"""SwarmFetch coordinator. Run as a single process on a trusted private network."""
import asyncio
import hashlib
import ipaddress
import json
import os
import secrets
import shutil
import re
import sys
import socket
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse, parse_qs

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response
from io import BytesIO
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parent
OUT = Path(os.environ.get('OUTPUT_DIR', ROOT.parent / 'downloads')).resolve()
OUT.mkdir(parents=True, exist_ok=True)
STATE = OUT / 'swarmfetch-state.json'
QUEUE_FILE = OUT / 'swarmfetch-queue.json'
HOST_KEY = os.environ.get('SWARMFETCH_HOST_KEY') or secrets.token_urlsafe(24)
JOIN_KEY = os.environ.get('SWARMFETCH_JOIN_CODE') or secrets.token_urlsafe(12)
LEASE_SECONDS = 180
app = FastAPI()
app.mount('/static', StaticFiles(directory=ROOT / 'static'), name='static')
lock = asyncio.Lock()
state = None
queue = []
workers = {}
worker_order = []
rates = {}
download_tokens = {}
yt_proc = None


def note_worker(worker: str):
    if not worker:
        return
    workers[worker] = time.time()
    if worker not in worker_order:
        worker_order.append(worker)


def lan_ip():
    ips = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(('8.8.8.8', 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith('127.'):
                ips.append(ip)
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith('127.') and not ip.startswith('169.254.') and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    for prefix in ('192.168.', '10.'):
        for ip in ips:
            if ip.startswith(prefix):
                return ip
    return ips[0] if ips else '127.0.0.1'


def get_worker_url(request: Request):
    parsed = urlparse(str(request.base_url))
    host = parsed.hostname or ''
    if host in ('localhost', '127.0.0.1', '::1', '0.0.0.0'):
        port = f':{parsed.port}' if parsed.port else ''
        return f'{parsed.scheme}://{lan_ip()}{port}/worker'
    return str(request.base_url).rstrip('/') + '/worker'


def save():
    if state is None:
        STATE.unlink(missing_ok=True)
        return
    tmp = STATE.with_suffix('.tmp')
    with tmp.open('w', encoding='utf-8') as f:
        json.dump(state, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, STATE)


def save_queue():
    tmp = QUEUE_FILE.with_suffix('.tmp')
    with tmp.open('w', encoding='utf-8') as f:
        json.dump(queue, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, QUEUE_FILE)


def load():
    global state, queue
    if STATE.exists():
        try:
            state = json.loads(STATE.read_text(encoding='utf-8'))
            for c in state.get('chunks', []):
                if c['status'] != 'done':
                    c.update(status='pending', token=None, expires=0)
            if state.get('status') in ('downloading', 'verifying'):
                state['status'] = 'paused'
            save()
        except (ValueError, OSError, KeyError):
            state = None
    if QUEUE_FILE.exists():
        try:
            loaded_q = json.loads(QUEUE_FILE.read_text(encoding='utf-8'))
            if isinstance(loaded_q, list):
                queue = loaded_q
        except (ValueError, OSError):
            queue = []


def auth(request, host=False):
    value = request.headers.get('x-swarm-key', '')
    expected = HOST_KEY if host else JOIN_KEY
    if not secrets.compare_digest(value, expected):
        raise HTTPException(401, 'Invalid access code')


def validate_url(url):
    p = urlparse(url)
    if p.scheme not in ('http', 'https') or not p.hostname or p.username or p.password:
        raise ValueError('Only HTTP(S) URLs without embedded credentials are supported')
    try:
        for info in socket.getaddrinfo(p.hostname, p.port or (443 if p.scheme == 'https' else 80), type=socket.SOCK_STREAM):
            if not ipaddress.ip_address(info[4][0]).is_global:
                raise ValueError('Private, local and reserved source addresses are blocked')
    except (socket.gaierror, ValueError) as e:
        raise ValueError(f'Invalid or unsafe source: {e}') from e


async def request_follow(client, method, url, **kwargs):
    for _ in range(6):
        validate_url(url)
        req = client.build_request(method, url, **kwargs)
        response = await client.send(req, stream=True, follow_redirects=False)
        if response.status_code in (301, 302, 303, 307, 308) and response.headers.get('location'):
            url = urljoin(url, response.headers['location'])
            await response.aclose()
            continue
        return response
    raise ValueError('Too many redirects')


def safe_name(url):
    name = Path(urlparse(url).path).name or 'download.bin'
    name = ''.join(c for c in name if c.isalnum() or c in '._-')[:150].strip('.')
    return name or 'download.bin'


def clean_title(raw: str) -> str:
    cleaned = re.sub(r'[\\/*?:"<>|\r\n\t]+', ' ', raw or '').strip()
    cleaned = re.sub(r'\s+', ' ', cleaned)[:120].strip('. ')
    return cleaned


class Start(BaseModel):
    url: str = Field(max_length=4096)
    chunk_mb: int = Field(default=32, ge=1, le=128)
    checksum: str = ''


class QueueAdd(BaseModel):
    urls: list[str] = Field(min_length=1, max_length=50)
    kind: str = Field(default='auto')
    chunk_mb: int = Field(default=32, ge=1, le=128)
    checksum: str = ''
    quality: str = Field(default='1080')
    subtitles: bool = Field(default=False)


class FileAction(BaseModel):
    path: str = Field(max_length=512)


@app.get('/')
async def home():
    return FileResponse(ROOT / 'static/index.html')


@app.get('/api/qr')
async def qr(request: Request):
    import qrcode
    image = qrcode.make(get_worker_url(request))
    buf = BytesIO()
    image.save(buf, format='PNG')
    return Response(buf.getvalue(), media_type='image/png')


@app.get('/worker')
async def worker_page():
    return FileResponse(ROOT / 'static/worker.html')


async def start_direct_internal(url: str, chunk_mb: int = 32, checksum: str = ''):
    global state
    if checksum and (len(checksum) != 64 or any(c not in '0123456789abcdefABCDEF' for c in checksum)):
        raise ValueError('SHA-256 must be 64 hexadecimal characters')
    async with lock:
        if state and state['status'] in ('downloading', 'verifying'):
            raise ValueError('A download is already active')
    async with httpx.AsyncClient(timeout=30, trust_env=False, headers={'Accept-Encoding': 'identity'}) as client:
        r = await request_follow(client, 'GET', url, headers={'Range': 'bytes=0-0'})
        final_url, headers, code = str(r.url), r.headers, r.status_code
        await r.aclose()
        if code >= 400:
            raise ValueError(f'Source returned HTTP {code}')
        content_range = headers.get('content-range', '')
        size = int(content_range.split('/')[-1]) if code == 206 and content_range.startswith('bytes 0-0/') else 0
        etag = headers.get('etag', '')
        strong_etag = etag if etag and not etag.startswith('W/') else ''
        expose = headers.get('access-control-expose-headers', '').lower().split(',')
        cors = headers.get('access-control-allow-origin') == '*' and (set(['content-range', 'etag']).issubset({x.strip() for x in expose}) or '*' in [x.strip() for x in expose])
        distributed = bool(size and strong_etag and cors)

    async with lock:
        if state and state['status'] in ('downloading', 'verifying'):
            raise ValueError('A download is already active')
        name = safe_name(final_url)
        output = OUT / name
        if output in (STATE, QUEUE_FILE) or output.exists():
            raise ValueError(f'Output {name} already exists; move or delete it first')
        chunk_bytes = chunk_mb * 1024 * 1024
        if distributed and (size + chunk_bytes - 1) // chunk_bytes > 10000:
            raise ValueError('Too many chunks; choose a larger chunk size')
        chunks = [{'start': i, 'end': min(i + chunk_bytes, size) - 1, 'status': 'pending', 'token': None, 'expires': 0} for i in range(0, size, chunk_bytes)] if distributed else []
        rates.clear()
        state = dict(url=final_url, filename=name, size=size, etag=strong_etag, mode='distributed' if distributed else 'coordinator', status='downloading', chunks=chunks, checksum=checksum.lower(), digest='', error='', started=time.time(), bytes=0)
        with output.open('xb') as f:
            if distributed:
                f.truncate(size)
        save()
        if not distributed:
            asyncio.create_task(stream_download())
        return {'mode': state['mode'], 'reason': 'Browser mode requires CORS, exposed Content-Range and ETag, byte ranges, and a strong ETag.'}


@app.post('/api/start')
async def start(body: Start, request: Request):
    auth(request, True)
    try:
        return await start_direct_internal(body.url, body.chunk_mb, body.checksum)
    except (ValueError, httpx.HTTPError) as e:
        raise HTTPException(400, str(e))


async def stream_download():
    global state
    sample_time, sample_bytes = time.monotonic(), 0
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(60, connect=15), trust_env=False, headers={'Accept-Encoding': 'identity'}) as client:
            r = await request_follow(client, 'GET', state['url'])
            if r.status_code != 200:
                raise ValueError(f'Source returned HTTP {r.status_code}')
            with (OUT / state['filename']).open('wb') as f:
                async for data in r.aiter_bytes():
                    if not state or state.get('status') != 'downloading':
                        break
                    f.write(data)
                    state['bytes'] += len(data)
                    now = time.monotonic()
                    if now - sample_time >= 1:
                        rates['coordinator'] = dict(time=now, speed=(state['bytes'] - sample_bytes) / (now - sample_time))
                        sample_time, sample_bytes = now, state['bytes']
                f.flush()
                os.fsync(f.fileno())
            await r.aclose()
        if not state or state.get('status') == 'cancelled':
            (OUT / state['filename']).unlink(missing_ok=True)
            return
        await finish()
    except Exception as e:
        if state and state.get('status') != 'cancelled':
            state['status'], state['error'] = 'error', str(e)
            save()


async def finish():
    if not state or state.get('status') == 'cancelled':
        return
    state['status'] = 'verifying'
    save()
    path = OUT / state['filename']
    def digest():
        h = hashlib.sha256()
        with path.open('rb') as f:
            for b in iter(lambda: f.read(1024 * 1024), b''):
                h.update(b)
        return h.hexdigest()
    state['digest'] = await asyncio.to_thread(digest)
    if state.get('status') == 'cancelled':
        path.unlink(missing_ok=True)
        return
    state['status'] = 'mismatch' if state['checksum'] and state['digest'] != state['checksum'] else 'complete'
    save()
    if state['status'] == 'complete':
        asyncio.create_task(process_queue())


class YouTubeStart(BaseModel):
    url: str = Field(max_length=4096)
    chunk_mb: int = Field(default=16, ge=1, le=64)
    quality: str = Field(default='1080')
    subtitles: bool = Field(default=False)


def is_youtube_url(url: str) -> bool:
    p = urlparse(url)
    return p.scheme == 'https' and p.hostname in ('youtube.com', 'www.youtube.com', 'm.youtube.com', 'youtu.be')


def canonical_youtube_url(url):
    p = urlparse(url)
    if p.scheme != 'https' or p.username or p.password or p.port or p.hostname not in ('youtube.com', 'www.youtube.com', 'm.youtube.com', 'youtu.be'):
        raise ValueError('Enter a public HTTPS YouTube video URL')
    if p.hostname == 'youtu.be':
        video_id = p.path.strip('/')
    elif p.path == '/watch':
        values = parse_qs(p.query).get('v', [])
        video_id = values[0] if len(values) == 1 else ''
    elif p.path.startswith('/shorts/'):
        video_id = p.path[len('/shorts/'):]
    else:
        video_id = ''
    if not re.fullmatch(r'[A-Za-z0-9_-]{11}', video_id):
        raise ValueError('Enter a single YouTube video URL, not a playlist')
    return 'https://www.youtube.com/watch?v=' + video_id


async def youtube_info(url):
    proc = await asyncio.create_subprocess_exec(sys.executable, '-m', 'yt_dlp', '--ignore-config', '--no-playlist', '--no-cache-dir', '--skip-download', '--no-warnings', '--dump-single-json', '--', url, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        output, _ = await asyncio.wait_for(proc.communicate(), 90)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise ValueError('YouTube lookup timed out')
    if proc.returncode != 0:
        raise ValueError('Unable to resolve this video without login or DRM; YouTube may block automated access')
    try:
        result = json.loads(output)
        if not isinstance(result, dict) or result.get('_type') in ('playlist', 'multi_video') or result.get('is_live'):
            raise ValueError('Only individual, non-live videos are supported')
        return result.get('formats', []), clean_title(result.get('title', ''))
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise ValueError('Could not read YouTube format information') from e


async def browser_stream(client, candidates):
    for fmt in candidates[:12]:
        url = fmt.get('url', '')
        if not isinstance(url, str) or not url.startswith('https://') or fmt.get('protocol') not in ('https', 'http'):
            continue
        try:
            r = await request_follow(client, 'GET', url, headers={'Range': 'bytes=0-0', 'Origin': 'http://swarmfetch.invalid'})
            headers, code, final = r.headers, r.status_code, str(r.url)
            await r.aclose()
            match = re.fullmatch(r'bytes 0-0/([0-9]+)', headers.get('content-range', ''))
            etag = headers.get('etag', '')
            strong_etag = etag if etag.startswith('"') and etag.endswith('"') else ''
            expose = {x.strip().lower() for x in headers.get('access-control-expose-headers', '').split(',')}
            origin_ok = headers.get('access-control-allow-origin') in ('*', 'http://swarmfetch.invalid')
            if code == 206 and match and int(match.group(1)) > 0 and origin_ok and (('*' in expose) or ('content-range' in expose)):
                return {'url': final, 'size': int(match.group(1)), 'etag': strong_etag}
        except (ValueError, httpx.HTTPError):
            continue
    raise ValueError('No stream was compatible with phone workers')


async def download_youtube_coordinator(url, folder, quality='1080', subtitles=False):
    global state, yt_proc
    parsed_bytes = 0
    parsed_total = 0
    completed_stream_bytes = 0
    last_stream_bytes = 0
    last_stream_total = 0

    async def poll_progress():
        sample_time = time.monotonic()
        sample_bytes = 0
        while True:
            await asyncio.sleep(0.8)
            if not state or state.get('status') != 'downloading':
                break
            folder_path = OUT / folder
            if not folder_path.exists():
                continue
            disk_bytes = sum(p.stat().st_size for p in folder_path.iterdir() if p.is_file() and '.part' in p.name)
            current_bytes = max(parsed_bytes, disk_bytes)
            now = time.monotonic()
            if now > sample_time:
                speed = max(0.0, (current_bytes - sample_bytes) / (now - sample_time))
                rates['coordinator'] = dict(time=now, speed=speed)
                sample_time, sample_bytes = now, current_bytes
            state['bytes'] = current_bytes
            if parsed_total >= current_bytes and parsed_total > 0:
                state['size'] = parsed_total

    poll_task = asyncio.create_task(poll_progress())
    try:
        cmd = [
            sys.executable, '-m', 'yt_dlp',
            '--ignore-config', '--no-playlist', '--no-cache-dir', '--newline',
            '--progress-template', 'download:PROG:%(progress.downloaded_bytes)s:%(progress.total_bytes)s:%(progress.total_bytes_estimate)s',
        ]
        if quality == 'audio':
            out_tpl = str(OUT / folder / 'audio.%(ext)s')
            cmd += ['-f', 'ba[ext=m4a]/ba/b', '--extract-audio', '--audio-format', 'm4a']
        else:
            max_h = int(quality) if quality in ('1080', '720', '480') else 1080
            out_tpl = str(OUT / folder / 'video.%(ext)s')
            cmd += [
                '-f', f'bv*[height<={max_h}][ext=mp4]+ba[ext=m4a]/bv*[height<={max_h}]+ba/b[height<={max_h}]/b',
                '--merge-output-format', 'mkv',
            ]
            if subtitles:
                cmd += ['--write-subs', '--write-auto-subs', '--sub-langs', 'en.*,en', '--embed-subs']
        cmd += ['-o', out_tpl, '--', url]

        yt_proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
        while True:
            line = await yt_proc.stdout.readline()
            if not line:
                break
            text = line.decode('utf-8', errors='ignore').strip()
            if text.startswith('PROG:'):
                parts = text.split(':')
                if len(parts) >= 4:
                    try:
                        dl = int(float(parts[1])) if parts[1] not in ('NA', 'None', '') else 0
                        tot = int(float(parts[2])) if parts[2] not in ('NA', 'None', '') else (int(float(parts[3])) if parts[3] not in ('NA', 'None', '') else 0)
                        if dl < last_stream_bytes and last_stream_bytes > 0:
                            completed_stream_bytes += last_stream_total or last_stream_bytes
                        last_stream_bytes = dl
                        if tot > 0:
                            last_stream_total = tot
                        parsed_bytes = completed_stream_bytes + dl
                        if tot > 0:
                            parsed_total = completed_stream_bytes + tot
                    except ValueError:
                        pass
        rc = await yt_proc.wait()
        yt_proc = None
        if not state or state.get('status') == 'cancelled':
            shutil.rmtree(OUT / folder, ignore_errors=True)
            return
        if rc != 0:
            raise ValueError('YouTube blocked the download on this PC')
        files = [p for p in (OUT / folder).iterdir() if p.is_file() and not p.name.endswith('.part') and p.name != 'title.txt']
        if not files:
            raise ValueError('Downloaded file was not created')
        total = sum(p.stat().st_size for p in files)
        rates.clear()
        state['bytes'] = total
        state['size'] = total
        state['status'] = 'complete'
        save()
        asyncio.create_task(process_queue())
    except Exception as e:
        yt_proc = None
        rates.clear()
        if state and state.get('status') == 'cancelled':
            shutil.rmtree(OUT / folder, ignore_errors=True)
        elif state:
            state['status'], state['error'] = 'error', str(e)
            save()
    finally:
        poll_task.cancel()
        try:
            await poll_task
        except asyncio.CancelledError:
            pass


async def start_youtube_internal(raw_url: str, chunk_mb: int = 16, quality: str = '1080', subtitles: bool = False):
    global state
    url = canonical_youtube_url(raw_url)
    quality = quality if quality in ('1080', '720', '480', 'audio') else '1080'
    subtitles = bool(subtitles) and quality != 'audio'
    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
        raise ValueError('Install FFmpeg and ffprobe and add them to PATH before starting SwarmFetch')
    async with lock:
        if state and state['status'] in ('downloading', 'verifying'):
            raise ValueError('A download is already active')

    title = ''
    formats = []
    try:
        formats, title = await youtube_info(url)
    except ValueError:
        formats, title = [], ''

    async with lock:
        if state and state['status'] in ('downloading', 'verifying'):
            raise ValueError('A download is already active')
        if quality == 'audio' or subtitles or not formats:
            folder = 'youtube-' + secrets.token_hex(8)
            (OUT / folder).mkdir()
            if title:
                (OUT / folder / 'title.txt').write_text(title, encoding='utf-8')
            rates.clear()
            state = dict(url=url, filename=folder, size=0, etag='', mode='youtube-coordinator', status='downloading', chunks=[], checksum='', digest='', error='', started=time.time(), bytes=0, quality=quality, subtitles=subtitles)
            save()
            asyncio.create_task(download_youtube_coordinator(url, folder, quality, subtitles))
            label = 'Audio Only (M4A)' if quality == 'audio' else f'{quality}p' + (' + Subtitles' if subtitles else '')
            return {'mode': 'youtube-coordinator', 'reason': f'Downloading {label} directly on PC.'}

    max_h = int(quality)
    try:
        videos = [f for f in formats if isinstance(f, dict) and f.get('vcodec') not in (None, 'none') and f.get('acodec') == 'none' and f.get('height') and f['height'] <= max_h and not f.get('has_drm')]
        audios = [f for f in formats if isinstance(f, dict) and f.get('vcodec') == 'none' and f.get('acodec') not in (None, 'none') and not f.get('has_drm')]
        if not audios or not videos:
            raise ValueError('No separate non-DRM video/audio streams available')
        videos.sort(key=lambda f: (f.get('height') or 0, f.get('tbr') or 0), reverse=True)
        audios.sort(key=lambda f: (1 if f.get('audio_channels') == 6 else 0, f.get('audio_channels') or 0, f.get('abr') or 0), reverse=True)
        async with httpx.AsyncClient(timeout=30, trust_env=False, headers={'Accept-Encoding': 'identity'}) as client:
            video = await browser_stream(client, videos)
            audio = await browser_stream(client, audios)
    except (ValueError, httpx.HTTPError, OSError):
        async with lock:
            if state and state['status'] in ('downloading', 'verifying'):
                raise ValueError('A download is already active')
            folder = 'youtube-' + secrets.token_hex(8)
            (OUT / folder).mkdir()
            if title:
                (OUT / folder / 'title.txt').write_text(title, encoding='utf-8')
            rates.clear()
            state = dict(url=url, filename=folder, size=0, etag='', mode='youtube-coordinator', status='downloading', chunks=[], checksum='', digest='', error='', started=time.time(), bytes=0, quality=quality, subtitles=subtitles)
            save()
            asyncio.create_task(download_youtube_coordinator(url, folder, quality, subtitles))
            return {'mode': 'youtube-coordinator', 'reason': f'Downloading {quality}p directly on PC.'}

    async with lock:
        if state and state['status'] in ('downloading', 'verifying'):
            raise ValueError('A download is already active')
        folder = 'youtube-' + secrets.token_hex(8)
        chunk_bytes = chunk_mb * 1024 * 1024
        chunks = []
        for track, stream in (('video', video), ('audio', audio)):
            for start in range(0, stream['size'], chunk_bytes):
                chunks.append({'start': start, 'end': min(start + chunk_bytes, stream['size']) - 1, 'status': 'pending', 'token': None, 'expires': 0, 'track': track})
        if len(chunks) > 10000:
            raise ValueError('Too many chunks')
        (OUT / folder).mkdir()
        if title:
            (OUT / folder / 'title.txt').write_text(title, encoding='utf-8')
        for name, stream in (('video', video), ('audio', audio)):
            with (OUT / folder / (name + '.part')).open('xb') as f:
                f.truncate(stream['size'])
        rates.clear()
        state = dict(url='', filename=folder, size=video['size'] + audio['size'], etag='', mode='youtube-shared', status='downloading', chunks=chunks, checksum='', digest='', error='', started=time.time(), bytes=0, streams={'video': video, 'audio': audio}, quality=quality, subtitles=subtitles)
        save()
        return {'mode': 'youtube-shared', 'reason': 'Waiting for compatible browser workers.'}


@app.post('/api/youtube')
async def start_youtube(body: YouTubeStart, request: Request):
    auth(request, True)
    try:
        return await start_youtube_internal(body.url, body.chunk_mb, body.quality, body.subtitles)
    except ValueError as e:
        code = 503 if 'FFmpeg' in str(e) else 400
        raise HTTPException(code, str(e))


async def finish_youtube():
    try:
        if not state or state.get('status') == 'cancelled':
            return
        state['status'] = 'verifying'
        save()
        folder = OUT / state['filename']
        tmp = folder / 'merged.tmp.mkv'
        proc = await asyncio.create_subprocess_exec(shutil.which('ffmpeg'), '-nostdin', '-y', '-v', 'error', '-i', str(folder / 'video.part'), '-i', str(folder / 'audio.part'), '-map', '0:v:0', '-map', '1:a:0', '-c', 'copy', str(tmp), stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        if await proc.wait() != 0:
            raise ValueError('FFmpeg could not combine the video and audio streams')
        probe = await asyncio.create_subprocess_exec(shutil.which('ffprobe'), '-v', 'error', '-select_streams', 'a:0', '-show_entries', 'stream=channels,channel_layout', '-of', 'json', str(tmp), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        output, _ = await probe.communicate()
        streams = json.loads(output).get('streams', []) if not probe.returncode else []
        stream = streams[0] if streams else {}
        channels = stream.get('channels') or 0
        if channels < 1:
            raise ValueError('The assembled audio stream could not be verified')
        out_name = 'video-5.1.mkv' if channels == 6 and stream.get('channel_layout') in ('5.1', '5.1(side)') else 'video.mkv'
        os.replace(tmp, folder / out_name)
        (folder / 'video.part').unlink(missing_ok=True)
        (folder / 'audio.part').unlink(missing_ok=True)
        state['status'] = 'complete'
        save()
        asyncio.create_task(process_queue())
    except Exception as e:
        if state and state.get('status') != 'cancelled':
            state['status'], state['error'] = 'error', str(e)
            save()


async def process_queue():
    global state
    while True:
        async with lock:
            if not queue:
                return
            if state and state.get('status') in ('downloading', 'verifying'):
                return
            item = queue.pop(0)
            save_queue()
        try:
            if item['kind'] == 'youtube':
                await start_youtube_internal(item['url'], item.get('chunk_mb', 16), item.get('quality', '1080'), item.get('subtitles', False))
            else:
                await start_direct_internal(item['url'], item.get('chunk_mb', 32), item.get('checksum', ''))
            return
        except Exception as e:
            async with lock:
                state = dict(
                    url=item['url'],
                    filename=item.get('label', 'queued-item'),
                    size=0,
                    etag='',
                    mode='queue',
                    status='error',
                    chunks=[],
                    checksum='',
                    digest='',
                    error=f'Queued item failed: {e}',
                    started=time.time(),
                    bytes=0,
                )
                save()


@app.post('/api/queue')
async def add_to_queue(body: QueueAdd, request: Request):
    auth(request, True)
    added = []
    async with lock:
        for raw in body.urls:
            u = raw.strip()
            if not u:
                continue
            kind = body.kind
            if kind == 'auto':
                kind = 'youtube' if is_youtube_url(u) else 'direct'
            if kind == 'youtube':
                try:
                    u = canonical_youtube_url(u)
                except ValueError as e:
                    raise HTTPException(400, f'Invalid YouTube URL ({u}): {e}')
                vid = parse_qs(urlparse(u).query).get('v', ['video'])[0]
                q_label = 'Audio M4A' if body.quality == 'audio' else f'{body.quality}p'
                label = f'YouTube ({vid}) · {q_label}'
                item = {'id': secrets.token_hex(6), 'kind': 'youtube', 'url': u, 'chunk_mb': min(body.chunk_mb, 64), 'quality': body.quality, 'subtitles': body.subtitles, 'label': label}
            else:
                try:
                    validate_url(u)
                except ValueError as e:
                    raise HTTPException(400, f'Invalid URL ({u}): {e}')
                item = {'id': secrets.token_hex(6), 'kind': 'direct', 'url': u, 'chunk_mb': body.chunk_mb, 'checksum': body.checksum.strip() if len(body.urls) == 1 else '', 'label': safe_name(u)}
            queue.append(item)
            added.append(item)
        if not added:
            raise HTTPException(400, 'Enter at least one valid URL')
        save_queue()
        idle = not state or state.get('status') not in ('downloading', 'verifying')
    if idle:
        asyncio.create_task(process_queue())
    return {'ok': True, 'added': len(added), 'message': f'Added {len(added)} item(s) to queue.'}


@app.delete('/api/queue/{item_id}')
async def remove_queue_item(item_id: str, request: Request):
    auth(request, True)
    async with lock:
        before = len(queue)
        queue[:] = [item for item in queue if item.get('id') != item_id]
        if len(queue) == before:
            raise HTTPException(404, 'Queue item not found')
        save_queue()
    return {'ok': True, 'message': 'Removed from queue.'}


@app.post('/api/queue/clear')
async def clear_queue(request: Request):
    auth(request, True)
    async with lock:
        queue.clear()
        save_queue()
    return {'ok': True, 'message': 'Queue cleared.'}


@app.post('/api/cancel')
async def cancel(request: Request):
    global state, yt_proc
    auth(request, True)
    async with lock:
        if not state or state['status'] in ('complete', 'cancelled', 'mismatch'):
            raise HTTPException(409, 'No active download to cancel')
        mode = state.get('mode')
        filename = state.get('filename')
        state['status'] = 'cancelled'
        state['error'] = 'Cancelled by host'
        rates.clear()
        if yt_proc and yt_proc.returncode is None:
            try:
                yt_proc.kill()
            except ProcessLookupError:
                pass
        if filename:
            target = OUT / filename
            if mode in ('youtube-coordinator', 'youtube-shared'):
                shutil.rmtree(target, ignore_errors=True)
            else:
                target.unlink(missing_ok=True)
        save()
        return {'ok': True, 'message': 'Download cancelled and temporary files cleaned up.'}


@app.post('/api/resume')
async def resume(request: Request):
    auth(request, True)
    async with lock:
        if not state or state['status'] not in ('paused', 'error'):
            raise HTTPException(409, 'No interrupted download to resume')
        if not (OUT / state['filename']).exists():
            raise HTTPException(409, 'Output file is missing')
        state.update(status='downloading', error='')
        if state['mode'] == 'torrent':
            state['status'] = 'paused'
            raise HTTPException(409, 'Torrent support has been removed. Existing files were not deleted.')
        if state['mode'] == 'youtube-shared':
            if not all((OUT / state['filename'] / (track + '.part')).is_file() for track in ('video', 'audio')):
                state['status'] = 'paused'
                raise HTTPException(409, 'YouTube staging files are missing')
            if all(c['status'] == 'done' for c in state['chunks']):
                asyncio.create_task(finish_youtube())
        elif state['mode'] == 'youtube-coordinator':
            asyncio.create_task(download_youtube_coordinator(state['url'], state['filename'], state.get('quality', '1080'), state.get('subtitles', False)))
        elif state['mode'] == 'coordinator':
            state['bytes'] = 0
            asyncio.create_task(stream_download())
        elif all(c['status'] == 'done' for c in state['chunks']):
            asyncio.create_task(finish())
        save()
        return {'ok': True, 'message': 'Resumed.'}


@app.post('/api/claim')
async def claim(request: Request):
    auth(request)
    data = await request.json()
    worker = str(data.get('worker', 'worker'))[:40]
    async with lock:
        note_worker(worker)
        if not state or state['status'] != 'downloading' or state['mode'] not in ('distributed', 'youtube-shared'):
            return {'task': None}
        now = time.time()
        for i, c in enumerate(state['chunks']):
            if c['status'] == 'pending' or (c['status'] == 'leased' and c['expires'] < now):
                c.update(status='leased', token=secrets.token_urlsafe(24), expires=now + LEASE_SECONDS, worker=worker)
                rates.pop(i, None)
                save()
                stream = state['streams'][c['track']] if state['mode'] == 'youtube-shared' else state
                return {'task': {'id': i, 'start': c['start'], 'end': c['end'], 'url': stream['url'], 'etag': stream['etag'], 'size': stream['size'], 'token': c['token']}}
        return {'task': None}


def lease(i, token):
    if not state or state['status'] != 'downloading' or i < 0 or i >= len(state['chunks']):
        raise HTTPException(409, 'Download or chunk unavailable')
    c = state['chunks'][i]
    if c['status'] != 'leased' or c['expires'] < time.time() or not secrets.compare_digest(c['token'] or '', token):
        raise HTTPException(409, 'Lease expired or invalid')
    return c


@app.post('/api/renew/{i}')
async def renew(i: int, request: Request):
    auth(request)
    async with lock:
        c = lease(i, request.headers.get('x-lease-token', ''))
        c['expires'] = time.time() + LEASE_SECONDS
        note_worker(c.get('worker', ''))
        return {'ok': True}


@app.post('/api/progress/{i}')
async def progress(i: int, request: Request):
    auth(request)
    data = await request.json()
    async with lock:
        c = lease(i, request.headers.get('x-lease-token', ''))
        count = data.get('bytes')
        if not isinstance(count, int) or isinstance(count, bool) or not 0 <= count <= c['end'] - c['start'] + 1:
            raise HTTPException(400, 'Invalid progress')
        now = time.monotonic()
        old = rates.get(i)
        speed = max(0, count - old['count']) / (now - old['time']) if old and old['token'] == c['token'] and now > old['time'] else 0
        rates[i] = dict(count=count, time=now, speed=speed, token=c['token'])
        c['expires'] = time.time() + LEASE_SECONDS
        note_worker(c.get('worker', ''))
        return {'ok': True}


@app.post('/api/upload/{i}')
async def upload(i: int, request: Request):
    auth(request)
    token = request.headers.get('x-lease-token', '')
    claimed_hash = request.headers.get('x-chunk-sha256', '')
    async with lock:
        c = lease(i, token)
        expected = c['end'] - c['start'] + 1
    length = request.headers.get('content-length')
    if length and (not length.isdigit() or int(length) != expected):
        raise HTTPException(413, 'Incorrect upload size')
    tmp = OUT / ('.chunk-' + secrets.token_hex(12))
    count, h = 0, hashlib.sha256()
    try:
        with tmp.open('xb') as f:
            async for data in request.stream():
                count += len(data)
                if count > expected:
                    raise HTTPException(413, 'Chunk too large')
                h.update(data)
                f.write(data)
        if count != expected or not secrets.compare_digest(h.hexdigest(), claimed_hash):
            raise HTTPException(400, 'Chunk length or SHA-256 mismatch')
        async with lock:
            c = lease(i, token)
            destination = OUT / state['filename'] / (c['track'] + '.part') if state['mode'] == 'youtube-shared' else OUT / state['filename']
            with destination.open('r+b') as dest, tmp.open('rb') as src:
                dest.seek(c['start'])
                for data in iter(lambda: src.read(1024 * 1024), b''):
                    dest.write(data)
                dest.flush()
                os.fsync(dest.fileno())
            rates.pop(i, None)
            c.update(status='done', token=None, expires=0, hash=h.hexdigest())
            state['bytes'] += count
            save()
            if all(x['status'] == 'done' for x in state['chunks']):
                state['status'] = 'verifying'
                save()
                asyncio.create_task(finish_youtube() if state['mode'] == 'youtube-shared' else finish())
        return {'ok': True}
    finally:
        tmp.unlink(missing_ok=True)


def list_finished_files():
    active_name = state.get('filename') if state and state.get('status') in ('downloading', 'verifying', 'paused') else None
    items = []
    if not OUT.exists():
        return items
    for entry in OUT.iterdir():
        if entry.name.startswith('.') or entry in (STATE, QUEUE_FILE) or entry.name.endswith('.tmp'):
            continue
        if active_name and entry.name == active_name:
            continue
        try:
            if entry.is_file():
                st = entry.stat()
                items.append({'path': entry.name, 'name': entry.name, 'download_name': entry.name, 'size': st.st_size, 'mtime': st.st_mtime})
            elif entry.is_dir() and entry.name.startswith('youtube-'):
                media_files = [f for f in entry.iterdir() if f.is_file() and not f.name.endswith('.part') and f.name != 'title.txt']
                if not media_files:
                    continue
                media = media_files[0]
                st = media.stat()
                title_file = entry / 'title.txt'
                raw_title = title_file.read_text(encoding='utf-8').strip() if title_file.exists() else ''
                dl_name = f'{raw_title}{media.suffix}' if raw_title else f'{entry.name}-{media.name}'
                disp_name = f'{raw_title}{media.suffix}' if raw_title else f'{media.name} ({entry.name})'
                items.append({'path': f'{entry.name}/{media.name}', 'name': disp_name, 'download_name': dl_name, 'size': st.st_size, 'mtime': st.st_mtime})
        except OSError:
            continue
    items.sort(key=lambda x: x['mtime'], reverse=True)
    return items


def resolve_library_file(rel_path: str) -> Path:
    norm = rel_path.replace('\\', '/').strip('/')
    if not norm or '..' in norm.split('/'):
        raise HTTPException(400, 'Invalid file path')
    target = (OUT / norm).resolve()
    if OUT not in target.parents or target in (STATE, QUEUE_FILE) or not target.is_file():
        raise HTTPException(404, 'File not found')
    active_name = state.get('filename') if state and state.get('status') in ('downloading', 'verifying', 'paused') else None
    if active_name and (target.name == active_name or target.parent.name == active_name):
        raise HTTPException(409, 'Cannot access a file while it is downloading')
    return target


@app.post('/api/files/token')
async def create_file_token(body: FileAction, request: Request):
    auth(request, True)
    target = resolve_library_file(body.path)
    dl_name = target.name
    if target.parent != OUT and target.parent.name.startswith('youtube-'):
        title_file = target.parent / 'title.txt'
        raw_title = title_file.read_text(encoding='utf-8').strip() if title_file.exists() else ''
        dl_name = f'{raw_title}{target.suffix}' if raw_title else f'{target.parent.name}-{target.name}'
    now = time.time()
    for k in [k for k, v in download_tokens.items() if v['expires'] < now]:
        download_tokens.pop(k, None)
    token = secrets.token_urlsafe(24)
    download_tokens[token] = {'target': target, 'filename': dl_name, 'expires': now + 60}
    return {'token': token}


@app.get('/api/files/stream/{token}')
async def stream_library_file(token: str):
    entry = download_tokens.pop(token, None)
    if not entry or entry['expires'] < time.time() or not entry['target'].is_file():
        raise HTTPException(404, 'Download link expired; click Download again')
    return FileResponse(entry['target'], filename=entry['filename'])


@app.post('/api/files/delete')
async def delete_library_file(body: FileAction, request: Request):
    global state
    auth(request, True)
    async with lock:
        target = resolve_library_file(body.path)
        parent = target.parent
        target.unlink(missing_ok=True)
        if parent != OUT and parent.name.startswith('youtube-'):
            shutil.rmtree(parent, ignore_errors=True)
            if state and state.get('filename') == parent.name:
                state = None
                save()
        elif state and state.get('filename') == target.name:
            state = None
            save()
    return {'ok': True, 'message': 'File deleted from disk.'}


def build_worker_stats():
    now_wall = time.time()
    now_mono = time.monotonic()
    chunks = state.get('chunks', []) if state else []
    for c in chunks:
        w = c.get('worker')
        if w and w not in worker_order:
            worker_order.append(w)

    stats = []
    for idx, w in enumerate(worker_order):
        online = workers.get(w, 0) > now_wall - 60
        done_chunks = sum(1 for c in chunks if c.get('worker') == w and c.get('status') == 'done')
        done_bytes = sum((c['end'] - c['start'] + 1) for c in chunks if c.get('worker') == w and c.get('status') == 'done')
        active_chunks = sum(1 for c in chunks if c.get('worker') == w and c.get('status') == 'leased' and c.get('expires', 0) >= now_wall)
        speed_bps = 0.0
        if state and state.get('status') == 'downloading':
            for i, c in enumerate(chunks):
                if c.get('worker') == w and c.get('status') == 'leased':
                    r = rates.get(i)
                    if r and now_mono - r['time'] < 5:
                        speed_bps += r['speed']
        if online or done_chunks > 0 or active_chunks > 0:
            stats.append({
                'label': f'Phone {idx + 1}',
                'online': online,
                'speed_bps': speed_bps,
                'done_chunks': done_chunks,
                'done_bytes': done_bytes,
                'active_chunks': active_chunks,
            })

    if state and state.get('mode') in ('coordinator', 'youtube-coordinator') and state.get('status') == 'downloading':
        r = rates.get('coordinator')
        pc_speed = r['speed'] if r and now_mono - r['time'] < 5 else 0.0
        stats.append({
            'label': 'Laptop (PC)',
            'online': True,
            'speed_bps': pc_speed,
            'done_chunks': 0,
            'done_bytes': state.get('bytes', 0),
            'active_chunks': 1,
        })
    return stats


@app.get('/api/status')
async def status(request: Request):
    auth(request, True)
    online = sum(t > time.time() - 60 for t in workers.values())
    worker_url = get_worker_url(request)
    worker_stats = build_worker_stats()
    files = list_finished_files()
    base = {'workers': online, 'worker_url': worker_url, 'worker_stats': worker_stats, 'queue': queue, 'files': files}
    if not state:
        return {'active': False, **base}
    return {'active': True, **{k: state[k] for k in ('filename', 'size', 'mode', 'status', 'error', 'bytes', 'digest', 'checksum', 'started')}, 'chunks': [c['status'] for c in state['chunks']], **base, 'speed_bps': sum(v['speed'] for v in rates.values() if time.monotonic() - v['time'] < 5) if state['status'] == 'downloading' else 0}


load()
if __name__ == '__main__':
    import uvicorn
    port = int(os.environ.get('PORT', '8000'))
    ip = lan_ip()
    print(f'Host dashboard:   http://localhost:{port}\nPhone worker URL: http://{ip}:{port}/worker\nHost control key: {HOST_KEY}\nWorker join code: {JOIN_KEY}\nUse only on a trusted private LAN. HTTP is not encrypted.', flush=True)
    uvicorn.run(app, host=os.environ.get('HOST', '0.0.0.0'), port=port)
