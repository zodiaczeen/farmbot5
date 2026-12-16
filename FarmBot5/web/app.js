'use strict';

const $ = (id) => document.getElementById(id);
const esc = (v) =>
  String(v ?? '').replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;',
  }[ch]));

// Global state
let data = null;
let page = 'pcoverview';
let busy = false;
let noticeTimer = null;
let lastChartFetch = 0;
let chartCache = null;

// Overview & preview mtime caches to prevent DOM flicker and wasted image downloads
const overviewCardsBuilt = new Map();
const previewMtimes = new Map();
const largePreviewMtimes = new Map();
let lastOverviewLiveTick = 0;

// Strategy editor state
let strategy = null;
let strategySerial = null;
let strategyMode = 'troop';
let selectedSpellIdx = 0;
let bgMode = 'schematic'; // 'schematic' | 'capture'
let bgImage = null;
let draggingMarker = null;
let cropStart = null;
let cropCurrent = null;

// OSLink Live Console (WebSocket 1080p video + touch/drag/long-press for ALL 4 screens)
let desktopViewing = true;
let desktopManual = true;
let desktopPseudoFs = false;
let liveScreens = [];
let activeScreenId = 'monitor:0';
let mainWs = null;
let mainCanvasStream = null;
let mainWsReconnectTimer = null;
let mainFpsFrames = 0;
let mainFpsStamp = performance.now();
let touchStartInfo = null;
let longPressTimer = null;
let videoZoom = 1.0;
let videoPanX = 0;
let videoPanY = 0;
const activePointers = new Map();
let pinchState = null;

// All-4 Quad View WebSocket sockets
let previewStreaming = true;
const quadSockets = new Map();
let lastMagicLink = '';

// Logs & LDPlayer caches
let lastLogLines = [];
let lastLdFetch = 0;
let lastCapSerial = '';
let lastCapFetch = 0;

// Formatters
function num(n) {
  if (n == null || Number.isNaN(Number(n))) return '—';
  return Number(n).toLocaleString('en-US');
}

function compact(n) {
  if (n == null || Number.isNaN(Number(n))) return '—';
  const v = Number(n);
  if (v >= 1e6) return (v / 1e6).toFixed(2) + 'M';
  if (v >= 1e3) return (v / 1e3).toFixed(1) + 'K';
  return Math.round(v).toLocaleString('en-US');
}

function duration(sec) {
  if (sec == null || Number.isNaN(Number(sec))) return '—';
  const total = Math.max(0, Math.floor(Number(sec)));
  const h = Math.floor(total / 3600);
  const m = String(Math.floor((total % 3600) / 60)).padStart(2, '0');
  const s = String(total % 60).padStart(2, '0');
  return `${h}h ${m}m ${s}s`;
}

function lootTotal(s, resource) {
  if (!s) return null;
  if (!s.results_read && s.results_missing) return null;
  return (s['loot_' + resource] || 0) + (s['bonus_' + resource] || 0);
}

function combatRate(s, resource = null) {
  if (!s || !s.combat_seconds) return null;
  const loot = resource
    ? (s['combat_' + resource] || 0)
    : (s.combat_gold || 0) + (s.combat_elixir || 0);
  return (loot * 3600) / s.combat_seconds;
}

function workerRate(s) {
  if (!s || !s.runtime_seconds) return null;
  return (((s.tracked_gold || 0) + (s.tracked_elixir || 0)) * 3600) / s.runtime_seconds;
}

function fmtTimestamp(ts) {
  if (ts == null) return 'Beginning of records';
  return new Date(ts * 1000).toLocaleString();
}

function msg(text) {
  const el = $('notice');
  el.textContent = text;
  el.style.display = 'block';
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => {
    el.style.display = 'none';
  }, 4500);
}

function setConnection(status, label) {
  const el = $('connection');
  const slow = status === 'ok' && (linkInfo().slow || linkFailed);
  if (slow) label = linkFailed ? 'PC connected · Ping unavailable' : 'Variable link';
  el.className = 'tag' + (status === 'ok' ? ' ok' : status === 'err' ? ' err' : '') + (slow ? ' link-warn' : '');
  if (nativeStatus) {
    const value = label === 'Pairing required' ? 4 : slow ? 2 : status === 'ok' ? 1 : status === 'err' ? 3 : 0;
    try { window.FarmBotNative.dashboardState(value); } catch (_) {}
  }
  el.innerHTML = `<span class="dot"></span>${esc(label)}`;
  if ($('linkState')) $('linkState').textContent = label;
}

// Custom in-app modal (works reliably in Qt WebEngine and Android WebView)
function openModal({ title, message = '', bodyHtml = '', confirmText = 'Confirm', danger = false, onConfirm }) {
  return new Promise((resolve) => {
    const overlay = $('modalOverlay');
    $('modalTitle').textContent = title;
    $('modalMessage').textContent = message;
    $('modalBody').innerHTML = bodyHtml;
    const okBtn = $('modalConfirm');
    const cancelBtn = $('modalCancel');
    okBtn.textContent = confirmText;
    okBtn.className = danger ? 'danger-btn' : '';
    overlay.hidden = false;

    const close = (result) => {
      overlay.hidden = true;
      okBtn.onclick = null;
      cancelBtn.onclick = null;
      overlay.onclick = null;
      resolve(result);
    };

    cancelBtn.onclick = () => close(null);
    overlay.onclick = (e) => {
      if (e.target === overlay) close(null);
    };
    okBtn.onclick = () => {
      const value = onConfirm ? onConfirm($('modalBody')) : true;
      if (value === false) return;
      close(value);
    };
  });
}

// API helpers
async function api(path, body, signal) {
  const opts =
    body === undefined
      ? { cache: 'no-store' }
      : {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        };
  if (signal) opts.signal = signal;
  const res = await fetch(path, opts);
  if (res.status === 401) {
    $('pcWait').hidden = true;
    $('pair').hidden = false;
    $('app').hidden = true;
    setConnection('err', 'Pairing required');
    throw new Error('Pair with PC');
  }
  if (!res.ok) {
    const route = path.split('?')[0];
    const action = route === '/api/gaming/start' ? 'Start game'
      : route === '/api/gaming/open' ? 'Open gaming room' : route;
    let errMsg = '';
    try {
      const parsed = await res.json();
      if (typeof parsed?.error === 'string') errMsg = parsed.error.trim();
      if (!errMsg && typeof parsed?.message === 'string') errMsg = parsed.message.trim();
    } catch (_) {}
    const failure = action + ' failed (HTTP ' + res.status + ')';
    throw new Error(errMsg ? failure + '. ' + errMsg : failure);
  }
  return res.json();
}

async function post(path, body, okMessage = 'Saved / requested') {
  try {
    const res = await api(path, body);
    if (okMessage) msg(okMessage);
    await refresh();
    return res;
  } catch (e) {
    msg(e.message);
    return null;
  }
}

function syncSelect(id, labels, values) {
  const el = $(id);
  const old = el.value;
  const html = labels
    .map((label, i) => `<option value="${esc(values ? values[i] : label)}">${esc(label)}</option>`)
    .join('');
  if (el.innerHTML !== html) {
    el.innerHTML = html;
    if ([...el.options].some((o) => o.value === old)) el.value = old;
  }
}

function getAccount(serial) {
  return data ? data.accounts.find((a) => a.serial === serial) : null;
}

function stateBadgeClass(a) {
  const st = String(a.state?.state || 'idle').toLowerCase();
  if (a.pending || st.includes('error') || st.includes('other_device') || a.state?.error) return 'state-pill error';
  if (a.paused || a.pause_requested || st.includes('paused')) return 'state-pill paused';
  if (a.running) return 'state-pill running';
  return 'state-pill';
}

// Overview metrics grid builder
function overviewMetricPairs(s) {
  return [
    ['Gold looted', num(lootTotal(s, 'gold')), 'gold'],
    ['Elixir looted', num(lootTotal(s, 'elixir')), 'elixir'],
    ['Dark elixir', num(lootTotal(s, 'dark_elixir')), ''],
    ['Gold spent', num(s?.wall_gold), 'gold'],
    ['Elixir spent', num(s?.wall_elixir), 'elixir'],
    ['Walls upgraded', num(s?.walls), ''],
    ['Worker time', duration(s?.runtime_seconds), ''],
    ['Combat time', duration(s?.combat_seconds), ''],
    ['Loot / combat h', compact(combatRate(s)), 'green'],
    ['Loot / worker h', compact(workerRate(s)), ''],
    ['Completed attacks', num(s ? s.results_read + s.results_missing : null), ''],
    ['Recovery events', num(s?.recovery_events), ''],
  ];
}

function renderMetricGrid(pairs) {
  return (
    '<div class="data">' +
    pairs.map(([k, v, cls]) => `<div><span>${esc(k)}</span><b class="${cls}">${esc(v)}</b></div>`).join('') +
    '</div>'
  );
}

// Build overview cards ONCE per serial, then patch DOM nodes in-place (ZERO flicker!)
function ensureOverviewCard(a) {
  const existing = overviewCardsBuilt.get(a.serial);
  if (existing) return existing;

  const el = document.createElement('article');
  el.className = 'account';
  el.dataset.serial = a.serial;
  el.innerHTML = `
    <div class="heading">
      <div>
        <small class="card-serial">${esc(a.serial)}</small>
      </div>
      <span class="state-pill" data-field="state">idle</span>
    </div>
    <div class="name-row">
      <input type="text" maxlength="60" placeholder="Account nickname (optional)" data-field="nameInput">
      <button type="button" class="secondary small-btn" data-save-name="${esc(a.serial)}">Save</button>
    </div>
    <div class="alert-box danger" data-field="errorBox" hidden></div>
    <div class="alert-box warn" data-field="humanBox" hidden>
      <span data-field="humanText"></span>
      <button type="button" class="small-btn" data-release-human="${esc(a.serial)}">Resume Bot Now</button>
    </div>
    <div class="alert-box warn" data-field="pendingBox" hidden>
      <span data-field="pendingText"></span>
      <button type="button" class="secondary small-btn" data-clear-pending="${esc(a.serial)}">Verify &amp; Clear</button>
    </div>
    <div class="resource"><span class="gold">Gold</span><b data-field="goldText">—</b></div>
    <progress class="gold" max="1" value="0" data-field="goldBar"></progress>
    <div class="resource"><span class="elixir">Elixir</span><b data-field="elixirText">—</b></div>
    <progress class="elixir" max="1" value="0" data-field="elixirBar"></progress>
    <div class="resource"><span>Regular builders free</span><b data-field="builders">—</b></div>
    <div class="preview-box">
      <img data-field="previewImg" alt="Worker snapshot" hidden>
      <div class="preview-empty" data-field="previewEmpty">No worker frame yet</div>
    </div>
    <small data-field="previewAge">Waiting for worker</small>
    <details class="timeline-box">
      <summary data-field="timelineSummary">Decision timeline</summary>
      <div class="timeline-list" data-field="timelineList"></div>
    </details>
    <div data-field="metrics"></div>
    <div class="actions">
      <button data-act="start" data-serial="${esc(a.serial)}">Start</button>
      <button class="secondary" data-act="pause" data-serial="${esc(a.serial)}">Pause</button>
      <button class="secondary" data-act="resume" data-serial="${esc(a.serial)}">Resume</button>
      <button class="secondary" data-act="stop" data-serial="${esc(a.serial)}">Stop</button>
    </div>
    <div class="card-footer-actions">
      <button type="button" class="secondary small-btn" data-open-settings="${esc(a.serial)}">Settings</button>
      <button type="button" class="danger-outline small-btn" data-act="force_stop" data-serial="${esc(a.serial)}">Force stop</button>
    </div>
  `;

  // Allow Enter key in inline rename box
  const nameInput = el.querySelector('[data-field="nameInput"]');
  nameInput.value = a.raw_name || '';
  nameInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      post('/api/rename', { serial: a.serial, name: nameInput.value }, 'Account name saved');
    }
  });

  $('cards').appendChild(el);
  overviewCardsBuilt.set(a.serial, el);
  return el;
}

function updatePreviewImage(imgEl, emptyEl, serial, mtime, cacheMap) {
  if (mtime == null) {
    imgEl.hidden = true;
    emptyEl.hidden = false;
    return;
  }
  emptyEl.hidden = true;
  imgEl.hidden = false;
  if (cacheMap.get(serial) !== mtime) {
    cacheMap.set(serial, mtime);
    imgEl.src = `/api/preview?serial=${encodeURIComponent(serial)}&m=${encodeURIComponent(mtime)}`;
  }
}

function renderOverview() {
  if (!data) return;
  const totals = data.accounts.reduce(
    (acc, a) => {
      if (a.running) acc.active += 1;
      if (!a.current) {
        acc.ok = false;
        return acc;
      }
      acc.loot += (a.current.loot_gold || 0) + (a.current.bonus_gold || 0) + (a.current.loot_elixir || 0) + (a.current.bonus_elixir || 0);
      acc.walls += a.current.walls || 0;
      acc.runtime += a.current.runtime_seconds || 0;
      return acc;
    },
    { loot: 0, walls: 0, runtime: 0, active: 0, ok: true }
  );

  $('summary').innerHTML = [
    ['Period Gold + Elixir', compact(totals.ok ? totals.loot : null)],
    ['Walls upgraded', num(totals.ok ? totals.walls : null)],
    ['Worker runtime', duration(totals.ok ? totals.runtime : null)],
    ['Active workers', `${totals.active} / ${data.accounts.length}`],
  ]
    .map(([k, v]) => `<div class="metric"><small>${esc(k)}</small><b>${esc(v)}</b></div>`)
    .join('');

  for (const a of data.accounts) {
    const card = ensureOverviewCard(a);
    const q = (f) => card.querySelector(`[data-field="${f}"]`);

    const pill = q('state');
    const stText = String(a.state?.state || 'idle').replace(/_/g, ' ');
    pill.textContent = a.human_hold > 0
      ? `human active · ${Math.ceil(a.human_hold)}s`
      : a.paused
        ? 'paused'
        : a.pause_requested
          ? `pause requested · ${stText}`
          : stText;
    pill.className = a.human_hold > 0 ? 'state-pill paused' : stateBadgeClass(a);

    const humanBox = q('humanBox');
    humanBox.hidden = !(a.running && a.human_hold > 0);
    if (a.running && a.human_hold > 0) {
      q('humanText').textContent = `Human touch detected — holding bot (${Math.ceil(a.human_hold)}s left)`;
    }

    const nameInput = q('nameInput');
    if (document.activeElement !== nameInput && nameInput.value !== (a.raw_name || '')) {
      nameInput.value = a.raw_name || '';
    }

    const errBox = q('errorBox');
    const errText = a.error || a.state?.error || '';
    errBox.hidden = !errText;
    if (errText) errBox.textContent = errText;

    const pendingBox = q('pendingBox');
    pendingBox.hidden = !a.pending;
    if (a.pending) {
      q('pendingText').textContent = 'Purchase verification required: ' + (a.pending_note || 'Inspect wall balances before starting.');
    }

    const storage = a.state?.storage || {};
    q('goldText').textContent = storage.gold != null ? `${num(storage.gold)} / ${num(storage.gold_capacity)}` : '—';
    q('goldBar').max = storage.gold_capacity || 1;
    q('goldBar').value = storage.gold || 0;

    q('elixirText').textContent = storage.elixir != null ? `${num(storage.elixir)} / ${num(storage.elixir_capacity)}` : '—';
    q('elixirBar').max = storage.elixir_capacity || 1;
    q('elixirBar').value = storage.elixir || 0;

    const etaStr = a.eta_full_minutes == null
      ? ''
      : (a.eta_full_minutes === 0 ? ' · Full' : ` · Full ~${a.eta_full_minutes}m`);
    q('builders').textContent = (storage.free_builders != null ? num(storage.free_builders) : '—') + etaStr;

    // Smooth live Overview preview status reflects actual capture state (never shows frozen frame as LIVE)
    const pMode = overviewPreviewMode.get(a.serial);
    if (pMode === 'live') {
      q('previewAge').textContent = a.running ? 'LIVE · real-time Win32/ADB feed' : 'LIVE · idle real-time feed';
    } else if (pMode === 'saved') {
      q('previewAge').textContent = 'Saved snapshot · live capture unavailable';
    } else if (pMode === 'offline') {
      q('previewAge').textContent = 'Live preview unavailable';
    } else {
      q('previewAge').textContent = 'Connecting live preview...';
    }

    const tl = Array.isArray(a.timeline) ? a.timeline : [];
    const tlSum = q('timelineSummary');
    const tlList = q('timelineList');
    if (tlSum && tlList) {
      tlSum.textContent = tl.length
        ? `Decision timeline · ${tl[tl.length - 1].detail}`
        : 'Decision timeline (no events yet)';
      tlList.innerHTML = tl.length
        ? tl.slice().reverse().map((ev) => `<div class="timeline-row"><span class="timeline-time">${esc(ev.time)}</span><span>${esc(ev.detail)}</span></div>`).join('')
        : '<span class="small-note">Waiting for first decision...</span>';
    }

    q('metrics').innerHTML = renderMetricGrid(overviewMetricPairs(a.current));
  }
  tickOverviewPreviews();
}

// Smooth live ~3 FPS Overview card refresh (zero flicker, automatic preview.jpg fallback, never frozen LIVE!)
const overviewInFlight = new Set();
const overviewPreviewMode = new Map();
function tickOverviewPreviews() {
  if (page !== 'overview' || document.visibilityState !== 'visible' || !data || !data.accounts) return;
  for (const a of data.accounts) {
    if (overviewInFlight.has(a.serial)) continue;
    const card = overviewCardsBuilt.get(a.serial) || document.querySelector(`[data-serial="${CSS.escape(a.serial)}"]`);
    if (!card) continue;
    const imgEl = card.querySelector('[data-field="previewImg"]');
    const emptyEl = card.querySelector('[data-field="previewEmpty"]');
    const ageEl = card.querySelector('[data-field="previewAge"]');
    if (!imgEl) continue;
    overviewInFlight.add(a.serial);
    const liveUrl = `/api/preview?serial=${encodeURIComponent(a.serial)}&live=1&quality=720&t=${Date.now()}`;
    const loader = new Image();
    loader.onload = () => {
      if (loader.naturalWidth > 0) {
        imgEl.src = liveUrl;
        imgEl.hidden = false;
        if (emptyEl) emptyEl.hidden = true;
        overviewPreviewMode.set(a.serial, 'live');
        if (ageEl) ageEl.textContent = a.running ? 'LIVE · real-time Win32/ADB feed' : 'LIVE · idle real-time feed';
      }
      overviewInFlight.delete(a.serial);
    };
    loader.onerror = () => {
      if (a.preview_mtime != null) {
        const fbUrl = `/api/preview?serial=${encodeURIComponent(a.serial)}&m=${encodeURIComponent(a.preview_mtime)}`;
        const fb = new Image();
        fb.onload = () => {
          if (fb.naturalWidth > 0) {
            imgEl.src = fbUrl;
            imgEl.hidden = false;
            if (emptyEl) emptyEl.hidden = true;
            overviewPreviewMode.set(a.serial, 'saved');
            if (ageEl) ageEl.textContent = 'Saved snapshot · live capture unavailable';
          }
          overviewInFlight.delete(a.serial);
        };
        fb.onerror = () => {
          overviewPreviewMode.set(a.serial, 'offline');
          if (ageEl) ageEl.textContent = 'Live preview unavailable';
          overviewInFlight.delete(a.serial);
        };
        fb.src = fbUrl;
      } else {
        overviewPreviewMode.set(a.serial, 'offline');
        if (ageEl) ageEl.textContent = 'Live preview unavailable';
        overviewInFlight.delete(a.serial);
      }
    };
    loader.src = liveUrl;
  }
}
setInterval(tickOverviewPreviews, 700);

// All 4 Screens Live Quad View & Hardware 60 FPS WebRTC + GPU H.264 WebCodecs
const SUPPORTS_WEBCODECS =
  typeof window.VideoDecoder === 'function' && typeof window.EncodedVideoChunk === 'function';
const SUPPORTS_WEBRTC = typeof window.RTCPeerConnection === 'function';
let webrtcSkipUntil = 0;

function wsUrlFor(target, quality, fps, codec = SUPPORTS_WEBCODECS ? 'h264' : 'jpeg', mode = '') {
  const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  const extra = mode ? `&mode=${encodeURIComponent(mode)}` : '';
  return `${proto}//${window.location.host}/ws/stream?target=${encodeURIComponent(target)}&quality=${encodeURIComponent(quality)}&fps=${encodeURIComponent(fps)}&codec=${encodeURIComponent(codec)}${extra}`;
}

function createWebRTCPlayer(target, quality, videoEl, onFps, onFallback, onDiag) {
  let pc = null;
  let closed = false;
  let firstFrameSeen = false;
  let fallbackFired = false;
  let connectTimer = null;
  let disconnectTimer = null;
  let framePollTimer = null;
  let statsTimer = null;
  let rvfcId = null;
  let frames = 0;
  let stamp = performance.now();
  let lastFrameAt = 0;
  let prevJbDelay = 0;
  let prevJbCount = 0;

  function fail(reason) {
    if (closed || fallbackFired) return;
    fallbackFired = true;
    if (!firstFrameSeen) {
      // Remember that direct UDP WebRTC is unreachable on this network (e.g. Tailscale DERP relay)
      // so subsequent streams skip straight to GPU H.264 wss:// in 0ms instead of waiting!
      webrtcSkipUntil = Date.now() + 180000;
    }
    close();
    if (onFallback) onFallback(reason || 'WebRTC unavailable');
  }

  function close() {
    if (closed) return;
    closed = true;
    clearTimeout(connectTimer);
    clearTimeout(disconnectTimer);
    clearInterval(framePollTimer);
    clearInterval(statsTimer);
    if (rvfcId !== null && videoEl && typeof videoEl.cancelVideoFrameCallback === 'function') {
      try { videoEl.cancelVideoFrameCallback(rvfcId); } catch (_) {}
    }
    if (pc) {
      try { pc.close(); } catch (_) {}
      pc = null;
    }
    if (videoEl) {
      try { videoEl.pause(); } catch (_) {}
      videoEl.srcObject = null;
      videoEl.hidden = true;
    }
  }

  function markFirstFrame() {
    if (closed || firstFrameSeen) return;
    firstFrameSeen = true;
    clearTimeout(connectTimer);
    clearInterval(framePollTimer);
    videoEl.hidden = false;
    startFpsLoop();
  }

  function startFpsLoop() {
    if (typeof videoEl.requestVideoFrameCallback === 'function') {
      const tick = (now) => {
        if (closed) return;
        frames += 1;
        if (lastFrameAt > 0 && onDiag) {
          onDiag({ type: 'frame', dtMs: now - lastFrameAt, w: videoEl.videoWidth || 0, h: videoEl.videoHeight || 0 });
        }
        lastFrameAt = now;
        if (now - stamp >= 1000) {
          const fps = Math.round((frames * 1000) / (now - stamp));
          if (onFps) onFps(fps, videoEl.videoWidth || 1920, videoEl.videoHeight || 1080);
          frames = 0;
          stamp = now;
        }
        rvfcId = videoEl.requestVideoFrameCallback(tick);
      };
      rvfcId = videoEl.requestVideoFrameCallback(tick);
    }
    statsTimer = setInterval(async () => {
      if (closed || !pc) return;
      try {
        const stats = await pc.getStats();
        stats.forEach((r) => {
          if (r.type === 'inbound-rtp' && r.kind === 'video') {
            if (typeof videoEl.requestVideoFrameCallback !== 'function' && typeof r.framesPerSecond === 'number') {
              if (onFps) onFps(Math.round(r.framesPerSecond), videoEl.videoWidth || 1920, videoEl.videoHeight || 1080);
            }
            if (onDiag) {
              const dDelay = (r.jitterBufferDelay || 0) - prevJbDelay;
              const dCount = (r.jitterBufferEmittedCount || 0) - prevJbCount;
              prevJbDelay = r.jitterBufferDelay || 0;
              prevJbCount = r.jitterBufferEmittedCount || 0;
              const jbMs = dCount > 0 ? (dDelay / dCount) * 1000 : 0;
              onDiag({
                type: 'rtc_stats',
                packetsLost: r.packetsLost || 0,
                jitterBufferMs: jbMs,
                framesDropped: r.framesDropped || 0,
                fps: r.framesPerSecond || 0,
                w: r.frameWidth || videoEl.videoWidth || 0,
                h: r.frameHeight || videoEl.videoHeight || 0,
              });
            }
          }
        });
      } catch (_) {}
    }, 1000);
  }

  (async () => {
    try {
      const rMode = (typeof activeNetworkRouteMode === 'string' && activeNetworkRouteMode) ? activeNetworkRouteMode : 'auto';
      if (rMode === 'cloudflare') {
        fail('Route locked to Cloudflare WebSocket');
        return;
      }
      const headers = { 'Content-Type': 'application/json' };
      if (typeof token === 'string' && token) headers.Authorization = 'Bearer ' + token;
      let iceServers = [{ urls: ['stun:stun.cloudflare.com:3478', 'stun:stun.l.google.com:19302'] }];
      let turnEnabled = false;
      try {
        const iceResp = await fetch('/api/ice-servers', { credentials: 'same-origin', headers });
        if (iceResp.ok) {
          const iceJson = await iceResp.json().catch(() => null);
          if (iceJson && Array.isArray(iceJson.iceServers) && iceJson.iceServers.length > 0) {
            iceServers = iceJson.iceServers;
            turnEnabled = !!iceJson.turn_enabled;
          }
        }
      } catch (_) {}
      if (closed) return;

      const rtcCfg = { iceServers };
      if (rMode === 'azure' && turnEnabled) {
        rtcCfg.iceTransportPolicy = 'relay';
      }
      pc = new RTCPeerConnection(rtcCfg);
      pc.addTransceiver('video', { direction: 'recvonly' });
      pc.ontrack = (ev) => {
        if (closed) return;
        const stream = (ev.streams && ev.streams[0]) || new MediaStream([ev.track]);
        videoEl.srcObject = stream;
        videoEl.muted = true;
        videoEl.playsInline = true;
        videoEl.play().catch(() => {});
        // Keep <video> hidden until a REAL decoded frame renders (prevents Android WebView gray Play icon!)
        const checkRealFrame = () => {
          if (closed || firstFrameSeen) return;
          if (videoEl.videoWidth > 0 && videoEl.readyState >= 2) {
            markFirstFrame();
          }
        };
        videoEl.addEventListener('loadeddata', checkRealFrame, { once: true });
        if (typeof videoEl.requestVideoFrameCallback === 'function') {
          videoEl.requestVideoFrameCallback(() => markFirstFrame());
        }
        framePollTimer = setInterval(checkRealFrame, 200);
      };
      const handleStateDrop = () => {
        if (!pc || closed) return;
        const ice = pc.iceConnectionState;
        const conn = pc.connectionState;
        if (ice === 'connected' || ice === 'completed' || conn === 'connected') {
          clearTimeout(disconnectTimer);
          disconnectTimer = null;
          return;
        }
        if (ice === 'failed' || ice === 'closed' || conn === 'failed' || conn === 'closed') {
          fail('WebRTC connection failed');
          return;
        }
        if (ice === 'disconnected' || conn === 'disconnected') {
          if (!disconnectTimer) {
            disconnectTimer = setTimeout(() => {
              disconnectTimer = null;
              if (!pc || closed) return;
              if (pc.iceConnectionState === 'disconnected' || pc.iceConnectionState === 'failed' || pc.connectionState === 'disconnected' || pc.connectionState === 'failed') {
                fail('WebRTC disconnected');
              }
            }, firstFrameSeen ? 2500 : 1200);
          }
        }
      };
      pc.oniceconnectionstatechange = handleStateDrop;
      pc.onconnectionstatechange = handleStateDrop;

      const offer = await pc.createOffer();
      await pc.setLocalDescription(offer);

      // Gather STUN/TURN relay candidates before sending SDP to go2rtc (short bounded wait so LAN stays snappy)
      if (pc.iceGatheringState !== 'complete') {
        await new Promise((resolve) => {
          let done = false;
          const finish = () => {
            if (done) return;
            done = true;
            try { pc.removeEventListener('icegatheringstatechange', onState); } catch (_) {}
            resolve();
          };
          const onState = () => {
            if (!pc || closed || pc.iceGatheringState === 'complete') finish();
          };
          pc.addEventListener('icegatheringstatechange', onState);
          setTimeout(finish, turnEnabled ? 1200 : 350);
        });
      }
      if (closed) return;

      // Fast first-frame watchdog (longer allowance when punching cross-city WAN via Cloudflare TURN)
      connectTimer = setTimeout(() => {
        if (!firstFrameSeen) fail('WebRTC first-frame timed out');
      }, turnEnabled ? 6000 : 3200);

      const finalSdp = (pc.localDescription && pc.localDescription.sdp) || offer.sdp;
      const resp = await fetch('/api/webrtc/offer', {
        method: 'POST',
        credentials: 'same-origin',
        headers,
        body: JSON.stringify({ target, quality, sdp: finalSdp }),
      });
      const json = await resp.json().catch(() => ({}));
      if (closed) return;
      if (!resp.ok || !json.sdp) {
        fail(json.error || `HTTP ${resp.status}`);
        return;
      }
      await pc.setRemoteDescription({ type: 'answer', sdp: json.sdp });
    } catch (err) {
      fail(err && err.message ? err.message : 'WebRTC error');
    }
  })();

  return { close };
}

function createH264Player(canvas, onFramePainted, onCodecFallback) {
  let decoder = null;
  let seenKey = false;
  let needKeyAfterDrop = false;
  let stopped = false;
  let failed = false;
  let codec = '';
  const ctx = canvas.getContext('2d', { alpha: false, desynchronized: true }) || canvas.getContext('2d');

  function fail(err) {
    if (failed || stopped) return;
    failed = true;
    if (onCodecFallback) onCodecFallback(err);
  }

  function initDecoder(codecString) {
    if (decoder && decoder.state !== 'closed') {
      try { decoder.close(); } catch (_) {}
    }
    seenKey = false;
    needKeyAfterDrop = false;
    decoder = new VideoDecoder({
      output: (frame) => {
        try {
          if (stopped || failed) return;
          if (canvas.width !== frame.displayWidth || canvas.height !== frame.displayHeight) {
            canvas.width = frame.displayWidth;
            canvas.height = frame.displayHeight;
          }
          ctx.drawImage(frame, 0, 0, canvas.width, canvas.height);
          if (onFramePainted) onFramePainted(canvas.width, canvas.height);
        } finally {
          frame.close();
        }
      },
      error: (err) => {
        seenKey = false;
        fail(err);
      },
    });
    decoder.configure({
      codec: codecString,
      hardwareAcceleration: 'prefer-hardware',
      optimizeForLatency: true,
    });
  }

  return {
    push(arrayBuffer) {
      if (stopped || failed) return;
      const u8 = new Uint8Array(arrayBuffer);
      if (u8.length < 6) return;
      const isKey = u8[0] === 1;
      if (isKey) {
        // Read profile/constraints/level from the actual Annex-B SPS.
        for (let i = 5; i + 6 < u8.length; i++) {
          if (u8[i] === 0 && u8[i + 1] === 0 && u8[i + 2] === 1 && (u8[i + 3] & 31) === 7) {
            const next = 'avc1.' + [...u8.slice(i + 4, i + 7)].map(v => v.toString(16).padStart(2, '0')).join('');
            if (next !== codec || !decoder || decoder.state === 'closed') {
              try { initDecoder(next); codec = next; } catch (err) { fail(err); return; }
            }
            break;
          }
        }
      }
      if (!decoder) { if (isKey) fail(new Error('Missing H.264 configuration')); return; }
      if (!seenKey) {
        if (!isKey) return;
        seenKey = true;
      }
      if (decoder.state === 'closed') { fail(new Error('Decoder closed')); return; }
      if (decoder.decodeQueueSize > 6) {
        if (!isKey) {
          needKeyAfterDrop = true;
          return;
        }
      }
      if (needKeyAfterDrop) {
        if (!isKey) return;
        needKeyAfterDrop = false;
      }
      const dv = new DataView(arrayBuffer);
      const tsUs = dv.getUint32(1) * 1000;
      const payload = u8.subarray(5);
      try {
        decoder.decode(new EncodedVideoChunk({
          type: isKey ? 'key' : 'delta',
          timestamp: tsUs,
          data: payload,
        }));
      } catch (err) {
        seenKey = false;
        fail(err);
      }
    },
    reset() {
      if (decoder && decoder.state !== 'closed') decoder.close();
      decoder = null;
      codec = '';
      seenKey = false;
      needKeyAfterDrop = false;
    },
    close() {
      stopped = true;
      if (decoder && decoder.state !== 'closed') {
        try { decoder.close(); } catch (_) {}
      }
      decoder = null;
    },
  };
}

async function paintBlobToCanvas(canvas, blob) {
  if (typeof createImageBitmap === 'function') {
    const bmp = await createImageBitmap(blob);
    if (canvas.width !== bmp.width || canvas.height !== bmp.height) {
      canvas.width = bmp.width;
      canvas.height = bmp.height;
    }
    canvas.getContext('2d').drawImage(bmp, 0, 0);
    bmp.close();
  } else {
    const url = URL.createObjectURL(blob);
    await new Promise((resolve) => {
      const im = new Image();
      im.onload = () => {
        if (canvas.width !== im.naturalWidth || canvas.height !== im.naturalHeight) {
          canvas.width = im.naturalWidth;
          canvas.height = im.naturalHeight;
        }
        canvas.getContext('2d').drawImage(im, 0, 0);
        URL.revokeObjectURL(url);
        resolve();
      };
      im.onerror = () => {
        URL.revokeObjectURL(url);
        resolve();
      };
      im.src = url;
    });
  }
}

function stopAllPreviewStreams() {
  for (const entry of quadSockets.values()) {
    if (entry.stop) entry.stop();
    if (entry.rtc) try { entry.rtc.close(); } catch (_) {}
    if (entry.ws) try { entry.ws.close(); } catch (_) {}
    if (entry.player) try { entry.player.close(); } catch (_) {}
  }
  quadSockets.clear();
}

async function fetchScreensList() {
  try {
    const res = await api('/api/screens');
    liveScreens = res.screens || [];
    if (!liveScreens.some((s) => s.id === activeScreenId) && liveScreens.length) {
      activeScreenId = liveScreens[0].id;
    }
    renderScreenSwitchers();
  } catch (_) {}
}

async function renderPreviewsTab(forceRestart = false) {
  if (!liveScreens.length) await fetchScreensList();
  const grid = $('previewGrid');
  const quality = $('previewQuality')?.value || '360';
  $('previewStreamToggle').textContent = previewStreaming ? 'Pause all 4' : 'Resume all 4';
  if (forceRestart) stopAllPreviewStreams();

  for (const sc of liveScreens) {
    let card = grid.querySelector(`[data-preview-card="${CSS.escape(sc.id)}"]`);
    if (!card) {
      card = document.createElement('article');
      card.className = 'account';
      card.dataset.previewCard = sc.id;
      card.innerHTML = `
        <div class="heading">
          <div>
            <h2 data-p="title"></h2>
            <small>${esc(sc.id)} · ${esc(sc.width)}×${esc(sc.height)}</small>
          </div>
          <span class="state-pill running" data-p="state">LIVE</span>
        </div>
        <div class="preview-box" data-p="stage">
          <video class="quad-video" data-p="video" autoplay muted playsinline poster="data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7" hidden></video>
          <canvas class="quad-canvas" data-p="canvas" width="640" height="360"></canvas>
          <div class="preview-empty" data-p="empty" hidden>Connecting...</div>
        </div>
        <div class="card-footer-actions">
          <small data-p="age">WebRTC live</small>
          <div class="actions">
            <button type="button" class="small-btn" data-open-console="${esc(sc.id)}">Open 1080p Control</button>
            <button type="button" class="accent-outline small-btn" data-open-console-fs="${esc(sc.id)}">Full screen</button>
          </div>
        </div>
      `;
      card.querySelector('[data-p="canvas"]').addEventListener('click', () => openScreenInConsole(sc.id, false));
      card.querySelector('[data-p="video"]').addEventListener('click', () => openScreenInConsole(sc.id, false));
      grid.appendChild(card);
    }

    card.querySelector('[data-p="title"]').textContent = sc.label;
    const pill = card.querySelector('[data-p="state"]');
    const ageEl = card.querySelector('[data-p="age"]');
    const canvas = card.querySelector('[data-p="canvas"]');
    const video = card.querySelector('[data-p="video"]');

    if (!previewStreaming) {
      pill.textContent = 'paused';
      pill.className = 'state-pill';
      ageEl.textContent = 'Paused';
      continue;
    }

    if (!quadSockets.has(sc.id)) {
      video.hidden = true;
      canvas.hidden = false;
      const transport = createCanvasStream({
        target: sc.id, quality, fps: 15, canvas,
        onPaint: () => {},
        onState: (label, error) => {
          pill.textContent = error ? 'Needs attention' : (label.startsWith('LIVE') ? 'LIVE' : 'Connecting');
          pill.className = 'state-pill' + (error ? ' error' : ' running');
          ageEl.textContent = label;
        },
      });
      quadSockets.set(sc.id, { stop: () => transport.close() });
    }
  }
}

$('previewQuality').addEventListener('change', () => {
  if (page === 'previews' && previewStreaming) renderPreviewsTab(true);
});

$('previewStreamToggle').addEventListener('click', () => {
  previewStreaming = !previewStreaming;
  if (!previewStreaming) stopAllPreviewStreams();
  renderPreviewsTab(true);
});

// Account Settings Tab
const SETTINGS_GROUPS = [
  {
    title: 'Farming & Wall Budget',
    fields: [
      ['minimum_gold', 'Minimum gold wall price (blank = unknown)', 'number', '1'],
      ['minimum_elixir', 'Minimum elixir wall price (blank = unknown)', 'number', '1'],
      ['minimum_loot', 'Minimum combined opponent loot', 'number', '1'],
      ['battle_seconds', 'Battle deadline (10–180 seconds)', 'number', '1'],
      ['storage_interval', 'Maximum storage check interval (1–10)', 'number', '1'],
      ['max_searches', 'Opponent search limit (1–100)', 'number', '1'],
    ],
  },
  {
    title: 'Session & Mode',
    fields: [
      ['mode', 'Worker mode', 'mode', null],
      ['cycles', 'Attacks per run (0 = unlimited)', 'number', '1'],
      ['wall_count', 'Wall test count (0 = exhaust)', 'number', '1'],
      ['hero_confidence', 'Hero face confidence (0.85–0.98)', 'number', '0.01'],
    ],
  },
  {
    title: 'Worker Behaviour & Safety',
    fields: [
      ['wall_enabled', 'Allow automatic wall upgrades', 'bool', null],
      ['standby_full', 'Standby until builder free (overnight auto-resume)', 'bool', null],
      ['early_end_battle', 'Smart early-end battle (+30–50% loot/h)', 'bool', null],
      ['auto_collect', 'Auto-collect home resource bubbles (every 30m)', 'bool', null],
      ['recovery', 'Automatic battle & connection recovery', 'bool', null],
      ['improved_heroes', 'Pet-independent hero recognition', 'bool', null],
      ['hero_abilities', 'Activate verified hero abilities', 'bool', null],
    ],
  },
  {
    title: 'Humanization, Quiet Hours & Daily Caps',
    fields: [
      ['humanize_input', 'Humanize taps, thumb micro-drift, delays & deployment order', 'bool', null],
      ['background_on_break', 'Background Clash of Clans during breaks & quiet hours', 'bool', null],
      ['daily_max_minutes', 'Daily farming limit (minutes, 0 = unlimited)', 'number', '1'],
      ['minimum_dark_elixir', 'Min Dark Elixir override (optional)', 'number', '1'],
      ['quiet_start', 'Quiet hours start (HH:MM, ±18m daily drift)', 'text', null],
      ['quiet_end', 'Quiet hours end (HH:MM, ±18m daily drift)', 'text', null],
      ['break_every_minutes', 'Take break every N min (0 = off, ±20% jitter)', 'number', '1'],
      ['break_duration_minutes', 'Break duration (minutes, ±20% jitter)', 'number', '1'],
    ],
  },
];

let settingsDirty = false;
let settingsLoadedSerial = '';

function loadSettings() {
  const serial = $('accountSelect').value;
  const a = getAccount(serial);
  if (!a) return;
  const p = a.profile;
  settingsLoadedSerial = serial;
  settingsDirty = false;
  $('accountRunningBadge').hidden = !a.running;

  const modes = data.modes || ['run', 'observe', 'calibrate', 'inspect-wall', 'test-wall'];
  let html = `<div class="form-section-title">Identity</div>
    <label>Account nickname (optional)
      <input type="text" name="name" maxlength="60" value="${esc(a.raw_name || '')}" placeholder="${esc(a.serial)}">
    </label>
    <label>Emulator serial
      <input type="text" value="${esc(a.serial)}" disabled>
    </label>`;

  for (const group of SETTINGS_GROUPS) {
    html += `<div class="form-section-title">${esc(group.title)}</div>`;
    for (const [key, label, kind, step] of group.fields) {
      if (kind === 'bool') {
        html += `<label class="checkbox-row">
          <input type="checkbox" name="${esc(key)}" ${p[key] ? 'checked' : ''}>
          <span>${esc(label)}</span>
        </label>`;
      } else if (kind === 'mode') {
        html += `<label>${esc(label)}
          <select name="${esc(key)}">
            ${modes.map((m) => `<option value="${esc(m)}" ${p[key] === m ? 'selected' : ''}>${esc(m)}</option>`).join('')}
          </select>
        </label>`;
      } else if (kind === 'text') {
        html += `<label>${esc(label)}
          <input type="text" name="${esc(key)}" value="${esc(p[key] ?? '')}" placeholder="e.g. 22:00">
        </label>`;
      } else {
        html += `<label>${esc(label)}
          <input type="number" step="${esc(step)}" name="${esc(key)}" value="${esc(p[key] ?? '')}">
        </label>`;
      }
    }
  }

  html += `<div class="form-submit-row">
    <button type="submit" ${a.running ? 'disabled' : ''}>Save account settings</button>
    <small id="settingsDirtyNote" class="hint-line" hidden style="color:var(--warn);">Unsaved changes</small>
  </div>`;
  $('settings').innerHTML = html;
}

$('settings').addEventListener('input', () => {
  settingsDirty = true;
  if ($('settingsDirtyNote')) $('settingsDirtyNote').hidden = false;
});
$('settings').addEventListener('change', () => {
  settingsDirty = true;
  if ($('settingsDirtyNote')) $('settingsDirtyNote').hidden = false;
});

$('settings').addEventListener('submit', async (e) => {
  e.preventDefault();
  const f = e.target.elements;
  const profile = {};
  for (const group of SETTINGS_GROUPS) {
    for (const [key, , kind] of group.fields) {
      const input = f[key];
      if (kind === 'bool') profile[key] = input.checked;
      else if (kind === 'mode' || kind === 'text') profile[key] = input.value.trim();
      else profile[key] = input.value === '' ? null : Number(input.value);
    }
  }
  const saved = await post(
    '/api/profile',
    { serial: $('accountSelect').value, name: f.name.value, profile },
    'Account settings saved'
  );
  if (saved) {
    settingsDirty = false;
    loadSettings();
  }
});

$('copyProfileBtn').addEventListener('click', async () => {
  const source = $('accountSelect').value;
  const acc = getAccount(source);
  const ok = await openModal({
    title: 'Copy profile settings',
    message: `Copy farming settings and deployment coordinates from ${acc ? acc.name : source} to the other account(s)? Hero and spell reference lists remain account-specific.`,
    confirmText: 'Copy profile',
  });
  if (!ok) return;
  const res = await post('/api/copy-profile', { source }, 'Settings copied to other account(s)');
  if (res) {
    strategy = null;
    strategySerial = null;
    loadSettings();
  }
});

// Strategy & Calibration Editor
function loadStrategy(force = false) {
  const serial = $('strategySelect').value;
  const a = getAccount(serial);
  if (!a) return;
  if (!force && strategy && strategySerial === serial) return;

  strategySerial = serial;
  strategy = JSON.parse(JSON.stringify(a.profile));
  if (!Array.isArray(strategy.troop_points) || !strategy.troop_points.length) {
    strategy.troop_points = [data.default_point || [0.1161, 0.4833]];
  }
  if (!Array.isArray(strategy.spells)) strategy.spells = [];
  if (!Array.isArray(strategy.hero_refs)) strategy.hero_refs = [];
  const defaultHeroes = Array.isArray(data?.heroes) && data.heroes.length
    ? data.heroes
    : ['Barbarian King', 'Archer Queen', 'Grand Warden', 'Royal Champion', 'Minion Prince', 'Dragon Duke'];
  const curOrder = Array.isArray(strategy.hero_order) ? strategy.hero_order.filter((h) => defaultHeroes.includes(h)) : [];
  defaultHeroes.forEach((h) => { if (!curOrder.includes(h)) curOrder.push(h); });
  strategy.hero_order = curOrder;
  const hd = Number(strategy.hero_deploy_delay);
  strategy.hero_deploy_delay = Number.isFinite(hd) && hd >= 0.05 && hd <= 5.0 ? Number(hd.toFixed(2)) : 0.65;
  selectedSpellIdx = Math.min(selectedSpellIdx, Math.max(0, strategy.spells.length - 1));
  $('spells').value = JSON.stringify(strategy.spells, null, 2);

  if (a.has_capture) {
    loadCaptureBackground(serial);
  } else {
    bgMode = 'schematic';
    bgImage = null;
    drawStrategy();
  }
  renderPlanList();
}

function loadCaptureBackground(serial) {
  const img = new Image();
  img.onload = () => {
    bgImage = img;
    bgMode = 'capture';
    drawStrategy();
  };
  img.onerror = () => {
    bgImage = null;
    bgMode = 'schematic';
    drawStrategy();
  };
  img.src = `/api/capture-image?serial=${encodeURIComponent(serial)}&t=${Date.now()}`;
}

function renderPlanList() {
  const list = $('planList');
  if (!strategy) {
    list.innerHTML = '';
    return;
  }
  const fmtPt = (pt) =>
    Array.isArray(pt) && pt.length === 2
      ? `(${(pt[0] * 100).toFixed(1)}%, ${(pt[1] * 100).toFixed(1)}%)`
      : '(invalid)';

  const items = [];
  strategy.troop_points.forEach((pt, i) => {
    items.push(`
      <div class="plan-item">
        <div class="plan-item-left"><span class="plan-text">Troop ${i + 1} ${fmtPt(pt)}</span></div>
        ${strategy.troop_points.length > 1 ? `<button type="button" class="secondary small-btn" data-rm-troop="${i}">Remove</button>` : ''}
      </div>
    `);
  });

  items.push(`<div class="plan-item"><div class="plan-item-left"><span class="plan-text">Hero point ${fmtPt(strategy.hero_point)}</span></div></div>`);
  items.push(`<div class="plan-item"><div class="plan-item-left"><span class="plan-text">Siege point ${fmtPt(strategy.siege_point)}</span></div></div>`);

  // User-controlled Hero Deployment Order & Speed (delay between heroes)
  const hDelay = Number(strategy.hero_deploy_delay ?? 0.65);
  const hOrder = Array.isArray(strategy.hero_order) ? strategy.hero_order : [];
  const heroRowsHtml = hOrder.map((h, i) => `
    <div class="plan-item" style="padding:5px 8px;">
      <div class="plan-item-left"><span class="plan-text"><strong>${i + 1}.</strong> ${esc(h)}</span></div>
      <div class="actions" style="gap:4px;">
        <button type="button" class="secondary small-btn" data-hero-move="${i}:-1" ${i === 0 ? 'disabled' : ''}>&uarr;</button>
        <button type="button" class="secondary small-btn" data-hero-move="${i}:1" ${i === hOrder.length - 1 ? 'disabled' : ''}>&darr;</button>
      </div>
    </div>`).join('');
  items.push(`
    <div class="panel stack" style="padding:10px;margin:6px 0;background:#140f22;">
      <strong style="font-size:12px;letter-spacing:0.04em;">HERO DEPLOYMENT ORDER &amp; SPEED</strong>
      <div class="stack" style="gap:4px;">${heroRowsHtml}</div>
      <label style="font-size:12px;margin-top:6px;">
        Delay between heroes: <strong id="heroDelayVal">${hDelay.toFixed(2)}s</strong>
        <input id="heroDelayRange" type="range" min="0.05" max="5.0" step="0.05" value="${hDelay.toFixed(2)}" style="width:100%;margin-top:4px;">
      </label>
      <div class="actions" style="gap:6px;">
        <button type="button" class="secondary small-btn" data-hero-delay="0.15">⚡ Fast (0.15s)</button>
        <button type="button" class="secondary small-btn" data-hero-delay="0.65">⚖ Normal (0.65s)</button>
        <button type="button" class="secondary small-btn" data-hero-delay="1.80">🐢 Slow (1.80s)</button>
      </div>
    </div>
  `);

  strategy.hero_refs.forEach((ref, i) => {
    const thumb = `/api/ref-image?serial=${encodeURIComponent(strategySerial)}&file=${encodeURIComponent(ref.file)}`;
    items.push(`
      <div class="plan-item">
        <div class="plan-item-left">
          <img class="plan-thumb" src="${thumb}" alt="">
          <span class="plan-text">Hero ref: ${esc(ref.hero)}</span>
        </div>
        <button type="button" class="danger-outline small-btn" data-rm-ref="hero_refs:${i}">Remove</button>
      </div>
    `);
  });

  strategy.spells.forEach((sp, i) => {
    const thumb = sp.file
      ? `/api/ref-image?serial=${encodeURIComponent(strategySerial)}&file=${encodeURIComponent(sp.file)}`
      : '';
    const isSel = i === selectedSpellIdx;
    items.push(`
      <div class="plan-item ${isSel ? 'selected' : ''}" data-select-spell="${i}">
        <div class="plan-item-left">
          ${thumb ? `<img class="plan-thumb" src="${thumb}" alt="">` : ''}
          <span class="plan-text">P${i + 1}: ${esc(sp.name || 'Spell')} &times;${esc(sp.casts)} ${fmtPt(sp.target)}</span>
        </div>
        <button type="button" class="danger-outline small-btn" data-rm-ref="spells:${i}">Remove</button>
      </div>
    `);
  });

  list.innerHTML = items.join('');
  const hRange = $('heroDelayRange');
  if (hRange) {
    hRange.addEventListener('input', () => {
      strategy.hero_deploy_delay = Number(hRange.value);
      if ($('heroDelayVal')) $('heroDelayVal').textContent = strategy.hero_deploy_delay.toFixed(2) + 's';
    });
  }
}

function drawStrategy() {
  if (!strategy) return;
  const canvas = $('board');
  const ctx = canvas.getContext('2d');
  const W = canvas.width;
  const H = canvas.height;

  ctx.clearRect(0, 0, W, H);

  if (bgMode === 'capture' && bgImage) {
    ctx.drawImage(bgImage, 0, 0, W, H);
  } else {
    ctx.fillStyle = '#203b28';
    ctx.fillRect(0, 0, W, H);
    ctx.save();
    ctx.translate(W / 2, H * 0.45);
    ctx.transform(1, 0.5, -1, 0.5, 0, 0);
    for (let y = -200; y < 200; y += 20) {
      for (let x = -200; x < 200; x += 20) {
        ctx.fillStyle = ((x + y) / 20) % 2 === 0 ? '#507841' : '#5b864b';
        ctx.fillRect(x, y, 20, 20);
      }
    }
    ctx.strokeStyle = '#a6bc80';
    ctx.lineWidth = 4;
    ctx.strokeRect(-200, -200, 400, 400);
    ctx.restore();
    // Toolbar zone indicator
    ctx.fillStyle = 'rgba(26, 21, 38, 0.85)';
    ctx.fillRect(0, H * 0.84, W, H * 0.16);
    ctx.fillStyle = '#a699ba';
    ctx.font = '600 13px system-ui';
    ctx.textAlign = 'center';
    ctx.fillText('BATTLE TOOLBAR ZONE (capture live screenshot to crop hero/spell icons here)', W / 2, H * 0.925);
  }

  // Highlight toolbar crop zone when cropping
  if (strategyMode === 'crop-hero' || strategyMode === 'crop-spell') {
    ctx.strokeStyle = '#a78bfa';
    ctx.lineWidth = 2;
    ctx.setLineDash([6, 4]);
    ctx.strokeRect(2, (910 / 1080) * H, W - 4, H - (910 / 1080) * H - 2);
    ctx.setLineDash([]);
  }

  const drawMarker = (pt, color, label, ring = '#ffffff') => {
    if (!Array.isArray(pt) || pt.length !== 2) return;
    const x = pt[0] * W;
    const y = pt[1] * H;
    ctx.fillStyle = color;
    ctx.beginPath();
    ctx.arc(x, y, 13, 0, Math.PI * 2);
    ctx.fill();
    ctx.strokeStyle = ring;
    ctx.lineWidth = 2.2;
    ctx.stroke();
    ctx.fillStyle = '#ffffff';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.font = 'bold 12px system-ui';
    ctx.fillText(label, x, y + 0.5);
  };

  strategy.troop_points.forEach((pt, i) => drawMarker(pt, '#3b82f6', 'T' + (i + 1)));
  drawMarker(strategy.hero_point, '#ea580c', 'H');
  drawMarker(strategy.siege_point, '#0d9488', 'S');
  strategy.spells.forEach((sp, i) =>
    drawMarker(sp.target, '#9333ea', 'P' + (i + 1), i === selectedSpellIdx ? '#facc15' : '#ffffff')
  );

  // Active crop selection rectangle
  if (cropStart && cropCurrent) {
    const x = Math.min(cropStart[0], cropCurrent[0]) * W;
    const y = Math.min(cropStart[1], cropCurrent[1]) * H;
    const w = Math.abs(cropCurrent[0] - cropStart[0]) * W;
    const h = Math.abs(cropCurrent[1] - cropStart[1]) * H;
    ctx.fillStyle = 'rgba(167, 139, 250, 0.25)';
    ctx.fillRect(x, y, w, h);
    ctx.strokeStyle = '#facc15';
    ctx.lineWidth = 2;
    ctx.strokeRect(x, y, w, h);
  }

  const modeLabels = {
    troop: `Troop points (${strategy.troop_points.length}/12) · click to add or drag any marker`,
    hero: 'Hero point · click battlefield or drag H marker',
    siege: 'Siege point · click battlefield or drag S marker',
    spell: `Spell target (editing P${selectedSpellIdx + 1}) · click battlefield to reposition`,
    'crop-hero': 'Crop hero face · drag a tight rectangle over a hero face in the bottom toolbar (y >= 910)',
    'crop-spell': 'Crop spell icon · drag a tight rectangle over a spell bottle in the bottom toolbar (y >= 910)',
  };
  $('strategyHint').textContent = modeLabels[strategyMode] || '';
}

function canvasNorm(evt) {
  const rect = $('board').getBoundingClientRect();
  return [
    Math.max(0, Math.min(1, (evt.clientX - rect.left) / rect.width)),
    Math.max(0, Math.min(1, (evt.clientY - rect.top) / rect.height)),
  ];
}

function findMarkerAt(normPt) {
  const W = 960;
  const H = 540;
  const px = normPt[0] * W;
  const py = normPt[1] * H;
  const all = [
    ...strategy.troop_points.map((pt, i) => ({ kind: 'troop', idx: i, pt })),
    { kind: 'hero', idx: null, pt: strategy.hero_point },
    { kind: 'siege', idx: null, pt: strategy.siege_point },
    ...strategy.spells.map((sp, i) => ({ kind: 'spell', idx: i, pt: sp.target })),
  ];
  for (const m of all) {
    if (!Array.isArray(m.pt)) continue;
    const dx = px - m.pt[0] * W;
    const dy = py - m.pt[1] * H;
    if (dx * dx + dy * dy <= 16 * 16) return m;
  }
  return null;
}

function isValidBattlefield(p) {
  return p[0] >= 0.025 && p[0] <= 0.975 && p[1] >= 0.05 && p[1] <= 0.78;
}

const board = $('board');
board.addEventListener('pointerdown', (e) => {
  if (!strategy) return;
  const pt = canvasNorm(e);
  board.setPointerCapture(e.pointerId);

  if (strategyMode === 'crop-hero' || strategyMode === 'crop-spell') {
    if (bgMode !== 'capture') {
      msg('Capture a live emulator frame or open a 1920x1080 PNG first');
      return;
    }
    cropStart = pt;
    cropCurrent = pt;
    drawStrategy();
    return;
  }

  const hit = findMarkerAt(pt);
  if (hit) {
    draggingMarker = hit;
    return;
  }

  if (!isValidBattlefield(pt)) {
    msg('Outside allowed battlefield region (keep clear of bottom toolbar)');
    return;
  }

  if (strategyMode === 'troop') {
    if (strategy.troop_points.length >= 12) {
      msg('Maximum 12 troop points');
      return;
    }
    strategy.troop_points.push(pt);
  } else if (strategyMode === 'hero') {
    strategy.hero_point = pt;
  } else if (strategyMode === 'siege') {
    strategy.siege_point = pt;
  } else if (strategyMode === 'spell') {
    if (!strategy.spells.length) {
      msg('Register a spell icon first');
      return;
    }
    const idx = Math.min(selectedSpellIdx, strategy.spells.length - 1);
    strategy.spells[idx].target = pt;
    $('spells').value = JSON.stringify(strategy.spells, null, 2);
  }
  renderPlanList();
  drawStrategy();
});

board.addEventListener('pointermove', (e) => {
  if (!strategy) return;
  const pt = canvasNorm(e);
  if (cropStart) {
    cropCurrent = pt;
    drawStrategy();
    return;
  }
  if (draggingMarker && isValidBattlefield(pt)) {
    if (draggingMarker.kind === 'troop') strategy.troop_points[draggingMarker.idx] = pt;
    else if (draggingMarker.kind === 'hero') strategy.hero_point = pt;
    else if (draggingMarker.kind === 'siege') strategy.siege_point = pt;
    else if (draggingMarker.kind === 'spell') {
      strategy.spells[draggingMarker.idx].target = pt;
      $('spells').value = JSON.stringify(strategy.spells, null, 2);
    }
    renderPlanList();
    drawStrategy();
  }
});

board.addEventListener('pointerup', async (e) => {
  if (draggingMarker) {
    draggingMarker = null;
    return;
  }
  if (!cropStart || !cropCurrent) return;
  const a = cropStart;
  const b = canvasNorm(e);
  cropStart = null;
  cropCurrent = null;
  drawStrategy();

  const box = [a[0] * 1920, a[1] * 1080, b[0] * 1920, b[1] * 1080];
  const w = Math.abs(box[2] - box[0]);
  const h = Math.abs(box[3] - box[1]);
  const minY = Math.min(box[1], box[3]);
  if (w < 12 || w > 120 || h < 12 || h > 145 || minY < 910) {
    msg('Crop must be 12–120px wide, 12–145px high inside the bottom battle toolbar');
    return;
  }

  if (strategyMode === 'crop-hero') {
    const heroes = data.heroes || ['Barbarian King', 'Archer Queen', 'Grand Warden', 'Royal Champion', 'Minion Prince', 'Dragon Duke'];
    const hero = await openModal({
      title: 'Register Hero Face Reference',
      message: 'Select which hero this cropped face belongs to:',
      bodyHtml: `<label>Hero<select id="modalHero">${heroes.map((h) => `<option>${esc(h)}</option>`).join('')}</select></label>`,
      confirmText: 'Save hero reference',
      onConfirm: (body) => body.querySelector('#modalHero').value,
    });
    if (!hero) return;
    const res = await post('/api/crop-ref', { serial: strategySerial, kind: 'hero', hero, box }, 'Hero reference registered');
    if (res && res.profile) {
      const prevOrder = strategy ? strategy.hero_order : null;
      const prevDelay = strategy ? strategy.hero_deploy_delay : null;
      const prevTroops = strategy ? strategy.troop_points : null;
      const prevHeroPt = strategy ? strategy.hero_point : null;
      const prevSiegePt = strategy ? strategy.siege_point : null;
      strategy = JSON.parse(JSON.stringify(res.profile));
      if (Array.isArray(prevOrder) && prevOrder.length) strategy.hero_order = prevOrder;
      if (Number.isFinite(Number(prevDelay))) strategy.hero_deploy_delay = Number(prevDelay);
      if (Array.isArray(prevTroops) && prevTroops.length) strategy.troop_points = prevTroops;
      if (Array.isArray(prevHeroPt) && prevHeroPt.length === 2) strategy.hero_point = prevHeroPt;
      if (Array.isArray(prevSiegePt) && prevSiegePt.length === 2) strategy.siege_point = prevSiegePt;
      renderPlanList();
      drawStrategy();
    }
  } else if (strategyMode === 'crop-spell') {
    const spec = await openModal({
      title: 'Register Spell Icon Reference',
      message: 'Configure this spell rule (you can drag its P marker on the battlefield afterward):',
      bodyHtml: `
        <div class="stack">
          <label>Spell name<input id="mSpellName" placeholder="e.g. Lightning"></label>
          <label>Casts per battle (1–20)<input id="mSpellCasts" type="number" min="1" max="20" value="1"></label>
          <label>Delay before each cast (0–20s)<input id="mSpellDelay" type="number" min="0" max="20" step="0.5" value="0"></label>
        </div>
      `,
      confirmText: 'Save spell rule',
      onConfirm: (body) => {
        const name = body.querySelector('#mSpellName').value.trim();
        if (!name) {
          msg('Enter a spell name');
          return false;
        }
        return {
          name,
          casts: Number(body.querySelector('#mSpellCasts').value),
          delay: Number(body.querySelector('#mSpellDelay').value),
        };
      },
    });
    if (!spec) return;
    const res = await post(
      '/api/crop-ref',
      {
        serial: strategySerial,
        kind: 'spell',
        name: spec.name,
        casts: spec.casts,
        delay: spec.delay,
        target: data.default_point || [0.1161, 0.4833],
        box,
      },
      'Spell registered — drag its P marker to position target'
    );
    if (res && res.profile) {
      const prevOrder = strategy ? strategy.hero_order : null;
      const prevDelay = strategy ? strategy.hero_deploy_delay : null;
      const prevTroops = strategy ? strategy.troop_points : null;
      const prevHeroPt = strategy ? strategy.hero_point : null;
      const prevSiegePt = strategy ? strategy.siege_point : null;
      strategy = JSON.parse(JSON.stringify(res.profile));
      if (Array.isArray(prevOrder) && prevOrder.length) strategy.hero_order = prevOrder;
      if (Number.isFinite(Number(prevDelay))) strategy.hero_deploy_delay = Number(prevDelay);
      if (Array.isArray(prevTroops) && prevTroops.length) strategy.troop_points = prevTroops;
      if (Array.isArray(prevHeroPt) && prevHeroPt.length === 2) strategy.hero_point = prevHeroPt;
      if (Array.isArray(prevSiegePt) && prevSiegePt.length === 2) strategy.siege_point = prevSiegePt;
      selectedSpellIdx = strategy.spells.length - 1;
      $('spells').value = JSON.stringify(strategy.spells, null, 2);
      setStrategyMode('spell');
      renderPlanList();
      drawStrategy();
    }
  }
});

function setStrategyMode(newMode) {
  strategyMode = newMode;
  document.querySelectorAll('[data-mode]').forEach((btn) => {
    btn.classList.toggle('active-mode', btn.dataset.mode === newMode);
  });
  drawStrategy();
}

$('bgSchematic').addEventListener('click', () => {
  bgMode = 'schematic';
  drawStrategy();
});

$('bgCapture').addEventListener('click', async () => {
  const serial = $('strategySelect').value;
  msg('Capturing 1920x1080 screenshot from ' + serial + '...');
  const res = await post('/api/capture', { serial }, 'Live emulator screenshot loaded');
  if (res) loadCaptureBackground(serial);
});

$('bgUpload').addEventListener('change', (e) => {
  const file = e.target.files?.[0];
  e.target.value = '';
  if (!file) return;
  const reader = new FileReader();
  reader.onload = async () => {
    const serial = $('strategySelect').value;
    const res = await post('/api/upload-capture', { serial, image: reader.result }, 'Screenshot loaded');
    if (res) loadCaptureBackground(serial);
  };
  reader.readAsDataURL(file);
});

$('clearPoints').addEventListener('click', async () => {
  if (!strategy) return;
  const ok = await openModal({
    title: 'Reset troop points',
    message: 'Reset troop deployment points back to the default coordinate?',
    confirmText: 'Reset points',
  });
  if (!ok) return;
  strategy.troop_points = [data.default_point ? [...data.default_point] : [0.1161, 0.4833]];
  renderPlanList();
  drawStrategy();
});

$('applySpellJson').addEventListener('click', () => {
  if (!strategy) return;
  try {
    const parsed = JSON.parse($('spells').value);
    if (!Array.isArray(parsed)) throw new Error('Spells must be a JSON array');
    strategy.spells = parsed;
    selectedSpellIdx = Math.min(selectedSpellIdx, Math.max(0, parsed.length - 1));
    renderPlanList();
    drawStrategy();
    msg('Spell JSON applied (click Save strategy to persist)');
  } catch (e) {
    msg('Invalid spell JSON: ' + e.message);
  }
});

$('saveStrategy').addEventListener('click', async () => {
  if (!strategy) return;
  try {
    const spells = JSON.parse($('spells').value);
    const res = await post(
      '/api/profile',
      {
        serial: $('strategySelect').value,
        profile: {
          troop_points: strategy.troop_points,
          hero_point: strategy.hero_point,
          siege_point: strategy.siege_point,
          hero_order: strategy.hero_order,
          hero_deploy_delay: Number(strategy.hero_deploy_delay ?? 0.65),
          spells,
        },
      },
      'Deployment strategy saved'
    );
    if (res) {
      await refresh();
      loadStrategy(true);
    }
  } catch (e) {
    msg('Invalid spell JSON: ' + e.message);
  }
});

// Analytics Tab + Hourly Loot Bar Chart
function analyticsPairs(s) {
  return [
    ['Gold looted', num(lootTotal(s, 'gold')), 'gold'],
    ['Elixir looted', num(lootTotal(s, 'elixir')), 'elixir'],
    ['Dark elixir looted', num(lootTotal(s, 'dark_elixir')), ''],
    ['Gold spent on walls', num(s?.wall_gold), 'gold'],
    ['Elixir spent on walls', num(s?.wall_elixir), 'elixir'],
    ['Walls upgraded', num(s?.walls), ''],
    ['Worker runtime', duration(s?.runtime_seconds), ''],
    ['Measured combat time', duration(s?.combat_seconds), ''],
    ['Gold + Elixir / combat h', compact(combatRate(s)), 'green'],
    ['Gold + Elixir / worker h', compact(workerRate(s)), ''],
    ['Gold / combat h', compact(combatRate(s, 'gold')), 'gold'],
    ['Elixir / combat h', compact(combatRate(s, 'elixir')), 'elixir'],
    ['Dark elixir / combat h', compact(combatRate(s, 'dark_elixir')), ''],
    ['Completed attacks', num(s ? s.results_read + s.results_missing : null), ''],
    ['Results counted', num(s?.results_read), ''],
    ['Results missed', num(s?.results_missing), ''],
    ['Timed results', num(s?.timed_results), ''],
    ['Timed results missed', num(s?.timed_missing), ''],
    ['Bonuses unverified', num(s?.bonus_missing), ''],
    ['Recovery events', num(s?.recovery_events), ''],
  ];
}

function renderAnalytics() {
  if (!data) return;
  const info = data.period_info;
  $('periodNotice').textContent = info
    ? `Reset ${info.number} · ${fmtTimestamp(info.start)} → ${fmtTimestamp(info.end)}`
    : `${data.scope} · Loot includes verified battle result + verified league bonus.`;

  const cards = [
    ...data.accounts.map((a) => ({
      title: info ? a.archived_name : a.name,
      sub: a.serial,
      stats: a.stats,
      error: a.error,
    })),
    { title: 'Both accounts combined', sub: data.scope, stats: data.total, error: null },
  ];

  $('stats').innerHTML = cards
    .map(
      (c) => `<article class="account">
        <h2>${esc(c.title)}</h2>
        <small>${esc(c.sub)}</small>
        ${c.error ? `<div class="alert-box danger">${esc(c.error)}</div>` : ''}
        ${renderMetricGrid(analyticsPairs(c.stats))}
      </article>`
    )
    .join('');
}

async function refreshChart(force = false) {
  const now = Date.now();
  if (!force && chartCache && now - lastChartFetch < 4000) {
    drawLootChart(chartCache);
    return;
  }
  try {
    const scope = $('scope').value || 'Current reset period';
    chartCache = await api('/api/chart?scope=' + encodeURIComponent(scope));
    lastChartFetch = now;
    drawLootChart(chartCache);
  } catch (_) {}
}

function drawLootChart(payload) {
  const canvas = $('lootChart');
  const ctx = canvas.getContext('2d');
  const dpr = Math.min(2, window.devicePixelRatio || 1);
  const cssW = canvas.clientWidth || 800;
  const cssH = canvas.clientHeight || 210;
  canvas.width = Math.round(cssW * dpr);
  canvas.height = Math.round(cssH * dpr);
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

  ctx.clearRect(0, 0, cssW, cssH);
  const bins = payload?.bins || [];
  if (!bins.length) {
    ctx.fillStyle = '#a699ba';
    ctx.font = '14px system-ui';
    ctx.textAlign = 'center';
    ctx.fillText('No verified battle events recorded in this period yet.', cssW / 2, cssH / 2);
    return;
  }

  const maxVal = Math.max(1, ...bins.flatMap((b) => [b.gold, b.elixir]));
  const padL = 56;
  const padR = 14;
  const padT = 18;
  const padB = 28;
  const plotW = cssW - padL - padR;
  const plotH = cssH - padT - padB;

  // Grid lines
  ctx.strokeStyle = 'rgba(167, 139, 250, 0.14)';
  ctx.lineWidth = 1;
  ctx.fillStyle = '#a699ba';
  ctx.font = '11px system-ui';
  ctx.textAlign = 'right';
  for (let i = 0; i <= 3; i++) {
    const y = padT + (plotH * i) / 3;
    ctx.beginPath();
    ctx.moveTo(padL, y);
    ctx.lineTo(cssW - padR, y);
    ctx.stroke();
    const labelVal = maxVal * (1 - i / 3);
    ctx.fillText(compact(labelVal), padL - 8, y + 4);
  }

  const slotW = plotW / bins.length;
  const barW = Math.max(4, Math.min(22, slotW * 0.34));
  ctx.textAlign = 'center';

  bins.forEach((b, i) => {
    const cx = padL + i * slotW + slotW / 2;
    const gH = (b.gold / maxVal) * plotH;
    const eH = (b.elixir / maxVal) * plotH;

    ctx.fillStyle = '#facc15';
    ctx.fillRect(cx - barW - 1, padT + plotH - gH, barW, gH);

    ctx.fillStyle = '#e879f9';
    ctx.fillRect(cx + 1, padT + plotH - eH, barW, eH);

    if (bins.length <= 12 || i % 2 === 0) {
      ctx.fillStyle = '#a699ba';
      ctx.fillText(b.label, cx, cssH - 8);
    }
  });
}

// Reset Period handler (used by BOTH Overview and Analytics Reset buttons!)
async function triggerResetPeriod() {
  const ok = await openModal({
    title: 'Reset statistics period',
    message:
      'Archive the current period for both accounts as the next numbered Reset? Overview counters will restart from zero while lifetime totals, settings, and running workers remain untouched.',
    confirmText: 'Archive & Reset',
  });
  if (!ok) return;
  const res = await post('/api/reset', {}, '');
  if (res && res.archived) {
    msg(`Reset ${res.archived.number} archived · new counting period started`);
    if (page === 'analytics') await refreshChart(true);
  }
}

$('overviewReset').addEventListener('click', triggerResetPeriod);
$('reset').addEventListener('click', triggerResetPeriod);

// Logs Tab
let lastRenderedLogText = '';
let logFollowPausedByScroll = false;
let logPendingNewCount = 0;

function isSelectionInside(node) {
  const sel = window.getSelection && window.getSelection();
  if (!sel || sel.isCollapsed || !sel.toString().trim()) return false;
  return node.contains(sel.anchorNode) || node.contains(sel.focusNode);
}

async function copyTextReliable(text) {
  if (!text) return false;
  if (navigator.clipboard && navigator.clipboard.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch (_) {}
  }
  try {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.top = '-9999px';
    ta.style.left = '-9999px';
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    const ok = document.execCommand('copy');
    document.body.removeChild(ta);
    return !!ok;
  } catch (_) {
    return false;
  }
}

function updateLogJumpButtons() {
  const el = $('logText');
  const floatBtn = $('jumpLatestFloatBtn');
  if (!el || !floatBtn) return;
  const distFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
  const away = distFromBottom > 36;
  floatBtn.hidden = !away;
  floatBtn.textContent = logPendingNewCount > 0 ? `↓ Latest (+${logPendingNewCount})` : '↓ Latest';
}

function jumpLogsToBottom() {
  const el = $('logText');
  logFollowPausedByScroll = false;
  logPendingNewCount = 0;
  $('logAutoScroll').checked = true;
  if (lastRenderedLogText && el.textContent !== lastRenderedLogText) {
    el.textContent = lastRenderedLogText;
  }
  el.scrollTop = el.scrollHeight;
  updateLogJumpButtons();
}

function renderLogs(force = false) {
  const filter = ($('logFilter').value || '').trim().toLowerCase();
  const visible = filter
    ? lastLogLines.filter((line) => line.toLowerCase().includes(filter))
    : lastLogLines;
  const nextText = visible.join('\n') || 'No log lines yet.';
  const el = $('logText');
  if (!force && nextText === lastRenderedLogText && el.textContent === nextText) {
    updateLogJumpButtons();
    return;
  }
  // Never wipe active text selection while user is highlighting messages to copy!
  if (!force && isSelectionInside(el)) {
    lastRenderedLogText = nextText;
    logPendingNewCount += 1;
    updateLogJumpButtons();
    return;
  }
  const prevTop = el.scrollTop;
  const wasAtBottom = (el.scrollHeight - el.scrollTop - el.clientHeight) <= 36;
  const shouldFollow = $('logAutoScroll').checked && !logFollowPausedByScroll && (wasAtBottom || !lastRenderedLogText);

  el.textContent = nextText;
  lastRenderedLogText = nextText;
  if (shouldFollow) {
    logPendingNewCount = 0;
    el.scrollTop = el.scrollHeight;
  } else {
    el.scrollTop = prevTop;
    if (!force) logPendingNewCount += 1;
  }
  updateLogJumpButtons();
}

$('logText').addEventListener('scroll', () => {
  const el = $('logText');
  const nearBottom = (el.scrollHeight - el.scrollTop - el.clientHeight) <= 36;
  if (!nearBottom) {
    logFollowPausedByScroll = true;
    if ($('logAutoScroll').checked) $('logAutoScroll').checked = false;
  } else {
    logFollowPausedByScroll = false;
    logPendingNewCount = 0;
    if (!$('logAutoScroll').checked) $('logAutoScroll').checked = true;
  }
  updateLogJumpButtons();
});

$('logAutoScroll').addEventListener('change', () => {
  if ($('logAutoScroll').checked) {
    jumpLogsToBottom();
  } else {
    logFollowPausedByScroll = true;
    updateLogJumpButtons();
  }
});

$('jumpLatestLogsBtn').addEventListener('click', jumpLogsToBottom);
$('jumpLatestFloatBtn').addEventListener('click', jumpLogsToBottom);
$('logFilter').addEventListener('input', () => renderLogs(true));

$('copySelectedLogsBtn').addEventListener('click', async () => {
  const el = $('logText');
  const sel = window.getSelection && window.getSelection();
  const chosen = sel && !sel.isCollapsed && isSelectionInside(el) ? sel.toString() : '';
  if (!chosen) {
    msg('Highlight log lines first, or click "Copy all logs"');
    return;
  }
  const ok = await copyTextReliable(chosen);
  msg(ok ? 'Selected log lines copied' : 'Clipboard copy unavailable');
});

$('copyLogsBtn').addEventListener('click', async () => {
  const el = $('logText');
  const sel = window.getSelection && window.getSelection();
  const chosen = sel && !sel.isCollapsed && isSelectionInside(el) ? sel.toString() : '';
  const text = chosen || el.textContent;
  const ok = await copyTextReliable(text);
  msg(ok ? (chosen ? 'Selected log lines copied' : 'All visible logs copied') : 'Clipboard copy unavailable');
});
$('openLogsFolder').addEventListener('click', () => post('/api/open-folder', { kind: 'logs' }, 'Opened logs folder on PC'));
$('openCapturesFolder').addEventListener('click', () => {
  const sel = $('logSelect').value;
  const targetSerial = sel === '__host__' ? (data?.accounts?.[0]?.serial || '') : sel;
  if (!targetSerial) return;
  post('/api/open-folder', { kind: 'captures', serial: targetSerial }, 'Opened captures folder on PC');
});

async function loadStreamDiagnostics() {
  const [identity, health, paired] = await Promise.all([
    api('/api/identity'), api('/api/screen-diagnostics'), api('/api/devices')
  ]);
  $('hostIdentity').textContent = `Build ${identity.build} · PID ${identity.pid} · Engine: ${identity.engine_root} · Host: ${identity.host_path}`;
  $('streamHealth').innerHTML = health.screens.map(screen => {
    const st = screen.stream || {};
    const age = st.frame_age == null ? 'No captured frame yet' : `Last capture ${st.frame_age.toFixed(1)}s ago`;
    return `<div class="panel"><strong>${esc(screen.label)}</strong><p>${esc(age)} · ${esc(st.codec || 'No active stream')} · ${esc(st.backend || '')}</p>
      <p>${esc(screen.adb_state ? 'ADB: ' + screen.adb_state : '')} ${esc(st.error || '')}</p><small>${esc(screen.recovery)}</small></div>`;
  }).join('');
  const discovery = health.discovery;
  const online = discovery.devices.filter(d => d.state === 'device' && /^emulator-\d+$/.test(d.serial));
  $('deviceDiscovery').innerHTML = discovery.accounts.map(account => `<div class="toolbar">
    <span>${esc(account.name)} (${esc(account.serial)}) → ${esc(account.device)}</span>
    <select data-map-account="${esc(account.serial)}">${online.map(d => `<option value="${esc(d.serial)}" ${d.serial === account.device ? 'selected' : ''}>${esc(d.serial)}</option>`).join('')}</select>
    <button type="button" data-save-device="${esc(account.serial)}" ${online.length ? '' : 'disabled'}>Assign device</button></div>`).join('') +
    `<p>${esc(discovery.error || (online.length ? online.length + ' online emulator(s)' : 'No online emulators. Start LDPlayer and enable ADB.'))}</p>`;
  if ($('pendingRequests')) {
    const reqs = paired.requests || [];
    $('pendingRequests').innerHTML = reqs.length ? reqs.map(r => `
      <div class="panel" style="border-color:var(--accent);padding:10px;">
        <strong>🔔 Access Request: ${esc(r.name)}</strong>
        <div class="toolbar" style="margin-top:6px;flex-wrap:wrap;gap:6px;">
          <select data-req-mins="${esc(r.id)}">
            <option value="1">1 min</option>
            <option value="3">3 min</option>
            <option value="10">10 min</option>
            <option value="30">30 min</option>
            <option value="60" selected>1 hr</option>
            <option value="360">6 hr</option>
            <option value="1440">24 hr</option>
            <option value="0">Unlimited</option>
            <option value="custom">Custom...</option>
          </select>
          <span data-req-custom-wrap="${esc(r.id)}" style="display:none;align-items:center;gap:4px;">
            <input type="number" min="1" step="1" value="15" style="width:68px;" data-req-custom-val="${esc(r.id)}">
            <select data-req-custom-unit="${esc(r.id)}" style="width:auto;">
              <option value="1" selected>min</option>
              <option value="60">hr</option>
              <option value="1440">days</option>
            </select>
          </span>
          <label class="checkbox-inline"><input type="checkbox" data-req-pc="${esc(r.id)}">PC</label>
          <label class="checkbox-inline"><input type="checkbox" data-req-bot="${esc(r.id)}">CoC</label>
          <label class="checkbox-inline"><input type="checkbox" data-req-files="${esc(r.id)}">Files</label>
        </div>
        <div class="actions" style="margin-top:6px;">
          <button type="button" class="small-btn" data-approve-req="${esc(r.id)}">Approve</button>
          <button type="button" class="secondary small-btn" data-deny-req="${esc(r.id)}">Deny</button>
          <button type="button" class="danger-outline small-btn" data-block-req="${esc(r.id)}">Block</button>
        </div>
      </div>`).join('') : '';
  }
  if ($('blockedDevices')) {
    const bl = paired.blocked || [];
    $('blockedDevices').innerHTML = bl.length
      ? `<strong style="font-size:12px;color:var(--muted);">BLOCKED DEVICES</strong>` + bl.map(b => `
        <div class="panel" style="padding:8px 10px;border-color:#7f1d1d;">
          <div class="toolbar">
            <span><strong>${esc(b.name || 'Blocked Device')}</strong> · Blocked</span>
            <button type="button" class="secondary small-btn" data-unblock-dev="${esc(b.id)}">Unblock</button>
          </div>
        </div>`).join('')
      : '';
  }
  $('pairedDevices').innerHTML = paired.devices.map(device => {
    const p = device.perms || {};
    const isAdmin = device.role === 'control' || p.admin;
    const badge = isAdmin ? 'MAIN ADMIN' : (device.role === 'guest' ? 'GUEST' : 'VIEW ONLY');
    const remSec = Math.max(0, Math.round((device.expires || 0) - Date.now() / 1000));
    const expTxt = remSec > 365 * 86400 ? 'Unlimited' : (remSec >= 3600 ? `${Math.round(remSec / 3600)}h left` : `${Math.max(1, Math.round(remSec / 60))}m left`);
    const toggles = isAdmin ? '' : `
      <div class="actions" style="margin-top:6px;">
        <button type="button" class="small-btn ${p.pc_control ? '' : 'secondary'}" data-toggle-perm="pc_control" data-dev-id="${esc(device.id)}" data-perms='${esc(JSON.stringify(p))}'>PC Control: ${p.pc_control ? 'ON' : 'OFF'}</button>
        <button type="button" class="small-btn ${p.bot_control ? '' : 'secondary'}" data-toggle-perm="bot_control" data-dev-id="${esc(device.id)}" data-perms='${esc(JSON.stringify(p))}'>CoC Bot: ${p.bot_control ? 'ON' : 'OFF'}</button>
        <button type="button" class="small-btn ${p.files ? '' : 'secondary'}" data-toggle-perm="files" data-dev-id="${esc(device.id)}" data-perms='${esc(JSON.stringify(p))}'>PC Files: ${p.files ? 'ON' : 'OFF'}</button>
      </div>`;
    return `<div class="panel" style="padding:10px;"><div class="toolbar"><span><strong>${esc(device.name)}</strong> · ${badge} · ${expTxt}</span>
      <button class="danger-outline small-btn" type="button" data-revoke-device="${esc(device.id)}">Log Out</button></div>${toggles}</div>`;
  }).join('') || '<p>No individually paired devices yet.</p>';
}
let latestGuestInvite = null;
let accessReqTimer = null;
function getClientDeviceId() {
  let id = localStorage.getItem('fb_device_id');
  if (!id) {
    id = 'dev-' + Math.random().toString(36).slice(2) + Date.now().toString(36);
    localStorage.setItem('fb_device_id', id);
  }
  return id;
}
if ($('reqAccessBtn')) {
  $('reqAccessBtn').addEventListener('click', async () => {
    const name = ($('reqAccessName')?.value || 'Guest Phone').trim() || 'Guest Phone';
    const stEl = $('reqAccessStatus');
    if (stEl) stEl.textContent = 'Sending request to PC Admin...';
    try {
      const r = await fetch('/api/access-request', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name, device_id: getClientDeviceId() }),
      });
      const data = await r.json();
      if (!r.ok) throw new Error(data.error || 'Request failed');
      if (stEl) stEl.textContent = 'Notification sent to PC Admin! Waiting for approval...';
      clearInterval(accessReqTimer);
      accessReqTimer = setInterval(async () => {
        try {
          const cr = await fetch('/api/access-request/claim', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            credentials: 'same-origin',
            body: JSON.stringify({ req_id: data.req_id, claim_secret: data.claim_secret }),
          });
          const cd = await cr.json();
          if (cd.status === 'approved') {
            clearInterval(accessReqTimer);
            if (stEl) stEl.textContent = 'Approved! Logging in...';
            if (window.FarmBotNative && typeof window.FarmBotNative.onPaired === 'function') window.FarmBotNative.onPaired();
            window.location.reload();
          } else if (cd.status === 'denied' || cd.status === 'blocked' || cd.status === 'expired') {
            clearInterval(accessReqTimer);
            if (stEl) {
              stEl.textContent = cd.status === 'blocked'
                ? 'Blocked by PC Admin.'
                : (cd.status === 'denied' ? 'Request denied by PC Admin.' : 'Request expired.');
            }
          }
        } catch (_) {}
      }, 2000);
    } catch (e) {
      if (stEl) stEl.textContent = e.message;
    }
  });
}
if ($('pendingRequests')) {
  $('pendingRequests').addEventListener('change', ev => {
    const sel = ev.target.closest('[data-req-mins]');
    if (!sel) return;
    const wrap = document.querySelector(`[data-req-custom-wrap="${sel.dataset.reqMins}"]`);
    if (wrap) wrap.style.display = sel.value === 'custom' ? 'inline-flex' : 'none';
  });
  $('pendingRequests').addEventListener('click', async ev => {
    const appBtn = ev.target.closest('[data-approve-req]');
    if (appBtn) {
      const id = appBtn.dataset.approveReq;
      const selVal = document.querySelector(`[data-req-mins="${id}"]`)?.value ?? '60';
      let mins;
      if (selVal === 'custom') {
        const qty = Math.max(1, Number(document.querySelector(`[data-req-custom-val="${id}"]`)?.value || 15));
        const mult = Math.max(1, Number(document.querySelector(`[data-req-custom-unit="${id}"]`)?.value || 1));
        mins = Math.round(qty * mult);
      } else {
        mins = Number(selVal);
      }
      const perms = {
        pc_control: !!document.querySelector(`[data-req-pc="${id}"]`)?.checked,
        bot_control: !!document.querySelector(`[data-req-bot="${id}"]`)?.checked,
        files: !!document.querySelector(`[data-req-files="${id}"]`)?.checked,
        gaming_buddy: !!document.querySelector(`[data-req-gaming="${id}"]`)?.checked,
      };
      await post('/api/access-requests/approve', { id, session_minutes: mins, perms }, 'Access approved!');
      loadStreamDiagnostics().catch(e => msg(e.message));
      return;
    }
    const denyBtn = ev.target.closest('[data-deny-req]');
    if (denyBtn) {
      await post('/api/access-requests/deny', { id: denyBtn.dataset.denyReq }, 'Access request denied');
      loadStreamDiagnostics().catch(e => msg(e.message));
      return;
    }
    const blkBtn = ev.target.closest('[data-block-req]');
    if (blkBtn) {
      await post('/api/access-requests/block', { id: blkBtn.dataset.blockReq }, 'Device blocked by Admin');
      loadStreamDiagnostics().catch(e => msg(e.message));
    }
  });
}
if ($('blockedDevices')) {
  $('blockedDevices').addEventListener('click', async ev => {
    const ub = ev.target.closest('[data-unblock-dev]');
    if (!ub) return;
    await post('/api/devices/unblock', { id: ub.dataset.unblockDev }, 'Device unblocked');
    loadStreamDiagnostics().catch(e => msg(e.message));
  });
}
if ($('guestMinutes')) {
  $('guestMinutes').addEventListener('change', () => {
    const wrap = $('guestCustomWrap');
    if (wrap) wrap.style.display = $('guestMinutes').value === 'custom' ? 'inline-flex' : 'none';
  });
}
$('refreshStreamHealth').addEventListener('click', () => loadStreamDiagnostics().catch(e => msg(e.message)));
$('retryStreams').addEventListener('click', async () => {
  await post('/api/stream/retry', {}, 'Capture reset; viewers will reconnect');
  loadStreamDiagnostics().catch(e => msg(e.message));
});
if ($('cleanupStaleBtn')) {
  $('cleanupStaleBtn').addEventListener('click', async () => {
    const res = await post('/api/system/cleanup', {}, 'Cleaned stale processes');
    if (res) {
      msg(`Cleaned: ${res.killed_cloudflared || 0} stale Cloudflare, ${res.killed_ffmpeg || 0} stale ffmpeg, ${res.closed_streams || 0} bg streams`);
    }
    loadDiagnostics().catch(() => {});
  });
}
$('createViewInvite').addEventListener('click', async () => {
  const gSel = $('guestMinutes')?.value ?? '60';
  let gMins;
  if (gSel === 'custom') {
    const qty = Math.max(1, Number($('guestCustomVal')?.value || 15));
    const mult = Math.max(1, Number($('guestCustomUnit')?.value || 1));
    gMins = Math.round(qty * mult);
  } else {
    gMins = Number(gSel);
  }
  const payload = {
    label: ($('guestLabel')?.value || 'Guest').trim() || 'Guest',
    session_minutes: gMins,
    perms: {
      pc_control: !!$('guestPermPc')?.checked,
      bot_control: !!$('guestPermBot')?.checked,
      files: !!$('guestPermFiles')?.checked,
      gaming_buddy: !!$('guestPermGaming')?.checked,
    },
  };
  const result = await post('/api/devices/invite', payload, 'One-use guest invite created (valid 15 min to pair)');
  if (!result) return;
  latestGuestInvite = result;
  const p = result.perms || {};
  const allowed = [
    p.gaming_buddy && !p.pc_control && !p.bot_control && !p.files ? '🎮 Gaming Buddy (Screen + Controller)' : 'View',
    p.pc_control && 'PC Control',
    p.bot_control && 'CoC Bot',
    p.files && 'PC Files',
  ].filter(Boolean).join(' + ');
  if ($('guestInviteTitle')) $('guestInviteTitle').textContent = `${result.label} (${allowed})`;
  $('viewInvite').innerHTML = result.web_link
    ? `WhatsApp / Browser link:<br><a href="${esc(result.web_link)}" target="_blank" rel="noopener">${esc(result.web_link)}</a>`
    : ('1-use invite key: ' + esc(result.token));
  if ($('guestInviteQr')) $('guestInviteQr').innerHTML = result.qr_svg || '';
  if ($('guestInviteBox')) $('guestInviteBox').hidden = false;
});
if ($('copyGuestLinkBtn')) {
  $('copyGuestLinkBtn').addEventListener('click', () => {
    if (!latestGuestInvite) return;
    const text = latestGuestInvite.web_link || latestGuestInvite.magic_link || latestGuestInvite.token;
    navigator.clipboard?.writeText(text).then(() => msg('Copied clickable WhatsApp / Browser invite link!'));
  });
}
if ($('copyGuestKeyBtn')) {
  $('copyGuestKeyBtn').addEventListener('click', () => {
    if (!latestGuestInvite) return;
    navigator.clipboard?.writeText(latestGuestInvite.token).then(() => msg('Copied 1-use guest invite key!'));
  });
}
$('deviceDiscovery').addEventListener('click', async ev => {
  const button = ev.target.closest('[data-save-device]');
  if (!button) return;
  const select = button.parentElement.querySelector('select');
  await post('/api/discovery/map', { account: button.dataset.saveDevice, device: select.value }, 'Device assignment saved');
  loadStreamDiagnostics().catch(e => msg(e.message));
});
$('pairedDevices').addEventListener('click', async ev => {
  const permBtn = ev.target.closest('[data-toggle-perm]');
  if (permBtn) {
    const key = permBtn.dataset.togglePerm;
    let cur = {};
    try { cur = JSON.parse(permBtn.dataset.perms || '{}'); } catch (_) {}
    cur[key] = !cur[key];
    await post('/api/devices/permissions', { id: permBtn.dataset.devId, perms: cur }, `Updated ${key} permission live`);
    loadStreamDiagnostics().catch(e => msg(e.message));
    return;
  }
  const button = ev.target.closest('[data-revoke-device]');
  if (!button) return;
  await post('/api/devices/revoke', { id: button.dataset.revokeDevice }, 'Device revoked');
  loadStreamDiagnostics().catch(e => msg(e.message));
});

// Diagnostics Tab
async function loadDiagnostics(forceProbe = false) {
  loadStreamDiagnostics().catch(e => { $('streamHealth').textContent = e.message; });
  try {
    const d = await api('/api/diagnostics' + (forceProbe ? '?refresh=1' : ''));
    $('pythonPath').value = d.python.path || '';
    const pkgHtml = Object.entries(d.python.packages || {})
      .map(([k, ok]) => `<span class="pkg-badge ${ok ? 'ok' : 'bad'}">${esc(k)}: ${ok ? 'OK' : 'Missing'}</span>`)
      .join('');
    const verBadge = d.python.version
      ? `<span class="pkg-badge ${d.python.ok ? 'ok' : 'bad'}">Python ${esc(d.python.version)}</span>`
      : `<span class="pkg-badge bad">${esc(d.python.error || 'Unavailable')}</span>`;
    $('pythonBadges').innerHTML = verBadge + pkgHtml;

    $('toggleRemoteBtn').textContent = d.remote_desktop ? 'Disable remote desktop' : 'Enable remote desktop';
    if ($('toggleAutostartBtn')) {
      $('toggleAutostartBtn').textContent = d.windows_autostart ? 'Windows auto-start: ON' : 'Windows auto-start: OFF';
      $('toggleAutostartBtn').dataset.enabled = d.windows_autostart ? '1' : '0';
    }
    if ($('toggleWatchdogBtn')) {
      $('toggleWatchdogBtn').textContent = d.watchdog_enabled ? 'LDPlayer watchdog: ON' : 'LDPlayer watchdog: OFF';
      $('toggleWatchdogBtn').dataset.enabled = d.watchdog_enabled ? '1' : '0';
    }
    const cf = d.cloudflare || {};
    if ($('toggleCfTunnelBtn')) {
      $('toggleCfTunnelBtn').textContent = cf.running
        ? 'Stop Cloudflare Tunnel'
        : 'Start Cloudflare Tunnel';
      $('toggleCfTunnelBtn').dataset.running = cf.running ? '1' : '0';
      $('toggleCfTunnelBtn').className = cf.running ? 'danger-outline' : '';
    }
    if ($('cfStatusLine')) {
      $('cfStatusLine').textContent = cf.checking_route ? 'Waiting for the public address to reach this PC.' : cf.running
        ? `Cloudflare Tunnel ACTIVE (${cf.mode}): ${cf.url || 'connected'} · Live in Global PC Sidebar & QR`
        : (cf.available ? 'Cloudflare Tunnel ready.' : 'cloudflared.exe not found in FarmBot5/bin/');
    }
    if ($('cfHostname') && cf.hostname && !$('cfHostname').value) {
      $('cfHostname').value = cf.hostname;
    }
    if ($('cfSyncUrl') && cf.sync_url && document.activeElement !== $('cfSyncUrl')) {
      $('cfSyncUrl').value = cf.sync_url;
    }
    if ($('cfSyncSecret') && cf.sync_secret && document.activeElement !== $('cfSyncSecret')) {
      $('cfSyncSecret').value = cf.sync_secret;
    }
    $('remoteStatusLine').textContent =
      `Remote desktop: ${d.remote_desktop ? 'ENABLED' : 'Disabled'} · Engine root: ${d.root}`;
    if ($('webhookUrl')) $('webhookUrl').value = d.webhook_url || '';

    const sh = d.system_health || {};
    const rows = [
      ['PC RAM usage', sh.ram_total_gb ? `${sh.ram_used_gb} / ${sh.ram_total_gb} GB (${sh.ram_percent}%)` : 'N/A', (sh.ram_percent || 0) < 90],
      ['LDPlayer RAM', sh.ldplayer_procs ? `${sh.ldplayer_mb} MB (${sh.ldplayer_procs} proc)` : 'Not running', (sh.ldplayer_mb || 0) < 6000],
      ['Worker Python', d.python.ok ? 'Verified' : (d.python.error || 'Missing packages'), d.python.ok],
      ['ADB binary', d.adb.found ? d.adb.path : 'Missing', d.adb.found],
      ['Tesseract OCR', d.tesseract.found ? d.tesseract.path : 'Missing', d.tesseract.found],
      ['LDPlayer CLI', d.ldconsole?.found ? d.ldconsole.path : 'Not detected', !!d.ldconsole?.found],
      ['Cloudflare Tunnel', cf.running ? (cf.url || 'Running') : (cf.available ? 'Ready (Click Start above)' : 'Missing'), cf.running || cf.available],
      ...d.profiles.map((p) => [`Profile (${p.serial})`, p.valid ? 'Valid' : p.error, p.valid]),
      ...d.assets.map((a) => [`Asset: ${a.name}`, a.found ? 'Found' : 'Missing', a.found]),
    ];

    $('diagChecklist').innerHTML = rows
      .map(
        ([k, v, ok]) => `<div class="diag-item">
          <span>${esc(k)}</span>
          <span class="pkg-badge ${ok ? 'ok' : 'bad'}">${esc(v)}</span>
        </div>`
      )
      .join('');

    // Load 1-Scan Admin QR code when viewing Diagnostics locally on PC (Cloudflare or LAN Direct App fallback)
    try {
      const pi = await api('/api/pair-info');
      lastMagicLink = '';
      window._lastPairInfo = pi || null;
      window._lastAdminPairToken = pi?.token || '';
      if (pi?.lan_urls?.length && $('cfStatusLine')) {
        $('cfStatusLine').textContent += ' · On trusted Wi-Fi use ' + pi.lan_urls[0];
      }
      if (pi && (pi.qr_svg || pi.app_qr_svg)) {
        lastMagicLink = pi.magic_url || '';
        // On LAN (no HTTPS Cloudflare yet), default to Direct App QR (farmbot5://) so Android Chrome never breaks http:// IP links!
        if (typeof window._pairQrAppMode !== 'boolean') {
          window._pairQrAppMode = pi.transport !== 'cloudflare';
        } else if (pi.transport === 'cloudflare' && window._pairQrAutoSwitchedToCf !== true) {
          window._pairQrAppMode = false;
          window._pairQrAutoSwitchedToCf = true;
        }
        renderPairQrCard();
        $('pairQrBox').hidden = false;
      } else {
        $('pairQrBox').hidden = true;
      }
    } catch (_) {
      $('pairQrBox').hidden = true;
    }
  } catch (e) {
    msg(e.message);
  }
}

function renderPairQrCard() {
  const pi = window._lastPairInfo;
  if (!pi) return;
  const useAppQr = Boolean(window._pairQrAppMode && pi.app_qr_svg);
  if ($('pairQrSvg')) $('pairQrSvg').innerHTML = useAppQr ? pi.app_qr_svg : (pi.qr_svg || pi.app_qr_svg || '');
  if ($('pairActiveUrlInput')) $('pairActiveUrlInput').value = pi.active_url || (pi.lan_urls?.[0] || '');
  if ($('pairAdminKeyInput')) $('pairAdminKeyInput').value = pi.token || '';
  if ($('toggleQrModeBtn')) $('toggleQrModeBtn').textContent = useAppQr ? 'Switch to Web QR' : 'Switch to Direct App QR';
  if ($('pairQrTitle')) {
    if (useAppQr) {
      $('pairQrTitle').textContent = pi.transport === 'cloudflare'
        ? '1-Scan Direct FarmBot App QR · Worldwide'
        : '1-Scan Direct FarmBot App QR · Local Wi-Fi / Hotspot';
    } else {
      $('pairQrTitle').textContent = pi.transport === 'cloudflare'
        ? '1-Scan Main Host (Admin) QR · Worldwide (Cloudflare)'
        : '1-Scan Web QR · Local Wi-Fi / Hotspot';
    }
  }
  if ($('pairQrHint')) {
    $('pairQrHint').innerHTML = useAppQr
      ? `Opens <b>FarmBot APK directly</b> (bypasses Chrome!) as full Main Host on <code>${esc(pi.active_url || '')}</code>. Or copy the PC Address + Admin Key below into FarmBot → ⋮ → Switch PC → Add PC.`
      : (pi.transport === 'cloudflare'
          ? 'Scan with your phone Camera → tap <b>Open FarmBot</b> to pair as Main Host (Admin) over any network.'
          : `Plain HTTP LAN link (<code>${esc(pi.active_url || '')}</code>). If Chrome blocks HTTP, click <b>Switch to Direct App QR</b> or copy the key below into the FarmBot app.`);
  }
}

async function copyTextReliable(text, inputEl, okMsg) {
  if (!text) return;
  try {
    await navigator.clipboard.writeText(text);
    msg(okMsg);
    return;
  } catch (_) {}
  try {
    const el = inputEl || document.createElement('textarea');
    const created = !inputEl;
    if (created) {
      el.value = text;
      el.style.position = 'fixed';
      el.style.opacity = '0';
      document.body.appendChild(el);
    }
    el.focus();
    el.select();
    const ok = document.execCommand('copy');
    if (created) el.remove();
    if (ok) { msg(okMsg); return; }
  } catch (_) {}
  msg('Select the text box above and press Ctrl+C.');
}

$('copyMagicLinkBtn').addEventListener('click', () => {
  if (!lastMagicLink) return;
  copyTextReliable(lastMagicLink, null, '1-Tap Magic Link copied! Paste it into FarmBot App → Switch PC → Add PC (or WhatsApp).');
});

$('copyAdminKeyBtn')?.addEventListener('click', () => {
  const key = window._lastAdminPairToken || '';
  if (!key) { msg('Admin pairing key is only available locally on the PC.'); return; }
  copyTextReliable(key, $('pairAdminKeyInput'), 'Main Host (Admin) Pairing Key copied!');
});

$('toggleQrModeBtn')?.addEventListener('click', () => {
  window._pairQrAppMode = !window._pairQrAppMode;
  renderPairQrCard();
});

$('refreshPairQrBtn')?.addEventListener('click', async () => {
  msg('Refreshing QR & tunnel status...');
  await loadDiagnostics();
});

$('refreshQrCardBtn')?.addEventListener('click', async () => {
  msg('Refreshing QR & tunnel status...');
  await loadDiagnostics();
});

$('refreshDiag').addEventListener('click', () => loadDiagnostics(true));
$('pythonForm').addEventListener('submit', async (e) => {
  e.preventDefault();
  const res = await post('/api/diagnostics/python', { python: $('pythonPath').value.trim() }, 'Worker Python updated');
  if (res) loadDiagnostics(false);
});
if ($('testApkAlertBtn')) {
  $('testApkAlertBtn').addEventListener('click', async () => {
    await post('/api/alerts/test', {}, 'Test notification queued for your Android APK!');
  });
}
if ($('webhookForm')) {
  $('webhookForm').addEventListener('submit', async (e) => {
    e.preventDefault();
    const res = await post('/api/webhook', { url: $('webhookUrl').value.trim() }, 'Webhook alert URL saved');
    if (res) loadDiagnostics(false);
  });
}
if ($('testWebhookBtn')) {
  $('testWebhookBtn').addEventListener('click', async () => {
    await post('/api/webhook/test', {}, 'Test alert sent to your webhook!');
  });
}
if ($('toggleAutostartBtn')) {
  $('toggleAutostartBtn').addEventListener('click', async () => {
    const next = $('toggleAutostartBtn').dataset.enabled !== '1';
    const res = await post('/api/autostart', { enabled: next }, next ? 'FarmBot 5 will start with Windows' : 'Windows auto-start disabled');
    if (res) loadDiagnostics(false);
  });
}
if ($('toggleCfTunnelBtn')) {
  $('toggleCfTunnelBtn').addEventListener('click', async () => {
    const isRunning = $('toggleCfTunnelBtn').dataset.running === '1';
    if (isRunning) {
      const res = await post('/api/tunnel/stop', {}, 'Cloudflare Tunnel stopped');
      if (res) loadDiagnostics(false);
    } else {
      msg('Starting free Cloudflare Tunnel (~3 seconds)...');
      const res = await post('/api/tunnel/start', { token: '', hostname: '' }, 'Cloudflare Tunnel live! Scan the updated QR code.');
      if (res) loadDiagnostics(false);
    }
  });
}
if ($('saveCfSyncBtn')) {
  $('saveCfSyncBtn').addEventListener('click', async () => {
    const sync_url = ($('cfSyncUrl')?.value || '').trim();
    const sync_secret = ($('cfSyncSecret')?.value || '').trim();
    const res = await post('/api/tunnel/sync', { sync_url, sync_secret }, 'Permanent auto-sync Worker saved & synced!');
    if (res) loadDiagnostics(false);
  });
}
if ($('saveCfNamedBtn')) {
  $('saveCfNamedBtn').addEventListener('click', async () => {
    const token = ($('cfToken')?.value || '').trim();
    const hostname = ($('cfHostname')?.value || '').trim();
    msg('Starting Cloudflare Tunnel...');
    const res = await post('/api/tunnel/start', { token, hostname }, 'Cloudflare Tunnel started!');
    if (res) loadDiagnostics(false);
  });
}
if ($('toggleWatchdogBtn')) {
  $('toggleWatchdogBtn').addEventListener('click', async () => {
    const next = $('toggleWatchdogBtn').dataset.enabled !== '1';
    const res = await post('/api/watchdog', { enabled: next }, next ? 'LDPlayer freeze watchdog enabled' : 'LDPlayer watchdog disabled');
    if (res) loadDiagnostics(false);
  });
}
if ($('lockPcBtn')) {
  $('lockPcBtn').addEventListener('click', async () => {
    await post('/api/pc-action', { action: 'lock' }, 'PC screen locked');
  });
}

async function runPcUpdateCheck() {
  msg('Checking GitHub for updates...');
  try {
    const res = await api('/api/update/check', {});
    if ($('updateStatusLine')) $('updateStatusLine').textContent = res.message || '';
    if ($('applyPcUpdateBtn')) $('applyPcUpdateBtn').hidden = !res.git_available;
    if (res.behind > 0) {
      const ok = await openModal({
        title: 'Update Available',
        message: `${res.message}. Pull the latest code from GitHub and hot-reload FarmBot 5 now?`,
        confirmText: 'Update & Reload',
      });
      if (ok) await runPcUpdateApply();
    } else {
      msg(res.message || 'Already up to date');
    }
  } catch (e) {
    msg(e.message);
  }
}

async function runPcUpdateApply() {
  msg('Pulling latest update & syncing...');
  try {
    const res = await api('/api/update/apply', { restart: true });
    msg(res.message || 'Updated! Reloading...');
    setTimeout(() => window.location.reload(), 2600);
  } catch (e) {
    msg(e.message);
  }
}

if ($('headerUpdateBtn')) $('headerUpdateBtn').addEventListener('click', runPcUpdateCheck);
if ($('checkPcUpdateBtn')) $('checkPcUpdateBtn').addEventListener('click', runPcUpdateCheck);
if ($('applyPcUpdateBtn')) $('applyPcUpdateBtn').addEventListener('click', runPcUpdateApply);
if ($('sleepPcBtn')) {
  $('sleepPcBtn').addEventListener('click', async () => {
    const ok = await openModal({
      title: 'Sleep PC',
      message: 'Put your PC to sleep now? (Only allowed when all workers are stopped.)',
      confirmText: 'Sleep PC',
      danger: true,
    });
    if (!ok) return;
    await post('/api/pc-action', { action: 'sleep' }, 'PC entering sleep mode...');
  });
}

async function loadHighlights() {
  const grid = $('highlightsGrid');
  if (!grid || !data || !data.accounts) return;
  const cards = [];
  for (const a of data.accounts) {
    try {
      const res = await api(`/api/highlights?serial=${encodeURIComponent(a.serial)}`);
      for (const h of (res.highlights || [])) {
        const imgUrl = `/api/highlight-image?serial=${encodeURIComponent(a.serial)}&file=${encodeURIComponent(h.file)}`;
        cards.push(`<a class="highlight-card" href="${imgUrl}" target="_blank">
          <img src="${imgUrl}" loading="lazy" alt="Best raid">
          <div class="highlight-meta">
            <b>${esc(a.name)}</b> · ${compact(h.total)} total<br>
            <span class="gold">${compact(h.gold)} G</span> · <span class="elixir">${compact(h.elixir)} E</span> · ${compact(h.dark_elixir)} DE
          </div>
        </a>`);
      }
    } catch (_) {}
  }
  grid.innerHTML = cards.length ? cards.join('') : '<span class="small-note">No 500k+ loot raid highlights saved yet — they appear automatically after big raids!</span>';
}
if ($('refreshHighlightsBtn')) {
  $('refreshHighlightsBtn').addEventListener('click', loadHighlights);
}
$('toggleRemoteBtn').addEventListener('click', async () => {
  const next = !(data && data.remote_desktop);
  const ok = await openModal({
    title: next ? 'Enable Remote Desktop' : 'Disable Remote Desktop',
    message: next
      ? 'Allow primary PC display snapshots and manual desktop input (only when both workers are stopped)?'
      : 'Disable PC desktop snapshots and remote input?',
    confirmText: next ? 'Enable' : 'Disable',
  });
  if (!ok) return;
  const res = await post('/api/remote-desktop', { enabled: next }, next ? 'Remote desktop enabled' : 'Remote desktop disabled');
  if (res) loadDiagnostics(false);
});
$('rotateTokenBtn').addEventListener('click', async () => {
  const ok = await openModal({
    title: 'Rotate pairing key',
    message: 'Generate a new pairing key? All paired phones and other browsers will need to pair again with the new key.',
    confirmText: 'Rotate key',
    danger: true,
  });
  if (!ok) return;
  const res = await post('/api/revoke-token', {}, 'Pairing key rotated');
  if (res && res.token) {
    await openModal({
      title: 'New pairing key',
      message: 'Copy this new key into your Android app:',
      bodyHtml: `<input id="rotatedTokenInput" type="text" value="${esc(res.token)}" readonly>`,
      confirmText: 'Copy & Close',
      onConfirm: (body) => {
        const inp = body.querySelector('#rotatedTokenInput');
        if (inp) {
          inp.select();
          if (navigator.clipboard) navigator.clipboard.writeText(inp.value).catch(() => {});
        }
        return true;
      },
    });
  }
});
$('openRootFolder').addEventListener('click', () => post('/api/open-folder', { kind: 'root' }, 'Opened engine folder on PC'));

// LDPlayer Power Control
async function refreshLdplayer(force = false) {
  const panel = $('ldplayerPanel');
  if (!data || !data.ldplayer_available) {
    panel.hidden = true;
    return;
  }
  const now = Date.now();
  if (!force && now - lastLdFetch < 8000) return;
  lastLdFetch = now;
  try {
    const res = await api('/api/ldplayer');
    if (!res.available) {
      panel.hidden = true;
      return;
    }
    panel.hidden = false;
    $('ldplayerList').innerHTML = (res.instances || [])
      .map(
        (inst) => `<div class="ldplayer-card">
          <div class="heading">
            <div><strong>${esc(inst.name)}</strong><small>${esc(inst.serial)} · Index ${esc(inst.index)}</small></div>
            <span class="state-pill ${inst.running ? 'running' : ''}">${inst.running ? 'running' : 'stopped'}</span>
          </div>
          <div class="actions">
            <button type="button" class="small-btn" data-ld-act="launch" data-ld-idx="${inst.index}">Launch</button>
            <button type="button" class="secondary small-btn" data-ld-act="reboot" data-ld-idx="${inst.index}">Reboot</button>
            <button type="button" class="danger-outline small-btn" data-ld-act="quit" data-ld-idx="${inst.index}">Power off</button>
          </div>
        </div>`
      )
      .join('') || '<p class="small-note">No LDPlayer instances reported.</p>';
  } catch (_) {}
}

$('refreshLdplayer').addEventListener('click', () => refreshLdplayer(true));

// Error Screenshot Gallery
async function refreshCaptureGallery(force = false) {
  const sel = $('logSelect').value;
  const targetSerial = sel === '__host__' ? (data?.accounts?.[0]?.serial || '') : sel;
  if (!targetSerial) return;
  const now = Date.now();
  if (!force && targetSerial === lastCapSerial && now - lastCapFetch < 10000) return;
  lastCapSerial = targetSerial;
  lastCapFetch = now;
  const gallery = $('captureGallery');
  try {
    const res = await api('/api/captures?serial=' + encodeURIComponent(targetSerial) + '&limit=24');
    const files = res.files || [];
    if (!files.length) {
      gallery.innerHTML = '<p class="small-note">No error/debug screenshots recorded for ' + esc(targetSerial) + '.</p>';
      return;
    }
    gallery.innerHTML = files
      .map((f) => {
        const url = `/api/capture-file?serial=${encodeURIComponent(targetSerial)}&file=${encodeURIComponent(f.file)}`;
        return `<div class="capture-card" data-view-cap="${esc(url)}" data-cap-name="${esc(f.file)}">
          <img src="${url}" loading="lazy" alt="${esc(f.file)}">
          <div class="capture-meta">${esc(f.file)}<br>${esc(fmtTimestamp(f.mtime))}</div>
        </div>`;
      })
      .join('');
  } catch (e) {
    gallery.innerHTML = '<p class="small-note">' + esc(e.message) + '</p>';
  }
}

$('refreshCaptures').addEventListener('click', () => refreshCaptureGallery(true));

// OSLink Live Console Handlers (WebSocket binary video + instant screen switch + full touch/drag/long-press)
function renderScreenSwitchers() {
  const bar = $('screenSwitcher');
  const fsBar = $('fsSwitchBtns');
  if (!bar || !fsBar) return;
  bar.innerHTML = liveScreens
    .map((sc) => {
      const active = sc.id === activeScreenId ? 'active-screen' : '';
      return `<button type="button" class="screen-pill ${active}" data-switch-screen="${esc(sc.id)}">${esc(sc.label)}</button>`;
    })
    .join('');
  fsBar.innerHTML = liveScreens
    .map((sc, i) => {
      const shortLbl = sc.kind === 'monitor' ? `M${sc.index + 1}` : `LD${i - liveScreens.filter((x) => x.kind === 'monitor').length + 1}`;
      const active = sc.id === activeScreenId ? 'active-screen' : '';
      return `<button type="button" class="screen-pill small-btn ${active}" data-switch-screen="${esc(sc.id)}">${esc(shortLbl)}</button>`;
    })
    .join('');
}

function sendWsInput(payload) {
  if (data?.access_role === 'view') return true;
  if (mainWs && mainWs.readyState === WebSocket.OPEN) {
    mainWs.send(JSON.stringify(payload));
    return true;
  }
  return false;
}

function showTouchRipple(clientX, clientY) {
  const stage = $('desktopStage');
  const r = stage.getBoundingClientRect();
  const el = $('touchRipple');
  el.style.left = (clientX - r.left) + 'px';
  el.style.top = (clientY - r.top) + 'px';
  el.hidden = false;
  clearTimeout(el._t);
  el._t = setTimeout(() => { el.hidden = true; }, 220);
}

let mainPlayer = null;
let mainRtc = null;
let mainForceWs = false;
let mainForceJpeg = false;
let ctlReconnectTimer = null;
let ctlReconnectAttempt = 0;
let diagPingTimer = null;
let diagVisible = false;
let liveDiag = null;

function mapUiQualityToRtc(quality) {
  const q = String(quality || '1080').toLowerCase();
  if (q === '1080u' || q === 'ultra') return 'ultra';
  if (q === '1080' || q === 'hd' || q === 'auto') return 'hd';
  if (q === '720' || q === 'md') return 'md';
  if (q === '360' || q === 'sd') return 'sd';
  return 'hd';
}

function createBrowserSessionDiag(target, quality, fps, transport) {
  const expectedMap = {
    '1080u': [1920, 1080], '1080': [1920, 1080], 'auto': [1920, 1080], '720': [1280, 720], '360': [640, 360],
  };
  const [iw, ih] = expectedMap[quality] || [1920, 1080];
  return {
    session_id: '',
    source: 'browser',
    device_name: navigator.userAgent.includes('Android') ? 'Android Browser' : 'Web Browser',
    started_at: Date.now() / 1000,
    started_ms: performance.now(),
    intended: {
      target, quality, rtc_tier: mapUiQualityToRtc(quality),
      width: iw, height: ih, fps, touch_mode: $('clickMode')?.value || 'touch',
    },
    actual: {
      transport, width: 0, height: 0, fps: 0,
      frames: 0, interval_sum_ms: 0, interval_max_ms: 0, jitter_sum_ms: 0,
      freezes: 0, input_rtt_sum_ms: 0, input_rtt_count: 0, input_rtt_max_ms: 0,
      webrtc_packets_lost: 0, webrtc_jitter_buf_ms: 0, webrtc_frames_dropped: 0,
      control_reconnects: 0,
    },
    anomalies: [],
  };
}

function recordDiagAnomaly(msgText) {
  if (!liveDiag || liveDiag.anomalies.length >= 20) return;
  const sec = ((performance.now() - liveDiag.started_ms) / 1000).toFixed(1);
  liveDiag.anomalies.push(`[+${sec}s] ${msgText}`);
}

function recordDiagFrame(dtMs, w, h) {
  if (!liveDiag) return;
  const a = liveDiag.actual;
  if (w > 0) a.width = w;
  if (h > 0) a.height = h;
  if (dtMs > 0 && dtMs < 10000) {
    a.frames += 1;
    a.interval_sum_ms += dtMs;
    if (dtMs > a.interval_max_ms) a.interval_max_ms = dtMs;
    const expectedMs = 1000 / Math.max(15, liveDiag.intended.fps || 60);
    a.jitter_sum_ms += Math.abs(dtMs - expectedMs);
    if (dtMs >= 50) {
      a.freezes += 1;
      if (dtMs >= 120) recordDiagAnomaly(`Video freeze ${dtMs.toFixed(0)}ms`);
    }
  }
}

function renderDiagOverlay() {
  const el = $('diagOverlay');
  if (!el) return;
  if (!diagVisible || !liveDiag) { el.hidden = true; return; }
  const a = liveDiag.actual;
  const i = liveDiag.intended;
  const avgInt = a.frames > 0 ? (a.interval_sum_ms / a.frames) : 0;
  const jit = a.frames > 0 ? (a.jitter_sum_ms / a.frames) : 0;
  const rtt = a.input_rtt_count > 0 ? (a.input_rtt_sum_ms / a.input_rtt_count) : 0;
  const lines = [
    `${a.transport.toUpperCase()} · ${a.width || i.width}x${a.height || i.height} (want ${i.width}x${i.height})`,
    `FPS: ${a.fps} / ${i.fps} · Int: ${avgInt.toFixed(1)}ms (max ${a.interval_max_ms.toFixed(0)}ms)`,
    `Jitter: ${jit.toFixed(1)}ms · Freezes: ${a.freezes} · Input Ack: ${rtt.toFixed(1)}ms`,
  ];
  if (a.transport === 'webrtc') {
    lines.push(`RTC Loss: ${a.webrtc_packets_lost} · JB: ${a.webrtc_jitter_buf_ms.toFixed(1)}ms · Reconn: ${a.control_reconnects}`);
  }
  el.textContent = lines.join('\n');
  el.hidden = false;
}

function buildBrowserSessionReportPayload() {
  if (!liveDiag) return null;
  const a = liveDiag.actual;
  const dur = Math.max(0.1, (performance.now() - liveDiag.started_ms) / 1000);
  return {
    session_id: liveDiag.session_id || '',
    source: liveDiag.source,
    device_name: liveDiag.device_name,
    duration_sec: Number(dur.toFixed(1)),
    intended: liveDiag.intended,
    actual: {
      transport: a.transport,
      width: a.width, height: a.height,
      fps_avg: Number((a.frames / dur).toFixed(1)),
      fps_last: a.fps,
      frame_interval_avg_ms: a.frames > 0 ? Number((a.interval_sum_ms / a.frames).toFixed(2)) : 0,
      frame_interval_max_ms: Number(a.interval_max_ms.toFixed(1)),
      jitter_avg_ms: a.frames > 0 ? Number((a.jitter_sum_ms / a.frames).toFixed(2)) : 0,
      freezes: a.freezes,
      input_ack_avg_ms: a.input_rtt_count > 0 ? Number((a.input_rtt_sum_ms / a.input_rtt_count).toFixed(1)) : 0,
      input_ack_max_ms: Number(a.input_rtt_max_ms.toFixed(1)),
      webrtc_packets_lost: a.webrtc_packets_lost,
      webrtc_jitter_buf_ms: Number(a.webrtc_jitter_buf_ms.toFixed(1)),
      webrtc_frames_dropped: a.webrtc_frames_dropped,
      control_reconnects: a.control_reconnects,
    },
    anomalies: liveDiag.anomalies.slice(),
  };
}

async function flushBrowserSessionReport(copyToClipboard = false) {
  const payload = buildBrowserSessionReportPayload();
  if (!payload) return;
  if (!copyToClipboard && payload.duration_sec < 2.0) return;
  try {
    const res = await api('/api/session-report', payload);
    if (copyToClipboard && res?.text) {
      try { await navigator.clipboard.writeText(res.text); } catch (_) {}
      msg(`Session report saved to PC (${res.file || 'session_reports'}) & copied!`);
    }
  } catch (e) {
    if (copyToClipboard) {
      const txt = JSON.stringify(payload, null, 2);
      try { await navigator.clipboard.writeText(txt); } catch (_) {}
      msg('Copied local session report JSON');
    }
  }
}

function setCtlStatusBadge(text, ok) {
  const el = $('ctlStatusBadge');
  if (!el) return;
  if (!text) { el.hidden = true; return; }
  el.textContent = text;
  el.className = 'tag ' + (ok ? 'ok' : 'err');
  el.hidden = false;
}

function stopDesktopStream() {
  clearTimeout(ctlReconnectTimer);
  ctlReconnectTimer = null;
  clearInterval(diagPingTimer);
  diagPingTimer = null;
  cancelScreenTouch();
  if (liveDiag) {
    flushBrowserSessionReport(false);
    liveDiag = null;
    renderDiagOverlay();
  }
  setCtlStatusBadge('', true);
  if (mainCanvasStream) { mainCanvasStream.close(); mainCanvasStream = null; }
  clearTimeout(mainWsReconnectTimer);
  if (mainRtc) {
    mainRtc.close();
    mainRtc = null;
  }
  if (mainWs) {
    const oldWs = mainWs;
    mainWs = null;
    try { oldWs.onclose = null; oldWs.close(); } catch (_) {}
  }
  if (mainPlayer) {
    mainPlayer.close();
    mainPlayer = null;
  }
  $('liveFpsBadge').textContent = 'Stopped';
  $('liveFpsBadge').className = 'tag';
}

function startDesktopWsStream() {
  if (!desktopViewing || page !== 'desktop') return;
  const canvas = $('desktopCanvas');
  const video = $('desktopVideo');
  if (video) video.hidden = true;
  canvas.hidden = false;
  $('desktopPlaceholder').hidden = true;
  const q = $('desktopQuality').value || 'auto';
  const fps = Number($('desktopMode').value || '60');
  liveDiag = createBrowserSessionDiag(activeScreenId, q, fps, 'websocket');
  let lastPaintAt = 0;
  mainCanvasStream = createCanvasStream({
    target: activeScreenId, quality: q, fps, canvas,
    onSocket: (ws) => { mainWs = ws; },
    onInfo: (info) => {
      if (!liveDiag || !info) return;
      if (info.session_id) liveDiag.session_id = info.session_id;
      if (info.codec) liveDiag.actual.codec = info.codec;
      if (info.backend) liveDiag.actual.backend = info.backend;
      if (info.link) liveDiag.actual.link = info.link;
    },
    onPong: (t) => {
      if (!liveDiag || !t) return;
      const rtt = Math.max(0, performance.now() - Number(t));
      if (rtt < 5000) {
        liveDiag.actual.input_rtt_sum_ms += rtt;
        liveDiag.actual.input_rtt_count += 1;
        if (rtt > liveDiag.actual.input_rtt_max_ms) liveDiag.actual.input_rtt_max_ms = rtt;
        renderDiagOverlay();
      }
    },
    onPaint: () => {
      const now = performance.now();
      if (lastPaintAt > 0) recordDiagFrame(now - lastPaintAt, canvas.width, canvas.height);
      lastPaintAt = now;
      renderDiagOverlay();
    },
    onState: (label, error) => {
      $('liveFpsBadge').textContent = label;
      $('liveFpsBadge').className = 'tag' + (error ? ' err' : ' ok');
      $('desktopHint').textContent = label;
      if (error) recordDiagAnomaly(label);
    },
  });
  clearInterval(diagPingTimer);
  diagPingTimer = setInterval(() => {
    if (mainWs && mainWs.readyState === WebSocket.OPEN) {
      try { mainWs.send(JSON.stringify({ type: 'room_ping', t: performance.now() })); } catch (_) {}
    }
  }, 2000);
}

function startDesktopView() {
  stopDesktopStream();
  if (!desktopViewing || page !== 'desktop') return;
  const quality = $('desktopQuality').value || '1080u';
  const fps = Number($('desktopMode').value || '60');
  const video = $('desktopVideo');
  const canvas = $('desktopCanvas');

  if (quality !== 'auto' && SUPPORTS_WEBRTC && !mainForceWs && video && Date.now() >= webrtcSkipUntil) {
    $('desktopPlaceholder').hidden = true;
    canvas.hidden = true;
    video.hidden = true;
    $('liveFpsBadge').textContent = 'Connecting (WebRTC 60 FPS)...';
    $('liveFpsBadge').className = 'tag';

    liveDiag = createBrowserSessionDiag(activeScreenId, quality, fps, 'webrtc');
    ctlReconnectAttempt = 0;
    const sessionTarget = activeScreenId;

    // Dedicated zero-video control WebSocket with independent reconnect (never kills live video!)
    const connectControlWs = () => {
      if (!desktopViewing || page !== 'desktop' || !mainRtc || activeScreenId !== sessionTarget) return;
      const ctlWs = new WebSocket(wsUrlFor(sessionTarget, quality, fps, 'h264', 'control'));
      mainWs = ctlWs;
      ctlWs.onopen = () => {
        if (mainWs !== ctlWs) return;
        ctlReconnectAttempt = 0;
        setCtlStatusBadge('Control: OK', true);
        $('desktopHint').textContent = `Connected (WebRTC Hardware Video + <1ms Touch) to ${sessionTarget}`;
      };
      ctlWs.onmessage = (ev) => {
        if (typeof ev.data === 'string') {
          try {
            const j = JSON.parse(ev.data);
            if (j.type === 'room_pong' && j.t && liveDiag) {
              const rtt = Math.max(0, performance.now() - Number(j.t));
              liveDiag.actual.input_rtt_sum_ms += rtt;
              liveDiag.actual.input_rtt_count += 1;
              if (rtt > liveDiag.actual.input_rtt_max_ms) liveDiag.actual.input_rtt_max_ms = rtt;
              renderDiagOverlay();
            } else if (j.error) {
              recordDiagAnomaly('Control error: ' + j.error);
              msg(j.error);
            }
          } catch (_) {}
        }
      };
      ctlWs.onerror = () => {};
      ctlWs.onclose = () => {
        if (mainWs === ctlWs) {
          cancelScreenTouch(); // Require a fresh touch after control reconnect!
          mainWs = null;
          if (desktopViewing && page === 'desktop' && mainRtc && activeScreenId === sessionTarget) {
            ctlReconnectAttempt += 1;
            if (liveDiag) liveDiag.actual.control_reconnects += 1;
            recordDiagAnomaly(`Control socket closed; reconnecting (#${ctlReconnectAttempt})`);
            setCtlStatusBadge('Control: Reconnecting...', false);
            const delay = Math.min(4000, 700 * ctlReconnectAttempt);
            clearTimeout(ctlReconnectTimer);
            ctlReconnectTimer = setTimeout(connectControlWs, delay);
          }
        }
      };
    };

    const rtcQ = mapUiQualityToRtc(quality);
    mainRtc = createWebRTCPlayer(
      activeScreenId,
      rtcQ,
      video,
      (realFps, w, h) => {
        if (liveDiag) {
          liveDiag.actual.fps = realFps;
          liveDiag.actual.width = w;
          liveDiag.actual.height = h;
          renderDiagOverlay();
        }
        $('liveFpsBadge').textContent = `LIVE WebRTC · ${realFps} FPS · ${w}×${h}`;
        $('liveFpsBadge').className = 'tag ok';
      },
      (reason) => {
        if (!desktopViewing || page !== 'desktop') return;
        recordDiagAnomaly('WebRTC fallback: ' + reason);
        $('desktopHint').textContent = `WebRTC fallback (${reason}) — switching to H.264 WebSocket...`;
        stopDesktopStream();
        startDesktopWsStream();
      },
      (d) => {
        if (!liveDiag) return;
        if (d.type === 'frame') {
          recordDiagFrame(d.dtMs, d.w, d.h);
        } else if (d.type === 'rtc_stats') {
          liveDiag.actual.webrtc_packets_lost = d.packetsLost;
          liveDiag.actual.webrtc_jitter_buf_ms = d.jitterBufferMs;
          liveDiag.actual.webrtc_frames_dropped = d.framesDropped;
          if (d.w > 0) liveDiag.actual.width = d.w;
          if (d.h > 0) liveDiag.actual.height = d.h;
        }
        renderDiagOverlay();
      },
    );
    connectControlWs();
    diagPingTimer = setInterval(() => {
      if (mainWs && mainWs.readyState === WebSocket.OPEN) {
        try { mainWs.send(JSON.stringify({ type: 'room_ping', t: performance.now() })); } catch (_) {}
      }
    }, 2000);
    return;
  }

  startDesktopWsStream();
}

function switchActiveScreen(screenId) {
  activeScreenId = screenId;
  renderScreenSwitchers();
  if (desktopViewing && page === 'desktop') {
    startDesktopView();
  }
}

async function openScreenInConsole(screenId, goFullscreen = false) {
  if (goFullscreen && window.FarmBotNative && typeof window.FarmBotNative.openNativeConsole === 'function') {
    stopAllPreviewStreams();
    window.FarmBotNative.openNativeConsole(screenId, $('desktopQuality')?.value || '1080', Number($('desktopMode')?.value || '60'));
    return;
  }
  activeScreenId = screenId;
  desktopViewing = true;
  desktopManual = true;
  $('desktopToggle').textContent = 'Stop live feed';
  updateFsButtons();
  switchPage('desktop');
  if (goFullscreen) {
    setTimeout(() => $('desktopFullscreen').click(), 120);
  }
}

let fsBarCollapsed = false;
let fsFillScreen = false;

function syncFsViewportSize() {
  const stage = $('desktopStage');
  const isFs = !!document.fullscreenElement || desktopPseudoFs;
  if (isFs) {
    stage.style.height = `${window.innerHeight}px`;
    stage.style.width = `${window.innerWidth}px`;
    document.body.style.overflow = 'hidden';
  } else {
    stage.style.height = '';
    stage.style.width = '';
    document.body.style.overflow = '';
  }
}

function updateFsButtons() {
  const isFs = !!document.fullscreenElement || desktopPseudoFs;
  const stage = $('desktopStage');
  stage.classList.toggle('pseudo-fs', desktopPseudoFs);
  stage.classList.toggle('fs-fill', fsFillScreen);
  syncFsViewportSize();
  if (!isFs) {
    $('fsBar').hidden = true;
    $('fsMenuToggle').hidden = true;
    $('fsKbBar').hidden = true;
  } else {
    $('fsBar').hidden = fsBarCollapsed;
    $('fsMenuToggle').hidden = !fsBarCollapsed;
  }
  if ($('fsScaleBtn')) $('fsScaleBtn').textContent = fsFillScreen ? 'Fill' : 'Fit';
  $('fsInputToggle').textContent = desktopManual ? 'Touch: ON' : 'Touch: OFF';
  $('inputToggle').textContent = desktopManual ? 'Touch control: ON' : 'Touch control: OFF';
}

window.addEventListener('resize', () => {
  if (!!document.fullscreenElement || desktopPseudoFs) syncFsViewportSize();
});
window.addEventListener('orientationchange', () => {
  setTimeout(syncFsViewportSize, 150);
});

$('desktopToggle').addEventListener('click', () => {
  desktopViewing = !desktopViewing;
  $('desktopToggle').textContent = desktopViewing ? 'Stop live feed' : 'Start live feed';
  if (desktopViewing) startDesktopView();
  else {
    stopDesktopStream();
    $('desktopCanvas').hidden = true;
    if ($('desktopVideo')) $('desktopVideo').hidden = true;
    $('desktopPlaceholder').hidden = false;
  }
});

$('desktopQuality').addEventListener('change', () => {
  if (desktopViewing) switchActiveScreen(activeScreenId);
});

$('desktopMode').addEventListener('change', () => {
  if (desktopViewing) switchActiveScreen(activeScreenId);
});

$('desktopFullscreen').addEventListener('click', async () => {
  // Inside FarmBot 6 Android APK, launch the native MediaCodec + SurfaceView 60 FPS console!
  if (window.FarmBotNative && typeof window.FarmBotNative.openNativeConsole === 'function') {
    const q = $('desktopQuality')?.value || '1080';
    const f = Number($('desktopMode')?.value || '60');
    stopDesktopStream();
    window.FarmBotNative.openNativeConsole(activeScreenId, q, f);
    return;
  }
  if (!desktopViewing) {
    desktopViewing = true;
    $('desktopToggle').textContent = 'Stop live feed';
    startDesktopView();
  }
  // On mobile/narrow viewports, start with floating bar collapsed so 100% of Clash of Clans is unobstructed
  fsBarCollapsed = window.innerWidth <= 1024;
  // Default Fill mode on wide phone screens (20:9) when viewing an emulator so it feels native edge-to-edge,
  // while keeping Fit one tap away in the menu pill.
  if (activeScreenId.startsWith('emu:') && window.innerWidth <= 1024) {
    fsFillScreen = false; // Fit guarantees 100% of troops/spells + exact 16:9 ratio; tap Fill in menu for full 20:9 stretch
  }
  const stage = $('desktopStage');
  try {
    if (stage.requestFullscreen) {
      await stage.requestFullscreen();
      if (screen.orientation && screen.orientation.lock) {
        screen.orientation.lock('landscape').catch(() => {});
      }
    } else {
      desktopPseudoFs = true;
    }
  } catch (_) {
    desktopPseudoFs = true;
  }
  updateFsButtons();
});

$('fsMenuToggle').addEventListener('click', () => {
  fsBarCollapsed = false;
  updateFsButtons();
});

$('fsHideBarBtn').addEventListener('click', () => {
  fsBarCollapsed = true;
  updateFsButtons();
});

$('fsScaleBtn').addEventListener('click', () => {
  fsFillScreen = !fsFillScreen;
  updateFsButtons();
});

$('fsExitBtn').addEventListener('click', async () => {
  desktopPseudoFs = false;
  if (document.fullscreenElement && document.exitFullscreen) {
    await document.exitFullscreen().catch(() => {});
  }
  updateFsButtons();
});

$('fsKbToggle').addEventListener('click', () => {
  const kb = $('fsKbBar');
  kb.hidden = !kb.hidden;
  if (!kb.hidden) $('fsKbInput').focus();
});

$('fsKbClose').addEventListener('click', () => {
  $('fsKbBar').hidden = true;
});

$('fsKbSend').addEventListener('click', () => {
  const val = $('fsKbInput').value;
  if (!val) return;
  if (!sendWsInput({ type: 'text', text: val })) post('/api/input', { kind: 'text', text: val }, '');
  $('fsKbInput').value = '';
});

$('fsKbEnter').addEventListener('click', () => {
  if (!sendWsInput({ type: 'key', key: 'enter' })) post('/api/input', { kind: 'key', key: 'enter' }, '');
});

$('releaseHumanBtn').addEventListener('click', () => post('/api/release-human', { serial: 'all' }, 'Bot resumed'));
$('fsResumeBotBtn').addEventListener('click', () => post('/api/release-human', { serial: 'all' }, 'Bot resumed'));

$('fsBackBtn').addEventListener('click', () => {
  const k = activeScreenId.startsWith('emu:') ? 'back' : 'esc';
  sendWsInput({ type: 'key', key: k });
});

document.addEventListener('fullscreenchange', () => {
  if (!document.fullscreenElement) desktopPseudoFs = false;
  updateFsButtons();
});

$('inputToggle').addEventListener('click', () => {
  cancelScreenTouch();
  desktopManual = !desktopManual;
  updateFsButtons();
});

$('fsInputToggle').addEventListener('click', () => {
  cancelScreenTouch();
  desktopManual = !desktopManual;
  updateFsButtons();
});

// Video Zoom In / Zoom Out + 2-Finger Pinch & Pan (accurate taps even at 4x zoom!)
function applyVideoTransform() {
  videoZoom = Math.max(1.0, Math.min(4.0, videoZoom));
  if (videoZoom <= 1.01) {
    videoZoom = 1.0;
    videoPanX = 0;
    videoPanY = 0;
  } else {
    const stage = $('desktopStage');
    const maxX = (stage.clientWidth * (videoZoom - 1)) / 2;
    const maxY = (stage.clientHeight * (videoZoom - 1)) / 2;
    videoPanX = Math.max(-maxX, Math.min(maxX, videoPanX));
    videoPanY = Math.max(-maxY, Math.min(maxY, videoPanY));
  }
  const tf = `translate(${videoPanX}px, ${videoPanY}px) scale(${videoZoom})`;
  for (const el of [$('desktopCanvas'), $('desktopVideo')]) {
    if (!el) continue;
    el.style.transformOrigin = 'center center';
    el.style.transform = tf;
  }
  const lbl = videoZoom.toFixed(1) + '×';
  if ($('zoomResetBtn')) $('zoomResetBtn').textContent = lbl;
  if ($('fsZoomReset')) $('fsZoomReset').textContent = lbl;
}

$('zoomInBtn').addEventListener('click', () => { videoZoom += 0.5; applyVideoTransform(); });
$('zoomOutBtn').addEventListener('click', () => { videoZoom -= 0.5; applyVideoTransform(); });
$('zoomResetBtn').addEventListener('click', () => { videoZoom = 1.0; applyVideoTransform(); });
$('fsZoomIn').addEventListener('click', () => { videoZoom += 0.5; applyVideoTransform(); });
$('fsZoomOut').addEventListener('click', () => { videoZoom -= 0.5; applyVideoTransform(); });
$('fsZoomReset').addEventListener('click', () => { videoZoom = 1.0; applyVideoTransform(); });

// Unified OSLink Touch + Mouse Gestures on #desktopVideo & #desktopCanvas (Tap, Drag/Swipe, 2-Finger Pinch-Zoom/Pan, Long-Press Right Click)
function canvasNormRect(el, clientX, clientY, requireInside = false) {
  const r = el.getBoundingClientRect();
  if ($('desktopStage')?.classList.contains('fs-fill') && (!!document.fullscreenElement || desktopPseudoFs)) {
    if (requireInside && (clientX < r.left || clientX > r.right || clientY < r.top || clientY > r.bottom)) {
      return null;
    }
    return [
      Math.max(0, Math.min(1, (clientX - r.left) / Math.max(1, r.width))),
      Math.max(0, Math.min(1, (clientY - r.top) / Math.max(1, r.height))),
    ];
  }
  const natW = el.videoWidth || el.width || 1920;
  const natH = el.videoHeight || el.height || 1080;
  const aspectMedia = natW / Math.max(1, natH);
  const aspectBox = r.width / Math.max(1, r.height);
  let drawW = r.width;
  let drawH = r.height;
  let offX = r.left;
  let offY = r.top;
  if (aspectBox > aspectMedia) {
    drawW = r.height * aspectMedia;
    offX = r.left + (r.width - drawW) / 2;
  } else {
    drawH = r.width / aspectMedia;
    offY = r.top + (r.height - drawH) / 2;
  }
  if (requireInside && (clientX < offX || clientX > offX + drawW || clientY < offY || clientY > offY + drawH)) {
    return null;
  }
  return [
    Math.max(0, Math.min(1, (clientX - offX) / Math.max(1, drawW))),
    Math.max(0, Math.min(1, (clientY - offY) / Math.max(1, drawH))),
  ];
}

let lastMoveSent = 0;
let livePointerDown = false;

const screenFingers = new Map();
let touchSocket = null, touchMoveFrame = 0, touchHeartbeat = 0;

function sendScreenTouch(phase) {
  cancelAnimationFrame(touchMoveFrame);
  touchMoveFrame = 0;
  if (touchSocket?.readyState === WebSocket.OPEN) {
    touchSocket.send(JSON.stringify({type: 'touch', phase, contacts: [...screenFingers.values()]}));
  }
  if (!screenFingers.size) {
    clearInterval(touchHeartbeat);
    touchSocket = null;
  }
}

function cancelScreenTouch() {
  if (!screenFingers.size) return;
  screenFingers.clear();
  sendScreenTouch('cancel');
}

window.addEventListener('blur', cancelScreenTouch);
$('clickMode').addEventListener('change', cancelScreenTouch);
$('diagToggleBtn')?.addEventListener('click', () => {
  diagVisible = !diagVisible;
  renderDiagOverlay();
});
$('copySessionReportBtn')?.addEventListener('click', () => {
  flushBrowserSessionReport(true);
});

let _reportFilterTarget = '';
let _reportFilterSymptom = '';
let _reportPageLimit = 25;

async function refreshSessionReportsPanel() {
  const listEl = $('sessionReportsList');
  if (!listEl) return;
  listEl.innerHTML = '<div class="small-note">Loading session reports...</div>';
  try {
    const qs = new URLSearchParams({
      limit: String(_reportPageLimit),
      offset: '0',
      target: _reportFilterTarget,
      symptom: _reportFilterSymptom,
    });
    const res = await api('/api/session-reports?' + qs.toString());
    const items = res?.reports || [];
    const masterBannerHtml = resourceAdmin() ? `<div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;padding:12px 14px;margin-bottom:10px;background:linear-gradient(135deg,rgba(185,166,255,0.16),rgba(105,224,182,0.08));border:1px solid var(--accent);border-radius:12px;">
      <div style="min-width:0;flex:1;">
        <strong style="font-size:14px;">📕 Master Session Report Book (All Sessions · PDF)</strong>
        <div class="small-note" style="margin-top:2px;">One ~25–30 page formatted book: Best vs Last Update, Engine &amp; Transport charts, Changelog, Every-Minute breakdown, Failure audit &amp; full graphs.</div>
      </div>
      <button type="button" class="primary" id="repMasterPdfBtn" style="white-space:nowrap;">Download Master PDF</button>
    </div>` : '';
    const controlsHtml = masterBannerHtml + `<div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:6px;">
      <select id="repFilterTarget" style="width:auto;padding:4px 8px;font-size:12px;">
        <option value="" ${_reportFilterTarget === '' ? 'selected' : ''}>All Targets</option>
        <option value="vm:gaming" ${_reportFilterTarget === 'vm:gaming' ? 'selected' : ''}>Gaming VM</option>
        <option value="monitor:0" ${_reportFilterTarget === 'monitor:0' ? 'selected' : ''}>Monitor 1 (RTX)</option>
        <option value="monitor:1" ${_reportFilterTarget === 'monitor:1' ? 'selected' : ''}>Monitor 2</option>
      </select>
      <select id="repFilterSymptom" style="width:auto;padding:4px 8px;font-size:12px;">
        <option value="" ${_reportFilterSymptom === '' ? 'selected' : ''}>All Symptoms</option>
        <option value="freeze" ${_reportFilterSymptom === 'freeze' ? 'selected' : ''}>Freezes</option>
        <option value="presentation gap" ${_reportFilterSymptom === 'presentation gap' ? 'selected' : ''}>Presentation Gap</option>
        <option value="control rtt" ${_reportFilterSymptom === 'control rtt' ? 'selected' : ''}>Control RTT</option>
      </select>
      <button type="button" class="secondary small-btn" id="repLoadMoreBtn">Show ${_reportPageLimit >= 60 ? '25' : '60'}</button>
    </div>`;
    if (!items.length) {
      listEl.innerHTML = controlsHtml + '<div class="small-note">No session reports match this filter yet.</div>';
    } else {
      listEl.innerHTML = controlsHtml + items.map((it) => {
        const ok = String(it.summary || '').startsWith('OK:');
        const cls = ok ? 'ok' : 'err';
        const pinLbl = it.pinned ? '📌 Pinned' : 'Pin';
        return `<div class="stack" style="gap:6px;padding:8px 10px;background:rgba(255,255,255,0.03);border:1px solid ${it.pinned ? 'var(--accent)' : 'var(--line)'};border-radius:8px;">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
            <div style="min-width:0;flex:1;">
              <strong>${esc([it.game, it.target === 'vm:gaming' ? 'Gaming VM' : it.target, it.timestamp].filter(Boolean).join(' · ') || 'Session')}</strong>
              <div class="small-note">${esc([
                it.source, it.transport, it.duration_sec > 0 && it.duration_sec + 's',
                it.fps > 0 && it.fps + (it.source === 'pc-host' ? ' encoded FPS' : ' FPS'),
                it.rtt_ms > 0 && it.rtt_ms + ' ms input RTT',
                it.jitter_ms > 0 && it.jitter_ms + ' ms frame jitter'
              ].filter(Boolean).join(' · '))}</div>
              <div style="font:600 12px monospace;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${it.pinned ? '📌 ' : ''}${esc(it.file)}</div>
              <div class="tag ${cls}" style="margin-top:3px;display:inline-block;max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(it.summary || 'Saved')}</div>
            </div>
            <div style="display:flex;gap:5px;flex-wrap:wrap;">
              ${resourceAdmin() ? (it.has_data && (it.fps > 0 || it.duration_sec >= 20) ? ['pdf','txt','json'] : (it.has_data ? ['txt','json'] : ['txt'])).map(fmt =>
                `<button type="button" class="secondary small-btn" data-export="${fmt}" data-report="${esc(it.file)}">${fmt.toUpperCase()}</button>`).join('') : ''}
              <button type="button" class="secondary small-btn" data-view-report="${esc(it.file)}">View</button>
              <button type="button" class="secondary small-btn" data-copy-report="${esc(it.file)}">Copy</button>
              <button type="button" class="secondary small-btn" data-share-diag="${esc(it.file)}">Share diagnostic report</button>
              <button type="button" class="secondary small-btn" data-zip-report="${esc(it.file)}">ZIP</button>
              <button type="button" class="secondary small-btn" data-pin-report="${esc(it.file)}" data-pinned="${it.pinned ? '1' : '0'}">${pinLbl}</button>
              <button type="button" class="secondary small-btn" data-del-report="${esc(it.file)}">Del</button>
            </div>
          </div>
          <pre class="report-preview" data-preview-for="${esc(it.file)}" hidden style="margin:0;padding:8px;background:rgba(0,0,0,0.35);border-radius:6px;font:11px/1.4 monospace;white-space:pre-wrap;max-height:260px;overflow:auto;"></pre>
        </div>`;
      }).join('');
    }
    listEl.querySelector('#repMasterPdfBtn')?.addEventListener('click', async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      const origTxt = btn.textContent;
      btn.textContent = 'Building Master PDF...';
      try {
        const relUrl = '/api/session-reports/master-pdf';
        if (typeof window.FarmBotNative?.downloadAndOpenReport === 'function') {
          window.FarmBotNative.downloadAndOpenReport(relUrl, 'FarmBot-Master-Report.pdf');
          msg('Downloading & opening Master PDF...');
          return;
        }
        const res = await fetch(relUrl, { cache: 'no-store' });
        const cd = res.headers.get('Content-Disposition') || '';
        if (!res.ok || !cd.includes('attachment')) throw new Error('Check admin access and host version.');
        const a = document.createElement('a');
        a.download = cd.match(/filename="([^"]+)"/)?.[1] || 'FarmBot-Master-Report.pdf';
        a.href = URL.createObjectURL(await res.blob());
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(a.href), 60000);
        msg('Master PDF downloaded!');
      } catch (err) {
        msg('Master PDF failed: ' + err.message);
      } finally {
        btn.disabled = false;
        btn.textContent = origTxt;
      }
    });
    listEl.querySelector('#repFilterTarget')?.addEventListener('change', (e) => {
      _reportFilterTarget = e.target.value;
      refreshSessionReportsPanel();
    });
    listEl.querySelector('#repFilterSymptom')?.addEventListener('change', (e) => {
      _reportFilterSymptom = e.target.value;
      refreshSessionReportsPanel();
    });
    listEl.querySelector('#repLoadMoreBtn')?.addEventListener('click', () => {
      _reportPageLimit = _reportPageLimit >= 60 ? 25 : 60;
      refreshSessionReportsPanel();
    });
    listEl.querySelectorAll('[data-view-report]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const fname = btn.getAttribute('data-view-report');
        const pre = listEl.querySelector(`[data-preview-for="${CSS.escape(fname)}"]`);
        if (!pre) return;
        if (!pre.hidden) { pre.hidden = true; btn.textContent = 'View'; return; }
        pre.textContent = 'Loading...';
        pre.hidden = false;
        btn.textContent = 'Hide';
        try {
          const r = await api('/api/session-reports/file?name=' + encodeURIComponent(fname));
          pre.textContent = r?.text || '(empty report)';
        } catch (e) {
          pre.textContent = 'Failed to load: ' + e.message;
        }
      });
    });
    listEl.querySelectorAll('[data-copy-report]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const fname = btn.getAttribute('data-copy-report');
        try {
          const r = await api('/api/session-reports/file?name=' + encodeURIComponent(fname));
          if (r?.text) {
            try { await navigator.clipboard.writeText(r.text); } catch (_) {}
            msg(`Copied ${fname} to clipboard!`);
          }
        } catch (e) {
          msg('Could not load report: ' + e.message);
        }
      });
    });
    listEl.querySelectorAll('[data-export]').forEach(btn => {
      btn.addEventListener('click', async () => {
        const fmt = btn.dataset.export;
        btn.disabled = true;
        try {
          const params = new URLSearchParams({ name: btn.dataset.report, format: fmt });
          const relUrl = '/api/session-reports/export?' + params;
          if (typeof window.FarmBotNative?.downloadAndOpenReport === 'function') {
            const stem = String(btn.dataset.report || 'FarmBot-session').replace(/\.(txt|json)$/i, '');
            window.FarmBotNative.downloadAndOpenReport(relUrl, `${stem}.${fmt}`);
            return;
          }
          const res = await fetch(relUrl, { cache: 'no-store' });
          const cd = res.headers.get('Content-Disposition') || '';
          if (!res.ok || !cd.includes('attachment')) throw new Error('Check admin access and host version, then refresh reports.');
          const a = document.createElement('a');
          a.download = cd.match(/filename="([^"]+)"/)?.[1] || ('FarmBot-session.' + fmt);
          a.href = URL.createObjectURL(await res.blob());
          document.body.appendChild(a);
          a.click();
          a.remove();
          setTimeout(() => URL.revokeObjectURL(a.href), 60000);
        } catch (e) { msg('Export failed. ' + e.message); }
        finally { btn.disabled = false; }
      });
    });
    listEl.querySelectorAll('[data-share-diag]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const fname = btn.getAttribute('data-share-diag');
        const pre = listEl.querySelector(`[data-preview-for="${CSS.escape(fname)}"]`);
        try {
          const r = await api('/api/session-reports/diagnostic?name=' + encodeURIComponent(fname) + '&preview=1');
          const dtext = r?.text || '';
          if (pre && dtext) {
            pre.textContent = dtext;
            pre.hidden = false;
          }
          if (navigator.share && dtext) {
            try {
              const file = new File([dtext], r.file || (fname.replace(/\.txt$/, '_diagnostic.txt')), { type: 'text/plain;charset=utf-8' });
              if (navigator.canShare && navigator.canShare({ files: [file] })) {
                await navigator.share({ title: 'FarmBot Diagnostic Report', files: [file] });
                msg('Shared redacted diagnostic report!');
                return;
              }
            } catch (_) {}
          }
          window.location.href = '/api/session-reports/diagnostic?name=' + encodeURIComponent(fname);
          msg('Requested a redacted text download.');
        } catch (e) {
          msg('Share diagnostic failed: ' + e.message);
        }
      });
    });
    listEl.querySelectorAll('[data-zip-report]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const fname = btn.getAttribute('data-zip-report');
        window.location.href = '/api/session-reports/bundle?name=' + encodeURIComponent(fname);
        msg(`Exporting redacted support bundle for ${fname}...`);
      });
    });
    listEl.querySelectorAll('[data-pin-report]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const fname = btn.getAttribute('data-pin-report');
        const nextPin = btn.getAttribute('data-pinned') !== '1';
        try {
          await api('/api/session-reports/pin', { name: fname, pinned: nextPin });
          refreshSessionReportsPanel();
        } catch (e) {
          msg('Pin failed: ' + e.message);
        }
      });
    });
    listEl.querySelectorAll('[data-del-report]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const fname = btn.getAttribute('data-del-report');
        try {
          await api('/api/session-reports/delete', { name: fname });
          refreshSessionReportsPanel();
        } catch (e) {
          msg('Delete blocked: ' + e.message);
        }
      });
    });
  } catch (e) {
    listEl.innerHTML = `<div class="small-note">${esc(e.message)}</div>`;
  }
}

$('refreshReportsBtn')?.addEventListener('click', refreshSessionReportsPanel);

function bindSurfaceGestures(surfaceEl) {
  if (!surfaceEl) return;
  surfaceEl.addEventListener('pointerdown', (e) => {
    if (!desktopViewing) return;
    const hitPt = canvasNormRect(surfaceEl, e.clientX, e.clientY, true);
    if (!hitPt) return; // Ignore touches that start in black letterbox/pillarbox borders!
    e.preventDefault();
    try { surfaceEl.setPointerCapture(e.pointerId); } catch (_) {}
    if (e.pointerType === 'touch' && $('clickMode').value === 'touch' && desktopManual && activeScreenId.startsWith('monitor:')) {
      if (touchSocket !== mainWs) cancelScreenTouch();
      if (mainWs?.readyState !== WebSocket.OPEN || screenFingers.size >= 10) return;
      const first = !screenFingers.size;
      touchSocket = mainWs;
      const [x, y] = hitPt;
      screenFingers.set(e.pointerId, {id: e.pointerId, x, y});
      sendScreenTouch(first ? 'start' : 'change');
      if (first) touchHeartbeat = setInterval(() => sendScreenTouch('move'), 3000);
      return;
    }
    activePointers.set(e.pointerId, { cx: e.clientX, cy: e.clientY });

    if (activePointers.size >= 2) {
      clearTimeout(longPressTimer);
      if (livePointerDown) {
        sendWsInput({ type: 'pup', x: touchStartInfo ? touchStartInfo.x : 0.5, y: touchStartInfo ? touchStartInfo.y : 0.5 });
        livePointerDown = false;
      }
      touchStartInfo = null;
      const pts = [...activePointers.values()];
      const dist = Math.hypot(pts[1].cx - pts[0].cx, pts[1].cy - pts[0].cy);
      const midX = (pts[0].cx + pts[1].cx) / 2;
      const midY = (pts[0].cy + pts[1].cy) / 2;
      pinchState = { dist: Math.max(10, dist), midX, midY, startZoom: videoZoom, startPanX: videoPanX, startPanY: videoPanY };
      return;
    }

    if (!desktopManual) return;
    const [x, y] = hitPt;
    showTouchRipple(e.clientX, e.clientY);
    const cm = $('clickMode').value === 'touch' ? 'left' : $('clickMode').value;
    touchStartInfo = { x, y, cx: e.clientX, cy: e.clientY, t: performance.now(), rightTriggered: false, moved: false, mode: cm };
    clearTimeout(longPressTimer);

    if (activeScreenId.startsWith('emu:') || cm === 'left') {
      const btn = cm === 'right' ? 'right' : 'left';
      livePointerDown = sendWsInput({ type: 'pdown', x, y, button: btn });
      lastMoveSent = performance.now();
    }

    if (activeScreenId.startsWith('monitor:') && cm === 'left') {
      longPressTimer = setTimeout(() => {
        if (touchStartInfo && !touchStartInfo.moved && activePointers.size === 1) {
          touchStartInfo.rightTriggered = true;
          if (livePointerDown) {
            sendWsInput({ type: 'pup', x: touchStartInfo.x, y: touchStartInfo.y, button: 'left' });
            livePointerDown = false;
          }
          sendWsInput({ type: 'tap', x: touchStartInfo.x, y: touchStartInfo.y, button: 'right', clicks: 1 });
          showTouchRipple(touchStartInfo.cx, touchStartInfo.cy);
        }
      }, 450);
    }
  });

  surfaceEl.addEventListener('pointermove', (e) => {
    if (screenFingers.has(e.pointerId)) {
      const [x, y] = canvasNormRect(surfaceEl, e.clientX, e.clientY);
      screenFingers.set(e.pointerId, {id: e.pointerId, x, y});
      if (!touchMoveFrame) touchMoveFrame = requestAnimationFrame(() => sendScreenTouch('move'));
      return;
    }
    if (activePointers.has(e.pointerId)) {
      activePointers.set(e.pointerId, { cx: e.clientX, cy: e.clientY });
    }
    if (pinchState && activePointers.size >= 2) {
      const pts = [...activePointers.values()];
      const dist = Math.hypot(pts[1].cx - pts[0].cx, pts[1].cy - pts[0].cy);
      const midX = (pts[0].cx + pts[1].cx) / 2;
      const midY = (pts[0].cy + pts[1].cy) / 2;
      videoZoom = pinchState.startZoom * (dist / pinchState.dist);
      videoPanX = pinchState.startPanX + (midX - pinchState.midX);
      videoPanY = pinchState.startPanY + (midY - pinchState.midY);
      applyVideoTransform();
      return;
    }
    if (!touchStartInfo || !desktopManual) return;
    if (Math.hypot(e.clientX - touchStartInfo.cx, e.clientY - touchStartInfo.cy) > 12) {
      touchStartInfo.moved = true;
      clearTimeout(longPressTimer);
    }
    if (livePointerDown) {
      const now = performance.now();
      if (now - lastMoveSent >= 16) {
        lastMoveSent = now;
        const [mx, my] = canvasNormRect(surfaceEl, e.clientX, e.clientY);
        sendWsInput({ type: 'pmove', x: mx, y: my });
      }
    }
  });

  const handlePointerEnd = (e) => {
    if (screenFingers.has(e.pointerId)) {
      if (e.type !== 'pointerup') {
        cancelScreenTouch();
      } else {
        const [x, y] = canvasNormRect(surfaceEl, e.clientX, e.clientY);
        const previous = screenFingers.get(e.pointerId);
        if (touchMoveFrame || previous.x !== x || previous.y !== y) {
          screenFingers.set(e.pointerId, {id: e.pointerId, x, y});
          sendScreenTouch('move');
        }
        screenFingers.delete(e.pointerId);
        sendScreenTouch('change');
      }
      return;
    }
    activePointers.delete(e.pointerId);
    clearTimeout(longPressTimer);
    if (pinchState) {
      if (activePointers.size < 2) pinchState = null;
      touchStartInfo = null;
      livePointerDown = false;
      return;
    }
    if (!touchStartInfo || !desktopManual || !desktopViewing) {
      if (livePointerDown) {
        sendWsInput({ type: 'pup', x: 0.5, y: 0.5 });
        livePointerDown = false;
      }
      touchStartInfo = null;
      return;
    }
    const start = touchStartInfo;
    touchStartInfo = null;
    if (start.rightTriggered) return;

    const [x2, y2] = canvasNormRect(surfaceEl, e.clientX, e.clientY);
    if (livePointerDown) {
      livePointerDown = false;
      sendWsInput({ type: 'pup', x: x2, y: y2, button: start.mode === 'right' ? 'right' : 'left' });
      return;
    }

    const payload = {
      type: 'tap',
      x: x2,
      y: y2,
      button: start.mode === 'right' ? 'right' : 'left',
      clicks: start.mode === 'double' ? 2 : 1,
    };
    if (!sendWsInput(payload)) {
      if (activeScreenId.startsWith('emu:')) {
        post('/api/emulator-tap', { serial: activeScreenId.slice(4), x: x2, y: y2 }, '');
      } else {
        post('/api/input', { kind: 'click', monitor: Number(activeScreenId.slice(8)), x: x2, y: y2, button: payload.button, clicks: payload.clicks }, '');
      }
    }
  };

  const handlePointerCancel = (e) => {
    if (screenFingers.has(e.pointerId)) {
      cancelScreenTouch();
    }
    activePointers.delete(e.pointerId);
    clearTimeout(longPressTimer);
    if (pinchState && activePointers.size < 2) pinchState = null;
    const start = touchStartInfo;
    touchStartInfo = null;
    if (livePointerDown) {
      livePointerDown = false;
      const [cx, cy] = canvasNormRect(surfaceEl, e.clientX, e.clientY);
      sendWsInput({ type: 'pup', x: cx, y: cy, button: start && start.mode === 'right' ? 'right' : 'left' });
    }
  };

  surfaceEl.addEventListener('pointerup', handlePointerEnd);
  surfaceEl.addEventListener('pointercancel', handlePointerCancel);
  surfaceEl.addEventListener('lostpointercapture', (e) => {
    if (screenFingers.has(e.pointerId)) cancelScreenTouch();
  });

  surfaceEl.addEventListener('wheel', (e) => {
    if (!desktopManual || !desktopViewing || !activeScreenId.startsWith('monitor:')) return;
    e.preventDefault();
    const [x, y] = canvasNormRect(surfaceEl, e.clientX, e.clientY);
    sendWsInput({ type: 'scroll', amount: e.deltaY < 0 ? 3 : -3, x, y });
  }, { passive: false });
}

bindSurfaceGestures($('desktopCanvas'));
bindSurfaceGestures($('desktopVideo'));

$('sendText').addEventListener('click', () => {
  if (!desktopManual) return msg('Enable touch control first');
  const txt = $('typeText').value;
  if (!txt) return;
  if (!sendWsInput({ type: 'text', text: txt })) post('/api/input', { kind: 'text', text: txt }, 'Text sent');
  $('typeText').value = '';
});

function desktopFrame() {
  // WebSocket handles live video; kept as no-op for compatibility
}

// Navigation & Global Event Delegation
let pcFilesCurrentPath = '';
let pcFilesParentPath = '';

function formatFileSize(bytes) {
  const n = Number(bytes || 0);
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

let pcPreviewCurrent = null;
let pcPreviewList = []; // Ordered list of previewable files in current directory / search
let pcPreviewIdx = -1;
let pcFilesViewMode = localStorage.getItem('fb_pcfiles_view') || (window.innerWidth <= 780 ? 'grid' : 'list');
let pcFilesLastRows = [];

const PC_IMG_EXTS = ['jpg', 'jpeg', 'png', 'webp', 'bmp', 'gif', 'tif', 'tiff'];
const PC_VID_EXTS = ['mp4', 'm4v', 'webm', 'mov', 'mkv', 'avi', 'wmv'];
const PC_AUD_EXTS = ['mp3', 'wav', 'm4a', 'ogg', 'flac', 'aac'];
const PC_TXT_EXTS = [
  'txt', 'log', 'md', 'json', 'csv', 'tsv', 'xml', 'yaml', 'yml', 'ini', 'cfg', 'conf', 'toml',
  'py', 'js', 'ts', 'jsx', 'tsx', 'java', 'kt', 'c', 'cpp', 'h', 'html', 'css', 'sql', 'sh', 'bat', 'ps1', 'iss', 'spec', 'zip',
];

function pcExtOf(name) {
  return ((name || '').split('.').pop() || '').toLowerCase();
}

function pcFileIcon(name, isDir) {
  if (isDir) return '📁';
  const ext = pcExtOf(name);
  if (PC_IMG_EXTS.includes(ext)) return '🖼️';
  if (PC_VID_EXTS.includes(ext)) return '🎬';
  if (PC_AUD_EXTS.includes(ext)) return '🎵';
  if (ext === 'pdf') return '📕';
  if (['zip', 'rar', '7z'].includes(ext)) return '🗜️';
  if (['apk', 'exe', 'msi'].includes(ext)) return '📦';
  return '📄';
}

function syncPcFilesViewBtn() {
  const b = $('pcFilesViewBtn');
  if (b) b.textContent = pcFilesViewMode === 'grid' ? '☰ List' : '⊞ Grid';
}

function highlightActivePcFile(pcPath) {
  document.querySelectorAll('#pcFilesList [data-pc-path]').forEach((el) => {
    el.classList.toggle('active', el.dataset.pcPath === pcPath);
  });
}

function renderPcPreviewStrip() {
  const strip = $('pcPreviewStrip');
  if (!strip) return;
  if (pcPreviewList.length <= 1) {
    strip.hidden = true;
    strip.innerHTML = '';
    return;
  }
  strip.hidden = false;
  strip.innerHTML = '';
  const start = Math.max(0, pcPreviewIdx - 12);
  const end = Math.min(pcPreviewList.length, pcPreviewIdx + 13);
  for (let i = start; i < end; i++) {
    const it = pcPreviewList[i];
    const ext = pcExtOf(it.name);
    const chip = document.createElement('div');
    chip.className = 'pcprev-chip' + (i === pcPreviewIdx ? ' active' : '');
    chip.title = it.name;
    if (PC_IMG_EXTS.includes(ext) || PC_VID_EXTS.includes(ext)) {
      const tUrl = `/api/pc/preview?thumb=1&path=${encodeURIComponent(it.path)}`;
      chip.innerHTML = `<img src="${tUrl}" loading="lazy" alt="">${PC_VID_EXTS.includes(ext) ? '<span class="vid-badge">▶</span>' : ''}`;
    } else {
      chip.textContent = pcFileIcon(it.name, false);
    }
    chip.addEventListener('click', () => openPcFilePreviewWeb(it.path, it.name));
    strip.appendChild(chip);
  }
  const activeChip = strip.querySelector('.pcprev-chip.active');
  if (activeChip) activeChip.scrollIntoView({ behavior: 'smooth', inline: 'center', block: 'nearest' });
}

function stepPcPreview(delta) {
  if (!pcPreviewList.length || pcPreviewIdx < 0) return;
  const next = pcPreviewIdx + delta;
  if (next < 0 || next >= pcPreviewList.length) return;
  const it = pcPreviewList[next];
  openPcFilePreviewWeb(it.path, it.name);
}

function attachPreviewImageZoom(imgEl) {
  let scale = 1;
  let tx = 0;
  let ty = 0;
  let lastTap = 0;
  let startDist = 0;
  let startScale = 1;
  let panStartX = 0;
  let panStartY = 0;
  let panning = false;

  const apply = () => {
    scale = Math.max(1, Math.min(4, scale));
    if (scale <= 1.02) { scale = 1; tx = 0; ty = 0; }
    imgEl.style.transform = `translate3d(${tx}px, ${ty}px, 0) scale(${scale})`;
    imgEl.style.cursor = scale > 1 ? 'grab' : 'zoom-in';
  };
  imgEl.addEventListener('dblclick', () => {
    scale = scale > 1.2 ? 1 : 2.3;
    tx = 0; ty = 0;
    apply();
  });
  imgEl.addEventListener('touchstart', (e) => {
    if (e.touches.length === 2) {
      startDist = Math.hypot(e.touches[0].clientX - e.touches[1].clientX, e.touches[0].clientY - e.touches[1].clientY);
      startScale = scale;
      panning = false;
    } else if (e.touches.length === 1) {
      const now = Date.now();
      if (now - lastTap < 280) {
        scale = scale > 1.2 ? 1 : 2.3;
        tx = 0; ty = 0;
        apply();
        lastTap = 0;
        return;
      }
      lastTap = now;
      if (scale > 1.05) {
        panning = true;
        panStartX = e.touches[0].clientX - tx;
        panStartY = e.touches[0].clientY - ty;
      }
    }
  }, { passive: true });
  imgEl.addEventListener('touchmove', (e) => {
    if (e.touches.length === 2 && startDist > 10) {
      e.preventDefault();
      const d = Math.hypot(e.touches[0].clientX - e.touches[1].clientX, e.touches[0].clientY - e.touches[1].clientY);
      scale = startScale * (d / startDist);
      apply();
    } else if (panning && e.touches.length === 1 && scale > 1.05) {
      e.preventDefault();
      tx = e.touches[0].clientX - panStartX;
      ty = e.touches[0].clientY - panStartY;
      apply();
    }
  }, { passive: false });
  imgEl.addEventListener('touchend', () => { panning = false; }, { passive: true });
  imgEl.dataset.zoomScale = () => scale;
  imgEl._getZoomScale = () => scale;
}

function openPcFilePreviewWeb(pcPath, dispName) {
  const panel = $('pcPreviewPanel');
  const body = $('pcPreviewBody');
  if (!panel || !body) return;
  pcPreviewCurrent = { path: pcPath, name: dispName || 'file' };
  pcPreviewIdx = pcPreviewList.findIndex((it) => it.path === pcPath);
  $('pcPreviewTitle').textContent = dispName || pcPath;
  const curItem = pcPreviewIdx >= 0 ? pcPreviewList[pcPreviewIdx] : null;
  const idxLabel = pcPreviewIdx >= 0 && pcPreviewList.length > 1 ? `${pcPreviewIdx + 1} / ${pcPreviewList.length}` : 'LIVE PREVIEW';
  if ($('pcPreviewMeta')) {
    $('pcPreviewMeta').textContent = curItem && curItem.sub ? `${idxLabel} · ${curItem.sub}` : idxLabel;
  }
  if ($('pcPreviewPrevBtn')) $('pcPreviewPrevBtn').disabled = pcPreviewIdx <= 0;
  if ($('pcPreviewNextBtn')) $('pcPreviewNextBtn').disabled = pcPreviewIdx < 0 || pcPreviewIdx >= pcPreviewList.length - 1;
  panel.hidden = false;
  highlightActivePcFile(pcPath);
  renderPcPreviewStrip();

  const ext = pcExtOf(dispName || pcPath);
  const pvUrl = `/api/pc/preview?path=${encodeURIComponent(pcPath)}`;
  const rawUrl = `/api/pc/preview?raw=1&path=${encodeURIComponent(pcPath)}`;
  const liveVidUrl = `/api/pc/video-stream?path=${encodeURIComponent(pcPath)}`;

  if (PC_IMG_EXTS.includes(ext)) {
    body.innerHTML = `<div class="pcprev-img-wrap"><img id="pcPrevImgEl" class="pcprev-img" src="${pvUrl}" alt="${esc(dispName)}"></div><p class="hint-line" style="margin:4px 0 0;">Pinch or double-tap to zoom · Swipe left/right for next</p>`;
    const imgEl = $('pcPrevImgEl');
    if (imgEl) attachPreviewImageZoom(imgEl);
    return;
  }
  if (PC_VID_EXTS.includes(ext)) {
    const streamSrc = ['mkv', 'avi', 'wmv'].includes(ext) ? liveVidUrl : rawUrl;
    body.innerHTML = `
      <video id="pcPrevVidEl" class="pcprev-vid" src="${streamSrc}" controls autoplay playsinline preload="metadata"></video>
      <div class="pcprev-vid-bar">
        <button id="pcVidBack10" class="secondary small-btn" type="button">-10s</button>
        <button id="pcVidFwd10" class="secondary small-btn" type="button">+10s</button>
        <button id="pcVidSpeed" class="secondary small-btn" type="button">1.0×</button>
        <button id="pcVidFs" class="small-btn" type="button">⛶ Fullscreen</button>
      </div>
      <p class="hint-line" style="margin:2px 0 0;">Streaming directly from PC (zero download).</p>`;
    const vid = $('pcPrevVidEl');
    if (vid) {
      const speeds = [1, 1.25, 1.5, 2];
      let spIdx = 0;
      $('pcVidBack10').onclick = () => { vid.currentTime = Math.max(0, (vid.currentTime || 0) - 10); };
      $('pcVidFwd10').onclick = () => { vid.currentTime = Math.min(vid.duration || 1e9, (vid.currentTime || 0) + 10); };
      $('pcVidSpeed').onclick = () => {
        spIdx = (spIdx + 1) % speeds.length;
        vid.playbackRate = speeds[spIdx];
        $('pcVidSpeed').textContent = `${speeds[spIdx].toFixed(spIdx === 0 ? 1 : 2).replace(/\.00$/, '.0')}×`;
      };
      $('pcVidFs').onclick = () => {
        if (vid.requestFullscreen) vid.requestFullscreen().catch(() => {});
        else if (vid.webkitEnterFullscreen) vid.webkitEnterFullscreen();
      };
      vid.onerror = () => {
        if (!vid.src.includes('/api/pc/video-stream')) {
          vid.src = liveVidUrl;
          vid.play().catch(() => {});
        }
      };
    }
    return;
  }
  if (PC_AUD_EXTS.includes(ext)) {
    body.innerHTML = `<div style="width:100%;max-width:460px;padding:18px;text-align:center;"><div style="font-size:48px;margin-bottom:10px;">🎵</div><audio src="${rawUrl}" controls autoplay style="width:100%"></audio></div>`;
    return;
  }
  if (ext === 'pdf') {
    const isAndroid = /Android/i.test(navigator.userAgent || '');
    if (isAndroid) {
      body.innerHTML = `
        <div style="text-align:center;padding:24px;">
          <div style="font-size:54px;margin-bottom:8px;">📕</div>
          <p style="margin:0 0 12px;font-weight:600;">${esc(dispName)}</p>
          <p class="hint-line" style="margin:0 0 14px;">Android WebView cannot render inline PDFs directly — open in native PDF viewer or Phone Vault.</p>
          <div class="actions" style="justify-content:center;">
            <button id="pcPdfOpenBtn" class="small-btn" type="button">Open PDF</button>
            <button id="pcPdfVaultBtn" class="secondary small-btn" type="button">Open in Native Vault</button>
          </div>
        </div>`;
      if ($('pcPdfOpenBtn')) $('pcPdfOpenBtn').onclick = () => window.open(rawUrl, '_blank');
      if ($('pcPdfVaultBtn')) $('pcPdfVaultBtn').onclick = () => {
        if (window.FarmBotNative && typeof window.FarmBotNative.openPhoneVault === 'function') {
          window.FarmBotNative.openPhoneVault('pc');
        } else {
          triggerCopyPcPathToPhone(pcPath, dispName);
        }
      };
    } else {
      body.innerHTML = `<iframe src="${rawUrl}" style="width:100%;height:66vh;border:0;border-radius:10px;background:#fff"></iframe>`;
    }
    return;
  }
  if (PC_TXT_EXTS.includes(ext)) {
    body.innerHTML = '<p class="hint-line">Loading preview...</p>';
    fetch(pvUrl, { credentials: 'same-origin' })
      .then((r) => (r.ok ? r.text() : Promise.reject(new Error('HTTP ' + r.status))))
      .then((txt) => {
        body.innerHTML = `<pre class="log-view" style="width:100%;max-height:66vh;overflow:auto;white-space:pre-wrap;margin:0;">${esc(txt)}</pre>`;
      })
      .catch((err) => {
        body.innerHTML = `<p class="hint-line">Preview failed: ${esc(err.message)}</p>`;
      });
    return;
  }
  body.innerHTML = `<div style="text-align:center;padding:24px;"><div style="font-size:46px;margin-bottom:8px;">${pcFileIcon(dispName, false)}</div><p class="hint-line">Inline preview unavailable for .${esc(ext || 'file')} — tap <strong>Open</strong> or <strong>Copy</strong> above.</p></div>`;
}

if ($('pcPreviewPrevBtn')) $('pcPreviewPrevBtn').addEventListener('click', () => stepPcPreview(-1));
if ($('pcPreviewNextBtn')) $('pcPreviewNextBtn').addEventListener('click', () => stepPcPreview(1));
if ($('pcPreviewCloseBtn')) {
  $('pcPreviewCloseBtn').addEventListener('click', () => {
    if ($('pcPreviewPanel')) $('pcPreviewPanel').hidden = true;
    if ($('pcPreviewBody')) $('pcPreviewBody').innerHTML = '';
    if ($('pcPreviewStrip')) $('pcPreviewStrip').hidden = true;
    highlightActivePcFile('');
  });
}
if ($('pcPreviewBody')) {
  let swX = 0;
  let swY = 0;
  $('pcPreviewBody').addEventListener('touchstart', (e) => {
    if (e.touches.length === 1) { swX = e.touches[0].clientX; swY = e.touches[0].clientY; }
  }, { passive: true });
  $('pcPreviewBody').addEventListener('touchend', (e) => {
    if (!e.changedTouches || e.changedTouches.length !== 1) return;
    const img = $('pcPrevImgEl');
    if (img && typeof img._getZoomScale === 'function' && img._getZoomScale() > 1.1) return;
    const dx = e.changedTouches[0].clientX - swX;
    const dy = e.changedTouches[0].clientY - swY;
    if (Math.abs(dx) > 58 && Math.abs(dx) > Math.abs(dy) * 1.4) {
      stepPcPreview(dx < 0 ? 1 : -1);
    }
  }, { passive: true });
}
document.addEventListener('keydown', (e) => {
  const panel = $('pcPreviewPanel');
  if (!panel || panel.hidden) return;
  if (e.key === 'ArrowLeft') stepPcPreview(-1);
  else if (e.key === 'ArrowRight') stepPcPreview(1);
  else if (e.key === 'Escape') $('pcPreviewCloseBtn')?.click();
});
if ($('pcFilesViewBtn')) {
  syncPcFilesViewBtn();
  $('pcFilesViewBtn').addEventListener('click', () => {
    pcFilesViewMode = pcFilesViewMode === 'grid' ? 'list' : 'grid';
    localStorage.setItem('fb_pcfiles_view', pcFilesViewMode);
    syncPcFilesViewBtn();
    renderPcFilesRows(pcFilesLastRows);
  });
}

function renderPcFilesRows(rows, onOpenDir) {
  const box = $('pcFilesList');
  if (!box) return;
  pcFilesLastRows = rows || [];
  pcPreviewList = pcFilesLastRows.filter((r) => !r.is_dir);
  box.innerHTML = '';
  const hasFiles = pcPreviewList.length > 0;
  const useGrid = pcFilesViewMode === 'grid' && hasFiles;
  box.classList.toggle('grid-mode', useGrid);
  box.classList.toggle('stack', !useGrid);
  if (!pcFilesLastRows.length) {
    box.innerHTML = '<p class="hint-line">Folder is empty.</p>';
    return;
  }
  const openDirFn = onOpenDir || ((p) => loadPcFiles(p));
  pcFilesLastRows.forEach((r) => {
    const ext = pcExtOf(r.name);
    const hasThumb = !r.is_dir && (PC_IMG_EXTS.includes(ext) || PC_VID_EXTS.includes(ext));
    const isVid = !r.is_dir && PC_VID_EXTS.includes(ext);
    const thumbHtml = hasThumb
      ? `<img src="/api/pc/preview?thumb=1&path=${encodeURIComponent(r.path)}" loading="lazy" alt="" onerror="this.remove()">${isVid ? '<span class="vid-badge">▶</span>' : ''}`
      : (r.icon || pcFileIcon(r.name, r.is_dir));

    if (useGrid) {
      const card = document.createElement('div');
      card.className = 'pcfile-card' + (pcPreviewCurrent && pcPreviewCurrent.path === r.path ? ' active' : '');
      card.dataset.pcPath = r.path;
      card.innerHTML = `
        <div class="pcfile-thumb">${thumbHtml}</div>
        <div class="pcfile-name" title="${esc(r.name)}">${esc(r.name)}</div>
        <div class="pcfile-card-foot">
          <span class="pcfile-sub">${esc(r.is_dir ? 'Folder' : (r.shortSub || r.sub))}</span>
        </div>`;
      card.addEventListener('click', () => {
        if (r.is_dir) openDirFn(r.path);
        else openPcFilePreviewWeb(r.path, r.name);
      });
      box.appendChild(card);
    } else {
      const row = document.createElement('div');
      row.className = 'pcfile-row' + (pcPreviewCurrent && pcPreviewCurrent.path === r.path ? ' active' : '');
      row.dataset.pcPath = r.path;
      row.innerHTML = `
        <div class="pcfile-thumb">${thumbHtml}</div>
        <div class="pcfile-info">
          <div class="pcfile-name">${esc(r.name)}</div>
          <div class="pcfile-sub">${esc(r.sub)}</div>
        </div>`;
      row.addEventListener('click', () => {
        if (r.is_dir) openDirFn(r.path);
        else openPcFilePreviewWeb(r.path, r.name);
      });
      const copyBtn = document.createElement('button');
      copyBtn.type = 'button';
      copyBtn.className = 'small-btn';
      copyBtn.textContent = 'Copy';
      copyBtn.addEventListener('click', (ev) => {
        ev.stopPropagation();
        triggerCopyPcPathToPhone(r.path, r.name);
      });
      row.appendChild(copyBtn);
      box.appendChild(row);
    }
  });
}
if ($('pcPreviewOpenRawBtn')) {
  $('pcPreviewOpenRawBtn').addEventListener('click', () => {
    if (!pcPreviewCurrent) return;
    window.open(`/api/pc/preview?raw=1&path=${encodeURIComponent(pcPreviewCurrent.path)}`, '_blank');
  });
}
if ($('pcPreviewCopyBtn')) {
  $('pcPreviewCopyBtn').addEventListener('click', () => {
    if (!pcPreviewCurrent) return;
    triggerCopyPcPathToPhone(pcPreviewCurrent.path, pcPreviewCurrent.name);
  });
}

function triggerCopyPcPathToPhone(pcPath, dispName) {
  if (window.FarmBotNative && typeof window.FarmBotNative.copyFromPc === 'function') {
    window.FarmBotNative.copyFromPc(pcPath, dispName || 'item');
    return;
  }
  const a = document.createElement('a');
  a.href = `/api/pc/download?path=${encodeURIComponent(pcPath)}`;
  a.download = dispName || 'download';
  document.body.appendChild(a);
  a.click();
  a.remove();
}

async function loadPcFiles(dirPath = '') {
  const box = $('pcFilesList');
  if (!box) return;
  pcFilesCurrentPath = dirPath || '';
  $('pcFilesPath').textContent = pcFilesCurrentPath || 'My PC Drives & Quick Folders';
  $('pcFilesUpBtn').hidden = !pcFilesCurrentPath;
  $('pcCopyCurDirBtn').hidden = !pcFilesCurrentPath;
  box.innerHTML = '<p class="hint-line">Loading PC directory...</p>';
  try {
    const url = pcFilesCurrentPath
      ? `/api/pc/files?path=${encodeURIComponent(pcFilesCurrentPath)}`
      : '/api/pc/drives';
    const data = await api(url);
    pcFilesParentPath = data.parent || '';
    box.innerHTML = '';
    const rows = [];
    if (!pcFilesCurrentPath) {
      (data.shortcuts || []).forEach((s) => rows.push({ name: s.name, path: s.path, is_dir: true, sub: s.path, icon: '📁' }));
      (data.drives || []).forEach((d) => rows.push({
        name: d.name, path: d.path, is_dir: true,
        sub: d.total ? `${formatFileSize(d.free)} free of ${formatFileSize(d.total)}` : d.path, icon: '💾',
      }));
    } else {
      (data.entries || []).forEach((e) => rows.push({
        name: e.name, path: e.path, is_dir: !!e.is_dir,
        sub: e.is_dir ? 'Folder · Tap to open' : formatFileSize(e.size),
        shortSub: e.is_dir ? 'Folder' : formatFileSize(e.size),
        icon: pcFileIcon(e.name, !!e.is_dir),
      }));
    }
    renderPcFilesRows(rows, (p) => loadPcFiles(p));
  } catch (err) {
    box.innerHTML = `<p class="hint-line">Failed to browse PC: ${esc(err.message)}</p>`;
  }
}

async function searchPcFilesWeb() {
  const box = $('pcFilesList');
  const q = ($('pcFilesSearchInput')?.value || '').trim();
  if (!box) return;
  if (!q) {
    if ($('pcFilesSearchClearBtn')) $('pcFilesSearchClearBtn').hidden = true;
    loadPcFiles(pcFilesCurrentPath);
    return;
  }
  if ($('pcFilesSearchClearBtn')) $('pcFilesSearchClearBtn').hidden = false;
  $('pcFilesPath').textContent = `Search "${q}" in ${pcFilesCurrentPath || 'My PC'}`;
  box.innerHTML = `<p class="hint-line">Searching PC for "${esc(q)}"...</p>`;
  try {
    const data = await api(`/api/pc/search?q=${encodeURIComponent(q)}&path=${encodeURIComponent(pcFilesCurrentPath)}`);
    const entries = data.entries || [];
    if (!entries.length) {
      box.innerHTML = `<p class="hint-line">No PC folders or files matched "${esc(q)}".</p>`;
      return;
    }
    const rows = entries.map((e) => ({
      name: e.name,
      path: e.path,
      is_dir: !!e.is_dir,
      sub: `${e.is_dir ? 'Folder' : formatFileSize(e.size)}${e.parent ? ' · ' + e.parent : ''}`,
      shortSub: e.is_dir ? 'Folder' : formatFileSize(e.size),
      icon: pcFileIcon(e.name, !!e.is_dir),
    }));
    renderPcFilesRows(rows, (p) => {
      if ($('pcFilesSearchInput')) $('pcFilesSearchInput').value = '';
      if ($('pcFilesSearchClearBtn')) $('pcFilesSearchClearBtn').hidden = true;
      loadPcFiles(p);
    });
  } catch (err) {
    box.innerHTML = `<p class="hint-line">Search failed: ${esc(err.message)}</p>`;
  }
}

if ($('pcFilesSearchBtn')) {
  $('pcFilesSearchBtn').addEventListener('click', () => searchPcFilesWeb());
}
if ($('pcFilesSearchInput')) {
  $('pcFilesSearchInput').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') searchPcFilesWeb();
  });
}
if ($('pcFilesSearchClearBtn')) {
  $('pcFilesSearchClearBtn').addEventListener('click', () => {
    if ($('pcFilesSearchInput')) $('pcFilesSearchInput').value = '';
    $('pcFilesSearchClearBtn').hidden = true;
    loadPcFiles(pcFilesCurrentPath);
  });
}

if ($('openPhoneVaultBtn')) {
  $('openPhoneVaultBtn').addEventListener('click', () => {
    if (window.FarmBotNative && typeof window.FarmBotNative.openPhoneVault === 'function') {
      window.FarmBotNative.openPhoneVault('vault');
    } else {
      msg('Phone Vault is available inside the Android APK (permanent offline storage).');
    }
  });
}
if ($('pcFilesUpBtn')) {
  $('pcFilesUpBtn').addEventListener('click', () => loadPcFiles(pcFilesParentPath));
}
if ($('pcFilesRefreshBtn')) {
  $('pcFilesRefreshBtn').addEventListener('click', () => loadPcFiles(pcFilesCurrentPath));
}
if ($('pcCopyCurDirBtn')) {
  $('pcCopyCurDirBtn').addEventListener('click', () => {
    if (!pcFilesCurrentPath) return;
    const parts = pcFilesCurrentPath.replace(/[\\/]+$/, '').split(/[\\/]/);
    triggerCopyPcPathToPhone(pcFilesCurrentPath, parts[parts.length - 1] || 'Folder');
  });
}
if ($('pcGrabSelBtn')) {
  $('pcGrabSelBtn').addEventListener('click', async () => {
    try {
      const res = await api('/api/pc/selection');
      const items = res.items || [];
      if (!items.length) {
        msg('No file/folder selected in Windows Explorer (or press Ctrl+C on PC).');
        return;
      }
      items.forEach((it) => triggerCopyPcPathToPhone(it.path, it.name));
      msg(`Copying ${items.length} selected item(s) to Phone!`);
    } catch (err) {
      msg('Selection check failed: ' + err.message);
    }
  });
}

async function loadPcOverview() {
  if (!$('pcSpecMetrics')) return;
  try {
    const d = await api('/api/pc/overview');
    if ($('pcOverviewTitle')) $('pcOverviewTitle').textContent = `${d.hostname || 'My PC'} · Live Specs`;
    const battVal = d.battery_percent != null
      ? `${d.battery_percent}%${d.battery_charging ? ' ⚡ Charging' : (d.battery_plugged ? ' 🔌 Plugged' : ' 🔋 Battery')}`
      : 'Desktop AC';
    const cpuVal = d.cpu_percent != null ? `${d.cpu_percent}%` : '—';
    const ramVal = d.ram_total_gb != null ? `${d.ram_used_gb} / ${d.ram_total_gb} GB (${d.ram_percent}%)` : '—';
    const mons = d.monitors || [];
    const monVal = mons.length ? mons.map(m => `${m.width}×${m.height}`).join(' + ') : '1 Display';
    if ($('v8TilePcSub')) {
      $('v8TilePcSub').textContent = mons.length ? `${mons.length} monitor${mons.length > 1 ? 's' : ''}` : 'Monitors & touch';
    }
    $('pcSpecMetrics').innerHTML = `
      <div class="metric"><small>Battery / Power</small><strong>${esc(battVal)}</strong></div>
      <div class="metric"><small>CPU Load</small><strong>${esc(cpuVal)}</strong></div>
      <div class="metric"><small>RAM Memory</small><strong>${esc(ramVal)}</strong></div>
      <div class="metric"><small>Displays (${mons.length})</small><strong>${esc(monVal)}</strong></div>`;
    const img = $('pcOverviewMonitorImg');
    if (img && page === 'pcoverview' && img.complete && !document.hidden &&
        img.getBoundingClientRect().top < innerHeight && img.getBoundingClientRect().bottom > 0) {
      img.src = `/api/desktop?monitor=0&quality=720&t=${Date.now()}`;
    }
    const list = $('pcOpenWindowsList');
    if (list) {
      const wins = d.open_windows || [];
      list.innerHTML = wins.length ? wins.map(w => `
        <div class="toolbar" style="border-bottom:1px solid var(--line);padding:6px 0;">
          <span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${w.active ? '🟢 ' : '🪟 '}${esc(w.title)}</span>
          <button type="button" class="secondary small-btn" data-focus-hwnd="${w.hwnd}">Focus</button>
        </div>`).join('') : '<p class="hint-line">No open windows detected.</p>';
    }
  } catch (err) {
    if ($('pcOpenWindowsList')) $('pcOpenWindowsList').innerHTML = `<p class="hint-line">${esc(err.message)}</p>`;
  }
}
if ($('pcOverviewRefresh')) $('pcOverviewRefresh').addEventListener('click', () => loadPcOverview());
if ($('pcOverviewOpenMon1')) $('pcOverviewOpenMon1').addEventListener('click', () => openScreenInConsole('monitor:0', true));
if ($('pcOverviewMon2Btn')) $('pcOverviewMon2Btn').addEventListener('click', () => openScreenInConsole('monitor:1', true));
if ($('pcOverviewMonitorImg')) $('pcOverviewMonitorImg').addEventListener('click', () => openScreenInConsole('monitor:0', true));
if ($('pcOpenWindowsList')) {
  $('pcOpenWindowsList').addEventListener('click', async (ev) => {
    const btn = ev.target.closest('[data-focus-hwnd]');
    if (!btn) return;
    await post('/api/pc/focus-window', { hwnd: Number(btn.dataset.focusHwnd) }, 'Brought window to front');
    setTimeout(loadPcOverview, 400);
  });
}

let v8LastNavGroup = 'home';
const V8_PAGE_GROUP = {
  pcoverview: 'home',
  gamingroom: 'play',
  desktop: 'pc',
  previews: 'pc',
  overview: 'farm',
  accounts: 'farm',
  strategy: 'farm',
  analytics: 'farm',
  pcfiles: 'more',
  more: 'more',
  settingsHub: 'more',
  resources: 'more',
  reports: 'more',
  diagnostics: 'more',
};

function syncV8Navigation(activePage, groupHint) {
  let grp = groupHint || V8_PAGE_GROUP[activePage];
  if (!grp) grp = (v8LastNavGroup === 'more' ? 'more' : 'farm');
  v8LastNavGroup = grp;
  document.querySelectorAll('#nav [data-v8-group]').forEach((btn) => {
    const railPage = ['resources','settingsHub','pcfiles'].includes(activePage) && window.matchMedia('(min-width:769px)').matches;
    btn.classList.toggle('active', !railPage && btn.dataset.v8Group === grp);
  });
  const subnav = $('v8Subnav');
  if (subnav) {
    const showSub = grp === 'pc' || grp === 'farm' || (grp === 'more' && activePage !== 'more');
    subnav.hidden = !showSub;
    subnav.querySelectorAll('button[data-sub-group]').forEach((btn) => {
      const matchGrp = btn.dataset.subGroup === grp;
      btn.hidden = !matchGrp;
      btn.classList.toggle('active', matchGrp && btn.dataset.page === activePage);
    });
  }
  document.querySelectorAll('.v8-rail-foot [data-page]').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.page === activePage);
  });
}

function switchPage(nextPage, groupHint) {
  if (page === 'desktop' && nextPage !== 'desktop' && desktopViewing) {
    stopDesktopStream();
  }
  if (page === 'previews' && nextPage !== 'previews') {
    stopAllPreviewStreams();
  }
  if (nextPage === 'resources' && !resourceAdmin()) return msg('PC resources require admin access');
  if (page === 'resources' && nextPage !== page) {
    $('resourceApps').replaceChildren();
    $('scanNote').textContent = 'Check the six largest private working sets. This leaves all apps running.';
  }
  page = nextPage;
  document.querySelectorAll('.page').forEach((p) => (p.hidden = p.id !== page));
  document.querySelectorAll('[data-page]').forEach((btn) => {
    if (btn.closest('#nav') || btn.closest('#v8Subnav')) return;
    btn.classList.toggle('active', btn.dataset.page === page);
  });
  syncV8Navigation(page, groupHint);
  if (page === 'pcoverview') {
    loadPcOverview();
    updateV8HomeHub(true);
  }
  if (page === 'gamingroom') loadGamingRoom();
  if (page === 'overview') {
    renderOverview();
    refreshLdplayer(false);
  }
  if (page === 'previews') renderPreviewsTab(true);
  if (page === 'accounts' && (!settingsDirty || settingsLoadedSerial !== $('accountSelect').value)) {
    loadSettings();
  }
  if (page === 'strategy') loadStrategy(false);
  if (page === 'analytics') {
    renderAnalytics();
    refreshChart(true);
    loadHighlights();
  }
  if (page === 'desktop') {
    fetchScreensList().then(() => {
      if (desktopViewing) startDesktopView();
    });
  }
  if (page === 'pcfiles') loadPcFiles(pcFilesCurrentPath);
  if (page === 'logs') refreshCaptureGallery(false);
  if (page === 'diagnostics') loadDiagnostics(false);
  if (page === 'reports') refreshSessionReportsPanel();
  if (page === 'more') checkLink();
  if (page === 'resources') {
    window.scrollTo(0,0);
    renderResourcePanel(null, null);
    refreshResources();
  }
  if (page === 'settingsHub') {
    window.scrollTo(0, 0);
    loadStreamSettings();
  }
  refresh();
}

document.addEventListener('click', async (e) => {
  const spellRow = e.target.closest('[data-select-spell]');
  if (spellRow && !e.target.closest('button')) {
    selectedSpellIdx = Number(spellRow.dataset.selectSpell);
    setStrategyMode('spell');
    renderPlanList();
    return;
  }

  const capCard = e.target.closest('[data-view-cap]');
  if (capCard) {
    openModal({
      title: capCard.dataset.capName || 'Error screenshot',
      message: 'Full 1920×1080 error/debug capture from worker:',
      bodyHtml: `<img class="lightbox-img" src="${esc(capCard.dataset.viewCap)}" alt="">`,
      confirmText: 'Close',
    });
    return;
  }

  const btn = e.target.closest('button');
  if (!btn) return;

  if (btn.dataset.releaseHuman) {
    post('/api/release-human', { serial: btn.dataset.releaseHuman }, 'Bot resumed');
    return;
  }
  if (btn.dataset.switchScreen) {
    switchActiveScreen(btn.dataset.switchScreen);
    return;
  }
  if (btn.dataset.openConsole) {
    openScreenInConsole(btn.dataset.openConsole, false);
    return;
  }
  if (btn.dataset.openConsoleFs) {
    openScreenInConsole(btn.dataset.openConsoleFs, true);
    return;
  }

  if (btn.dataset.ldAct) {
    const idx = Number(btn.dataset.ldIdx);
    const act = btn.dataset.ldAct;
    const ok = await openModal({
      title: `LDPlayer ${act}`,
      message: `Confirm ${act} on LDPlayer instance #${idx}?`,
      confirmText: act.charAt(0).toUpperCase() + act.slice(1),
      danger: act === 'quit',
    });
    if (!ok) return;
    await post('/api/ldplayer', { index: idx, action: act }, `LDPlayer ${act} requested`);
    setTimeout(() => refreshLdplayer(true), 2500);
    return;
  }

  if (btn.dataset.page) {
    switchPage(btn.dataset.page, btn.dataset.subGroup || btn.dataset.v8Group || null);
    return;
  }
  if (btn.dataset.mode) {
    setStrategyMode(btn.dataset.mode);
    return;
  }
  if (btn.dataset.saveName) {
    const serial = btn.dataset.saveName;
    const card = overviewCardsBuilt.get(serial);
    const nameVal = card ? card.querySelector('[data-field="nameInput"]').value : '';
    post('/api/rename', { serial, name: nameVal }, 'Account name saved');
    return;
  }
  if (btn.dataset.openSettings) {
    $('accountSelect').value = btn.dataset.openSettings;
    switchPage('accounts');
    loadSettings();
    return;
  }
  if (btn.dataset.clearPending) {
    const serial = btn.dataset.clearPending;
    const ok = await openModal({
      title: 'Clear unverified wall purchase?',
      message: `Only confirm after you have checked ${serial} in-game and verified your gold/elixir balances and wall state.`,
      confirmText: 'Clear pending marker',
      danger: true,
    });
    if (ok) post('/api/clear-pending', { serial, confirm: true }, 'Pending marker cleared');
    return;
  }
  if (btn.dataset.rmTroop != null && strategy) {
    strategy.troop_points.splice(Number(btn.dataset.rmTroop), 1);
    renderPlanList();
    drawStrategy();
    return;
  }
  if (btn.dataset.heroMove && strategy && Array.isArray(strategy.hero_order)) {
    const [idxStr, deltaStr] = btn.dataset.heroMove.split(':');
    const idx = Number(idxStr);
    const dst = idx + Number(deltaStr);
    if (dst >= 0 && dst < strategy.hero_order.length) {
      const tmp = strategy.hero_order[idx];
      strategy.hero_order[idx] = strategy.hero_order[dst];
      strategy.hero_order[dst] = tmp;
      renderPlanList();
    }
    return;
  }
  if (btn.dataset.heroDelay && strategy) {
    strategy.hero_deploy_delay = Number(btn.dataset.heroDelay);
    renderPlanList();
    return;
  }
  if (btn.dataset.rmRef && strategy) {
    const [kind, idxStr] = btn.dataset.rmRef.split(':');
    const res = await post('/api/delete-ref', { serial: strategySerial, kind, index: Number(idxStr) }, 'Reference removed');
    if (res && res.profile) {
      const prevOrder = strategy ? strategy.hero_order : null;
      const prevDelay = strategy ? strategy.hero_deploy_delay : null;
      const prevTroops = strategy ? strategy.troop_points : null;
      const prevHeroPt = strategy ? strategy.hero_point : null;
      const prevSiegePt = strategy ? strategy.siege_point : null;
      strategy = JSON.parse(JSON.stringify(res.profile));
      if (Array.isArray(prevOrder) && prevOrder.length) strategy.hero_order = prevOrder;
      if (Number.isFinite(Number(prevDelay))) strategy.hero_deploy_delay = Number(prevDelay);
      if (Array.isArray(prevTroops) && prevTroops.length) strategy.troop_points = prevTroops;
      if (Array.isArray(prevHeroPt) && prevHeroPt.length === 2) strategy.hero_point = prevHeroPt;
      if (Array.isArray(prevSiegePt) && prevSiegePt.length === 2) strategy.siege_point = prevSiegePt;
      selectedSpellIdx = Math.min(selectedSpellIdx, Math.max(0, strategy.spells.length - 1));
      $('spells').value = JSON.stringify(strategy.spells, null, 2);
      renderPlanList();
      drawStrategy();
    }
    return;
  }
  if (btn.dataset.act) {
    const action = btn.dataset.act;
    const serial = btn.dataset.serial;
    if (action === 'start' || action === 'resume') {
      const ok = await openModal({
        title: action === 'start' ? 'Start worker(s)?' : 'Resume worker(s)?',
        message: `Confirm ${action} for ${serial === 'all' ? 'both accounts' : serial}. Run and test-wall modes can perform attacks and spend gold/elixir.`,
        confirmText: action === 'start' ? 'Start' : 'Resume',
      });
      if (!ok) return;
    } else if (action === 'force_stop') {
      const ok = await openModal({
        title: 'Emergency Force Stop',
        message: `Immediately terminate ${serial}? If a wall upgrade was in progress, inspect balances before restarting.`,
        confirmText: 'Force stop now',
        danger: true,
      });
      if (!ok) return;
    }
    post('/api/action', { serial, action }, `${action.replace('_', ' ')} requested`);
    return;
  }
  if (btn.dataset.key) {
    if (!desktopManual) return msg('Enable touch control first');
    if (!sendWsInput({ type: 'key', key: btn.dataset.key })) {
      post('/api/input', { kind: 'key', key: btn.dataset.key }, '');
    }
    return;
  }
  if (btn.dataset.scroll) {
    if (!desktopManual) return msg('Enable touch control first');
    if (!sendWsInput({ type: 'scroll', amount: Number(btn.dataset.scroll) })) {
      post('/api/input', { kind: 'scroll', amount: Number(btn.dataset.scroll) }, '');
    }
    return;
  }
  if (btn.dataset.hot) {
    if (!desktopManual) return msg('Enable touch control first');
    if (!sendWsInput({ type: 'hotkey', keys: btn.dataset.hot.split(',') })) {
      post('/api/input', { kind: 'hotkey', keys: btn.dataset.hot.split(',') }, '');
    }
  }
});

// Form & Select Listeners
$('pairForm').addEventListener('submit', async (e) => {
  e.preventDefault();
  try {
    await api('/api/pair', { token: $('token').value.trim() });
    $('token').value = '';
    if (window.FarmBotNative && typeof window.FarmBotNative.onPaired === 'function') {
      try { window.FarmBotNative.onPaired(); } catch (_) {}
    }
    $('pair').hidden = true;
    await refresh();
  } catch (err) {
    msg(err.message);
  }
});

$('accountSelect').addEventListener('change', async () => {
  const nextSerial = $('accountSelect').value;
  if (settingsDirty && settingsLoadedSerial && nextSerial !== settingsLoadedSerial) {
    const ok = await openModal({
      title: 'Discard unsaved settings?',
      message: 'You have unsaved account settings changes. Switching accounts will discard them.',
      confirmText: 'Discard & Switch',
      danger: true,
    });
    if (!ok) {
      $('accountSelect').value = settingsLoadedSerial;
      return;
    }
  }
  loadSettings();
});
$('strategySelect').addEventListener('change', () => loadStrategy(true));
$('scope').addEventListener('change', async () => {
  await refresh();
  await refreshChart(true);
});
$('logSelect').addEventListener('change', refresh);

// Bound the entire read, including JSON decoding. A stalled poll otherwise
// holds busy forever and suppresses every subsequent refresh.
async function pollDashboard(path) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 8000);
  try {
    return await api(path, undefined, controller.signal);
  } finally {
    clearTimeout(timeout);
  }
}

$('pcRetry').addEventListener('click', refresh);

// Main Polling Loop
async function refresh() {
  if (busy) return;
  busy = true;
  const waiting = $('app').hidden && $('pair').hidden && $('handoff').hidden;
  if (waiting) {
    $('pcWait').hidden = false;
    $('pcRetry').disabled = true;
    $('pcRetry').textContent = 'Retrying...';
  }
  let receivedStatus = false;
  try {
    const scope = $('scope').value || 'Current reset period';
    const live = !document.hidden && ['pcoverview','gamingroom','settingsHub','resources'].includes(page);
    data = await pollDashboard('/api/status?scope=' + encodeURIComponent(scope) + (live ? '&live=1' : ''));
    receivedStatus = true;
    $('pcWait').hidden = true;
    setConnection('ok', 'PC connected');
    $('pair').hidden = true;
    $('app').hidden = false;
    if (live) {
      lastLiveAt = Date.now();
      renderLiveCards(data.live);
    }
    if (!linkSamples.length && !linkFailed) checkLink();
    const heldAccounts = data.accounts.filter((a) => a.running && a.human_hold > 0);
    $('humanHoldBanner').hidden = heldAccounts.length === 0;
    $('fsResumeBotBtn').hidden = heldAccounts.length === 0;
    if (heldAccounts.length > 0) {
      const maxRem = Math.ceil(Math.max(...heldAccounts.map((a) => a.human_hold)));
      $('humanHoldText').textContent = `Human touch active — holding worker(s) (${maxRem}s left before auto-resume)`;
    }
    $('sleepBadge').hidden = !data.sleep_guard_active;
    const perms = data.access_perms || {};
    const isAdmin = data.access_role === 'control' || !!perms.admin;
    const isGamingBuddyOnly = !isAdmin && !!perms.gaming_buddy && !perms.pc_control && !perms.bot_control && !perms.files;
    const isViewOnly = !isAdmin && !perms.pc_control && !perms.bot_control && !perms.files && !perms.gaming_buddy;
    document.body.classList.toggle('view-only', isViewOnly);
    document.body.classList.toggle('gaming-buddy-only', isGamingBuddyOnly);
    document.body.classList.toggle('guest-restricted', !isAdmin);
    document.body.classList.toggle('guest-no-files', !isAdmin && !perms.files);
    document.body.classList.toggle('guest-no-bot', !isAdmin && !perms.bot_control);
    document.body.classList.toggle('guest-no-pc', !isAdmin && !perms.pc_control);
    if (!isAdmin && page === 'resources') switchPage(isGamingBuddyOnly ? 'gamingroom' : 'more');
    if (isGamingBuddyOnly && page !== 'gamingroom') {
      switchPage('gamingroom');
    } else {
      // If guest does NOT have CoC Bot permission, hide all CoC pages (BotFarm/Accounts/Strategy/Analytics/Logs/Diagnostics)
      if (!isAdmin && !perms.bot_control && ['overview', 'accounts', 'strategy', 'analytics', 'logs', 'diagnostics'].includes(page)) {
        switchPage('pcoverview');
      }
      if (!isAdmin && !perms.files && page === 'pcfiles') {
        switchPage('desktop');
      }
    }
    const vb = $('viewOnlyBanner');
    if (vb) {
      vb.hidden = isAdmin;
      if (!isAdmin) {
        const list = isGamingBuddyOnly
          ? '🎮 Gaming Buddy (Game Screen + Controller Only)'
          : ['Screen Share', perms.pc_control && 'PC Control', perms.bot_control && 'CoC Bot', perms.files && 'PC Files', perms.gaming_buddy && 'Gaming Room'].filter(Boolean).join(' + ');
        vb.textContent = `Guest Access (${list}) — managed by Main Admin.`;
      }
    }
    renderLiveAccessPrompt(isAdmin ? (data.pending_requests || []) : []);
    if (!isAdmin && !perms.pc_control) desktopManual = false;
    $('footerText').textContent = `FarmBot ${data.version} · Verified ledger accounting`;

    const labels = data.accounts.map((a) => `${a.name} · ${a.serial}`);
    const serials = data.accounts.map((a) => a.serial);
    syncSelect('accountSelect', labels, serials);
    syncSelect('strategySelect', labels, serials);
    syncSelect('logSelect', [...labels, 'Host System Log (PC)'], [...serials, '__host__']);
    syncSelect('scope', data.periods);

    if (!document.hidden && page === 'pcoverview') {
      loadPcOverview();
      updateV8HomeHub(false);
    }
    if (!document.hidden && page === 'gamingroom') loadGamingRoom();
    if (!document.hidden && page === 'resources') refreshResources();
    if (page === 'overview') {
      renderOverview();
      refreshLdplayer(false);
    }
    if (page === 'previews') renderPreviewsTab();
    if (page === 'accounts') {
      if (!$('settings').children.length) {
        loadSettings();
      } else {
        const cur = getAccount($('accountSelect').value);
        if (cur) {
          $('accountRunningBadge').hidden = !cur.running;
          const submitBtn = $('settings').querySelector('button[type="submit"]');
          if (submitBtn) submitBtn.disabled = !!cur.running;
        }
      }
    }
    if (page === 'strategy' && !strategy) loadStrategy(true);
    if (page === 'analytics') {
      renderAnalytics();
      refreshChart(false);
    }
    if (page === 'logs') {
      const sel = $('logSelect').value;
      const logRes = sel === '__host__'
        ? await pollDashboard('/api/host-log?lines=400')
        : await pollDashboard('/api/log?serial=' + encodeURIComponent(sel));
      lastLogLines = logRes.lines || [];
      renderLogs();
      refreshCaptureGallery(false);
    }
  } catch (e) {
    if (e.message === 'Pair with PC') return;
    if (receivedStatus) {
      console.error('Dashboard refresh failed', e);
      msg('Could not refresh this view. Retrying automatically.');
      return;
    }
    setConnection('err', e.name === 'AbortError' ? 'PC timed out' : 'Disconnected');
    renderLiveCards(null);
    if (page === 'resources') renderResourcePanel(null, null);
    if (waiting && $('pair').hidden) {
      $('pcWaitTitle').textContent = 'PC status unavailable';
      $('pcWaitDetail').textContent = 'Retrying automatically. Check that FarmBot is running on your PC.';
      $('pcRetry').hidden = false;
    }
  } finally {
    $('pcRetry').disabled = false;
    $('pcRetry').textContent = 'Retry now';
    busy = false;
  }
}

window.addEventListener('resize', () => {
  if (page === 'analytics' && chartCache) drawLootChart(chartCache);
});

window.addEventListener('online', () => {
  setConnection('', 'Reconnecting...');
  refresh();
  if (desktopViewing && page === 'desktop') startDesktopView();
  if (previewStreaming && page === 'previews') renderPreviewsTab(true);
});

document.addEventListener('visibilitychange', () => {
  if (!document.hidden) {
    refresh();
    if (desktopViewing && page === 'desktop') startDesktopView();
    if (previewStreaming && page === 'previews') renderPreviewsTab(true);
  }
});

// 1-Tap Magic Link auto-pairing + Smart Android Handoff (Open in App vs Continue in Chrome)
async function completeAutoPair(autoToken) {
  try {
    await api('/api/pair', { token: autoToken.trim() });
    if ($('handoff')) $('handoff').hidden = true;
    if (window.FarmBotNative && typeof window.FarmBotNative.onPaired === 'function') {
      window.FarmBotNative.onPaired();
    }
    $('pair').hidden = true;
  } catch (e) {
    if ($('handoff')) $('handoff').hidden = true;
    // If already paired with a valid session cookie, silently continue instead of showing an error
    let alreadyAuthed = false;
    try {
      const sess = await fetch('/api/session', { credentials: 'same-origin' });
      alreadyAuthed = sess.ok;
    } catch (_) {}
    if (!alreadyAuthed) {
      msg('This one-time invite link was already used or expired — tap "Request Access from Admin" below.');
    }
  } finally {
    // Always strip ?pair= from the URL so refreshing never retries a dead 1-use token
    try { history.replaceState({}, document.title, window.location.pathname); } catch (_) {}
  }
  refresh();
}

async function bootstrap() {
  const params = new URLSearchParams(window.location.search);
  const autoToken = params.get('pair');
  const isAndroidBrowser = /Android/i.test(navigator.userAgent || '') && !window.FarmBotNative;
  if (autoToken && isAndroidBrowser && $('handoff')) {
    $('handoff').hidden = false;
    $('pair').hidden = true;
    $('app').hidden = true;
    setConnection('', 'Choose App or Browser');
    const cleanOrigin = window.location.origin;
    const intentUrl = `intent://connect?u=${encodeURIComponent(cleanOrigin)}&k=${encodeURIComponent(autoToken.trim())}#Intent;scheme=farmbot5;package=com.personal.farmbot5;end`;
    $('handoffOpenAppBtn').onclick = () => {
      window.location.href = intentUrl;
    };
    $('handoffBrowserBtn').onclick = async () => {
      $('handoffBrowserBtn').disabled = true;
      $('handoffBrowserBtn').textContent = 'Connecting...';
      await completeAutoPair(autoToken);
      setInterval(refresh, 2000);
      setInterval(desktopFrame, 550);
    };
    return;
  }
  if (autoToken) {
    await completeAutoPair(autoToken);
  }
  setInterval(refresh, 2000);
  setInterval(desktopFrame, 550);
  refresh();
}
// ==================== GAMING ROOM (SINGLE PLAYER & LOCAL MULTIPLAYER CO-OP) ====================
let gamingRoomState = null;
let gamingBrowseCurPath = '';
let latestBuddyInvite = null;
let gamingJoinedRoom = '';
let gamingDraftGame = { path: '', name: '' };
let gamingUserPickedTarget = false;
let grRemoteGpuBoostDirty = false;
let browserGpRaf = 0;
let browserGpLastSend = 0;
let browserGpPrevMask = -1;

function openGamingFullscreen() {
  const mon = (gamingRoomState && gamingRoomState.monitor) || 'monitor:1';
  const seat = (gamingRoomState && gamingRoomState.my_seat) || 0;
  const preset = getV8StreamPreset();
  const q = preset.quality || '1080';
  const f = preset.fps || 60;
  if (window.FarmBotNative && typeof window.FarmBotNative.openGamingConsole === 'function') {
    stopAllPreviewStreams();
    window.FarmBotNative.openGamingConsole(mon, q, f, seat);
    return;
  }
  if (window.FarmBotNative && typeof window.FarmBotNative.openNativeConsole === 'function') {
    stopAllPreviewStreams();
    window.FarmBotNative.openNativeConsole(mon, q, f);
    return;
  }
  openScreenInConsole(mon, true);
}

function detectBrowserGamepadInfo() {
  try {
    if (window.FarmBotNative && typeof window.FarmBotNative.getDetectedGamepad === 'function') {
      const nat = JSON.parse(window.FarmBotNative.getDetectedGamepad() || '{}');
      if (nat && nat.type === 'physical' && nat.name) {
        return { type: 'physical', name: nat.name };
      }
    }
  } catch (_) {}
  try {
    const gps = navigator.getGamepads ? Array.from(navigator.getGamepads()).filter(Boolean) : [];
    if (gps.length > 0) return { type: 'physical', name: gps[0].id || 'Controller' };
  } catch (_) {}
  return { type: 'touch_pad', name: 'On-Screen Xbox Pad / Mobile' };
}

function readBrowserGamepadState() {
  const gps = navigator.getGamepads ? Array.from(navigator.getGamepads()).filter(Boolean) : [];
  if (!gps.length) return null;
  const gp = gps[0];
  const b = gp.buttons || [];
  const ax = gp.axes || [];
  const pressed = (idx) => !!(b[idx] && (b[idx].pressed || b[idx].value > 0.5));
  let mask = 0;
  const labels = [];
  if (pressed(12)) { mask |= (1 << 0); labels.push('UP'); }
  if (pressed(13)) { mask |= (1 << 1); labels.push('DN'); }
  if (pressed(14)) { mask |= (1 << 2); labels.push('LT'); }
  if (pressed(15)) { mask |= (1 << 3); labels.push('RT'); }
  if (pressed(9))  { mask |= (1 << 4); labels.push('START'); }
  if (pressed(8))  { mask |= (1 << 5); labels.push('BACK'); }
  if (pressed(10)) { mask |= (1 << 6); labels.push('L3'); }
  if (pressed(11)) { mask |= (1 << 7); labels.push('R3'); }
  if (pressed(4))  { mask |= (1 << 8); labels.push('LB'); }
  if (pressed(5))  { mask |= (1 << 9); labels.push('RB'); }
  if (pressed(16)) { mask |= (1 << 10); labels.push('GUIDE'); }
  if (pressed(0))  { mask |= (1 << 12); labels.push('A'); }
  if (pressed(1))  { mask |= (1 << 13); labels.push('B'); }
  if (pressed(2))  { mask |= (1 << 14); labels.push('X'); }
  if (pressed(3))  { mask |= (1 << 15); labels.push('Y'); }
  const curve = (v) => {
    const av = Math.abs(v || 0);
    if (av <= 0.08) return 0;
    const n = (av - 0.08) / 0.92;
    return (v < 0 ? -1 : 1) * Math.pow(Math.min(1, n), 1.35);
  };
  const lx = curve(ax[0] || 0), ly = curve(ax[1] || 0);
  const rx = curve(ax[2] || 0), ry = curve(ax[3] || 0);
  const lt = b[6] ? Math.max(0, Math.min(1, b[6].value || 0)) : 0;
  const rt = b[7] ? Math.max(0, Math.min(1, b[7].value || 0)) : 0;
  if (lt > 0.15) labels.push(`LT ${Math.round(lt * 100)}%`);
  if (rt > 0.15) labels.push(`RT ${Math.round(rt * 100)}%`);
  if (Math.hypot(lx, ly) > 0.18) labels.push('L-Stick');
  if (Math.hypot(rx, ry) > 0.18) labels.push('R-Stick');
  return { id: gp.id || 'Controller', mask, lx, ly, rx, ry, lt, rt, labels };
}

function startBrowserGamepadMonitor() {
  if (browserGpRaf) return;
  const loop = () => {
    browserGpRaf = requestAnimationFrame(loop);
    const st = readBrowserGamepadState();
    const nameEl = $('grPadDetectName');
    const liveEl = $('grPadLiveInput');
    if (page === 'gamingroom' && nameEl && liveEl) {
      const info = st ? { type: 'physical', name: st.id } : detectBrowserGamepadInfo();
      nameEl.textContent = info.type === 'physical'
        ? `✅ Controller Detected: ${info.name}`
        : `📱 ${info.name} (Connect BT/USB gamepad anytime)`;
      if (st && st.labels.length) {
        liveEl.textContent = `LIVE: ${st.labels.join(' + ')}`;
        liveEl.className = 'tag ok';
      } else {
        liveEl.textContent = info.type === 'physical' ? 'Ready · Press any button' : 'Virtual Pad Ready';
        liveEl.className = 'tag';
      }
    }
    if (st && desktopViewing && (activeScreenId.startsWith('monitor:') || activeScreenId === 'vm:gaming') && mainWs && mainWs.readyState === WebSocket.OPEN) {
      const now = performance.now();
      const btnChanged = st.mask !== browserGpPrevMask;
      const activeStick = (st.lx || st.ly || st.rx || st.ry || st.lt || st.rt);
      if (btnChanged || (activeStick && now - browserGpLastSend >= 8)) {
        browserGpPrevMask = st.mask;
        browserGpLastSend = now;
        try {
          mainWs.send(JSON.stringify({
            type: 'gamepad', source: 'browser',
            buttons: st.mask, lx: st.lx, ly: st.ly, rx: st.rx, ry: st.ry, lt: st.lt, rt: st.rt,
          }));
        } catch (_) {}
      }
    }
  };
  browserGpRaf = requestAnimationFrame(loop);
}

window.addEventListener('gamepadconnected', (e) => {
  const name = e.gamepad?.id || 'Controller';
  msg(`🎮 Controller connected: ${name}`);
  startBrowserGamepadMonitor();
  if (gamingRoomState && gamingRoomState.active) {
    post('/api/gaming/ready', { controller_type: 'physical', controller_name: name, ready: true }, '');
    loadGamingRoom(true);
  }
});
window.addEventListener('gamepaddisconnected', () => {
  msg('Controller disconnected');
  if (page === 'gamingroom') loadGamingRoom(true);
});
startBrowserGamepadMonitor();

async function loadGamingRoom(silent = false) {
  try {
    const rm = await api('/api/gaming/room');
    gamingRoomState = rm;
    const isAdmin = !!(data && (data.access_role === 'control' || (data.access_perms && data.access_perms.admin)));
    if (!rm.active) gamingJoinedRoom = '';
    if (rm.active && rm.room_id && gamingJoinedRoom !== rm.room_id &&
        (isAdmin || data?.access_perms?.gaming_buddy || data?.access_perms?.pc_control)) {
      const gp = detectBrowserGamepadInfo();
      gamingJoinedRoom = rm.room_id;
      try {
        await api('/api/gaming/join', { controller_type: gp.type, controller_name: gp.name });
      } catch (e) {
        if (gamingJoinedRoom === rm.room_id) gamingJoinedRoom = '';
        if (!silent) msg(e.message);
      }
      if (gamingJoinedRoom === rm.room_id) gamingRoomState = await api('/api/gaming/room');
    }
    renderGamingRoom(gamingRoomState, isAdmin);
    return gamingRoomState;
  } catch (e) {
    if (!silent) msg(e.message);
  }
}

function renderGamingRoom(rm, isAdmin) {
  if (!rm) return;
  const tag = $('grStatusTag');
  if (tag) {
    tag.textContent = !rm.active ? 'Idle' : (rm.state === 'playing' ? `LIVE · ${rm.game_name || rm.monitor}` : `Lobby · ${rm.room_id}`);
    tag.className = 'tag ' + (!rm.active ? '' : (rm.state === 'playing' ? 'ok' : 'warn'));
  }
  $('playSession').hidden = !rm.active || !isAdmin;
  $('playNow').textContent = rm.game_name || 'Gaming room';
  $('grEnterFsBtn').hidden = !rm.active;
  $('grEnterFsBtn').textContent = rm.state === 'playing' ? 'Resume Game' : rm.game_path ? 'Launch Game' : 'Enter Stream';
  renderLiveCards(Date.now() - lastLiveAt < 6000 ? data?.live : null);
  if ($('grStartGameBtn')) $('grStartGameBtn').hidden = !rm.active;
  if ($('grEndRoomBtn')) $('grEndRoomBtn').hidden = !rm.active;
  if ($('grCloseGameBtn')) $('grCloseGameBtn').hidden = !(rm.active && rm.state === 'playing');
  if ($('grRestorePrimaryBtn')) $('grRestorePrimaryBtn').hidden = !rm.primary_swapped;
  if ($('grRestoreGpuBtn')) $('grRestoreGpuBtn').hidden = !rm.gpu_profile_active;
  if ($('grRemoteGpuBoost') && typeof rm.remote_gpu_boost === 'boolean' && !grRemoteGpuBoostDirty) {
    $('grRemoteGpuBoost').checked = rm.remote_gpu_boost;
  }
  if ($('grOpenRoomBtn')) $('grOpenRoomBtn').textContent = rm.active ? 'Update Room Settings' : '1. Open Room & Plug Controllers';

  const cInfo = rm.controllers || {};
  const plugged = cInfo.plugged_slots || [];
  const vmInfo = rm.vm || {};
  if ($('grCheckRam')) $('grCheckRam').hidden = !isAdmin;
  if (!isAdmin && $('grRamReport')) {
    $('grRamReport').hidden = true;
    $('grRamReport').textContent = '';
  }
  const monSel = $('grMonitorSelect');
  if (monSel) {
    const vmOpt = monSel.querySelector('option[value="vm:gaming"]');
    if (vmOpt) {
      vmOpt.disabled = !vmInfo.available;
      vmOpt.textContent = vmInfo.available
        ? `🖥 Gaming VM (RTX 3050 · ${vmInfo.state === 'Running' ? 'LIVE ' + (vmInfo.ram_gb || '') + 'GB' : 'Auto-Boot · Zero Focus Loss'})`
        : '🖥 Gaming VM (Not installed on host)';
    }
    const isAndroidClient = !!(window.FarmBotNative || /Android/i.test(navigator.userAgent || ''));
    if (rm.active && rm.monitor) {
      monSel.value = rm.monitor;
    } else if (!gamingUserPickedTarget && isAndroidClient && vmInfo.available) {
      // Android APK defaults game launches to Headless Gaming VM so host 2-monitor focus is never lost!
      monSel.value = 'vm:gaming';
    }
  }
  const vmLine = $('grVmStatusLine');
  const vmBtn = $('grVmToggleBtn');
  if (vmLine && vmBtn) {
    if (vmInfo.available) {
      const running = vmInfo.state === 'Running';
      vmLine.hidden = false;
      vmBtn.hidden = false;
      const orch = vmInfo.orchestrator || {};
      const cap = orch.applied_mode && orch.vm_cpu_max > 0 ? ' · CPU limit ' + orch.vm_cpu_max + '%' : '';
      vmLine.textContent = resourceSummary(vmInfo) + (running ? ' · ' + gib(vmInfo.ram_gb || null) + cap : '');
      vmBtn.textContent = running ? 'Stop VM' : 'Pre-warm VM';
      vmBtn.dataset.action = running ? 'stop' : 'start';
      vmBtn.disabled = !!vmInfo.booting || !['Off', 'Running'].includes(vmInfo.state);
      if (isAdmin && vmInfo.memory) {
        const m = vmInfo.memory;
        vmLine.textContent += ' · PC available ' + gib(m.available_gb);
        if (!running && !m.can_boot) vmLine.textContent += ' · Startup needs ' + gib(m.required_gb);
      }
    } else {
      vmLine.hidden = true;
      vmBtn.hidden = true;
    }
  }
  if ($('grControllerStatus')) {
    $('grControllerStatus').textContent = plugged.length
      ? `✅ Windows ViGEmBus Ready: ${plugged.length} Virtual Xbox 360 Controller(s) plugged (${plugged.map((s) => 'P' + s).join(', ')})`
      : (cInfo.error || 'Controllers: click "Open Room & Plug Controllers" first so games detect all players before launch.');
  }
  if ($('grNoTouchLock') && rm.active) {
    $('grNoTouchLock').checked = rm.locked_no_touch !== false;
  }
  const selName = rm.game_name || gamingDraftGame.name || '';
  const selPath = rm.game_path || gamingDraftGame.path || '';
  if ($('grSelectedGameLine')) {
    $('grSelectedGameLine').dataset.path = selPath;
    $('grSelectedGameLine').dataset.name = selName;
    $('grSelectedGameLine').innerHTML = selName
      ? `Selected Game: <strong>${esc(selName)}</strong> <small style="color:var(--muted)">(${esc(selPath || 'Manual launch')})</small>`
      : 'No game selected yet — click "Auto-Scan PC Games" or "Browse PC Files" below.';
  }

  // Top Dedicated Game Shelf is for Host/Admin; Buddy Hero is for Gaming Buddy
  if ($('grTopShelfPanel')) $('grTopShelfPanel').hidden = !isAdmin;
  if ($('grBuddyHero')) {
    $('grBuddyHero').hidden = isAdmin;
    if (!isAdmin) {
      const seat = rm.my_seat || 0;
      $('grBuddySeatBadge').textContent = seat > 0 ? `Player ${seat} (Xbox P${seat})` : (rm.active ? 'Spectator (60 FPS)' : 'Not In Room');
      $('grBuddyTitle').textContent = !rm.active
        ? 'Waiting for Host to open Gaming Room...'
        : (rm.state === 'playing'
          ? `🎮 Playing Now: ${rm.game_name || 'Local Multiplayer'}`
          : `🎮 Lobby Open (${rm.players.length} joined) — Get Your Controller Ready!`);
      $('grBuddyJoinFsBtn').disabled = !rm.active;
      $('grReadyBtn').disabled = !rm.active;
    }
  }

  // Players & Seat Hot-Swap Roster
  const pl = $('grPlayersList');
  if (pl) {
    const players = rm.players || [];
    if (!rm.active) {
      pl.innerHTML = '<p class="small-note">Open a Gaming Room to see joined players &amp; Xbox controller slots.</p>';
    } else if (!players.length) {
      pl.innerHTML = '<p class="small-note">No players joined yet.</p>';
    } else {
      pl.innerHTML = players.map((p) => {
        const seatLabel = p.seat > 0 ? `P${p.seat}` : 'Spectator';
        const ctrlText = p.ready ? `✅ Ready (${esc(p.controller_name || p.controller_type || 'Gamepad')})` : '⏳ Waiting for controller...';
        const seatOpts = [1, 2, 3, 4, 0].map((s) => `<option value="${s}" ${p.seat === s ? 'selected' : ''}>${s > 0 ? 'Xbox P' + s : 'Spectator'}</option>`).join('');
        const adminCtrls = isAdmin ? `
          <div class="actions" style="gap:4px;">
            <select class="gr-seat-sel" data-dev="${esc(p.id)}" style="width:auto;padding:4px 8px;">${seatOpts}</select>
            ${!p.is_admin ? `<button type="button" class="secondary small-btn gr-kick-btn" data-dev="${esc(p.id)}">Kick</button>` : ''}
          </div>` : '';
        return `<div class="gr-player-row">
          <div>
            <span class="gr-seat-pill ${p.seat > 0 ? 'active' : ''}">${seatLabel}</span>
            <strong style="margin-left:6px;">${esc(p.name)}</strong>
            ${p.is_admin ? '<small style="color:var(--accent);margin-left:4px;">HOST</small>' : ''}
            <div class="small-note" style="margin-top:2px;">${ctrlText}</div>
          </div>
          ${adminCtrls}
        </div>`;
      }).join('');
      pl.querySelectorAll('.gr-seat-sel').forEach((sel) => {
        sel.onchange = async () => {
          await post('/api/gaming/assign-seat', { device_id: sel.dataset.dev, seat: Number(sel.value) }, 'Seat hot-swapped cleanly!');
          loadGamingRoom(true);
        };
      });
      pl.querySelectorAll('.gr-kick-btn').forEach((btn) => {
        btn.onclick = async () => {
          await post('/api/gaming/kick', { device_id: btn.dataset.dev }, 'Removed player from room');
          loadGamingRoom(true);
        };
      });
    }
  }

  // Console-Style Visual Game Library with Real 64x64 Windows Icons
  const libEl = $('grLibraryList');
  if (libEl) {
    const lib = rm.library || [];
    if (!lib.length) {
      libEl.innerHTML = '<p class="small-note" style="grid-column:1/-1;">No pinned games yet. Tap "🔍 Auto-Scan PC Games" or "Browse PC Files" to add any .exe, .lnk shortcut, Steam, or Epic game with its real icon.</p>';
    } else {
      const activePath = (selPath || '').toLowerCase();
      libEl.innerHTML = lib.map((g) => {
        const isSel = activePath && String(g.path || '').toLowerCase() === activePath;
        const iconUrl = `/api/gaming/icon?id=${encodeURIComponent(g.id)}`;
        const iconHtml = `<img class="gr-game-icon" src="${iconUrl}" alt="" onerror="this.outerHTML='<div class=\\'gr-game-icon-fallback\\'>🎮</div>'">`;
        const kindLbl = (g.kind || 'exe').toUpperCase();
        return `<div class="gr-game-card ${isSel ? 'selected' : ''}">
          <div class="gr-game-card-top">
            ${iconHtml}
            <div style="min-width:0;flex:1;">
              <div class="gr-game-title" title="${esc(g.path)}">${esc(g.name)}</div>
              <span class="gr-kind-pill">${esc(kindLbl)}</span>
            </div>
          </div>
          <div class="actions" style="gap:4px;margin-top:auto;">
            <button type="button" class="small-btn gr-play-game" data-path="${esc(g.path)}" data-name="${esc(g.name)}" style="flex:1;">▶ Play</button>
            <button type="button" class="secondary small-btn gr-pick-game" data-path="${esc(g.path)}" data-name="${esc(g.name)}">${isSel ? '✓' : 'Select'}</button>
            <button type="button" class="secondary small-btn gr-del-game" data-id="${esc(g.id)}">✕</button>
          </div>
        </div>`;
      }).join('');
      libEl.querySelectorAll('.gr-pick-game').forEach((b) => {
        b.onclick = async () => {
          gamingDraftGame = { path: b.dataset.path, name: b.dataset.name };
          if (gamingRoomState && gamingRoomState.active) {
            await post('/api/gaming/config', { game_path: b.dataset.path, game_name: b.dataset.name }, `Selected ${b.dataset.name}`);
            loadGamingRoom(true);
          } else {
            renderGamingRoom(gamingRoomState, isAdmin);
            msg(`Selected ${b.dataset.name}`);
          }
        };
      });
      libEl.querySelectorAll('.gr-play-game').forEach((b) => {
        b.onclick = () => launchGameAndEnter({game_path: b.dataset.path, game_name: b.dataset.name}, true);
      });
      libEl.querySelectorAll('.gr-del-game').forEach((b) => {
        b.onclick = async () => {
          await post('/api/gaming/library/remove', { id: b.dataset.id }, 'Removed from Game Shelf');
          loadGamingRoom(true);
        };
      });
    }
  }
  filterV8GameLibrary();
  updateV8PlayHealthChecks(rm);
  updateV8HomeHeroFromRoom(rm);
}

async function loadGamingQuickFolders() {
  const bar = $('grQuickFoldersBar');
  if (!bar || bar.dataset.loaded === '1') return;
  try {
    const res = await api('/api/gaming/quick-folders');
    const folders = res.folders || [];
    bar.innerHTML = `<button type="button" class="secondary small-btn gr-qf-btn" data-dir="">💾 Drives</button>`
      + folders.map((f) => `<button type="button" class="secondary small-btn gr-qf-btn" data-dir="${esc(f.path)}">📁 ${esc(f.label)}</button>`).join('');
    bar.querySelectorAll('.gr-qf-btn').forEach((b) => {
      b.onclick = () => loadGamingFileBrowser(b.dataset.dir);
    });
    bar.dataset.loaded = '1';
  } catch (_) {}
}

async function loadGamingFileBrowser(dirPath) {
  const listEl = $('grBrowseList');
  const pathEl = $('grBrowsePath');
  if (!listEl) return;
  loadGamingQuickFolders();
  try {
    if (!dirPath) {
      gamingBrowseCurPath = '';
      pathEl.textContent = 'PC Drives (or pick Desktop / Steam above)';
      const dr = await api('/api/pc/drives');
      listEl.innerHTML = (dr.drives || []).map((d) => `<div class="gr-game-row">
        <strong>💾 ${esc(d.path || d.name)}</strong>
        <button type="button" class="secondary small-btn gr-open-dir" data-dir="${esc(d.path || d.name)}">Open</button>
      </div>`).join('');
    } else {
      gamingBrowseCurPath = dirPath;
      pathEl.textContent = dirPath;
      const res = await api('/api/pc/files?path=' + encodeURIComponent(dirPath));
      const entries = (res.items || res.entries || []).filter((it) => {
        if (it.is_dir || it.type === 'dir') return true;
        const n = (it.name || '').toLowerCase();
        return n.endsWith('.exe') || n.endsWith('.lnk') || n.endsWith('.url') || n.endsWith('.bat') || n.endsWith('.cmd');
      });
      listEl.innerHTML = entries.length ? entries.map((it) => {
        const isDir = !!(it.is_dir || it.type === 'dir');
        const cleanName = (it.name || '').replace(/\.(exe|lnk|url|bat|cmd)$/i, '');
        const badge = isDir ? '📁' : (it.name.toLowerCase().endsWith('.lnk') || it.name.toLowerCase().endsWith('.url') ? '🔗' : '🎮');
        return `<div class="gr-game-row">
          <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${badge} ${esc(it.name)}</span>
          ${isDir
            ? `<button type="button" class="secondary small-btn gr-open-dir" data-dir="${esc(it.path)}">Open</button>`
            : `<button type="button" class="small-btn gr-pin-file" data-path="${esc(it.path)}" data-name="${esc(cleanName)}">Pin &amp; Select</button>`}
        </div>`;
      }).join('') : '<p class="small-note">No folders or game executables/shortcuts (.exe / .lnk / .url) here.</p>';
    }
    listEl.querySelectorAll('.gr-open-dir').forEach((b) => { b.onclick = () => loadGamingFileBrowser(b.dataset.dir); });
    listEl.querySelectorAll('.gr-pin-file').forEach((b) => {
      b.onclick = async () => {
        const added = await post('/api/gaming/library/add', { path: b.dataset.path, name: b.dataset.name }, `Pinned ${b.dataset.name}!`);
        if (!added) return;
        gamingDraftGame = { path: b.dataset.path, name: b.dataset.name };
        if (gamingRoomState && gamingRoomState.active) {
          await post('/api/gaming/config', { game_path: b.dataset.path, game_name: b.dataset.name });
        }
        $('grFileBrowserBox').hidden = true;
        loadGamingRoom(true);
      };
    });
  } catch (e) {
    msg('Browse failed: ' + e.message);
  }
}

// Home, Play and library buttons share a launch. A second tap must never
// enter a half-started room or submit a second start request.
let gamingLaunchInFlight = false;
async function launchGameAndEnter(game, fromLibrary = false) {
  if (gamingLaunchInFlight) return;
  gamingLaunchInFlight = true;
  const buttons = [$('v8HeroPlayBtn'), $('grEnterFsBtn'), $('grStartGameBtn')];
  buttons.forEach(button => { button.disabled = true; });
  try {
    if (fromLibrary) {
      gamingDraftGame = { path: game.game_path, name: game.game_name };
      if (!gamingRoomState?.active) {
        const opened = await post('/api/gaming/open', {
          mode: $('grModeSelect')?.value || 'multiplayer',
          max_slots: Number($('grSlotsSelect')?.value || '2'),
          monitor: $('grMonitorSelect')?.value || 'monitor:1',
          locked_no_touch: !!$('grNoTouchLock')?.checked,
          remote_gpu_boost: !!$('grRemoteGpuBoost')?.checked,
          ...game,
        }, '');
        if (!opened || opened.ok === false) return;
        grRemoteGpuBoostDirty = false;
      }
    }
    msg('Starting ' + (game.game_name || 'game') + '…');
    const started = await post('/api/gaming/start', game, '');
    if (!started) return;
    if (started.ok !== true || !started.room?.active || started.room.state !== 'playing') {
      msg(started.error || 'Game launch was not confirmed. Check the room before retrying.');
      return;
    }
    const current = await loadGamingRoom(false);
    if (!current?.active || current.state !== 'playing' || current.room_id !== started.room.room_id) {
      msg('The room changed or stopped responding. Refresh Play to reconnect.');
      return;
    }
    if (page === 'gamingroom' || page === 'pcoverview') openGamingFullscreen();
  } finally {
    gamingLaunchInFlight = false;
    buttons.forEach(button => { button.disabled = false; });
  }
}

function ensureGameStartedAndEnter() {
  const rm = gamingRoomState;
  if (gamingLaunchInFlight || !rm?.active) return;
  if (rm.state !== 'playing' && rm.game_path &&
      (data?.access_role === 'control' || data?.access_perms?.admin)) {
    return launchGameAndEnter({game_path: rm.game_path, game_name: rm.game_name || ''});
  }
  openGamingFullscreen();
}

$('grRefreshBtn')?.addEventListener('click', () => loadGamingRoom(false));
$('grEnterFsBtn')?.addEventListener('click', () => { ensureGameStartedAndEnter(); });
$('grBuddyJoinFsBtn')?.addEventListener('click', openGamingFullscreen);
$('grModeSelect')?.addEventListener('change', () => {
  if ($('grModeSelect').value === 'single' && $('grSlotsSelect')) $('grSlotsSelect').value = '1';
  else if ($('grSlotsSelect') && $('grSlotsSelect').value === '1') $('grSlotsSelect').value = '2';
});
$('grMonitorSelect')?.addEventListener('change', async () => {
  gamingUserPickedTarget = true;
  const mon = $('grMonitorSelect')?.value || 'monitor:1';
  if (gamingRoomState && gamingRoomState.active) {
    const lbl = mon === 'vm:gaming' ? 'Headless Gaming VM (RTX 3050)' : (mon === 'monitor:0' ? 'Monitor 1' : 'Monitor 2');
    await post('/api/gaming/config', { monitor: mon }, `Switched Gaming Room to ${lbl}!`);
    loadGamingRoom(true);
  }
});
$('grCheckRam')?.addEventListener('click', async () => {
  const btn = $('grCheckRam');
  const line = $('grRamReport');
  btn.disabled = true;
  line.hidden = false;
  line.textContent = 'Checking PC memory…';
  try {
    const info = await api('/api/gaming/host-ram', {});
    const top = info.apps.map(app => app.name + ' ' + app.mb + ' MiB').join(' · ');
    line.textContent = new Date().toLocaleTimeString() + ' · ' + gib(info.available_gb) +
      ' available · ' + (gamingRoomState?.vm?.state === 'Running' ? 'VM already running' :
        info.can_boot ? gib(info.planned_mb / 1024) + ' planned' : 'Startup needs ' + gib(info.required_gb)) +
      ' · ' + (top || 'Process details unavailable.');
  } catch (e) {
    line.textContent = e.message;
  } finally {
    btn.disabled = false;
  }
});
$('grVmToggleBtn')?.addEventListener('click', async () => {
  const act = $('grVmToggleBtn')?.dataset?.action || 'start';
  if (act === 'stop') {
    if (!await openModal({title:'Stop gaming VM?', message:'Save your game first. This disconnects everyone using the VM.', confirmText:'Stop VM', danger:true})) return;
    await post('/api/gaming/vm-stop', {}, 'VM shutdown requested');
  } else {
    await post('/api/gaming/vm-start', { wait_ready: false }, 'Booting Headless Gaming VM (RTX 3050 GPU-P)...');
  }
  setTimeout(() => loadGamingRoom(true), 2000);
});
$('grOpenRoomBtn')?.addEventListener('click', async () => {
  const selLine = $('grSelectedGameLine');
  const payload = {
    mode: $('grModeSelect')?.value || 'multiplayer',
    max_slots: Number($('grSlotsSelect')?.value || '2'),
    monitor: $('grMonitorSelect')?.value || 'monitor:1',
    locked_no_touch: !!$('grNoTouchLock')?.checked,
    remote_gpu_boost: !!$('grRemoteGpuBoost')?.checked,
    game_path: gamingDraftGame.path || selLine?.dataset?.path || (gamingRoomState && gamingRoomState.game_path) || '',
    game_name: gamingDraftGame.name || selLine?.dataset?.name || (gamingRoomState && gamingRoomState.game_name) || '',
  };
  const endpoint = (gamingRoomState && gamingRoomState.active) ? '/api/gaming/config' : '/api/gaming/open';
  const res = await post(endpoint, payload, 'Gaming Room ready & Xbox controllers plugged!');
  if (res) {
    grRemoteGpuBoostDirty = false;
    loadGamingRoom(true);
  }
});
$('grNoTouchLock')?.addEventListener('change', async () => {
  if (gamingRoomState && gamingRoomState.active) {
    await post('/api/gaming/config', { locked_no_touch: !!$('grNoTouchLock').checked },
      $('grNoTouchLock').checked ? 'Fullscreen No-Touch lock ON' : 'Fullscreen No-Touch lock OFF');
    loadGamingRoom(true);
  }
});
$('grTestRumbleBtn')?.addEventListener('click', async () => {
  const res = await post('/api/gaming/test-rumble', {}, 'Sent 350ms test rumble pulse!');
  if (res && navigator.vibrate) {
    try { navigator.vibrate(200); } catch (_) {}
  }
});
$('grTopScanBtn')?.addEventListener('click', () => {
  $('grScanGamesBtn')?.click();
  $('grScanResults')?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
});
$('grTopBrowseBtn')?.addEventListener('click', () => {
  const box = $('grFileBrowserBox');
  if (box && box.hidden) $('grToggleBrowserBtn')?.click();
  box?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
});
$('grMoveMonitorBtn')?.addEventListener('click', async () => {
  const mon = $('grMonitorSelect')?.value || 'monitor:1';
  const r = await post('/api/gaming/move-to-monitor', { monitor: mon },
    mon === 'monitor:1' ? 'Moved game window to Monitor 2!' : 'Moved game window to Monitor 1!');
  if (r && !r.ok) {
    msg(r.error || 'Could not locate active game window — switch game to Borderless/Windowed once.');
  }
  loadGamingRoom(true);
});
$('grRestorePrimaryBtn')?.addEventListener('click', async () => {
  await post('/api/gaming/restore-primary', {}, 'Monitor 1 restored as Windows Primary!');
  loadGamingRoom(true);
});
$('grRestoreGpuBtn')?.addEventListener('click', async () => {
  await post('/api/gaming/restore-gpu-profile', {}, 'Native RTX GPU settings restored!');
  loadGamingRoom(true);
});
$('grRemoteGpuBoost')?.addEventListener('change', async () => {
  grRemoteGpuBoostDirty = true;
  if (gamingRoomState && gamingRoomState.active) {
    const res = await post('/api/gaming/config', { remote_gpu_boost: !!$('grRemoteGpuBoost').checked },
      $('grRemoteGpuBoost').checked ? 'Remote-Only RTX Profile ON' : 'Remote-Only RTX Profile OFF');
    if (res) grRemoteGpuBoostDirty = false;
    loadGamingRoom(true);
  }
});
$('grScanGamesBtn')?.addEventListener('click', async () => {
  const box = $('grScanResults');
  if (!box) return;
  box.hidden = false;
  box.innerHTML = '<p class="small-note" style="grid-column:1/-1;">🔍 Scanning Desktop, Public Desktop, Steam &amp; Epic Games...</p>';
  try {
    const res = await api('/api/gaming/scan', {});
    const games = res?.games || [];
    if (!games.length) {
      box.innerHTML = '<p class="small-note" style="grid-column:1/-1;">No games auto-detected. Use "Browse PC Files" → Desktop to pick any shortcut manually.</p>';
      return;
    }
    box.innerHTML = games.map((g) => {
      const iconUrl = `/api/gaming/icon?path=${encodeURIComponent(g.path)}`;
      const iconHtml = `<img class="gr-game-icon" src="${iconUrl}" alt="" onerror="this.outerHTML='<div class=\\'gr-game-icon-fallback\\'>🎮</div>'">`;
      return `<div class="gr-game-card">
        <div class="gr-game-card-top">
          ${iconHtml}
          <div style="min-width:0;flex:1;">
            <div class="gr-game-title">${esc(g.name)}</div>
            <span class="gr-kind-pill">${esc(g.source || g.kind || 'PC')}</span>
          </div>
        </div>
        <button type="button" class="small-btn gr-scan-add" data-path="${esc(g.path)}" data-name="${esc(g.name)}">+ Add to Shelf</button>
      </div>`;
    }).join('');
    box.querySelectorAll('.gr-scan-add').forEach((b) => {
      b.onclick = async () => {
        const added = await post('/api/gaming/library/add', { path: b.dataset.path, name: b.dataset.name }, `Added ${b.dataset.name} to Game Shelf!`);
        if (added) {
          gamingDraftGame = { path: b.dataset.path, name: added.item?.name || b.dataset.name };
          b.textContent = '✓ In Top Shelf';
          b.disabled = true;
          await loadGamingRoom(true);
          $('grTopShelfPanel')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
        }
      };
    });
  } catch (e) {
    box.innerHTML = `<p class="small-note" style="grid-column:1/-1;">Scan error: ${esc(e.message)}</p>`;
  }
});
$('grPrepPadsBtn')?.addEventListener('click', async () => {
  const slots = Number($('grSlotsSelect')?.value || '2');
  await post('/api/gaming/prepare-controllers', { slots }, `Plugged ${slots} Xbox 360 controller(s) on PC!`);
  loadGamingRoom(true);
});
$('grStartGameBtn')?.addEventListener('click', () => launchGameAndEnter({}));
$('grCloseGameBtn')?.addEventListener('click', async () => {
  const gname = (gamingRoomState && gamingRoomState.game_name) || 'the active game';
  const ok = await openModal({
    title: 'End active game?',
    message: `Close ${gname} now and restore Monitor 1? Make sure your game progress is saved first.`,
    confirmText: 'Close Game',
    danger: true,
  });
  if (!ok) return;
  await post('/api/gaming/close-game', { end_session: false }, 'Game closed & Monitor 1 restored!');
  loadGamingRoom(true);
});
$('grEndRoomBtn')?.addEventListener('click', async () => {
  const ok = await openModal({
    title: 'End Gaming Session for everyone?',
    message: 'All connected players will be disconnected and virtual Xbox controllers will be unplugged. Save your game first.',
    confirmText: 'End Session',
    danger: true,
  });
  if (!ok) return;
  await post('/api/gaming/end', {}, 'Gaming Room ended & virtual Xbox controllers unplugged');
  gamingJoinedRoom = '';
  grRemoteGpuBoostDirty = false;
  loadGamingRoom(true);
});
$('grToggleBrowserBtn')?.addEventListener('click', () => {
  const box = $('grFileBrowserBox');
  if (!box) return;
  box.hidden = !box.hidden;
  if (!box.hidden) loadGamingFileBrowser(gamingBrowseCurPath);
});
$('grBrowseUpBtn')?.addEventListener('click', () => {
  if (!gamingBrowseCurPath) return;
  const trimmed = gamingBrowseCurPath.replace(/[\\/]+$/, '');
  const idx = Math.max(trimmed.lastIndexOf('\\'), trimmed.lastIndexOf('/'));
  if (idx <= 2) loadGamingFileBrowser('');
  else loadGamingFileBrowser(trimmed.slice(0, idx + 1));
});
const _markReadyHandler = async () => {
  const gp = detectBrowserGamepadInfo();
  await post('/api/gaming/ready', { controller_type: gp.type, controller_name: gp.name, ready: true }, 'Controller marked Ready!');
  loadGamingRoom(true);
};
$('grReadyBtn')?.addEventListener('click', _markReadyHandler);
$('grSelfReadyBtn')?.addEventListener('click', _markReadyHandler);
$('grCreateBuddyInviteBtn')?.addEventListener('click', async () => {
  const label = ($('grBuddyLabel')?.value || 'Gaming Buddy').trim() || 'Gaming Buddy';
  const mins = Number($('grBuddyMins')?.value || '240');
  const res = await post('/api/gaming/invite', { label, session_minutes: mins }, 'Gaming Buddy QR & 1-tap link ready!');
  if (!res) return;
  latestBuddyInvite = res;
  if ($('grBuddyInviteTitle')) $('grBuddyInviteTitle').textContent = `🎮 ${res.label} (Screen + Controller Only)`;
  if ($('grBuddyInviteLink')) {
    $('grBuddyInviteLink').innerHTML = res.web_link
      ? `<a href="${esc(res.web_link)}" target="_blank" rel="noopener">${esc(res.web_link)}</a>`
      : esc(res.token);
  }
  if ($('grBuddyInviteQr')) $('grBuddyInviteQr').innerHTML = res.qr_svg || '';
  if ($('grBuddyInviteBox')) $('grBuddyInviteBox').hidden = false;
});
$('grCopyBuddyLinkBtn')?.addEventListener('click', async () => {
  const txt = (latestBuddyInvite && (latestBuddyInvite.web_link || latestBuddyInvite.token)) || '';
  if (!txt) return;
  try { await navigator.clipboard.writeText(txt); msg('Copied Gaming Buddy link!'); } catch (_) { msg(txt); }
});

let lastLiveReqSignature = '';
function renderLiveAccessPrompt(reqs) {
  const box = $('liveAccessPrompt');
  if (!box) return;
  if (!reqs || !reqs.length) {
    box.hidden = true;
    if (lastLiveReqSignature !== '') {
      box.innerHTML = '';
      lastLiveReqSignature = '';
    }
    return;
  }
  box.hidden = false;
  const sig = reqs.map((r) => `${r.id}:${r.name}`).join('|');
  if (sig === lastLiveReqSignature) return;
  lastLiveReqSignature = sig;
  box.innerHTML = `
    <div class="heading" style="margin-bottom:6px;">
      <div>
        <small style="color:#C4B5FD;">INCOMING PHONE ACCESS REQUEST (${reqs.length})</small>
        <h2 style="margin:2px 0 0;">Approve or Remove Access</h2>
      </div>
    </div>
    ${reqs.map((r) => `
      <div class="gr-player-row" style="background:rgba(15,10,28,0.75);flex-direction:column;align-items:stretch;">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
          <strong>📱 ${esc(r.name || 'Guest Phone')}</strong>
          <small style="color:var(--muted);">Wants to connect to this PC</small>
        </div>
        <div class="actions" style="flex-wrap:wrap;margin-top:6px;">
          <label class="checkbox-inline"><input type="checkbox" data-live-gaming="${esc(r.id)}" checked>🎮 Gaming Buddy</label>
          <label class="checkbox-inline"><input type="checkbox" data-live-pc="${esc(r.id)}">Control PC</label>
          <label class="checkbox-inline"><input type="checkbox" data-live-files="${esc(r.id)}">PC Files</label>
          <label class="checkbox-inline"><input type="checkbox" data-live-bot="${esc(r.id)}">CoC Bot</label>
        </div>
        <div class="toolbar" style="flex-wrap:wrap;gap:6px;margin-top:6px;">
          <label class="small-note" style="margin:0;">How long:</label>
          <select data-live-mins="${esc(r.id)}" style="width:auto;">
            <option value="10">10 min</option>
            <option value="30">30 min</option>
            <option value="60" selected>1 hour</option>
            <option value="240">4 hours</option>
            <option value="1440">24 hours</option>
            <option value="10080">7 days</option>
            <option value="0">Unlimited</option>
            <option value="custom">Custom...</option>
          </select>
          <span data-live-custom-wrap="${esc(r.id)}" style="display:none;gap:4px;align-items:center;">
            <input type="number" min="1" step="1" value="15" data-live-custom-val="${esc(r.id)}" style="width:68px;">
            <select data-live-custom-unit="${esc(r.id)}" style="width:auto;">
              <option value="1" selected>min</option>
              <option value="60">hr</option>
              <option value="1440">days</option>
            </select>
          </span>
          <button type="button" class="small-btn" data-live-approve="${esc(r.id)}">✅ Approve</button>
          <button type="button" class="secondary small-btn" data-live-remove="${esc(r.id)}">✕ Remove</button>
          <button type="button" class="danger secondary small-btn" data-live-block="${esc(r.id)}">🚫 Block</button>
        </div>
      </div>
    `).join('')}
  `;
}

if ($('liveAccessPrompt')) {
  $('liveAccessPrompt').addEventListener('change', (ev) => {
    const sel = ev.target.closest('[data-live-mins]');
    if (!sel) return;
    const wrap = $('liveAccessPrompt').querySelector(`[data-live-custom-wrap="${sel.dataset.liveMins}"]`);
    if (wrap) wrap.style.display = sel.value === 'custom' ? 'inline-flex' : 'none';
  });
  $('liveAccessPrompt').addEventListener('click', async (ev) => {
    const appBtn = ev.target.closest('[data-live-approve]');
    if (appBtn) {
      const id = appBtn.dataset.liveApprove;
      const selVal = $('liveAccessPrompt').querySelector(`[data-live-mins="${id}"]`)?.value ?? '60';
      let mins;
      if (selVal === 'custom') {
        const qty = Math.max(1, Number($('liveAccessPrompt').querySelector(`[data-live-custom-val="${id}"]`)?.value || 15));
        const mult = Math.max(1, Number($('liveAccessPrompt').querySelector(`[data-live-custom-unit="${id}"]`)?.value || 1));
        mins = Math.round(qty * mult);
      } else {
        mins = Number(selVal);
      }
      const perms = {
        gaming_buddy: !!$('liveAccessPrompt').querySelector(`[data-live-gaming="${id}"]`)?.checked,
        pc_control: !!$('liveAccessPrompt').querySelector(`[data-live-pc="${id}"]`)?.checked,
        files: !!$('liveAccessPrompt').querySelector(`[data-live-files="${id}"]`)?.checked,
        bot_control: !!$('liveAccessPrompt').querySelector(`[data-live-bot="${id}"]`)?.checked,
      };
      await post('/api/access-requests/approve', { id, session_minutes: mins, perms }, 'Phone access approved!');
      lastLiveReqSignature = '';
      refresh();
      return;
    }
    const remBtn = ev.target.closest('[data-live-remove]');
    if (remBtn) {
      await post('/api/access-requests/deny', { id: remBtn.dataset.liveRemove }, 'Access request removed');
      lastLiveReqSignature = '';
      refresh();
      return;
    }
    const blkBtn = ev.target.closest('[data-live-block]');
    if (blkBtn) {
      await post('/api/access-requests/block', { id: blkBtn.dataset.liveBlock }, 'Phone blocked permanently');
      lastLiveReqSignature = '';
      refresh();
    }
  });
}

// ==================== FARMBOT v8 DESIGN SYSTEM: THEMES, PRESETS, HOME HUB & QUICK SEARCH ====================
const V8_THEMES = [
  { id: 'midnight', label: 'Midnight' },
  { id: 'oled', label: 'OLED' },
  { id: 'light', label: 'Light' },
  { id: 'system', label: 'System' },
];
const V8_PRESETS = {
  fast: { id: 'fast', label: 'Competitive', quality: '720', fps: 60, desc: '720p · 60 FPS · Lower bandwidth' },
  balanced: { id: 'balanced', label: 'Balanced', quality: '1080', fps: 60, desc: '1080p · 60 FPS · 900p for remote Android play' },
  sharp: { id: 'sharp', label: 'Quality', quality: '1080u', fps: 60, desc: '1080p Ultra · 60 FPS · High detail' },
};

function applyV8Theme(themeId) {
  const valid = V8_THEMES.find((t) => t.id === themeId) || V8_THEMES[0];
  document.documentElement.dataset.theme = valid.id;
  try { localStorage.setItem('fb_theme', valid.id); } catch (_) {}
  if ($('v8ThemeLabel')) $('v8ThemeLabel').textContent = valid.label;
  if ($('v8RailMeta')) $('v8RailMeta').textContent = `FarmBot v8 · ${valid.label}`;
}

function getV8StreamPreset() {
  let id = 'balanced';
  try { id = localStorage.getItem('fb_stream_preset') || 'balanced'; } catch (_) {}
  return V8_PRESETS[id] || V8_PRESETS.balanced;
}

function applyV8StreamPreset(presetId) {
  const p = V8_PRESETS[presetId] || V8_PRESETS.balanced;
  try { localStorage.setItem('fb_stream_preset', p.id); } catch (_) {}
  if ($('v8HeroPresetBtn')) $('v8HeroPresetBtn').textContent = `${p.label} ▾`;
  if ($('grPresetBtn')) $('grPresetBtn').textContent = `${p.label} ▾`;
  $('morePreset').textContent = p.label + ' · ' + p.desc.split(' · ').slice(0,2).join(' · ');
  document.querySelectorAll('[data-profile]').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.profile === p.id)));
  if ($('desktopQuality') && $('desktopQuality').querySelector(`option[value="${p.quality}"]`)) {
    $('desktopQuality').value = p.quality;
  }
  if ($('desktopMode') && $('desktopMode').querySelector(`option[value="${p.fps}"]`)) {
    $('desktopMode').value = String(p.fps);
  }
  updateV8HomeHeroFromRoom(gamingRoomState);
}

async function openV8PresetPicker() {
  const cur = getV8StreamPreset().id;
  const bodyHtml = `
    <div class="stack" style="gap:10px;">
      ${Object.values(V8_PRESETS).map((p) => `
        <button type="button" class="${p.id === cur ? '' : 'secondary'}" data-v8-pick-preset="${p.id}" style="justify-content:space-between;text-align:left;padding:12px 14px;width:100%;">
          <span><strong>${esc(p.label)}</strong><br><small style="color:${p.id === cur ? '#151126' : 'var(--muted)'};font-weight:400;">${esc(p.desc)}</small></span>
          <span>${p.id === cur ? '✓' : '›'}</span>
        </button>`).join('')}
    </div>`;
  const modalPromise = openModal({
    title: 'Stream Quality Preset',
    message: 'Choose how FarmBot balances sharpness and responsiveness.',
    bodyHtml,
    confirmText: 'Done',
  });
  $('modalBody')?.querySelectorAll('[data-v8-pick-preset]').forEach((b) => {
    b.onclick = () => {
      applyV8StreamPreset(b.dataset.v8PickPreset);
      $('modalConfirm')?.click();
      msg(`Stream preset set to ${V8_PRESETS[b.dataset.v8PickPreset].label}`);
    };
  });
  await modalPromise;
}

function openV8QuickSearch() {
  const perms = (data && data.access_perms) || {};
  const isAdmin = !data || data.access_role === 'control' || !!perms.admin;
  const allowFiles = isAdmin || !!perms.files;
  const allowBot = isAdmin || !!perms.bot_control;
  const allowPc = isAdmin || !!perms.pc_control;
  const isBuddyOnly = !isAdmin && !!perms.gaming_buddy && !perms.pc_control && !perms.bot_control && !perms.files;
  const items = [
    !isBuddyOnly && { title: 'Home', sub: 'Continue playing, quick tiles & PC specs', run: () => switchPage('pcoverview', 'home') },
    { title: 'Play · Game Library', sub: 'Launch PC games, controllers & Gaming VM', run: () => switchPage('gamingroom', 'play') },
    !isBuddyOnly && { title: 'Remote Desktop Console', sub: 'Live 60 FPS hardware control for PC monitors', run: () => switchPage('desktop', 'pc') },
    !isBuddyOnly && { title: 'All 4 Live Grid', sub: 'Simultaneous 2×2 preview of monitors & emulators', run: () => switchPage('previews', 'pc') },
    allowBot && { title: 'BotFarm', sub: 'Clash of Clans automation accounts & LDPlayer', run: () => switchPage('overview', 'farm') },
    isAdmin && { title: 'Farm Accounts', sub: 'Per-account settings and bindings', run: () => switchPage('accounts', 'farm') },
    isAdmin && { title: 'Attack Strategy', sub: 'Troop, hero order & spell deployment editor', run: () => switchPage('strategy', 'farm') },
    allowBot && { title: 'Farm Analytics', sub: 'Loot rates, charts & verified ledger totals', run: () => switchPage('analytics', 'farm') },
    allowFiles && { title: 'PC Files & Vault', sub: 'Browse PC drives, preview media & Phone Vault', run: () => switchPage('pcfiles', 'more') },
    !isBuddyOnly && { title: 'Session reports', sub: 'FPS and input latency', run: () => switchPage('reports') },
    !isBuddyOnly && { title: 'Stream settings', sub: 'Display, audio, network and controller', run: () => switchPage('settingsHub') },
    { title: 'Connection', sub: 'Ping and jitter', run: openConnectionPanel },
    isAdmin && { title: 'PC & VM resources', sub: 'Memory, CPU and packet delivery', run: () => switchPage('resources') },
    isAdmin && { title: 'Diagnostics & Devices', sub: 'Pairing, audio & updates', run: () => switchPage('diagnostics', 'more') },
    isAdmin && { title: 'Logs & Captures', sub: 'Worker logs, host log & error screenshots', run: () => switchPage('logs', 'farm') },
    allowPc && { title: 'Open Monitor 1 Fullscreen', sub: 'Jump straight to main display', run: () => openScreenInConsole('monitor:0', true) },
    allowPc && { title: 'Open Monitor 2 Fullscreen', sub: 'Jump straight to second display', run: () => openScreenInConsole('monitor:1', true) },
    { title: 'Stream Quality Preset', sub: `Current: ${getV8StreamPreset().label}`, run: () => openV8PresetPicker() },
    { title: 'Switch Theme', sub: 'Cycle Midnight Violet / OLED / Light / System', run: () => $('v8ThemeBtn')?.click() },
  ].filter(Boolean);
  const lib = (gamingRoomState && gamingRoomState.library) || [];
  lib.forEach((g) => {
    items.push({
      title: `Game: ${g.name}`,
      sub: 'Open Play & select game',
      run: () => {
        gamingDraftGame = { path: g.path, name: g.name };
        switchPage('gamingroom', 'play');
      },
    });
  });

  const renderMatches = (query) => {
    const q = (query || '').trim().toLowerCase();
    const list = $('v8SearchResults');
    if (!list) return [];
    const hits = items.filter((it) => !q || it.title.toLowerCase().includes(q) || it.sub.toLowerCase().includes(q)).slice(0, 10);
    list.innerHTML = hits.length
      ? hits.map((it, idx) => `<button type="button" class="v8-search-item" data-v8-sidx="${idx}"><span><strong>${esc(it.title)}</strong><br><small style="color:var(--muted);font-weight:400;">${esc(it.sub)}</small></span><span style="color:var(--muted);">↵</span></button>`).join('')
      : '<p class="hint-line">No matching actions or games.</p>';
    list.querySelectorAll('[data-v8-sidx]').forEach((b) => {
      b.onclick = () => {
        const chosen = hits[Number(b.dataset.v8Sidx)];
        $('modalCancel')?.click();
        if (chosen) chosen.run();
      };
    });
    return hits;
  };

  openModal({
    title: 'Quick Search',
    message: 'Jump to any screen, game, monitor, or setting.',
    bodyHtml: '<input id="v8SearchInput" type="search" placeholder="Type to search (e.g. Elden Ring, Files, Analytics, Theme)..." autocomplete="off"><div id="v8SearchResults" class="v8-search-list" style="margin-top:10px;"></div>',
    confirmText: 'Close',
  });
  let currentHits = renderMatches('');
  const inp = $('v8SearchInput');
  if (inp) {
    setTimeout(() => inp.focus(), 20);
    inp.addEventListener('input', () => { currentHits = renderMatches(inp.value); });
    inp.addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter' && currentHits.length) {
        ev.preventDefault();
        const chosen = currentHits[0];
        $('modalCancel')?.click();
        chosen.run();
      }
    });
  }
}

function filterV8GameLibrary() {
  const inp = $('grSearchInput');
  const libEl = $('grLibraryList');
  if (!inp || !libEl) return;
  const q = (inp.value || '').trim().toLowerCase();
  libEl.querySelectorAll('.gr-game-card').forEach((card) => {
    const txt = (card.textContent || '').toLowerCase();
    card.hidden = !!(q && !txt.includes(q));
  });
}

function setV8CheckPill(elId, text, state) {
  const el = $(elId);
  if (!el) return;
  el.textContent = text;
  el.className = state === 'ok' ? 'v8-ok' : state === 'warn' ? 'v8-warn' : state === 'err' ? 'v8-err' : '';
}

function updateV8PlayHealthChecks(rm) {
  const gp = detectBrowserGamepadInfo();
  if (gp.type === 'physical') {
    setV8CheckPill('grChkPad', 'Connected ✓', 'ok');
  } else {
    setV8CheckPill('grChkPad', 'Virtual Pad', '');
  }
  const vm = (rm && rm.vm) || {};
  const targetMon = (rm && rm.active && rm.monitor) || ($('grMonitorSelect') && $('grMonitorSelect').value) || '';
  const usingVm = targetMon === 'vm:gaming' || (!targetMon && !!vm.available);
  if (vm.available) {
    if (vm.state === 'Running') {
      setV8CheckPill('grChkVm', vm.farmbot_ready ? `Ready (${vm.ram_gb || '?'} GB) ✓` : 'Starting…', vm.farmbot_ready ? 'ok' : 'warn');
    } else {
      setV8CheckPill('grChkVm', resourceSummary(vm), vm.memory?.can_boot ? 'ok' : 'warn');
    }
    const ss = vm.save_sync || null;
    if (!usingVm) {
      setV8CheckPill('grChkSave', 'Local PC', '');
    } else if (ss && ss.verified === true) {
      setV8CheckPill('grChkSave', 'Verified ✓', 'ok');
    } else if (ss && (ss.state === 'conflict' || ss.state === 'failed' || ss.error)) {
      setV8CheckPill('grChkSave', ss.state === 'conflict' ? 'Conflict — check' : 'Sync failed', 'err');
    } else {
      setV8CheckPill('grChkSave', 'Unverified', '');
    }
  } else {
    setV8CheckPill('grChkVm', 'Direct PC', '');
    setV8CheckPill('grChkSave', 'Local PC', '');
  }
  showRoomLink();
}

function updateV8HomeHeroFromRoom(rm) {
  renderRecentGames(rm);
  const titleEl = $('v8HeroTitle');
  if (!titleEl) return;
  const preset = getV8StreamPreset();
  if ($('v8HeroPresetBtn')) $('v8HeroPresetBtn').textContent = `${preset.label} ▾`;
  if ($('grPresetBtn')) $('grPresetBtn').textContent = `${preset.label} ▾`;

  const lib = (rm && rm.library) || [];
  const activePlaying = !!(rm && rm.active && rm.state === 'playing');
  const activeRoom = !!(rm && rm.active);
  const topGame = (rm && rm.game_name) || (lib[0] && lib[0].name) || '';
  const targetLbl = rm?.monitor === 'vm:gaming' || (!rm?.monitor && rm?.vm?.available)
    ? 'Gaming VM'
    : 'Direct PC';

  if ($('v8TilePlaySub')) {
    $('v8TilePlaySub').textContent = activePlaying && topGame
      ? `Playing ${topGame}`
      : (lib.length ? `${lib.length} game${lib.length > 1 ? 's' : ''}` : 'Launch & co-op');
  }

  if (activePlaying) {
    if ($('v8HeroTag')) $('v8HeroTag').textContent = 'Session active';
    titleEl.textContent = topGame || 'Active Game Session';
    if ($('v8HeroMeta')) $('v8HeroMeta').textContent = `${targetLbl} · ${preset.label} (${preset.desc.split(" · ")[0]} · ${preset.fps} FPS target)`;
    $('v8HeroPlayBtn').textContent = 'Resume Game';
  } else if (topGame || activeRoom) {
    if ($('v8HeroTag')) $('v8HeroTag').textContent = activeRoom ? 'Lobby ready' : 'Continue playing';
    titleEl.textContent = topGame || 'Gaming room';
    if ($('v8HeroMeta')) $('v8HeroMeta').textContent = `${targetLbl} · ${preset.label} · Click to open or resume`;
    const canStart = data?.access_role === 'control' || data?.access_perms?.admin;
    $('v8HeroPlayBtn').textContent = !activeRoom ? 'Open Play' : (canStart && rm.game_path ? 'Launch Game' : 'Enter Stream');
  } else {
    if ($('v8HeroTag')) $('v8HeroTag').textContent = 'Game library';
    titleEl.textContent = 'Ready to play';
    if ($('v8HeroMeta')) $('v8HeroMeta').textContent = `${targetLbl} · Add PC games in Play for 1-tap launch`;
    if ($('v8HeroPlayBtn')) $('v8HeroPlayBtn').textContent = 'Open Play';
  }
}

let v8LastHealthFetchMs = 0;
let v8LastHealthFile = '';
let v8LastRoomFetchMs = 0;

async function updateV8HomeHub(force) {
  // 1. Live Farm Activity card & Quick Tile
  const farmList = $('v8HomeFarmList');
  if (farmList && data && Array.isArray(data.accounts)) {
    const accs = data.accounts;
    const runningCount = accs.filter((a) => a.running && !a.paused).length;
    if ($('v8TileFarmSub')) {
      $('v8TileFarmSub').textContent = runningCount
        ? `${runningCount} running · ${accs.length} total`
        : (accs.length ? `All paused · ${accs.length} account${accs.length > 1 ? 's' : ''}` : 'No accounts');
    }
    if (!accs.length) {
      farmList.innerHTML = '<p class="hint-line">No Clash of Clans accounts configured yet.</p>';
    } else {
      farmList.innerHTML = accs.map((a) => {
        const isRun = !!a.running;
        const isPaused = !!a.paused;
        const statusTxt = isRun ? (isPaused ? 'Paused' : 'Running') : 'Stopped';
        const raids = (a.stats && Number.isFinite(Number(a.stats.attacks))) ? ` · ${a.stats.attacks} raids` : '';
        const act = isRun ? (isPaused ? 'resume' : 'pause') : 'start';
        const actLbl = isRun ? (isPaused ? 'Resume' : 'Pause') : 'Start';
        const dotCls = isRun && !isPaused ? 'v8-ok' : 'muted';
        return `<div class="v8-farm-row">
          <div style="min-width:0;">
            <strong>${esc(a.name || a.serial)}</strong><br>
            <small class="${dotCls}">● ${esc(statusTxt + raids)}</small>
          </div>
          <button type="button" class="secondary small-btn" data-act="${act}" data-serial="${esc(a.serial)}">${actLbl}</button>
        </div>`;
      }).join('');
    }
  }

  // 2. Gaming Room status for Hero (throttled to every 5s unless forced)
  const now = Date.now();
  if (force || !gamingRoomState || (now - v8LastRoomFetchMs > 5000)) {
    v8LastRoomFetchMs = now;
    try {
      const rm = await pollDashboard('/api/gaming/room');
      if (page !== 'pcoverview') return;
      if (rm) {
        gamingRoomState = rm;
        updateV8HomeHeroFromRoom(rm);
        renderLiveCards(Date.now() - lastLiveAt < 6000 ? data?.live : null);
      }
    } catch (_) {
      updateV8HomeHeroFromRoom(gamingRoomState);
    }
  } else {
    updateV8HomeHeroFromRoom(gamingRoomState);
  }

  // 3. Last Session Health Sparkline from real saved session reports (throttled to 30s)
  if (force || (now - v8LastHealthFetchMs > 30000)) {
    v8LastHealthFetchMs = now;
    try {
      const res = await api('/api/session-reports?limit=1');
      const items = res?.reports || [];
      if (!items.length) {
        if ($('v8HealthFps')) $('v8HealthFps').textContent = '— FPS';
        if ($('v8HealthRtt')) $('v8HealthRtt').textContent = '— ms RTT';
        if ($('v8HealthLink')) { $('v8HealthLink').textContent = 'No recent report'; $('v8HealthLink').className = 'tag'; }
        if ($('v8HealthChart')) $('v8HealthChart').innerHTML = '';
        if ($('v8HealthCaption')) $('v8HealthCaption').textContent = 'Complete a streaming session to see measured FPS & RTT.';
        return;
      }
      const latest = items[0];
      const summary = String(latest.summary || '');
      const ok = summary.startsWith('OK:');
      $('v8HealthFps').textContent = Number.isFinite(latest.fps) ? latest.fps.toFixed(1) + ' FPS' : 'No FPS sample';
      $('v8HealthRtt').textContent = latest.rtt_ms > 0 ? Math.round(latest.rtt_ms) + ' ms RTT' : 'No RTT sample';
      if ($('v8HealthLink')) {
        $('v8HealthLink').textContent = ok ? 'Healthy' : 'Check report';
        $('v8HealthLink').className = 'tag ' + (ok ? 'ok' : 'err');
      }
      const capture = Number.isFinite(latest.fresh_fps) && Number.isFinite(latest.repeat_fps)
        ? latest.fresh_fps.toFixed(1) + ' fresh/s · ' + latest.repeat_fps.toFixed(1) + ' repeated/s · ' : '';
      $('v8HealthCaption').textContent = capture + summary.slice(0, 100);

      if (latest.file && latest.file !== v8LastHealthFile && $('v8HealthChart')) {
        v8LastHealthFile = latest.file;
        const tail = (latest.fps_tail || []).filter(Number.isFinite).slice(-24);
        if (tail.length) {
          $('v8HealthChart').innerHTML = tail.map((n) => {
            const h = Math.max(12, Math.min(100, Math.round((n / 60) * 100)));
            const cls = n < 40 ? 'err' : n < 54 ? 'warn' : '';
            return `<i class="${cls}" style="height:${h}%" title="${n.toFixed(1)} FPS"></i>`;
          }).join('');
        } else {
          $('v8HealthChart').innerHTML = '';
        }
      }
    } catch (_) {}
  }
}

// HTTP round trips include WebView, tunnel and host time. Stream input uses separate acknowledgements.
const linkSamples = [];
let linkTesting = false;
let linkFailed = false;
let lastLiveAt = 0;
const nativeStatus = typeof window.FarmBotNative?.dashboardState === 'function';
document.body.classList.toggle('native-status', nativeStatus);

function linkInfo() {
  const n = linkSamples.length;
  const ping = n ? linkSamples[n - 1] : null;
  const jitter = n > 1 ? linkSamples.slice(1).reduce((v, p, i) => v + Math.abs(p - linkSamples[i]), 0) / (n - 1) : null;
  const slow = ping >= 150 || jitter >= 35;
  const state = linkFailed ? 'Probe failed' : slow ? 'Variable' : n < 2 ? 'Checking' : 'Stable';
  return { ping, jitter, slow, state };
}

function renderLink() {
  const {ping, jitter, slow, state} = linkInfo();
  const detail = ping == null ? state : Math.round(ping) + ' ms ping · ' +
    (jitter == null ? 'sampling jitter' : Math.round(jitter) + ' ms jitter');
  $('netLoad').textContent = state;
  $('netDetail').textContent = detail;
  $('moreConnection').textContent = detail;
  $('netLoad').className = linkFailed ? 'link-bad' : slow ? 'link-warn' : ping != null ? 'link-ok' : '';
  if ($('linkReading')) {
    $('linkReading').textContent = detail;
    $('linkState').textContent = $('connection').textContent;
    $('linkCheck').disabled = linkTesting;
    $('linkCheck').textContent = linkTesting ? 'Checking…' : 'Test now';
  }
  if ($('connection').classList.contains('ok')) setConnection('ok', 'PC connected');
  if (page === 'gamingroom') showRoomLink();
}

function showRoomLink() {
  const {ping, slow, state} = linkInfo();
  const ok = $('connection').classList.contains('ok');
  setV8CheckPill('grChkNet', !ok ? 'Offline' : ping === null ? state : Math.round(ping) + ' ms ping',
    !ok || linkFailed ? 'err' : slow ? 'warn' : ping == null ? '' : 'ok');
}

async function checkLink() {
  if (linkTesting || document.hidden || ($('app').hidden && !$('linkReading'))) return;
  linkTesting = true;
  renderLink();
  const ac = new AbortController();
  const timer = setTimeout(() => ac.abort(), 4500);
  const start = performance.now();
  try {
    const res = await fetch('/api/health', {cache:'no-store', signal:ac.signal});
    if (!res.ok || !(await res.json()).ok) throw new Error('Unavailable');
    linkSamples.push(performance.now() - start);
    if (linkSamples.length > 8) linkSamples.shift();
    linkFailed = false;
  } catch (_) {
    linkSamples.length = 0;
    linkFailed = true;
  } finally {
    clearTimeout(timer);
    linkTesting = false;
    renderLink();
  }
}

async function openConnectionPanel() {
  if (!$('modalOverlay').hidden) return;
  const result = openModal({
    title: 'Connection',
    message: 'HTTP ping includes the route to your PC. Jitter is the average change between the last eight pings.',
    bodyHtml: '<div class="stack"><strong id="linkState"></strong><p id="linkReading"></p>' +
      '<button class="secondary" id="linkCheck" type="button">Test now</button>' +
      '<small>Reconnect reloads the dashboard. Save any edits first.</small></div>',
    confirmText: 'Reconnect',
  });
  $('linkCheck').onclick = checkLink;
  renderLink();
  checkLink();
  if (await result) location.reload();
}

function renderLiveCards(live) {
  const streams = live?.streams || [];
  const gpu = live?.gpu;
  const sending = streams.find(s => Number.isFinite(s.enc_fps));
  $('pcLive').hidden = !(data?.access_role === 'control' || data?.access_perms?.admin);
  $('gpuLoad').textContent = gpu ? gpu.load + '%' : '—';
  $('gpuDetail').textContent = gpu?.name || 'No GPU sample';
  $('encLoad').textContent = sending ? sending.enc_fps.toFixed(1) + ' FPS' : gpu ? gpu.encoder + '%' : '—';
  $('encDetail').textContent = sending ? (sending.backend || 'Encoder') + (gpu ? ' · ' + gpu.encoder + '% NVENC' : '') :
    gpu ? 'NVIDIA encoder load' : 'No encoder sample';
  $('deviceCount').textContent = live ? String(live.devices) : '—';
  $('deviceDetail').textContent = live ? 'Active in 15 s · ' + streams.length + (streams.length === 1 ? ' stream' : ' streams') : 'No device sample';
  const target = gamingRoomState?.active ? gamingRoomState.monitor : streams.length === 1 ? streams[0].target : gamingRoomState?.monitor;
  const stream = streams.filter(s => s.target === target).sort((a,b) => (b.receiver?.at || 0) - (a.receiver?.at || 0))[0];
  const rx = stream?.receiver;
  recordHistory(target, rx);
  const timing = [];
  if (Number.isFinite(rx?.ren_fps)) timing.push(rx.ren_fps + ' FPS decoded');
  else if (Number.isFinite(stream?.enc_fps)) timing.push(stream.enc_fps.toFixed(1) + ' FPS encoded');
  if (Number.isFinite(stream?.fresh_cap_fps)) timing.push(stream.fresh_cap_fps.toFixed(1) + ' fresh/s');
  if (rx?.rtt_ms > 0) timing.push(Math.round(rx.rtt_ms) + ' ms input RTT');
  if (Number.isFinite(rx?.jitter_ms)) timing.push(rx.jitter_ms.toFixed(1) + ' ms frame jitter');
  const text = timing.join(' · ');
  $('playTiming').textContent = text || 'Live readings appear when a stream reports data';
  $('heroTiming').textContent = gamingRoomState?.active ? text : '';
  $('heroTiming').hidden = !$('heroTiming').textContent;
}

function showSettingsAt(destination, id) {
  switchPage(destination);
  requestAnimationFrame(() => {
    const section = $(id);
    section.focus({preventScroll:true});
    section.scrollIntoView({block:'center'});
  });
}
$('connection').onclick = openConnectionPanel;
document.querySelectorAll('[data-connection]').forEach(el => el.onclick = openConnectionPanel);
$('deviceCard').onclick = () => showSettingsAt('diagnostics', 'deviceSettings');
$('moreController').onclick = () => showSettingsAt('gamingroom', 'controllerSettings');
$('moreDisplay').onclick = openV8PresetPicker;
$('moreTheme').onclick = () => $('v8ThemeBtn').click();
$('moreSearch').onclick = openV8QuickSearch;
document.addEventListener('visibilitychange', () => {
  if (document.hidden) linkSamples.length = 0;
  else checkLink();
});
setInterval(checkLink, 4000);

const resourceAdmin = () => data?.access_role === 'control' || !!data?.access_perms?.admin;
const gib = value => Number.isFinite(value) ? Number(value.toFixed(2)) + ' GiB' : '—';
function resourceSummary(vm) {
  const m = vm?.memory;
  if (!vm?.available) return 'Gaming VM unavailable';
  if (vm.state === 'Running') return vm.farmbot_ready ? 'VM running' : 'VM starting';
  if (vm.booting) return 'Booting VM';
  if (vm.state !== 'Off') return vm.state || 'Checking VM';
  if (!m || !Number.isFinite(m.available_gb)) return 'RAM unknown';
  return m.can_boot ? gib(m.planned_mb / 1024) + ' planned' : 'Low PC RAM';
}
function renderResourcePanel(room, live) {
  const vm = room?.vm, m = vm?.memory, gov = vm?.orchestrator;
  const running = vm?.state === 'Running';
  const planning = vm?.available && vm.state === 'Off' && !vm.booting;
  const ready = planning && m?.can_boot && m.planned_mb > 0;
  const low = planning && m?.can_boot === false && Number.isFinite(m.available_gb);
  const streams = live?.streams || [];
  const stream = streams.find(s => s.target === (room?.active ? room.monitor : 'vm:gaming')) ||
    (!room?.active && streams.length === 1 ? streams[0] : null);
  const guest = streams.find(s => s.target === 'vm:gaming' && s.ram_pct > 0);
  $('resourceMode').textContent = !m ? 'NO MEMORY SAMPLE' :
    (m.manager === 'advanced' ? 'ADVANCED MANAGER' : 'BASIC FALLBACK') + (m.monitoring ? ' · MONITORING' : ' · STANDBY');
  $('resourceHeadline').textContent = !room ? 'Waiting for PC data' : ready ? 'Enough memory for the VM' :
    low ? 'Free up PC memory before launch' : resourceSummary(vm);
  $('resourceHeadline').dataset.low = String(!!low);
  $('resourceNote').textContent = !room ? 'Refresh to request a new reading.' :
    !vm?.available ? 'Direct gaming uses a PC monitor. The VM is unavailable.' :
    running ? 'The game runs on a separate Windows desktop. Your PC keeps keyboard and mouse focus. VM memory stays fixed until shutdown.' :
    low ? 'Startup needs ' + gib(m.required_gb) + ' available including ' + gib(m.reserve_gb) + ' for Windows. Close unused apps or choose a PC monitor in Play.' :
    ready ? 'Estimated split of currently available PC memory. FarmBot checks again at launch. RAM stays fixed while the VM runs.' :
    'Waiting for a valid RAM reading or VM state.';
  $('memoryBar').hidden = $('memoryLegend').hidden = !ready;
  if (ready) {
    const sizes = [m.planned_mb / 1024, m.reserve_gb, Math.max(0, m.remaining_gb - m.reserve_gb)];
    const parts = ['legendVm','legendHost','legendExtra'].map((id,i) => {
      $('memoryBar').children[i].style.flex = sizes[i] + ' 1 0px';
      return $(id).textContent = ['Gaming VM','Windows reserve','Spare'][i] + ' · ' + gib(sizes[i]);
    });
    $('memoryBar').setAttribute('aria-label', parts.join(', '));
  }
  $('resFree').textContent = gib(m?.available_gb);
  $('resPressure').textContent = m?.pressure ? 'Memory pressure · ' + m.pressure :
    m ? 'Windows reserve · ' + gib(m.reserve_gb) : 'Waiting for memory data';
  $('resVmLabel').textContent = running ? 'VM allocation' : 'Planned VM RAM';
  $('resVm').textContent = running ? gib(vm.ram_gb || null) : ready ? gib(m.planned_mb / 1024) : '—';
  $('resGuest').textContent = running && guest ? guest.ram_pct + '% used · ' + guest.ram_avail_mb + ' MiB free' :
    running ? 'Guest usage unavailable' : vm?.available ? vm.state : 'No VM detected';
  const applied = running && gov?.active && gov?.applied_mode;
  $('resCpu').textContent = applied && gov.vm_cpu_max > 0 ? gov.vm_cpu_max + '%' : '—';
  $('resCpuNote').textContent = applied ? applied.replaceAll('_',' ').toLowerCase() + ' · ' + gov.eco_parked_count + ' background apps in EcoQoS' :
    running ? 'Waiting for scheduler' : 'Scheduler idle';
  $('resNet').textContent = stream?.net_state ? stream.net_state[0].toUpperCase() + stream.net_state.slice(1) : '—';
  const network = [];
  if (stream?.pacing_kbps > 0) network.push((stream.pacing_kbps / 1000).toFixed(1) + ' Mbps pacing');
  if (Number.isFinite(stream?.qdelay_ms)) network.push(stream.qdelay_ms.toFixed(1) + ' ms queue');
  if (stream?.fec_group > 0) network.push('1 parity per ' + stream.fec_group + ' packets');
  $('resNetNote').textContent = network.join(' · ') || 'Waiting for stream data';
}

let resourceLoading = false;
async function refreshResources() {
  if (resourceLoading || !resourceAdmin() || page !== 'resources') return;
  resourceLoading = $('resourceRefresh').disabled = true;
  try {
    const room = await pollDashboard('/api/gaming/room');
    if (resourceAdmin() && page === 'resources') renderResourcePanel(room, Date.now()-lastLiveAt < 6000 ? data?.live : null);
  } catch (_) {
    renderResourcePanel(null, null);
  } finally {
    resourceLoading = $('resourceRefresh').disabled = false;
  }
}
$('resourceRefresh').onclick = refreshResources;
$('resourceScan').onclick = async () => {
  if (!resourceAdmin()) return;
  $('resourceScan').disabled = true;
  $('resourceApps').replaceChildren();
  $('scanNote').textContent = 'Checking private working sets…';
  try {
    const info = await api('/api/gaming/host-ram', {});
    if (!resourceAdmin() || page !== 'resources') return;
    const apps = (info.apps || []).slice(0,6);
    $('scanNote').textContent = apps.length ? 'Private working sets · ' + new Date().toLocaleTimeString() : 'No process readings available.';
    apps.forEach(app => {
      const row = document.createElement('div');
      const name = document.createElement('span'), amount = document.createElement('strong');
      name.textContent = app.name;
      amount.textContent = app.mb + ' MiB';
      row.append(name,amount);
      $('resourceApps').append(row);
    });
  } catch (err) { $('scanNote').textContent = err.message; }
  finally { $('resourceScan').disabled = false; }
};
$('moreGraphs').onclick = () => showSettingsAt('settingsHub','streamHistory');
const moreIcons = [
  'M2 13h5l3-9 4 16 3-7h5', 'M3 3v18h18M6 15l5-6 4 3 6-7',
  'M3 7h4m5 0h9M3 17h9m5 0h4M7 5h5v4H7zM12 15h5v4h-5z',
  'M2 8Q12 0 22 8M5 12q7-6 14 0M9 16q3-3 6 0M12 20v-.5',
  'M5 3h10l4 4v14H5zM9 11h6m-6 5h6M14 3v5h5',
  'M5 6h14l3 12-3 1-4-4H9l-4 4-3-1zM6 11h4m-2-2v4m7-2h.1m2-2h.1',
  'M2 4h20v13H2zM12 17v4m-5 0h10',
  'M5 2h14v20H5zM9 6h6M9 12l2 2 4-4M11 18h2',
  'M2 4h20v16H2zM6 9l3 3-3 3m6 0h5',
  'M2 5h7l3 3h10v12H2z',
  'M20 14A9 9 0 0110 3a9 9 0 1010 11z',
  'M17 10a7 7 0 11-14 0 7 7 0 0114 0M15 15l6 6'
];
document.querySelectorAll('#more .more-grid button').forEach((b,i) => {
  if (moreIcons[i]) b.insertAdjacentHTML('afterbegin', '<svg aria-hidden="true" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" fill="none"><path d="' + moreIcons[i] + '"/></svg>');
});

function setRailCompact(compact) {
  $('app').classList.toggle('compact', compact);
  const toggle = $('railToggle');
  toggle.title = compact ? 'Expand sidebar' : 'Collapse sidebar';
  toggle.setAttribute('aria-label', toggle.title);
  toggle.setAttribute('aria-expanded', String(!compact));
}
document.querySelectorAll('#v8Rail [data-page]').forEach(button => {
  button.title = button.textContent.trim();
  button.setAttribute('aria-label', button.title);
});
try { setRailCompact(localStorage.getItem('fb_compact') === '1'); } catch (_) {}
$('railToggle').onclick = () => {
  const compact = !$('app').classList.contains('compact');
  setRailCompact(compact);
  try { localStorage.setItem('fb_compact', compact ? '1' : '0'); } catch (_) {}
};

const recentTrack = $('recentTrack');
function updateScrollButtons() {
  const end = recentTrack.scrollWidth - recentTrack.clientWidth;
  $('recentBack').hidden = $('recentNext').hidden = end <= 1;
  $('recentBack').disabled = recentTrack.scrollLeft < 1;
  $('recentNext').disabled = recentTrack.scrollLeft >= end - 1;
}
recentTrack.onscroll = updateScrollButtons;
window.addEventListener('resize', updateScrollButtons);
window.matchMedia('(min-width:769px)').addEventListener('change', () => syncV8Navigation(page));
for (const [button, direction] of [['recentBack', -1], ['recentNext', 1]]) {
  $(button).onclick = () => recentTrack.scrollBy({left: direction * recentTrack.clientWidth, behavior:'smooth'});
}
function playDuration(g) {
  const mins = Math.floor((g.play_seconds || 0) / 60);
  if (!g.last_played) return 'Play game';
  if (!mins) return '<1 min played';
  return (mins >= 60 ? Math.floor(mins / 60) + 'h ' : '') + mins % 60 + 'm played';
}
let recentSignature = '';
function renderRecentGames(rm) {
  const library = rm?.library || [];
  $('recentGames').hidden = !library.length || !(data?.access_role === 'control' || data?.access_perms?.admin);
  if ($('recentGames').hidden) return;
  const played = library.filter(g => g.last_played > 0).sort((a,b) => b.last_played - a.last_played);
  $('recentTitle').textContent = played.length ? 'Recent games' : 'Pinned games';
  const games = (played.length ? played : library).slice(0, 12);
  const signature = JSON.stringify(games.map(g => [g.id, g.name, g.path, playDuration(g)]));
  if (recentSignature !== signature) {
    recentSignature = signature;
    recentTrack.replaceChildren(...games.map(g => {
      const card = document.createElement('button');
      card.type = 'button';
      card.title = g.name;
      const art = document.createElement('span');
      art.className = 'game-art';
      art.setAttribute('aria-hidden', 'true');
      const img = new Image();
      img.alt = '';
      img.loading = 'lazy';
      img.onerror = () => { art.textContent = (g.name || '?')[0].toUpperCase(); };
      img.src = '/api/gaming/icon?id=' + encodeURIComponent(g.id);
      art.append(img);
      const title = document.createElement('strong');
      title.textContent = g.name;
      const elapsed = document.createElement('small');
      elapsed.textContent = playDuration(g);
      card.append(art, title, elapsed);
      card.onclick = () => {
        const room = gamingRoomState;
        if (room?.active && room.state === 'playing') {
          if (room.game_path === g.path) return ensureGameStartedAndEnter();
          msg('End the current game in Play before starting another.');
          return;
        }
        launchGameAndEnter({game_path:g.path, game_name:g.name}, true);
      };
      return card;
    }));
  }
  requestAnimationFrame(updateScrollButtons);
}

const liveHistory = [];
let historyTarget, savedHistory = [], historyMode = 'saved', historyRequest = 0;
function recordHistory(target, rx) {
  if (target !== historyTarget) {
    historyTarget = target;
    liveHistory.length = 0;
  }
  const last = liveHistory[liveHistory.length - 1];
  if (rx?.at && (!last || rx.at > last.at)) {
    liveHistory.push({...rx, fps:rx.ren_fps, received:Date.now()});
    if (liveHistory.length > 60) liveHistory.shift();
  }
  if (page === 'settingsHub' && historyMode === 'live') drawHistory();
}
function drawHistory() {
  const live = historyMode === 'live';
  const rows = live ? liveHistory : savedHistory;
  document.querySelectorAll('[data-history]').forEach(b => b.setAttribute('aria-pressed', String(historyMode === b.dataset.history)));
  const last = rows[rows.length - 1];
  const stale = live && (!last || Date.now() - last.received > 5000);
  const series = [['fps',live ? 'Decoded FPS' : 'Session FPS',''], ['rtt_ms','Input RTT',' ms'], ['jitter_ms','Frame jitter',' ms']];
  $('historyGraphs').innerHTML = series.map(([key,label,unit]) => {
    const valid = n => Number.isFinite(n) && (key !== 'rtt_ms' || n > 0);
    const values = rows.map(row => row[key]).filter(valid);
    const max = Math.max(1,...values);
    const format = n => valid(n) ? n.toFixed(1) + unit : '—';
    let path = '', dots = '', previous;
    rows.forEach((row,i) => {
      const n = row[key];
      if (!valid(n)) { previous = null; return; }
      const x = rows.length === 1 ? 100 : 200 * i / (rows.length - 1);
      const y = 58 - n / max * 52;
      path += (previous && (!live || row.at - previous.at <= 5) ? 'L' : 'M') + x + ',' + y;
      const stamp = new Date(1000 * (live ? row.at : row.mtime));
      const time = Number.isFinite(stamp.getTime()) ? stamp.toLocaleString() : '';
      dots += `<circle cx="${x}" cy="${y}" r="3"><title>${esc(time)} · ${format(n)}</title></circle>`;
      previous = row;
    });
    const range = values.length ? format(Math.min(...values)) + ' – ' + format(Math.max(...values)) : 'No samples';
    return `<article><small>${label}</small><strong>${stale ? '—' : format(last?.[key])}</strong>
      <svg viewBox="0 0 200 64" role="img" aria-label="${label} history, ${range}" fill="currentColor">
        <path d="M0 58H200 M0 32H200 M0 6H200" stroke="currentColor" opacity=".16"/>
        <path d="${path}" fill="none" stroke="currentColor" stroke-width="2.5"/>${dots}
      </svg><small>${range}</small></article>`;
  }).join('');
  $('historyInfo').textContent = live
    ? (stale ? 'Waiting for fresh receiver data. ' : '') + 'Up to 60 receiver samples for ' + (historyTarget || 'the current screen') + ', oldest first.'
    : rows.length ? rows.length + ' saved sessions, oldest first. Values show the latest session and range.' : 'Finish a stream to see saved results.';
}
document.querySelectorAll('[data-history]').forEach(button => button.onclick = () => {
  historyMode = button.dataset.history;
  drawHistory();
});
function showPadInfo() {
  const pad = detectBrowserGamepadInfo();
  $('padSummary').textContent = pad.type === 'physical' ? pad.name : 'No physical controller detected. Press a button, then try Detect.';
}
$('padRefresh').onclick = showPadInfo;
$('padSettings').onclick = () => showSettingsAt('gamingroom', 'controllerSettings');
document.querySelectorAll('[data-volume]').forEach(button => button.onclick = () =>
  post('/api/input', {kind:'key', key:button.dataset.volume}, 'PC volume key sent'));
$('phoneAudio').onchange = () => window.FarmBotNative.setPhoneSound($('phoneAudio').checked);

async function loadStreamSettings() {
  showPadInfo();
  const native = window.FarmBotNative;
  const phone = typeof native?.phoneSound === 'function' && typeof native?.setPhoneSound === 'function';
  $('phoneAudioLine').hidden = !phone;
  if (phone) $('phoneAudio').checked = native.phoneSound();
  $('audioInfo').textContent = document.body.classList.contains('guest-no-pc')
    ? 'PC volume requires desktop control.' : 'Volume buttons change the PC speakers immediately.';
  loadNetworkRouting(false);
  const request = ++historyRequest;
  savedHistory = [];
  drawHistory();
  if (!(data?.access_role === 'control' || data?.access_perms?.admin)) return;
  try {
    const res = await api('/api/session-reports?limit=24');
    if (request !== historyRequest) return;
    const seen = new Set();
    savedHistory = (res?.reports || []).filter(row => {
      if (!row.history_id) return true;
      if (seen.has(row.history_id)) return false;
      seen.add(row.history_id);
      return true;
    }).slice(0,12).reverse();
    drawHistory();
  } catch (_) {
    if (request === historyRequest && historyMode === 'saved') $('historyInfo').textContent = 'Could not load saved reports.';
  }
}
for (const profile of Object.values(V8_PRESETS)) {
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'secondary';
  button.dataset.profile = profile.id;
  button.innerHTML = '<strong>' + profile.label + '</strong><small>' + profile.desc + '</small>';
  button.onclick = () => applyV8StreamPreset(profile.id);
  $('streamProfiles').append(button);
}

const NETWORK_ROUTE_OPTIONS = [
  { id: 'auto', label: '🟢 Auto — Recommended', desc: 'Automatically select the best working route' },
  { id: 'lan', label: '🏠 Direct LAN', desc: 'Force hotspot / Wi-Fi' },
  { id: 'wan_direct', label: '⚡ Direct WAN', desc: 'Prefer internet P2P' },
  { id: 'azure', label: '☁️ Azure UDP', desc: 'Force Azure relay' },
  { id: 'cloudflare', label: '🌐 Cloudflare', desc: 'Force WebSocket fallback' },
];
let activeNetworkRouteMode = (() => {
  try {
    if (typeof window.FarmBotNative?.routeMode === 'function') return window.FarmBotNative.routeMode() || 'auto';
    return localStorage.getItem('fb_route_mode') || 'auto';
  } catch (_) { return 'auto'; }
})();

function renderNetworkRouteButtons() {
  const box = $('networkRouteButtons');
  if (!box) return;
  box.querySelectorAll('button[data-route]').forEach((btn) => {
    const selected = btn.dataset.route === activeNetworkRouteMode;
    btn.classList.toggle('is-selected', selected);
    btn.setAttribute('aria-pressed', selected ? 'true' : 'false');
  });
}

async function selectNetworkRouteMode(mode) {
  const clean = NETWORK_ROUTE_OPTIONS.some((o) => o.id === mode) ? mode : 'auto';
  activeNetworkRouteMode = clean;
  try { localStorage.setItem('fb_route_mode', clean); } catch (_) {}
  try { if (typeof window.FarmBotNative?.setRouteMode === 'function') window.FarmBotNative.setRouteMode(clean); } catch (_) {}
  renderNetworkRouteButtons();
  try {
    await api('/api/network/route', { route_mode: clean });
    const opt = NETWORK_ROUTE_OPTIONS.find((o) => o.id === clean);
    msg(`Route mode: ${opt ? opt.label : clean}`);
  } catch (err) {
    msg(`Route saved locally (${err?.message || 'offline'})`, true);
  }
}

async function loadNetworkRouting(forceProbe = false) {
  renderNetworkRouteButtons();
  try {
    const res = await api('/api/network/latency' + (forceProbe ? '?refresh=1' : ''));
    if (!res || !res.ok) return;
    if (res.route_mode && NETWORK_ROUTE_OPTIONS.some((o) => o.id === res.route_mode)) {
      activeNetworkRouteMode = res.route_mode;
      try { localStorage.setItem('fb_route_mode', res.route_mode); } catch (_) {}
      try { if (typeof window.FarmBotNative?.setRouteMode === 'function') window.FarmBotNative.setRouteMode(res.route_mode); } catch (_) {}
      renderNetworkRouteButtons();
    }
    const paths = res.paths || {};
    const az = paths.azure_turn || {};
    const cf = paths.cloudflare_turn || {};
    const st = paths.direct_stun || {};
    const e2e = res.e2e || null;
    const sig = res.signalling || {};

    if ($('routeE2eVal')) {
      $('routeE2eVal').textContent = e2e && e2e.last_ms != null ? `${Math.round(e2e.last_ms)} ms` : 'Idle';
      $('routeE2eNote').textContent = e2e
        ? `${e2e.transport || 'active'} · avg ${Math.round(e2e.ewma_ms || e2e.last_ms)} ms`
        : 'Measures complete phone → game path during play';
    }
    if ($('routeAzVal')) {
      $('routeAzVal').textContent = az.ok && az.last_ms != null ? `${Math.round(az.last_ms)} ms` : (az.host ? 'Offline' : 'Not set');
      $('routeAzNote').textContent = az.host
        ? `${az.host}${az.ewma_ms != null ? ` · avg ${Math.round(az.ewma_ms)} ms` : ''}`
        : 'Configure Azure coturn to enable';
    }
    if ($('routeStunVal')) {
      const bestMs = cf.ok && cf.last_ms != null ? cf.last_ms : (st.ok ? st.last_ms : null);
      $('routeStunVal').textContent = bestMs != null ? `${Math.round(bestMs)} ms` : 'Unavailable';
      $('routeStunNote').textContent = cf.ok && st.ok
        ? `CF ${Math.round(cf.last_ms)} ms · STUN ${Math.round(st.last_ms)} ms`
        : (st.ok ? `Google STUN ${Math.round(st.last_ms)} ms` : 'UDP probe blocked or offline');
    }
    if ($('routeSigVal')) {
      const lanCount = Array.isArray(sig.lan_urls) ? sig.lan_urls.length : 0;
      $('routeSigVal').textContent = sig.cloudflare_ready ? 'Online' : (sig.cloudflare_checking ? 'Verifying…' : (lanCount > 0 ? 'LAN only' : 'Offline'));
      $('routeSigNote').textContent = sig.cloudflare_ready
        ? `Cloudflare + ${lanCount} LAN endpoint${lanCount === 1 ? '' : 's'}`
        : (sig.cloudflare_checking ? 'Waiting for Cloudflare DNS verification' : 'Cloudflare signalling offline; LAN direct still works');
    }
    if ($('routeSignallingNote')) {
      $('routeSignallingNote').textContent = sig.note || '';
    }
  } catch (_) {}
}

if ($('networkRouteButtons')) {
  for (const opt of NETWORK_ROUTE_OPTIONS) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'secondary route-pill';
    btn.dataset.route = opt.id;
    btn.innerHTML = '<strong>' + opt.label + '</strong><small>' + opt.desc + '</small>';
    btn.onclick = () => selectNetworkRouteMode(opt.id);
    $('networkRouteButtons').append(btn);
  }
  renderNetworkRouteButtons();
}
$('refreshRouteLatencyBtn')?.addEventListener('click', () => loadNetworkRouting(true));

 // Wire v8 Theme, Search, Preset & Hero Controls
applyV8Theme((() => { try { return localStorage.getItem('fb_theme') || 'midnight'; } catch (_) { return 'midnight'; } })());
applyV8StreamPreset(getV8StreamPreset().id);
syncV8Navigation(page, 'home');

$('v8ThemeBtn')?.addEventListener('click', () => {
  const cur = document.documentElement.dataset.theme || 'midnight';
  const idx = V8_THEMES.findIndex((t) => t.id === cur);
  const next = V8_THEMES[(idx + 1) % V8_THEMES.length];
  applyV8Theme(next.id);
  msg(`Theme: ${next.label}`);
});
$('v8SearchBtn')?.addEventListener('click', () => openV8QuickSearch());
$('v8HeroPresetBtn')?.addEventListener('click', () => openV8PresetPicker());
$('grPresetBtn')?.addEventListener('click', () => openV8PresetPicker());
$('grSearchInput')?.addEventListener('input', () => filterV8GameLibrary());
$('v8HeroPlayBtn')?.addEventListener('click', () => {
  if (gamingRoomState && gamingRoomState.active) {
    ensureGameStartedAndEnter();
  } else {
    switchPage('gamingroom', 'play');
  }
});
document.addEventListener('keydown', (e) => {
  if ((e.ctrlKey || e.metaKey) && String(e.key || '').toLowerCase() === 'k') {
    e.preventDefault();
    if ($('app') && !$('app').hidden) openV8QuickSearch();
  }
});

bootstrap();
