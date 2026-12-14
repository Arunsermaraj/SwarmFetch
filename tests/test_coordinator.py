import asyncio
import hashlib
import importlib.util
import os
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv('OUTPUT_DIR', str(tmp_path))
    monkeypatch.setenv('SWARMFETCH_HOST_KEY', 'host-secret')
    monkeypatch.setenv('SWARMFETCH_JOIN_CODE', 'worker-secret')
    spec = importlib.util.spec_from_file_location('swarm_server', Path(__file__).parents[1] / 'coordinator/server.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_url_safety(app):
    for url in ('file:///etc/passwd', 'http://127.0.0.1/', 'http://localhost/', 'http://user:pass@example.com/'):
        with pytest.raises(ValueError):
            app.validate_url(url)


def test_claim_and_verified_upload(app, monkeypatch):
    async def probe(client, method, url, **kwargs):
        return httpx.Response(206, request=httpx.Request('GET', url), headers={'content-range': 'bytes 0-0/3', 'etag': '"v1"', 'access-control-allow-origin': '*', 'access-control-expose-headers': 'Content-Range, ETag'})
    monkeypatch.setattr(app, 'request_follow', probe)
    host = {'x-swarm-key': 'host-secret'}
    worker = {'x-swarm-key': 'worker-secret'}
    with TestClient(app.app) as client:
        assert client.get('/api/status').status_code == 401
        r = client.post('/api/start', headers=host, json={'url': 'https://example.com/file.bin', 'checksum': hashlib.sha256(b'abc').hexdigest()})
        assert r.status_code == 200 and r.json()['mode'] == 'distributed'
        task = client.post('/api/claim', headers=worker, json={'worker': 'phone'}).json()['task']
        h = {**worker, 'x-lease-token': task['token'], 'x-chunk-sha256': hashlib.sha256(b'abc').hexdigest()}
        assert client.post('/api/upload/0', headers={**h, 'x-lease-token': 'wrong'}, content=b'abc').status_code == 409
        assert client.post('/api/upload/0', headers=h, content=b'wrong').status_code == 413
        assert client.post('/api/upload/0', headers=h, content=b'abc').status_code == 200
        assert (app.OUT / 'file.bin').read_bytes() == b'abc'
        assert client.post('/api/upload/0', headers=h, content=b'abc').status_code == 409
    asyncio.run(app.finish())
    assert app.state['status'] == 'complete'


def test_restart_resets_leases(app):
    app.state = {'status': 'downloading', 'chunks': [{'status': 'leased', 'token': 'secret', 'expires': 9999999999}]}
    app.save()
    app.load()
    assert app.state['status'] == 'paused'
    assert app.state['chunks'][0]['status'] == 'pending'
    assert app.state['chunks'][0]['token'] is None


def test_non_cors_uses_coordinator_fallback(app, monkeypatch):
    async def probe(client, method, url, **kwargs):
        return httpx.Response(206, request=httpx.Request('GET', url), headers={'content-range': 'bytes 0-0/3', 'etag': '"v1"'})
    async def no_stream():
        pass
    monkeypatch.setattr(app, 'request_follow', probe)
    monkeypatch.setattr(app, 'stream_download', no_stream)
    with TestClient(app.app) as client:
        r = client.post('/api/start', headers={'x-swarm-key': 'host-secret'}, json={'url': 'https://example.com/test.bin'})
        assert r.status_code == 200
        assert r.json()['mode'] == 'coordinator'
        assert not app.state['chunks']


def test_torrent_requires_host_key_and_aria2(app, monkeypatch):
    monkeypatch.setattr(app.shutil, 'which', lambda _: None)
    with TestClient(app.app) as client:
        assert client.post('/api/torrent', content=b'de').status_code == 401
        response = client.post('/api/torrent', headers={'x-swarm-key': 'host-secret'}, content=b'de')
        assert response.status_code == 503
        assert 'aria2c' in response.json()['detail']


def test_worker_progress_updates_speed_and_online(app, monkeypatch):
    app.state = {'status': 'downloading', 'mode': 'distributed', 'chunks': [{'start': 0, 'end': 999, 'status': 'leased', 'expires': 9999999999, 'token': 'lease', 'worker': 'phone'}]}
    headers = {'x-swarm-key': 'worker-secret', 'x-lease-token': 'lease'}
    with TestClient(app.app) as client:
        assert client.post('/api/progress/0', headers=headers, json={'bytes': 0}).status_code == 200
        assert client.post('/api/progress/0', headers=headers, json={'bytes': 500}).status_code == 200
    assert app.rates[0]['speed'] > 0
    assert 'phone' in app.workers
