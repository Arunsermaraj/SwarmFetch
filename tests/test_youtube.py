import hashlib
import pytest
from fastapi.testclient import TestClient
from test_coordinator import app


def test_youtube_url_allowlist(app):
    assert app.canonical_youtube_url('https://youtu.be/abcdefghijk?t=3') == 'https://www.youtube.com/watch?v=abcdefghijk'
    for u in ('http://youtube.com/watch?v=abcdefghijk', 'https://youtube.com.evil.test/watch?v=abcdefghijk', 'https://youtube.com/redirect?q=http://127.0.0.1/', 'https://youtube.com/playlist?list=abc'):
        with pytest.raises(ValueError): app.canonical_youtube_url(u)


def test_no_51_reports_error_and_removes_torrent_endpoint(app, monkeypatch):
    monkeypatch.setattr(app.shutil, 'which', lambda _: '/dummy')
    async def fake_formats(url):
        return [{'vcodec': 'h264', 'acodec': 'none', 'height': 720}, {'vcodec': 'none', 'acodec': 'aac', 'audio_channels': 2}]
    monkeypatch.setattr(app, 'youtube_formats', fake_formats)
    with TestClient(app.app) as client:
        r=client.post('/api/youtube',headers={'x-swarm-key':'host-secret'},json={'url':'https://youtu.be/abcdefghijk'})
        assert r.status_code==400 and '5.1' in r.json()['detail']
        assert client.post('/api/torrent',headers={'x-swarm-key':'host-secret'},content=b'de').status_code==404


def test_shared_youtube_chunks_are_written_to_separate_streams(app, monkeypatch):
    monkeypatch.setattr(app.shutil, 'which', lambda _: '/dummy')
    async def formats(url):
        return [{'vcodec':'h264','acodec':'none','height':720}, {'vcodec':'none','acodec':'aac','audio_channels':6}]
    streams=iter([{'url':'https://example.com/video','size':3,'etag':'"v"'}, {'url':'https://example.com/audio','size':3,'etag':'"a"'}])
    async def probe(client, candidates): return next(streams)
    async def fake_finish(): app.state['status']='complete'
    monkeypatch.setattr(app,'youtube_formats', formats)
    monkeypatch.setattr(app,'browser_stream', probe)
    monkeypatch.setattr(app,'finish_youtube', fake_finish)
    with TestClient(app.app) as client:
        host={'x-swarm-key':'host-secret'}; worker={'x-swarm-key':'worker-secret'}
        r=client.post('/api/youtube',headers=host,json={'url':'https://youtu.be/abcdefghijk','chunk_mb':1})
        assert r.status_code == 200, r.text
        for value in (b'vid',b'aud'):
            task=client.post('/api/claim',headers=worker,json={'worker':'phone'}).json()['task']
            headers={**worker,'x-lease-token':task['token'],'x-chunk-sha256':hashlib.sha256(value).hexdigest()}
            assert client.post('/api/upload/'+str(task['id']),headers=headers,content=value).status_code==200
        folder=app.OUT/app.state['filename']
        assert (folder/'video.part').read_bytes()==b'vid'
        assert (folder/'audio.part').read_bytes()==b'aud'


def test_browser_stream_rejects_missing_exposed_headers(app, monkeypatch):
    import asyncio
    import httpx
    async def response(client, method, url, **kwargs):
        return httpx.Response(206, request=httpx.Request('GET', url), headers={'content-range':'bytes 0-0/3','etag':'"v1"','access-control-allow-origin':'*','access-control-expose-headers':'etag'})
    monkeypatch.setattr(app, 'request_follow', response)
    with pytest.raises(ValueError, match='compatible'):
        asyncio.run(app.browser_stream(None, [{'url':'https://example.com/a', 'protocol':'https'}]))


def test_retired_torrent_cannot_resume_or_delete_data(app):
    app.state={'mode':'torrent','status':'paused','filename':'torrent-old', 'chunks':[]}
    folder=app.OUT/'torrent-old'; folder.mkdir(); (folder/'old.bin').write_bytes(b'keep')
    with TestClient(app.app) as client:
        response=client.post('/api/resume',headers={'x-swarm-key':'host-secret'})
        assert response.status_code==409
        assert 'removed' in response.json()['detail']
    assert (folder/'old.bin').read_bytes()==b'keep'
