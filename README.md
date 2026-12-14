# SwarmFetch

A private-LAN download coordinator with zero-install browser workers. Distributed mode requires an HTTP(S) source that supports byte ranges, a **strong ETag**, wildcard CORS, and exposes both `Content-Range` and `ETag` to browsers. The source must allow the browser's range request. Otherwise the coordinator downloads the file itself; that mode does **not** aggregate worker bandwidth. Redirects, CORS policies, signed URL expiration, authentication and source rate limits can prevent a download. Torrent files are supported separately through optional coordinator-only aria2; cloud-site link resolution and native workers are not implemented.

## Run

Python 3.10+; on Windows, macOS, Linux or Termux:

```sh
python -m venv .venv
# Linux/macOS/Termux: source .venv/bin/activate
# Windows: .venv\Scripts\activate
pip install -r coordinator/requirements.txt
python coordinator/server.py
```

Open `http://localhost:8000` on the host. The terminal prints separate host and worker keys; enter the host key in the dashboard. For phones, open the dashboard using the host's **LAN IP** (e.g. `http://192.168.1.10:8000`), scan its QR code, and enter the worker join code. Keep phone browsers visible and awake. Allow port 8000 through your firewall manually if necessary. Both generated keys change on restart; set `SWARMFETCH_HOST_KEY` and `SWARMFETCH_JOIN_CODE` environment variables to persist them. `HOST`, `PORT`, and `OUTPUT_DIR` are optional environment variables. Termux users can run `termux-setup-storage` and set `OUTPUT_DIR=/sdcard/Download` after granting access.

## Safety and limitations

* **Trusted private LAN only:** HTTP is unencrypted; codes, URLs and downloaded content can be observed or modified by network participants. Codes do not protect against active network attackers. Do not expose this server to the internet or public Wi-Fi. Keep source URLs free of credentials or sensitive signed tokens. Anyone with the worker code can request source URLs and upload chunks. Anyone with the host key can control downloads.
* The coordinator blocks local, private and reserved source addresses and checks redirects, but DNS rebinding and proxy configuration can undermine this check. Do not run on a sensitive network or accept untrusted source URLs. Network-level egress restrictions are recommended.
* HTTPS, user accounts, TLS certificate setup, authenticated HTTP downloads, magnet links and general CORS bypass are not provided. Phones may suspend tabs, wake lock may be unavailable on HTTP, and some sources block browser requests. Each task renews its lease while active; expired tasks are reassigned.
* The coordinator persists chunk completion after flushing file data. Restart and use **Resume interrupted**; browser tasks will validate the source ETag on each response. Coordinator-only downloads restart from the beginning. Disk corruption after a completed write is not automatically detected on resume. Keep sufficient disk space for the output and concurrent temporary chunks. Only one coordinator process may use an output directory at a time.
* A worker-supplied chunk hash detects accidental corruption during upload, not malicious workers or source authenticity. Supply a trusted publisher SHA-256 for meaningful final verification. A mismatch is reported and the file is retained for inspection. Without a trusted hash the displayed final hash is informational.
* Source support, bandwidth, shared Wi-Fi capacity, browser memory, and network policies determine performance. No speedup is guaranteed. Use only where permitted.

## Torrent files and live speed

The dashboard shows an approximate **live download speed**, not a general internet speed test. Browser-worker speed reflects recent data received by active workers; the completed MiB counter increases after each chunk is verified and uploaded. The value can briefly fall to zero between chunks, during verification/upload, or if a browser doesn't report streaming progress. Coordinator downloads and torrents show their own receive rate. Units are MiB/s, not Mbps.

To download a `.torrent`, install **aria2** separately and ensure `aria2c` is on the coordinator's PATH before starting SwarmFetch. On Windows, obtain an official aria2 release from https://github.com/aria2/aria2/releases and add the folder containing `aria2c.exe` to PATH (then reopen the terminal); on Debian/Ubuntu use `sudo apt install aria2`, macOS `brew install aria2`, and Termux `pkg install aria2`. In the dashboard choose the `.torrent` file and click **Start torrent on coordinator**. Torrents use the coordinator's network connection, **not browser workers**. No magnet links or distributed browser torrenting are provided. Files go in a dedicated `downloads/torrent-...` folder; torrent metadata is saved in `downloads/.swarmfetch-torrents` for resume. After a coordinator restart, use **Resume interrupted**; aria2 checks the existing data. aria2 validates the torrent's piece hashes, which doesn't establish that the torrent itself is trustworthy. Torrents may contact peers, trackers and web seeds named in the file, including local network addresses; your IP address is visible to peers. Only use trusted torrent files on networks where this is permitted and download content you are authorized to use. Do not expose aria2's local RPC port or the SwarmFetch server to untrusted networks.

### Local torrent integration test

The optional integration test creates a temporary 2 MiB file, torrent, tracker and seeding peer on loopback, uploads the torrent through the API, and checks the downloaded file's SHA-256. It requires a real `aria2c`, `pytest`, and the Python `libtorrent` bindings; it does not contact a public swarm. For example on Linux/macOS:

```sh
pip install pytest libtorrent
SWARMFETCH_TEST_ARIA2="$(command -v aria2c)" pytest -q tests/test_torrent_integration.py
```
