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
        self._mode = 'quick'
        self._token = ''
        self._hostname = ''
        self._url = ''
        self._error = ''
        self._started_at = 0.0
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
            self._token = token
            self._hostname = hostname
            self._mode = 'named' if token else 'quick'
            self._url = hostname if token else ''
            self._error = ''
            self._started_at = time.time()
            self._spawn_unlocked(exe)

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
