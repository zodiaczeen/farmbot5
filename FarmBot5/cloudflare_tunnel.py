"""Cloudflare Tunnel manager (free HTTPS + WSS edge routing via cloudflared.exe).

Supports two modes:
  1. Quick Tunnel (zero account, zero card, zero domain): spawns `cloudflared tunnel --url http://127.0.0.1:<port>`
     and parses the live `https://<random>.trycloudflare.com` URL in ~2-3 seconds.
  2. Named Tunnel (optional free permanent URL): spawns `cloudflared tunnel run --token <token>`
     using your custom Cloudflare Zero Trust tunnel token & hostname.
"""
import atexit
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
TRY_URL_RE = re.compile(r'https://[a-z0-9-]+\.trycloudflare\.com', re.IGNORECASE)


def _tls_context():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def find_cloudflared():
    bundled = HERE / 'bin' / 'cloudflared.exe'
    if bundled.is_file():
        return str(bundled)
    return shutil.which('cloudflared') or ''


def publish_sync_url(sync_url, sync_secret, tunnel_url, pc_id='', pc_name='', owner=''):
    """Push this PC's active Quick Tunnel URL & identity to the multi-PC Cloudflare Worker registry."""
    su = str(sync_url or '').strip().rstrip('/')
    sk = str(sync_secret or '').strip()
    tu = str(tunnel_url or '').strip().rstrip('/')
    if not su or not sk or not tu:
        return False, 'Sync URL or secret not configured'
    host_name = str(pc_name or socket.gethostname() or 'FarmBot PC').strip()
    pid = str(pc_id or host_name).strip().lower()
    payload_str = json.dumps({
        'url': tu,
        'pc_id': pid,
        'name': host_name,
        'owner': str(owner or os.environ.get('USERNAME', '')).strip(),
    })
    req = urllib.request.Request(
        su + '/update',
        data=payload_str.encode('utf-8'),
        headers={
            'Content-Type': 'application/json',
            'Authorization': 'Bearer ' + sk,
            'User-Agent': 'FarmBot6/6.0',
        },
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=8, context=_tls_context()) as r:
            return (200 <= r.status < 300), ''
    except Exception as exc:
        # Fallback to Windows built-in curl.exe (uses up-to-date Windows Schannel CA store with full TLS verification)
        curl = shutil.which('curl.exe') or shutil.which('curl')
        if curl:
            try:
                r = subprocess.run(
                    [
                        curl, '-fsS', '--max-time', '8', '-X', 'POST', su + '/update',
                        '-H', 'Content-Type: application/json',
                        '-H', 'Authorization: Bearer ' + sk,
                        '-H', 'User-Agent: FarmBot6/6.0',
                        '--data-binary', '@-',
                    ],
                    input=payload_str,
                    capture_output=True,
                    text=True,
                    timeout=10,
                    creationflags=CREATE_NO_WINDOW,
                )
                if r.returncode == 0:
                    return True, ''
                return False, (r.stderr or r.stdout or str(exc)).strip()[:200]
            except Exception as exc2:
                return False, str(exc2)
        return False, str(exc)


def _list_windows_processes(image_name):
    """Return list of (pid, exe_path, cmdline) for image_name via CIM; returns None on failure (fail-safe)."""
    if os.name != 'nt':
        return []
    ps_cmd = (
        f"Get-CimInstance Win32_Process -Filter \"Name='{image_name}'\" "
        "| ForEach-Object { '{0}\t{1}\t{2}' -f $_.ProcessId, $_.ExecutablePath, $_.CommandLine }"
    )
    try:
        out = subprocess.check_output(
            ['powershell', '-NoProfile', '-NonInteractive', '-Command', ps_cmd],
            text=True,
            errors='replace',
            timeout=6,
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception:
        return None
    procs = []
    for line in out.splitlines():
        parts = line.split('\t', 2)
        if len(parts) >= 1 and parts[0].strip().isdigit():
            pid = int(parts[0].strip())
            exe = parts[1].strip() if len(parts) >= 2 else ''
            cmdline = parts[2].strip() if len(parts) >= 3 else ''
            procs.append((pid, exe, cmdline))
    return procs


def _is_farmbot_cloudflared(exe_path, cmdline, port=8765):
    """Only match cloudflared.exe instances owned by FarmBot (never unrelated user tunnels)."""
    exe_low = (exe_path or '').replace('/', '\\').lower()
    cmd_low = (cmdline or '').replace('/', '\\').lower()
    bundled_low = str((HERE / 'bin' / 'cloudflared.exe').resolve()).replace('/', '\\').lower()
    if exe_low and exe_low == bundled_low:
        return True
    if '\\farmbot5\\bin\\cloudflared.exe' in exe_low or '\\farmbot5\\bin\\cloudflared.exe' in cmd_low:
        return True
    target_url = f'http://127.0.0.1:{int(port)}'
    if target_url in cmd_low and 'tunnel' in cmd_low:
        return True
    return False


def cleanup_orphan_cloudflared(keep_pid=None, port=8765):
    """Terminate ONLY FarmBot-owned stale cloudflared.exe processes (never unrelated tunnels)."""
    if os.name != 'nt':
        return 0
    procs = _list_windows_processes('cloudflared.exe')
    if not procs:
        return 0
    killed = 0
    for pid, exe, cmdline in procs:
        if keep_pid and pid == int(keep_pid):
            continue
        if not _is_farmbot_cloudflared(exe, cmdline, port=port):
            continue
        try:
            subprocess.run(
                ['taskkill', '/PID', str(pid), '/F'],
                capture_output=True,
                timeout=4,
                creationflags=CREATE_NO_WINDOW,
            )
            killed += 1
        except Exception:
            pass
    return killed


class CloudflareTunnelManager:
    def __init__(self, port=8765, on_url=None):
        self.port = int(port)
        self.on_url = on_url
        self._lock = threading.Lock()
        self._proc = None
        self._stop_ev = threading.Event()
        self._thread = None
        self._watchdog_thread = None
        self._exe = ''
        self._mode = 'quick'
        self._token = ''
        self._hostname = ''
        self._url = ''
        self._error = ''
        self._started_at = 0.0
        self._health_fail_streak = 0
        self._last_probe_at = 0.0
        self._last_publish_at = 0.0
        self._publish_refresh_sec = 15 * 60.0  # Refresh directory heartbeat every 15 min (< 30 min TTL)
        atexit.register(self.stop)

    def available(self):
        return bool(find_cloudflared())

    def status(self):
        with self._lock:
            alive = self._proc is not None and self._proc.poll() is None
            return {
                'available': self.available(),
                'running': alive,
                'mode': self._mode,
                'url': self._url if alive else '',
                'hostname': self._hostname,
                'token_configured': bool(self._token),
                'error': self._error,
            }

    def start(self, token='', hostname='', wait_seconds=12.0):
        exe = find_cloudflared()
        if not exe:
            raise ValueError('cloudflared.exe not found in FarmBot5/bin/')
        token = str(token or '').strip()
        hostname = str(hostname or '').strip()
        if hostname and not (hostname.startswith('https://') or hostname.startswith('http://')):
            hostname = 'https://' + hostname
        hostname = hostname.rstrip('/')

        with self._lock:
            self._stop_unlocked()
            # Clean only leftover FarmBot-owned orphan cloudflared.exe instances before spawning a fresh tunnel
            cleanup_orphan_cloudflared(keep_pid=None, port=self.port)
            self._stop_ev.clear()
            self._exe = exe
            self._token = token
            self._hostname = hostname
            self._mode = 'named' if token else 'quick'
            self._url = hostname if token else ''
            self._error = ''
            self._started_at = time.time()
            self._health_fail_streak = 0
            self._last_probe_at = time.monotonic()
            self._last_publish_at = 0.0
            self._spawn_unlocked(exe)
            if self._mode == 'named' and self._url and self.on_url:
                self._last_publish_at = time.monotonic()
                threading.Thread(target=self.on_url, args=(self._url,), daemon=True).start()
            if self._watchdog_thread is None or not self._watchdog_thread.is_alive():
                self._watchdog_thread = threading.Thread(target=self._watchdog_loop, daemon=True, name='CF-TunnelWatchdog')
                self._watchdog_thread.start()

        deadline = time.monotonic() + float(wait_seconds)
        while time.monotonic() < deadline:
            st = self.status()
            if not st['running']:
                if st['error']:
                    raise RuntimeError(st['error'])
                break
            if st['url']:
                return st
            if self._mode == 'named' and (time.time() - self._started_at) >= 2.0:
                return st
            time.sleep(0.2)
        return self.status()

    def _spawn_unlocked(self, exe):
        if self._mode == 'named':
            cmd = [exe, 'tunnel', '--no-autoupdate', 'run', '--token', self._token]
        else:
            cmd = [
                exe, 'tunnel', '--no-autoupdate',
                '--url', f'http://127.0.0.1:{self.port}',
            ]
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding='utf-8',
            errors='replace',
            bufsize=1,
            creationflags=CREATE_NO_WINDOW,
        )
        proc = self._proc

        def _reader():
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    if self._stop_ev.is_set():
                        break
                    m = TRY_URL_RE.search(line)
                    if m:
                        new_url = m.group(0).rstrip('/')
                        with self._lock:
                            self._url = new_url
                            self._error = ''
                            self._last_publish_at = time.monotonic()
                        cb = self.on_url
                        if cb:
                            threading.Thread(target=cb, args=(new_url,), daemon=True).start()
                    elif 'ERR ' in line or 'failed to' in line.lower():
                        with self._lock:
                            if not self._url:
                                self._error = line.strip()[:220]
            except Exception:
                pass

        self._thread = threading.Thread(target=_reader, daemon=True)
        self._thread.start()

    def _probe_url_health(self, url, timeout=8.0):
        """Return True if <url>/api/health answers HTTP 200; False on 530/502/DNS/timeout."""
        target = str(url or '').strip().rstrip('/') + '/api/health'
        if not target.startswith('http'):
            return False
        req = urllib.request.Request(target, headers={'User-Agent': 'FarmBot6-Watchdog/1.0'})
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=_tls_context()) as r:
                return 200 <= r.status < 300
        except Exception:
            curl = shutil.which('curl.exe') or shutil.which('curl')
            if curl:
                try:
                    res = subprocess.run(
                        [curl, '-fsS', '--max-time', str(int(timeout)), target],
                        capture_output=True,
                        timeout=timeout + 2,
                        creationflags=CREATE_NO_WINDOW,
                    )
                    return res.returncode == 0
                except Exception:
                    return False
            return False

    def _check_watchdog_once(self):
        """Inspect tunnel process + quick-tunnel edge health; auto-respawn on death or stale 530 DNS."""
        if self._stop_ev.is_set():
            return False
        with self._lock:
            exe = self._exe
            proc = self._proc
            mode = self._mode
            url = self._url
            started_at = self._started_at
        if not exe:
            return False
        # 1. Process crashed/exited unexpectedly -> respawn immediately!
        if proc is None or proc.poll() is not None:
            named_url = ''
            with self._lock:
                if self._stop_ev.is_set():
                    return False
                self._error = 'Tunnel exited; restarting...'
                self._url = self._hostname if self._mode == 'named' else ''
                self._health_fail_streak = 0
                self._started_at = time.time()
                self._spawn_unlocked(exe)
                if self._mode == 'named' and self._url:
                    named_url = self._url
                    self._last_publish_at = time.monotonic()
            if named_url and self.on_url:
                threading.Thread(target=self.on_url, args=(named_url,), daemon=True).start()
            return True
        # 1b. Periodic directory heartbeat refresh (< 30 min TTL) so stable tunnels never appear offline!
        now_m = time.monotonic()
        if url and self.on_url and (now_m - self._last_publish_at) >= self._publish_refresh_sec:
            with self._lock:
                self._last_publish_at = now_m
            threading.Thread(target=self.on_url, args=(url,), daemon=True).start()
        # 2. Quick tunnel edge route check (every ~20s when healthy, 5s fast re-check after 1st failure)
        #    so Cloudflare 530/502 Origin DNS errors rotate in ~25-30s instead of 2+ minutes!
        probe_interval = 5.0 if self._health_fail_streak >= 1 else 20.0
        if mode == 'quick' and url and (time.time() - started_at) >= 20.0 and (now_m - self._last_probe_at) >= probe_interval:
            self._last_probe_at = now_m
            if self._probe_url_health(url, timeout=8.0):
                self._health_fail_streak = 0
                return False
            # Only blame the tunnel if local host itself is healthy
            if not self._probe_url_health(f'http://127.0.0.1:{self.port}', timeout=3.0):
                return False
            self._health_fail_streak += 1
            if self._health_fail_streak >= 2:
                with self._lock:
                    if self._stop_ev.is_set():
                        return False
                    self._stop_unlocked()
                    self._stop_ev.clear()
                    self._error = 'Cloudflare quick tunnel stalled (530/DNS); rotating URL...'
                    self._url = ''
                    self._health_fail_streak = 0
                    self._started_at = time.time()
                    self._last_probe_at = time.monotonic()
                    self._spawn_unlocked(exe)
                return True
        return False

    def _watchdog_loop(self):
        while not self._stop_ev.wait(10.0):
            try:
                self._check_watchdog_once()
            except Exception:
                pass

    def _stop_unlocked(self):
        self._stop_ev.set()
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=2.5)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None
        self._url = ''

    def stop(self):
        with self._lock:
            self._stop_unlocked()
            self._error = ''
        return self.status()
