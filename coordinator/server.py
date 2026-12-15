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
HOST_KEY = os.environ.get('SWARMFETCH_HOST_KEY') or secrets.token_urlsafe(24)
JOIN_KEY = os.environ.get('SWARMFETCH_JOIN_CODE') or secrets.token_urlsafe(12)
LEASE_SECONDS = 180
app = FastAPI()
app.mount('/static', StaticFiles(directory=ROOT / 'static'), name='static')
lock = asyncio.Lock()
state = None
workers = {}
rates = {}


def save():
    tmp = STATE.with_suffix('.tmp')
    with tmp.open('w') as f:
        json.dump(state, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, STATE)


def load():
    global state
    if STATE.exists():
        try:
            state = json.loads(STATE.read_text())
            for c in state.get('chunks', []):
                if c['status'] != 'done':
                    c.update(status='pending', token=None, expires=0)
            if state.get('status') in ('downloading', 'verifying'):
                state['status'] = 'paused'
            save()
        except (ValueError, OSError, KeyError):
            state = None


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


class Start(BaseModel):
    url: str = Field(max_length=4096)
    chunk_mb: int = Field(default=32, ge=1, le=128)
    checksum: str = ''


@app.get('/')
async def home():
    return FileResponse(ROOT / 'static/index.html')


@app.get('/api/qr')
async def qr(request: Request):
    import qrcode
    image = qrcode.make(str(request.base_url).rstrip('/') + '/worker')
    buf = BytesIO()
    image.save(buf, format='PNG')
    return Response(buf.getvalue(), media_type='image/png')


@app.get('/worker')
async def worker_page():
    return FileResponse(ROOT / 'static/worker.html')


@app.post('/api/start')
async def start(body: Start, request: Request):
    global state
    auth(request, True)
    if body.checksum and (len(body.checksum) != 64 or any(c not in '0123456789abcdefABCDEF' for c in body.checksum)):
        raise HTTPException(400, 'SHA-256 must be 64 hexadecimal characters')
    async with lock:
        if state and state['status'] in ('downloading', 'verifying'):
            raise HTTPException(409, 'A download is already active')
        try:
            async with httpx.AsyncClient(timeout=30, trust_env=False, headers={'Accept-Encoding': 'identity'}) as client:
                r = await request_follow(client, 'GET', body.url, headers={'Range': 'bytes=0-0'})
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
        except (ValueError, httpx.HTTPError) as e:
            raise HTTPException(400, str(e))
        name = safe_name(final_url)
        output = OUT / name
        if output == STATE or output.exists():
            raise HTTPException(409, f'Output {name} already exists; move or rename it first')
        chunk_bytes = body.chunk_mb * 1024 * 1024
        if distributed and (size + chunk_bytes - 1) // chunk_bytes > 10000:
            raise HTTPException(400, 'Too many chunks; choose a larger chunk size')
        chunks = [{'start': i, 'end': min(i + chunk_bytes, size) - 1, 'status': 'pending', 'token': None, 'expires': 0} for i in range(0, size, chunk_bytes)] if distributed else []
        rates.clear()
        state = dict(url=final_url, filename=name, size=size, etag=strong_etag, mode='distributed' if distributed else 'coordinator', status='downloading', chunks=chunks, checksum=body.checksum.lower(), digest='', error='', started=time.time(), bytes=0)
        with output.open('xb') as f:
            if distributed:
                f.truncate(size)
        save()
        if not distributed:
            asyncio.create_task(stream_download())
        return {'mode': state['mode'], 'reason': 'Browser mode requires CORS, exposed Content-Range and ETag, byte ranges, and a strong ETag.'}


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
                    f.write(data)
                    state['bytes'] += len(data)
                    now = time.monotonic()
                    if now - sample_time >= 1:
                        rates['coordinator'] = dict(time=now, speed=(state['bytes'] - sample_bytes) / (now - sample_time))
                        sample_time, sample_bytes = now, state['bytes']
                f.flush()
                os.fsync(f.fileno())
            await r.aclose()
        await finish()
    except Exception as e:
        state['status'], state['error'] = 'error', str(e)
        save()


async def finish():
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
    state['status'] = 'mismatch' if state['checksum'] and state['digest'] != state['checksum'] else 'complete'
    save()


class YouTubeStart(BaseModel):
    url: str = Field(max_length=4096)
    chunk_mb: int = Field(default=16, ge=1, le=64)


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


async def youtube_formats(url):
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
        return result.get('formats', [])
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


async def download_youtube_coordinator(url, folder):
    global state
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
        out_tpl = str(OUT / folder / 'video.%(ext)s')
        proc = await asyncio.create_subprocess_exec(
            sys.executable, '-m', 'yt_dlp',
            '--ignore-config', '--no-playlist', '--no-cache-dir', '--newline',
            '--progress-template', 'download:PROG:%(progress.downloaded_bytes)s:%(progress.total_bytes)s:%(progress.total_bytes_estimate)s',
            '-f', 'bv*[height<=1080][ext=mp4]+ba[ext=m4a]/bv*[height<=1080]+ba/b[height<=1080]/b',
            '--merge-output-format', 'mkv',
            '-o', out_tpl, '--', url,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
        while True:
            line = await proc.stdout.readline()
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
        if await proc.wait() != 0:
            raise ValueError('YouTube blocked the download on this PC')
        files = [p for p in (OUT / folder).iterdir() if p.is_file() and not p.name.endswith('.part')]
        if not files:
            raise ValueError('Downloaded video file was not created')
        total = sum(p.stat().st_size for p in files)
        rates.clear()
        state['bytes'] = total
        state['size'] = total
        state['status'] = 'complete'
        save()
    except Exception as e:
        rates.clear()
        state['status'], state['error'] = 'error', str(e)
        save()
    finally:
        poll_task.cancel()
        try:
            await poll_task
        except asyncio.CancelledError:
            pass


@app.post('/api/youtube')
async def start_youtube(body: YouTubeStart, request: Request):
    global state
    auth(request, True)
    try:
        url = canonical_youtube_url(body.url)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
        raise HTTPException(503, 'Install FFmpeg and ffprobe and add them to PATH before starting SwarmFetch')
    async with lock:
        if state and state['status'] in ('downloading', 'verifying'):
            raise HTTPException(409, 'A download is already active')
        try:
            formats = await youtube_formats(url)
            videos = [f for f in formats if isinstance(f, dict) and f.get('vcodec') not in (None, 'none') and f.get('acodec') == 'none' and f.get('height') and f['height'] <= 1080 and not f.get('has_drm')]
            audios = [f for f in formats if isinstance(f, dict) and f.get('vcodec') == 'none' and f.get('acodec') not in (None, 'none') and not f.get('has_drm')]
            if not audios or not videos:
                raise ValueError('No separate non-DRM video/audio streams available')
            videos.sort(key=lambda f: (f.get('height') or 0, f.get('tbr') or 0), reverse=True)
            audios.sort(key=lambda f: (1 if f.get('audio_channels') == 6 else 0, f.get('audio_channels') or 0, f.get('abr') or 0), reverse=True)
            async with httpx.AsyncClient(timeout=30, trust_env=False, headers={'Accept-Encoding': 'identity'}) as client:
                video = await browser_stream(client, videos)
                audio = await browser_stream(client, audios)
        except (ValueError, httpx.HTTPError, OSError):
            folder = 'youtube-' + secrets.token_hex(8)
            (OUT / folder).mkdir()
            rates.clear()
            state = dict(url=url, filename=folder, size=0, etag='', mode='youtube-coordinator', status='downloading', chunks=[], checksum='', digest='', error='', started=time.time(), bytes=0)
            save()
            asyncio.create_task(download_youtube_coordinator(url, folder))
            return {'mode': 'youtube-coordinator', 'reason': 'YouTube blocked phone workers for this video; downloading directly on PC.'}
        folder = 'youtube-' + secrets.token_hex(8)
        chunk_bytes = body.chunk_mb * 1024 * 1024
        chunks = []
        for track, stream in (('video', video), ('audio', audio)):
            for start in range(0, stream['size'], chunk_bytes):
                chunks.append({'start': start, 'end': min(start + chunk_bytes, stream['size']) - 1, 'status': 'pending', 'token': None, 'expires': 0, 'track': track})
        if len(chunks) > 10000:
            raise HTTPException(400, 'Too many chunks')
        (OUT / folder).mkdir()
        for name, stream in (('video', video), ('audio', audio)):
            with (OUT / folder / (name + '.part')).open('xb') as f:
                f.truncate(stream['size'])
        rates.clear()
        state = dict(url='', filename=folder, size=video['size'] + audio['size'], etag='', mode='youtube-shared', status='downloading', chunks=chunks, checksum='', digest='', error='', started=time.time(), bytes=0, streams={'video': video, 'audio': audio})
        save()
        return {'mode': 'youtube-shared', 'reason': 'Waiting for compatible browser workers.'}


async def finish_youtube():
    try:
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
        state['status'] = 'complete'
        save()
    except Exception as e:
        state['status'], state['error'] = 'error', str(e)
        save()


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
            asyncio.create_task(download_youtube_coordinator(state['url'], state['filename']))
        elif state['mode'] == 'coordinator':
            state['bytes'] = 0
            asyncio.create_task(stream_download())
        elif all(c['status'] == 'done' for c in state['chunks']):
            asyncio.create_task(finish())
        save()
        return {'ok': True}


@app.post('/api/claim')
async def claim(request: Request):
    auth(request)
    data = await request.json()
    worker = str(data.get('worker', 'worker'))[:40]
    async with lock:
        workers[worker] = time.time()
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
        workers[c.get('worker', '')] = time.time()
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
        workers[c.get('worker', '')] = time.time()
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


@app.get('/api/status')
async def status(request: Request):
    auth(request, True)
    if not state:
        return {'active': False, 'workers': 0}
    return {'active': True, **{k: state[k] for k in ('filename', 'size', 'mode', 'status', 'error', 'bytes', 'digest', 'checksum', 'started')}, 'chunks': [c['status'] for c in state['chunks']], 'workers': sum(t > time.time() - 60 for t in workers.values()), 'speed_bps': sum(v['speed'] for v in rates.values() if time.monotonic() - v['time'] < 5) if state['status'] == 'downloading' else 0}


load()
if __name__ == '__main__':
    import uvicorn
    print(f'Host control key: {HOST_KEY}\nWorker join code: {JOIN_KEY}\nUse only on a trusted private LAN. HTTP is not encrypted.', flush=True)
    uvicorn.run(app, host=os.environ.get('HOST', '0.0.0.0'), port=int(os.environ.get('PORT', '8000')))