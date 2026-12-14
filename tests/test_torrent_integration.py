"""Optional integration test: real aria2 + local BitTorrent peer; no public swarm."""
import hashlib
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

lt = pytest.importorskip('libtorrent')
from test_coordinator import app  # reuse isolated output directory fixture


@pytest.mark.skipif(not os.environ.get('SWARMFETCH_TEST_ARIA2'), reason='Set SWARMFETCH_TEST_ARIA2 to the real aria2c executable')
def test_torrent_from_local_peer(app, tmp_path, monkeypatch):
    aria2 = Path(os.environ['SWARMFETCH_TEST_ARIA2']).resolve()
    assert aria2.is_file()
    monkeypatch.setattr(app.shutil, 'which', lambda name: str(aria2) if name == 'aria2c' else None)
    source = tmp_path / 'seeder'
    source.mkdir()
    payload = os.urandom(2 * 1024 * 1024)
    (source / 'fixture.bin').write_bytes(payload)
    session = lt.session({'listen_interfaces': '127.0.0.1:0', 'enable_dht': False, 'enable_lsd': False, 'enable_upnp': False, 'enable_natpmp': False, 'allow_multiple_connections_per_ip': True})
    for _ in range(30):
        if session.listen_port():
            break
        time.sleep(.1)
    peer_port = session.listen_port()
    assert peer_port

    class Tracker(BaseHTTPRequestHandler):
        def do_GET(self):
            announced_port = parse_qs(urlsplit(self.path).query).get('port', [''])[0]
            peers = b'' if announced_port == str(peer_port) else bytes([127, 0, 0, 1]) + peer_port.to_bytes(2, 'big')
            body = lt.bencode({'interval': 5, 'peers': peers})
            self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *args):
            pass

    tracker = ThreadingHTTPServer(('127.0.0.1', 0), Tracker)
    thread = threading.Thread(target=tracker.serve_forever, daemon=True)
    thread.start()
    try:
        files = lt.file_storage()
        lt.add_files(files, str(source / 'fixture.bin'))
        torrent = lt.create_torrent(files, 256 * 1024, flags=lt.create_torrent.v1_only)
        torrent.add_tracker('http://127.0.0.1:%d/announce' % tracker.server_port)
        lt.set_piece_hashes(torrent, str(source))
        torrent_data = lt.bencode(torrent.generate())
        params = lt.add_torrent_params()
        seed_metadata = lt.bdecode(torrent_data)
        seed_metadata.pop(b'announce', None)
        seed_metadata.pop(b'announce-list', None)
        params.ti = lt.torrent_info(lt.bencode(seed_metadata))
        params.save_path = str(source)
        params.flags &= ~(lt.torrent_flags.paused | lt.torrent_flags.auto_managed)
        seed = session.add_torrent(params)
        end = time.monotonic() + 15
        while not seed.status().is_seeding and time.monotonic() < end:
            time.sleep(.1)
        assert seed.status().is_seeding
        with TestClient(app.app) as client:
            headers = {'x-swarm-key': 'host-secret'}
            response = client.post('/api/torrent', headers=headers, content=torrent_data)
            assert response.status_code == 200, response.text
            end = time.monotonic() + 30
            while time.monotonic() < end:
                current = client.get('/api/status', headers=headers).json()
                if current['status'] in ('complete', 'error'):
                    break
                time.sleep(.25)
            assert current['status'] == 'complete', current
            result = app.OUT / current['filename'] / 'fixture.bin'
            assert result.is_file()
            assert hashlib.sha256(result.read_bytes()).digest() == hashlib.sha256(payload).digest()
    finally:
        tracker.shutdown()
        tracker.server_close()
