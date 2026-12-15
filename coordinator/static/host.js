const $=id=>document.getElementById(id);
$('join').textContent=location.origin+'/worker';
$('key').value=sessionStorage.getItem('hostKey')||'';
let hasLoadedOnce=false;

function triggerTopSweep(){
  const el=$('sfTopSweep');
  if(!el)return;
  el.classList.remove('is-sweeping');
  void el.offsetWidth;
  el.classList.add('is-sweeping');
}

function showInitialSkeletons(){
  const statusLine=document.createElement('div');
  statusLine.className='sf-skeleton-line';
  $('status').replaceChildren(statusLine);

  const qSkel=document.createElement('div');
  qSkel.className='sf-skeleton-row';
  $('queueList').replaceChildren(qSkel);

  const fSkel=document.createElement('div');
  fSkel.className='sf-skeleton-row';
  $('filesList').replaceChildren(fSkel);
}

(function initRefreshChoreography(){
  const curtain=$('sfCurtain');
  const reveal=()=>{
    document.body.classList.add('sf-ready');
    triggerTopSweep();
    if(curtain){
      curtain.classList.add('is-done');
      setTimeout(()=>curtain.remove(),320);
    }
  };
  setTimeout(reveal,220);
  setTimeout(()=>{if(!document.body.classList.contains('sf-ready'))reveal();},650);
  if($('key').value)showInitialSkeletons();
})();

function headers(){
  sessionStorage.setItem('hostKey',$('key').value);
  return {'Content-Type':'application/json','X-Swarm-Key':$('key').value};
}

async function action(path,body,btn,method='POST'){
  if(btn){btn.classList.add('is-loading');btn.disabled=true;}
  try{
    let opts={method,headers:headers()};
    if(method!=='DELETE'&&body!==undefined)opts.body=JSON.stringify(body);
    let r=await fetch(path,opts);
    let d=await r.json();
    if(!r.ok)throw Error(d.detail||'Request failed');
    $('message').textContent=d.mode?`Mode: ${d.mode}. ${d.reason}`:(d.message||'Done.');
    await poll();
    return true;
  }catch(e){
    $('message').textContent=e.message;
    return false;
  }finally{
    if(btn){btn.classList.remove('is-loading');btn.disabled=false;}
  }
}

$('start').onclick=e=>action('/api/start',{url:$('url').value.trim(),checksum:$('checksum').value.trim(),chunk_mb:Number($('chunk').value)},e.currentTarget);
$('queueDirect').onclick=async e=>{
  const u=$('url').value.trim();
  if(!u){$('message').textContent='Enter a Source URL first.';return;}
  if(await action('/api/queue',{urls:[u],kind:'direct',checksum:$('checksum').value.trim(),chunk_mb:Number($('chunk').value)},e.currentTarget)){
    $('url').value='';
  }
};
$('resume').onclick=e=>action('/api/resume',{},e.currentTarget);
$('cancel').onclick=e=>action('/api/cancel',{},e.currentTarget);
$('key').oninput=()=>{
  if(!$('key').value){
    hasLoadedOnce=false;
    $('status').textContent='Enter your host key to view activity.';
    $('workersList').replaceChildren();
    $('queueList').replaceChildren();
    $('filesList').replaceChildren();
    $('grid').replaceChildren();
    updateProgress(null);
    return;
  }
  if(!hasLoadedOnce)showInitialSkeletons();
  poll();
};

$('refreshNow').onclick=async e=>{
  const btn=e.currentTarget;
  btn.classList.remove('is-spinning');
  void btn.offsetWidth;
  btn.classList.add('is-spinning');
  triggerTopSweep();
  if(!$('key').value){
    $('status').textContent='Enter your host key in 01 / CONTROL first.';
    return;
  }
  await poll();
};

$('startYouTube').onclick=e=>action('/api/youtube',{url:$('youtubeUrl').value.trim(),chunk_mb:Number($('chunk').value),quality:$('youtubeQuality').value,subtitles:$('youtubeSubs').checked},e.currentTarget);
$('queueYouTube').onclick=async e=>{
  const u=$('youtubeUrl').value.trim();
  if(!u){$('message').textContent='Enter a YouTube video URL first.';return;}
  if(await action('/api/queue',{urls:[u],kind:'youtube',chunk_mb:Number($('chunk').value),quality:$('youtubeQuality').value,subtitles:$('youtubeSubs').checked},e.currentTarget)){
    $('youtubeUrl').value='';
  }
};

$('addBatch').onclick=async e=>{
  const lines=$('batchUrls').value.split(/\r?\n/).map(s=>s.trim()).filter(Boolean);
  if(!lines.length){$('message').textContent='Paste at least one URL into the queue box.';return;}
  if(await action('/api/queue',{urls:lines,kind:'auto',chunk_mb:Number($('chunk').value),quality:$('youtubeQuality').value,subtitles:$('youtubeSubs').checked},e.currentTarget)){
    $('batchUrls').value='';
  }
};
$('clearQueue').onclick=e=>action('/api/queue/clear',{},e.currentTarget);

async function downloadFile(path,btn){
  if(btn){btn.classList.add('is-loading');btn.disabled=true;}
  try{
    const r=await fetch('/api/files/token',{method:'POST',headers:headers(),body:JSON.stringify({path})});
    const d=await r.json();
    if(!r.ok)throw Error(d.detail||'Could not start file download');
    const a=document.createElement('a');
    a.href='/api/files/stream/'+encodeURIComponent(d.token);
    document.body.appendChild(a);
    a.click();
    a.remove();
  }catch(e){
    $('message').textContent=e.message;
  }finally{
    if(btn){btn.classList.remove('is-loading');btn.disabled=false;}
  }
}

function renderWorkers(list){
  const el=$('workersList');
  if(!list||!list.length){el.replaceChildren();return;}
  const mb=n=>(n/1048576).toFixed(1);
  el.replaceChildren(...list.map(w=>{
    const row=document.createElement('div');
    row.className='sf-item-row';
    const left=document.createElement('span');
    left.innerHTML=`<strong>${w.label}</strong> · <span style="color:${w.online?'#a3e635':'#9ca3af'}">${w.online?'Online':'Offline'}</span>`;
    const right=document.createElement('span');
    right.className='muted';
    right.textContent=w.done_chunks>0?`${mb(w.speed_bps)} MiB/s · ${w.done_chunks} chunks (${mb(w.done_bytes)} MiB)`:`${mb(w.speed_bps)} MiB/s${w.active_chunks?' · Downloading...':''}`;
    row.append(left,right);
    return row;
  }));
}

function renderQueue(items){
  const el=$('queueList');
  if(!items||!items.length){
    el.innerHTML='<div class="muted">Queue is empty.</div>';
    return;
  }
  el.replaceChildren(...items.map((item,idx)=>{
    const row=document.createElement('div');
    row.className='sf-item-row';
    const meta=document.createElement('div');
    meta.className='sf-item-meta';
    const title=document.createElement('div');
    title.className='sf-item-title';
    title.textContent=`#${idx+1} · ${item.label}`;
    const sub=document.createElement('div');
    sub.className='muted';
    sub.style.cssText='font-size:0.8rem;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;';
    sub.textContent=item.url;
    meta.append(title,sub);

    const actions=document.createElement('div');
    actions.className='sf-item-actions';
    const rm=document.createElement('button');
    rm.className='secondary sf-mini-btn';
    rm.textContent='Remove';
    rm.onclick=e=>action('/api/queue/'+encodeURIComponent(item.id),undefined,e.currentTarget,'DELETE');
    actions.append(rm);
    row.append(meta,actions);
    return row;
  }));
}

function renderFiles(files){
  const el=$('filesList');
  if(!files||!files.length){
    el.innerHTML='<div class="muted">No finished files yet.</div>';
    return;
  }
  const mb=n=>(n/1048576).toFixed(1);
  el.replaceChildren(...files.map(f=>{
    const row=document.createElement('div');
    row.className='sf-item-row';
    const meta=document.createElement('div');
    meta.className='sf-item-meta';
    const title=document.createElement('div');
    title.className='sf-item-title';
    title.title=f.name;
    title.textContent=f.name;
    const sub=document.createElement('div');
    sub.className='muted';
    sub.style.fontSize='0.8rem';
    sub.textContent=`${mb(f.size)} MiB`;
    meta.append(title,sub);

    const actions=document.createElement('div');
    actions.className='sf-item-actions';
    const dl=document.createElement('button');
    dl.className='secondary sf-mini-btn';
    dl.textContent='Download';
    dl.onclick=e=>downloadFile(f.path,e.currentTarget);
    const del=document.createElement('button');
    del.className='secondary sf-mini-btn sf-danger-btn';
    del.textContent='Delete';
    del.onclick=e=>action('/api/files/delete',{path:f.path},e.currentTarget,'POST');
    actions.append(dl,del);
    row.append(meta,actions);
    return row;
  }));
}

function updateProgress(d){
  const wrap=$('progressWrap'),bar=$('progressBar');
  if(!d||!d.active||d.status==='cancelled'){
    wrap.classList.remove('is-visible','is-indeterminate');
    bar.style.transform='scaleX(0)';
    return;
  }
  wrap.classList.add('is-visible');
  if(d.status==='verifying'||(d.status==='downloading'&&!d.size)){
    wrap.classList.add('is-indeterminate');
    bar.style.transform='';
  }else{
    wrap.classList.remove('is-indeterminate');
    const ratio=d.status==='complete'?1:(d.size>0?Math.min(1,Math.max(0,d.bytes/d.size)):0);
    bar.style.transform=`scaleX(${ratio.toFixed(4)})`;
  }
}

async function poll(){
  if(!$('key').value)return;
  try{
    let r=await fetch('/api/status',{headers:headers()});
    if(!r.ok)throw Error('Invalid host key');
    let d=await r.json();
    hasLoadedOnce=true;
    if(d.worker_url)$('join').textContent=d.worker_url;
    renderWorkers(d.worker_stats);
    renderQueue(d.queue);
    renderFiles(d.files);
    updateProgress(d);
    if(!d.active){
      $('status').textContent=`No download yet · ${d.workers} workers online`;
      $('grid').replaceChildren();
      return;
    }
    let mb=n=>(n/1048576).toFixed(1);
    const isLive=d.status==='downloading'||d.status==='verifying';
    const nodes=[];
    if(isLive){
      const dot=document.createElement('span');
      dot.className='sf-live-dot';
      nodes.push(dot);
    }
    nodes.push(document.createTextNode(`${d.filename} · ${d.status} · ${d.mode} mode · ${mb(d.bytes)}${d.size?' / '+mb(d.size):''} MiB · ${d.workers} workers online · Live download: ${mb(d.speed_bps || 0)} MiB/s${d.error?' · '+d.error:''}${d.digest?' · SHA-256: '+d.digest:''}`));
    $('status').replaceChildren(...nodes);
    $('grid').replaceChildren(...d.chunks.map(s=>{let e=document.createElement('i');e.className=s;e.title=s;return e}));
  }catch(e){
    hasLoadedOnce=true;
    $('status').textContent=e.message;
    $('workersList').replaceChildren();
    $('queueList').replaceChildren();
    $('filesList').replaceChildren();
    updateProgress(null);
  }
}
setInterval(poll,2000);
poll();
