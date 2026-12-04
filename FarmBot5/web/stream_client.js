'use strict';

// Reuse the last painted image during reconnects; never clear to black.
function createCanvasStream({ target, quality, fps, canvas, onPaint, onState, onSocket, onInfo, onPong }) {
  let stopped = false, socket = null, player = null, retry = null, generation = 0;
  let jpeg = !SUPPORTS_WEBCODECS, failures = 0, lastPaint = 0, openedAt = 0;
  let captureError = '', backend = '', received = 0, frames = 0, painting = false;
  let lastInfoSig = '';
  let sampleAt = performance.now(), lastChange = 0;
  const automatic = quality === 'auto';
  const levels = ['360', '720', '1080', '1080u'];
  let level = automatic ? 1 : Math.max(0, levels.indexOf(quality));

  function report(label, error = false) {
    if (!stopped && onState) onState(label, error);
  }
  function painted(w, h) {
    if (stopped) return;
    lastPaint = performance.now();
    frames++;
    failures = 0;
    if (!captureError && onPaint) onPaint(w, h);
  }
  function disconnect() {
    generation++;
    if (player) player.close();
    player = null;
    const old = socket;
    socket = null;
    if (old) { old.onclose = null; old.close(); }
  }
  function schedule(delay) {
    disconnect();
    clearTimeout(retry);
    if (!stopped) retry = setTimeout(connect, delay);
  }
  function fallback(reason) {
    if (stopped || jpeg) return;
    jpeg = true;
    report('Using JPEG fallback: ' + (reason?.message || reason || 'decoder unavailable'));
    schedule(100);
  }
  function connect() {
    if (stopped) return;
    const gen = ++generation;
    captureError = '';
    lastPaint = 0;
    sampleAt = openedAt = performance.now();
    received = frames = 0;
    report('Connecting…');
    if (!jpeg) {
      try { player = createH264Player(canvas, painted, fallback); }
      catch (err) { fallback(err); return; }
    }
    const ws = new WebSocket(wsUrlFor(target, levels[level], fps, jpeg ? 'jpeg' : 'h264'));
    ws.binaryType = 'arraybuffer';
    socket = ws;
    if (onSocket) onSocket(ws);
    ws.onmessage = async (ev) => {
      if (stopped || gen !== generation) return;
      if (ev.data instanceof ArrayBuffer) {
        received += ev.data.byteLength;
        const u8 = new Uint8Array(ev.data);
        if (u8[0] === 255 && u8[1] === 216) {
          if (painting) return;
          painting = true;
          try {
            const blob = new Blob([ev.data], { type: 'image/jpeg' });
            if (typeof createImageBitmap === 'function') {
              const bitmap = await createImageBitmap(blob);
              try {
                if (!stopped && gen === generation) {
                  if (canvas.width !== bitmap.width) canvas.width = bitmap.width;
                  if (canvas.height !== bitmap.height) canvas.height = bitmap.height;
                  canvas.getContext('2d').drawImage(bitmap, 0, 0);
                  captureError = '';
                  painted(canvas.width, canvas.height);
                }
              } finally { bitmap.close(); }
            } else if (!stopped && gen === generation) {
              await paintBlobToCanvas(canvas, blob);
              captureError = '';
              if (gen === generation) painted(canvas.width, canvas.height);
            }
          } catch (err) { report('JPEG decode failed: ' + err.message, true); }
          finally {
            painting = false;
            if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: 'ack' }));
          }
        } else if (player) {
          player.push(ev.data);
        }
      } else {
        try {
          const info = JSON.parse(ev.data);
          if (info.type === 'room_pong') {
            if (onPong) onPong(info.t);
            return;
          }
          if (info.type === 'stream_info') {
            backend = info.backend || info.codec;
            if (onInfo) onInfo(info);
            const sig = `${info.codec || ''}:${info.width || 0}x${info.height || 0}`;
            if (player && lastInfoSig && sig !== lastInfoSig) player.reset();
            lastInfoSig = sig;
          }
          if (info.type === 'stream_status') captureError = info.error || '';
          if (info.error) {
            if (!info.recovering) captureError = info.error;
            report(info.error, true);
          }
        } catch (_) {}
      }
    };
    ws.onclose = () => {
      if (stopped || gen !== generation) return;
      report('Reconnecting…', true);
      schedule(Math.min(10000, 700 * 2 ** Math.min(failures++, 4)));
    };
    ws.onerror = () => report('Stream connection failed; retrying…', true);
  }

  const watchdog = setInterval(() => {
    if (stopped || !socket) return;
    const now = performance.now();
    const age = now - (lastPaint || openedAt);
    if (captureError) report(captureError, true);
    else if (age > 3000) report('Capture stalled · last frame ' + Math.round(age / 1000) + 's ago', true);
    if (!captureError && age > 8000) {
      if (!jpeg) fallback('No decoded frames');
      else schedule(1500);
      return;
    }
    const elapsed = now - sampleAt;
    if (elapsed < 4000) return;
    const actualFps = frames * 1000 / elapsed;
    const mbps = received * 8 / elapsed / 1000;
    if (!captureError && frames) report(`LIVE · ${Math.round(actualFps)} FPS · ${levels[level]}p · ${backend} · ${mbps.toFixed(1)} Mbps`);
    if (automatic && !captureError && frames && now - lastChange > 15000) {
      let next = level;
      if (actualFps < fps * 0.65) next = Math.max(0, level - 1);
      else if (!jpeg && actualFps >= fps * 0.9 && now - lastChange > 30000) next = Math.min(2, level + 1);
      if (next !== level) {
        level = next;
        lastChange = now;
        schedule(100);
      }
    }
    sampleAt = now;
    frames = received = 0;
  }, 1000);
  connect();
  return {
    close() { stopped = true; clearInterval(watchdog); clearTimeout(retry); disconnect(); },
    get socket() { return socket; },
  };
}
