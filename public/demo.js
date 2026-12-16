const STORE_KEY = 'swarmfetch_portfolio_demo_v1';
const $ = id => document.getElementById(id);

function triggerTopSweep() {
  const el = $('sfTopSweep');
  if (!el) return;
  el.classList.remove('is-sweeping');
  void el.offsetWidth;
  el.classList.add('is-sweeping');
}

(function initChoreography() {
  const curtain = $('sfCurtain');
  const reveal = () => {
    document.body.classList.add('sf-ready');
    triggerTopSweep();
    if (curtain) {
      curtain.classList.add('is-done');
      setTimeout(() => curtain.remove(), 300);
    }
  };
  setTimeout(reveal, 200);
  setTimeout(() => {
    if (!document.body.classList.contains('sf-ready')) reveal();
  }, 600);
})();

function defaultState() {
  return {
    workers: [
      { id: 'w1', label: 'Phone 1 (Android · 5G)', online: true, baseBps: 1237319, speed_bps: 0, done_chunks: 14, done_bytes: 469762048, active_chunks: 0 },
      { id: 'w2', label: 'Phone 2 (iOS · LTE)', online: true, baseBps: 1195376, speed_bps: 0, done_chunks: 13, done_bytes: 436207616, active_chunks: 0 },
      { id: 'w3', label: 'Laptop (PC Coordinator)', online: true, baseBps: 1268776, speed_bps: 0, done_chunks: 15, done_bytes: 503316480, active_chunks: 0 }
    ],
    active: {
      filename: 'debian-12.8.0-amd64-netinst.iso',
      status: 'complete',
      mode: 'distributed',
      size: 660602880,
      bytes: 660602880,
      chunkSize: 33554432,
      speed_bps: 0,
      digest: '9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08',
      chunks: Array.from({ length: 20 }, () => 'done')
    },
    queue: [
      {
        id: 'q-101',
        label: '4K Nature Documentary (1080p MKV · 5.1 + Subtitles)',
        url: 'https://www.youtube.com/watch?v=LXb3EKWsInQ',
        kind: 'youtube',
        chunk_mb: 32,
        quality: '1080',
        subtitles: true
      }
    ],
    files: [
      {
        id: 'f-1',
        name: 'debian-12.8.0-amd64-netinst.iso',
        size: 660602880,
        sha256: '9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08'
      },
      {
        id: 'f-2',
        name: 'Big Buck Bunny 60fps [1080p MKV].mkv',
        size: 374341632,
        sha256: '4b227777d4dd1fc61c6f884f48641d02b4d121d3fd328cb08b5531fcacdabf8a'
      }
    ],
    logs: [
      'Chunk #19 verified (SHA-256 ok) · written at offset 637,534,208',
      'Chunk #18 verified (SHA-256 ok) · written at offset 603,979,776'
    ]
  };
}

function loadState() {
  try {
    const raw = localStorage.getItem(STORE_KEY);
    if (raw) return JSON.parse(raw);
  } catch (_) {}
  const fresh = defaultState();
  saveState(fresh);
  return fresh;
}

function saveState(st) {
  try {
    localStorage.setItem(STORE_KEY, JSON.stringify(st));
  } catch (_) {}
}

function inferFilename(url, kind, quality) {
  if (kind === 'youtube' || /youtube\.com|youtu\.be/i.test(url)) {
    const ext = quality === 'audio' ? 'M4A' : `${quality || '1080'}p MKV`;
    return `YouTube Media Stream [${ext}].${quality === 'audio' ? 'm4a' : 'mkv'}`;
  }
  try {
    const clean = url.split('?')[0].split('#')[0];
    const part = clean.substring(clean.lastIndexOf('/') + 1);
    if (part && part.includes('.')) return decodeURIComponent(part);
  } catch (_) {}
  return 'swarmfetch-archive.bin';
}

function startJob(st, { url, kind, chunk_mb, quality, subtitles }) {
  const isYt = kind === 'youtube' || /youtube\.com|youtu\.be/i.test(url);
  const chunkBytes = (Number(chunk_mb) || 32) * 1048576;
  const totalChunks = isYt ? 16 : 24;
  const totalSize = totalChunks * chunkBytes;
  const filename = inferFilename(url, isYt ? 'youtube' : 'direct', quality);

  st.active = {
    filename,
    status: 'downloading',
    mode: isYt ? 'coordinator (yt-dlp + ffmpeg)' : 'distributed',
    size: totalSize,
    bytes: 0,
    chunkSize: chunkBytes,
    speed_bps: 0,
    digest: '',
    verifyTicks: 0,
    chunks: Array.from({ length: totalChunks }, () => 'pending')
  };
  saveState(st);
}

function tickSimulation() {
  const st = loadState();
  const act = st.active;

  if (!act || act.status === 'complete' || act.status === 'cancelled') {
    st.workers.forEach(w => {
      w.speed_bps = 0;
      w.active_chunks = 0;
    });
    if (act) act.speed_bps = 0;
    if ((!act || act.status === 'complete') && st.queue.length > 0 && (!act || act.autoAdvanced !== true)) {
      // Wait for user trigger unless an active job just finished
    }
    saveState(st);
    return st;
  }

  if (act.status === 'verifying') {
    act.verifyTicks = (act.verifyTicks || 0) + 1;
    act.speed_bps = 0;
    st.workers.forEach(w => {
      w.speed_bps = 0;
      w.active_chunks = 0;
    });
    if (act.verifyTicks >= 2) {
      act.status = 'complete';
      act.digest = Array.from({ length: 64 }, (_, i) => ((i * 7 + act.size) % 16).toString(16)).join('');
      st.files.unshift({
        id: 'f-' + Date.now(),
        name: act.filename,
        size: act.size,
        sha256: act.digest
      });
      st.logs.unshift(`Verified full file SHA-256: ${act.digest.slice(0, 16)}...`);
      st.logs = st.logs.slice(0, 8);

      if (st.queue.length > 0) {
        const next = st.queue.shift();
        startJob(st, next);
        return st;
      }
    }
    saveState(st);
    return st;
  }

  if (act.status === 'downloading') {
    const onlineWorkers = st.workers.filter(w => w.online);
    if (!onlineWorkers.length) {
      act.speed_bps = 0;
      saveState(st);
      return st;
    }

    let totalSpeed = 0;
    st.workers.forEach(w => {
      if (!w.online) {
        w.speed_bps = 0;
        w.active_chunks = 0;
        return;
      }
      const jitter = 0.92 + Math.random() * 0.16;
      w.speed_bps = Math.round(w.baseBps * jitter);
      totalSpeed += w.speed_bps;

      // Complete any previously leased chunk owned by this worker
      const leasedIdx = act.chunks.findIndex(c => c === 'leased');
      if (leasedIdx !== -1) {
        act.chunks[leasedIdx] = 'done';
        w.done_chunks += 1;
        w.done_bytes += act.chunkSize;
        st.logs.unshift(`${w.label.split(' ')[0]} verified chunk #${leasedIdx + 1} (SHA-256 ok)`);
        st.logs = st.logs.slice(0, 8);
      }

      // Lease next pending chunk
      const nextPending = act.chunks.findIndex(c => c === 'pending');
      if (nextPending !== -1) {
        act.chunks[nextPending] = 'leased';
        w.active_chunks = 1;
      } else {
        w.active_chunks = 0;
      }
    });

    act.speed_bps = totalSpeed;
    const doneCount = act.chunks.filter(c => c === 'done').length;
    const leasedCount = act.chunks.filter(c => c === 'leased').length;
    act.bytes = Math.min(act.size, doneCount * act.chunkSize + Math.round(leasedCount * act.chunkSize * 0.45));

    if (doneCount === act.chunks.length) {
      act.bytes = act.size;
      act.status = 'verifying';
      act.verifyTicks = 0;
    }
    saveState(st);
  }
  return st;
}

function downloadReceipt(file) {
  const text = [
    'SwarmFetch Verified Download Receipt (Portfolio Demo)',
    '====================================================',
    `File Name : ${file.name}`,
    `Size      : ${(file.size / 1048576).toFixed(2)} MiB (${file.size} bytes)`,
    `SHA-256   : ${file.sha256}`,
    `Timestamp : ${new Date().toISOString()}`,
    `Repository: https://github.com/Arunsermaraj/SwarmFetch`
  ].join('\n');
  const blob = new Blob([text], { type: 'text/plain;charset=utf-8' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = `${file.name}.sha256.txt`;
  document.body.appendChild(a);
  a.click();
  a.remove();
}

function renderLiveQr() {
  const box = $('qrBox');
  if (!box || typeof window.qrcode !== 'function') return;
  const qr = window.qrcode(0, 'M');
  qr.addData(location.origin + '/worker');
  qr.make();
  const n = qr.getModuleCount();
  let d = '';
  for (let r = 0; r < n; r++) {
    for (let c = 0; c < n; c++) {
      if (qr.isDark(r, c)) d += `M${c},${r}h1v1h-1z`;
    }
  }
  const oldSvg = box.querySelector('svg');
  if (oldSvg) oldSvg.outerHTML = `<svg width="144" height="144" viewBox="0 0 ${n} ${n}" shape-rendering="crispEdges" aria-label="QR code for worker page"><rect width="${n}" height="${n}" fill="#ffffff"/><path fill="#0d1312" d="${d}"/></svg>`;
}

function initHostPage() {
  renderLiveQr();
  $('join').textContent = location.origin + '/worker';
  const mb = n => (n / 1048576).toFixed(1);

  function render(st) {
    // Workers
    $('workersList').replaceChildren(
      ...st.workers.map(w => {
        const row = document.createElement('div');
        row.className = 'sf-item-row';
        const left = document.createElement('span');
        left.innerHTML = `<strong>${w.label}</strong> · <span style="color:${w.online ? '#a3e635' : '#9ca3af'}">${w.online ? 'Online' : 'Offline'}</span>`;
        const right = document.createElement('span');
        right.className = 'muted';
        right.textContent = `${mb(w.speed_bps)} MiB/s · ${w.done_chunks} chunks (${mb(w.done_bytes)} MiB)${w.active_chunks ? ' · Leased' : ''}`;
        row.append(left, right);
        return row;
      })
    );

    // Queue
    if (!st.queue.length) {
      $('queueList').innerHTML = '<div class="muted">Queue is empty.</div>';
    } else {
      $('queueList').replaceChildren(
        ...st.queue.map((item, idx) => {
          const row = document.createElement('div');
          row.className = 'sf-item-row';
          const meta = document.createElement('div');
          meta.className = 'sf-item-meta';
          const title = document.createElement('div');
          title.className = 'sf-item-title';
          title.textContent = `#${idx + 1} · ${item.label}`;
          const sub = document.createElement('div');
          sub.className = 'muted';
          sub.style.cssText = 'font-size:0.8rem;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;';
          sub.textContent = item.url;
          meta.append(title, sub);

          const actions = document.createElement('div');
          actions.className = 'sf-item-actions';
          const rm = document.createElement('button');
          rm.className = 'secondary sf-mini-btn';
          rm.textContent = 'Remove';
          rm.onclick = () => {
            const cur = loadState();
            cur.queue = cur.queue.filter(q => q.id !== item.id);
            saveState(cur);
            render(cur);
          };
          actions.append(rm);
          row.append(meta, actions);
          return row;
        })
      );
    }

    // Library
    if (!st.files.length) {
      $('filesList').innerHTML = '<div class="muted">No finished files yet.</div>';
    } else {
      $('filesList').replaceChildren(
        ...st.files.map(f => {
          const row = document.createElement('div');
          row.className = 'sf-item-row';
          const meta = document.createElement('div');
          meta.className = 'sf-item-meta';
          const title = document.createElement('div');
          title.className = 'sf-item-title';
          title.textContent = f.name;
          const sub = document.createElement('div');
          sub.className = 'muted';
          sub.style.fontSize = '0.8rem';
          sub.textContent = `${mb(f.size)} MiB · SHA-256 verified`;
          meta.append(title, sub);

          const actions = document.createElement('div');
          actions.className = 'sf-item-actions';
          const dl = document.createElement('button');
          dl.className = 'secondary sf-mini-btn';
          dl.textContent = 'Download';
          dl.onclick = () => downloadReceipt(f);
          const del = document.createElement('button');
          del.className = 'secondary sf-mini-btn sf-danger-btn';
          del.textContent = 'Delete';
          del.onclick = () => {
            const cur = loadState();
            cur.files = cur.files.filter(x => x.id !== f.id);
            saveState(cur);
            render(cur);
          };
          actions.append(dl, del);
          row.append(meta, actions);
          return row;
        })
      );
    }

    // Active status & progress rail
    const act = st.active;
    const wrap = $('progressWrap');
    const bar = $('progressBar');
    if (!act || act.status === 'cancelled') {
      wrap.classList.remove('is-visible', 'is-indeterminate');
      bar.style.transform = 'scaleX(0)';
      $('status').textContent = `Idle · ${st.workers.filter(w => w.online).length} workers online`;
      $('grid').replaceChildren();
      return;
    }

    wrap.classList.add('is-visible');
    if (act.status === 'verifying') {
      wrap.classList.add('is-indeterminate');
      bar.style.transform = '';
    } else {
      wrap.classList.remove('is-indeterminate');
      const ratio = act.status === 'complete' ? 1 : Math.min(1, act.bytes / act.size);
      bar.style.transform = `scaleX(${ratio.toFixed(4)})`;
    }

    const onlineCount = st.workers.filter(w => w.online).length;
    const isLive = act.status === 'downloading' || act.status === 'verifying';
    const nodes = [];
    if (isLive) {
      const dot = document.createElement('span');
      dot.className = 'sf-live-dot';
      nodes.push(dot);
    }
    nodes.push(
      document.createTextNode(
        `${act.filename} · ${act.status} · ${act.mode} · ${mb(act.bytes)} / ${mb(act.size)} MiB · ${onlineCount} workers online · Live download: ${mb(act.speed_bps)} MiB/s${act.digest ? ' · SHA-256: ' + act.digest.slice(0, 16) + '...' : ''}`
      )
    );
    $('status').replaceChildren(...nodes);
    $('grid').replaceChildren(
      ...act.chunks.map(c => {
        const i = document.createElement('i');
        i.className = c;
        i.title = c;
        return i;
      })
    );
  }

  $('start').onclick = () => {
    const url = $('url').value.trim();
    if (!url) {
      $('message').textContent = 'Enter a Source URL first.';
      return;
    }
    const st = loadState();
    startJob(st, { url, kind: 'direct', chunk_mb: Number($('chunk').value) });
    $('message').textContent = 'Mode: distributed. Byte-range chunks leased across online LAN workers.';
    render(st);
  };

  $('startYouTube').onclick = () => {
    const url = $('youtubeUrl').value.trim();
    if (!url) {
      $('message').textContent = 'Enter a YouTube URL first.';
      return;
    }
    const st = loadState();
    startJob(st, {
      url,
      kind: 'youtube',
      chunk_mb: Number($('chunk').value),
      quality: $('youtubeQuality').value,
      subtitles: $('youtubeSubs').checked
    });
    $('message').textContent = `Mode: coordinator. Downloading YouTube stream (${$('youtubeQuality').value}) with FFmpeg muxing.`;
    render(st);
  };

  $('queueDirect').onclick = () => {
    const url = $('url').value.trim();
    if (!url) return;
    const st = loadState();
    st.queue.push({
      id: 'q-' + Date.now(),
      label: inferFilename(url, 'direct'),
      url,
      kind: 'direct',
      chunk_mb: Number($('chunk').value)
    });
    saveState(st);
    $('message').textContent = 'Added direct download to queue.';
    render(st);
  };

  $('queueYouTube').onclick = () => {
    const url = $('youtubeUrl').value.trim();
    if (!url) return;
    const st = loadState();
    const q = $('youtubeQuality').value;
    st.queue.push({
      id: 'q-' + Date.now(),
      label: inferFilename(url, 'youtube', q),
      url,
      kind: 'youtube',
      chunk_mb: Number($('chunk').value),
      quality: q,
      subtitles: $('youtubeSubs').checked
    });
    saveState(st);
    $('message').textContent = 'Added YouTube video to queue.';
    render(st);
  };

  $('addBatch').onclick = () => {
    const lines = $('batchUrls').value.split(/\r?\n/).map(s => s.trim()).filter(Boolean);
    if (!lines.length) return;
    const st = loadState();
    const q = $('youtubeQuality').value;
    lines.forEach((u, idx) => {
      const isYt = /youtube\.com|youtu\.be/i.test(u);
      st.queue.push({
        id: 'q-' + Date.now() + '-' + idx,
        label: inferFilename(u, isYt ? 'youtube' : 'direct', q),
        url: u,
        kind: isYt ? 'youtube' : 'direct',
        chunk_mb: Number($('chunk').value),
        quality: q
      });
    });
    $('batchUrls').value = '';
    saveState(st);
    $('message').textContent = `Queued ${lines.length} link(s).`;
    render(st);
  };

  $('clearQueue').onclick = () => {
    const st = loadState();
    st.queue = [];
    saveState(st);
    render(st);
  };

  $('cancel').onclick = () => {
    const st = loadState();
    if (st.active) st.active.status = 'cancelled';
    saveState(st);
    $('message').textContent = 'Active transfer cancelled and partial buffers cleared.';
    render(st);
  };

  $('resume').onclick = () => {
    const st = loadState();
    if (st.active && st.active.status === 'cancelled') {
      st.active.status = 'downloading';
      saveState(st);
      $('message').textContent = 'Resumed interrupted download from last verified chunk.';
      render(st);
    } else if (st.queue.length > 0) {
      const next = st.queue.shift();
      startJob(st, next);
      $('message').textContent = 'Started next queued download.';
      render(st);
    } else {
      $('message').textContent = 'No interrupted download to resume.';
    }
  };

  $('refreshNow').onclick = e => {
    const btn = e.currentTarget;
    btn.classList.remove('is-spinning');
    void btn.offsetWidth;
    btn.classList.add('is-spinning');
    triggerTopSweep();
    render(loadState());
  };

  render(loadState());
  setInterval(() => render(tickSimulation()), 900);
}

function initWorkerPage() {
  const mb = n => (n / 1048576).toFixed(1);

  function renderWorker(st) {
    const w = st.workers[0];
    $('toggleWorker').textContent = w.online ? 'Pause worker' : 'Resume worker';
    const act = st.active;
    if (act && act.status === 'downloading' && w.online) {
      $('workerStatus').textContent = `Fetching chunks for ${act.filename} · ${mb(w.speed_bps)} MiB/s · ${w.done_chunks} chunks verified`;
    } else {
      $('workerStatus').textContent = w.online
        ? 'Connected to coordinator · Waiting for byte-range chunk lease...'
        : 'Worker paused · Paused chunk leases return to coordinator pool.';
    }

    $('workerLog').replaceChildren(
      ...st.logs.map(line => {
        const div = document.createElement('div');
        div.className = 'sf-item-row';
        div.textContent = line;
        return div;
      })
    );
  }

  $('toggleWorker').onclick = () => {
    const st = loadState();
    st.workers[0].online = !st.workers[0].online;
    st.workers[0].label = $('deviceName').value.trim() || 'Phone 1 (Mobile Browser)';
    saveState(st);
    renderWorker(st);
  };

  $('triggerBurst').onclick = () => {
    const st = loadState();
    startJob(st, {
      url: 'https://releases.ubuntu.com/24.04/ubuntu-24.04.1-desktop-amd64.iso',
      kind: 'direct',
      chunk_mb: 32
    });
    renderWorker(st);
  };

  renderWorker(loadState());
  setInterval(() => renderWorker(tickSimulation()), 900);
}

if (document.body.dataset.page === 'worker') {
  initWorkerPage();
} else {
  initHostPage();
}