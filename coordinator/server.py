"""SwarmFetch coordinator. Run as a single process on a trusted private network."""
import asyncio
import hashlib
import ipaddress
import json
import os
import secrets
import shutil
import re
import socket
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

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
torrent_process = None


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
                # Browsers must be able to read Content-Range to validate every response.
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


MAX_TORRENT_BYTES = 2 * 1024 * 1024


@app.post('/api/torrent')
async def start_torrent(request: Request):
    global state
    auth(request, True)
    if not shutil.which('aria2c'):
        raise HTTPException(503, 'aria2c was not found. Install aria2 and add it to PATH, then restart SwarmFetch.')
    data = bytearray()
    async for part in request.stream():
        data.extend(part)
        if len(data) > MAX_TORRENT_BYTES:
            raise HTTPException(413, 'Torrent file exceeds 2 MiB')
    if not data or data[:1] != b'd':
        raise HTTPException(400, 'Invalid torrent file')
    async with lock:
        if state and state['status'] in ('downloading', 'verifying'):
            raise HTTPException(409, 'A download is already active')
        job = secrets.token_hex(12)
        metadata = OUT / '.swarmfetch-torrents'
        metadata.mkdir(exist_ok=True)
        (metadata / (job + '.torrent')).write_bytes(data)
        folder = 'torrent-' + job
        (OUT / folder).mkdir()
        rates.clear()
        state = dict(url='', filename=folder, size=0, etag='', mode='torrent', status='downloading', chunks=[], checksum='', digest='', error='', started=time.time(), bytes=0, torrent_id=job)
        save()
        asyncio.create_task(run_torrent(job))
        return {'mode': 'torrent', 'reason': 'aria2 downloads on the coordinator only; browser workers do not download torrent peers.'}


async def run_torrent(job):
    global torrent_process
    process = None
    rpc_secret = secrets.token_urlsafe(24)
    # aria2 listens only on loopback and requires a fresh random RPC secret.
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    try:
        process = await asyncio.create_subprocess_exec(
            shutil.which('aria2c'), '--no-conf=true', '--enable-rpc=true',
            '--rpc-listen-all=false', f'--rpc-listen-port={port}', f'--rpc-secret={rpc_secret}',
            '--seed-time=0', '--continue=true', '--check-integrity=true',
            '--allow-overwrite=false', '--auto-file-renaming=false',
            '--file-allocation=none', '--summary-interval=0',
            '--dir=' + str(OUT / ('torrent-' + job)),
            str(OUT / '.swarmfetch-torrents' / (job + '.torrent')),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        torrent_process = process
        async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
            failures = 0
            while process.returncode is None:
                await asyncio.sleep(1)
                try:
                    response = await client.post(f'http://127.0.0.1:{port}/jsonrpc', json={'jsonrpc': '2.0', 'id': 'status', 'method': 'aria2.tellActive', 'params': ['token:' + rpc_secret, ['status', 'totalLength', 'completedLength', 'downloadSpeed', 'errorMessage']]})
                    body = response.json()
                    if 'result' not in body:
                        raise ValueError('aria2 RPC unavailable')
                    failures = 0
                    items = body['result']
                    if not items:
                        stopped_response = await client.post(f'http://127.0.0.1:{port}/jsonrpc', json={'jsonrpc': '2.0', 'id': 'stopped', 'method': 'aria2.tellStopped', 'params': ['token:' + rpc_secret, 0, 10, ['status', 'totalLength', 'completedLength', 'errorMessage']]})
                        stopped = stopped_response.json()
                        if 'result' not in stopped:
                            raise ValueError('aria2 RPC unavailable')
                        items = stopped['result']
                    if items:
                        item = items[0]
                        state['size'] = int(item.get('totalLength', 0))
                        state['bytes'] = int(item.get('completedLength', 0))
                        rates['torrent'] = dict(time=time.monotonic(), speed=int(item.get('downloadSpeed', 0)))
                        if item.get('status') == 'complete':
                            state['status'] = 'complete'
                            save()
                            return
                        if item.get('status') in ('error', 'removed'):
                            raise RuntimeError(item.get('errorMessage') or 'aria2 could not complete the torrent')
                except (httpx.HTTPError, ValueError, KeyError):
                    failures += 1
                    if failures > 15:
                        raise RuntimeError('Unable to contact aria2. Check the torrent and local RPC port.')
            code = await process.wait()
            if code != 0:
                raise RuntimeError(f'aria2 exited with code {code}; check the torrent file and network.')
            raise RuntimeError('aria2 exited before reporting a completed torrent')
    except Exception as e:
        state['status'], state['error'] = 'error', str(e)
        save()
    finally:
        rates.pop('torrent', None)
        if process and process.returncode is None:
            process.terminate()
            await process.wait()
        torrent_process = None


@app.on_event('shutdown')
async def stop_torrent():
    if torrent_process and torrent_process.returncode is None:
        torrent_process.terminate()
        await torrent_process.wait()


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
            if not shutil.which('aria2c') or not (OUT / '.swarmfetch-torrents' / (state['torrent_id'] + '.torrent')).is_file():
                state['status'] = 'paused'
                raise HTTPException(409, 'aria2c or saved torrent metadata is missing')
            asyncio.create_task(run_torrent(state['torrent_id']))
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
        if not state or state['status'] != 'downloading' or state['mode'] != 'distributed':
            return {'task': None}
        now = time.time()
        for i, c in enumerate(state['chunks']):
            if c['status'] == 'pending' or (c['status'] == 'leased' and c['expires'] < now):
                c.update(status='leased', token=secrets.token_urlsafe(24), expires=now + LEASE_SECONDS, worker=worker)
                rates.pop(i, None)
                save()
                return {'task': {'id': i, 'start': c['start'], 'end': c['end'], 'url': state['url'], 'etag': state['etag'], 'size': state['size'], 'token': c['token']}}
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
    # Stream into a bounded temporary file, then recheck the lease before writing.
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
            with (OUT / state['filename']).open('r+b') as dest, tmp.open('rb') as src:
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
                asyncio.create_task(finish())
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
