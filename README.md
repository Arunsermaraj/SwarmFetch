# SwarmFetch

A private-LAN download coordinator with zero-install browser workers. Distributed mode requires an HTTP(S) source that supports byte ranges, a **strong ETag**, wildcard CORS, and exposes both `Content-Range` and `ETag` to browsers. The source must allow the browser's range request. Otherwise the coordinator downloads the file itself; that mode does **not** aggregate worker bandwidth. Redirects, CORS policies, signed URL expiration, authentication and source rate limits can prevent a download. Torrent and magnet support has been removed. Cloud-site link resolution and native workers are not implemented.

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
* HTTPS, user accounts, TLS certificate setup, authenticated HTTP downloads, torrent/magnet links and general CORS bypass are not provided. Phones may suspend tabs, wake lock may be unavailable on HTTP, and some sources block browser requests. Each task renews its lease while active; expired tasks are reassigned.
* The coordinator persists chunk completion after flushing file data. Restart and use **Resume interrupted**; browser tasks will validate the source ETag on each response. Coordinator-only downloads restart from the beginning. Disk corruption after a completed write is not automatically detected on resume. Keep sufficient disk space for the output and concurrent temporary chunks. Only one coordinator process may use an output directory at a time.
* A worker-supplied chunk hash detects accidental corruption during upload, not malicious workers or source authenticity. Supply a trusted publisher SHA-256 for meaningful final verification. A mismatch is reported and the file is retained for inspection. Without a trusted hash the displayed final hash is informational.
* Source support, bandwidth, shared Wi-Fi capacity, browser memory, and network policies determine performance. No speedup is guaranteed. Use only where permitted.

## YouTube with 5.1 audio (experimental)

The dashboard can **attempt** a shared-worker download of a single public YouTube video. Install `yt-dlp` from `coordinator/requirements.txt` and install both `ffmpeg` and `ffprobe` separately on the coordinator; both executables must be on PATH when the coordinator starts. For example, on Windows install a trusted FFmpeg build containing both executables, add its `bin` folder to PATH, and verify `ffmpeg -version` and `ffprobe -version` in the same terminal. Linux: install FFmpeg using the system package manager; Termux: `pkg install ffmpeg`.

Connect phone workers first. Enter the YouTube link in the YouTube field and press **Try shared 5.1 download**. The resolver looks for separate non-DRM video (up to 1080p) and genuine six-channel audio. Both direct media streams must support ranges, wildcard CORS, exposed Content-Range and ETag, and a strong ETag. Browser workers use their own network connections. FFmpeg combines the completed streams without re-encoding; ffprobe must confirm a 5.1 channel layout before the dashboard reports complete. The result is `downloads/youtube-.../video-5.1.mkv`. There is no stereo or coordinator-only fallback in this mode.

**Many YouTube videos and network environments will not work**: 5.1 may not be available to the resolver, streams may not support the required browser headers, login, DRM or browser challenges may block access, signed links can expire, and YouTube can change its delivery. If a stream becomes inaccessible, workers can retry without progress; restart the job when links expire. This integration has not been tested against live YouTube. Only download videos you have permission to use and comply with applicable terms and law. Workers receive the resolved stream URLs; treat them as sensitive. A 5.1 track requires a compatible player and speakers to hear surround sound.

The dashboard's **live download speed** is an approximate recent receive rate, not a general internet speed test. Completed MiB updates after each chunk is verified and uploaded. The speed can fall to zero between chunks, while uploading or if a browser does not report streaming progress. Units are MiB/s, not Mbps.

### Existing torrent downloads

Torrent upload and aria2 integration were removed. This version does not delete previous downloads or metadata, but cannot resume old torrents. Before replacing an older installation or starting another download in the same output folder, back up its entire `downloads` directory (including hidden files and `.swarmfetch-torrents`). To resume an old torrent, retain and use the earlier program version separately; do not run two coordinators against the same output folder simultaneously.
