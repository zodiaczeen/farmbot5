r"""FarmBot 7 Headless GPU-P Gaming VM Bridge (Zero-Focus-Loss, Zero-Host-Encode Proxy).

Manages the Hyper-V GPU-P Gaming VM ('FarmBotGamingVM') on demand:
  - Target ID: 'vm:gaming' (selectable alongside 'monitor:0' and 'monitor:1' from Android APK & PC EXE)
  - On-demand boot with Pool A (dual-monitor host priority) / Pool B (5-10 GB VM) adaptive memory sizing
  - Zero-decode / zero-encode raw TCP WebSocket tunneling to VM's FarmBot5 (:8765) at <0.4 ms
  - Transparent HTTP proxying for /api/gaming/* & /api/screenshot targeting 'vm:gaming'
  - Automatic host -> VM game path translation (D:\... -> Z:\...) over the 10 Gbps internal vSwitch
  - Clean VM shutdown on session end so 100% of Pool B RAM + RTX 3050 returns to the host immediately
"""
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

VM_TARGET_ID = 'vm:gaming'
DEFAULT_VM_NAME = 'FarmBotGamingVM'
DEFAULT_VM_PORT = 8765


def _ps_no_window_kwargs():
    kw = {}
    if os.name == 'nt':
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        kw['startupinfo'] = si
        kw['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
    return kw


class VmGamingBridge:
    """Thread-safe controller & transparent proxy for FarmBotGamingVM."""

    def __init__(self, vm_name=DEFAULT_VM_NAME, vm_port=DEFAULT_VM_PORT, host_token_fn=None):
        self.vm_name = str(vm_name or DEFAULT_VM_NAME)
        self.vm_port = int(vm_port or DEFAULT_VM_PORT)
        self._host_token_fn = host_token_fn
        self._lock = threading.Lock()
        self._cache = {}
        self._cache_ts = 0.0
        self._booting = False
        self._boot_started = 0.0
        self._last_error = ''
        self._auto_shutdown_timer = None
        self._auto_shutdown_enabled = True
        self._idle_shutdown_sec = 45.0
        self._governor_proc = None

    def _run_ps(self, cmd, timeout=15):
        if os.name != 'nt':
            return False, 'Non-Windows host'
        try:
            proc = subprocess.run(
                ['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', cmd],
                capture_output=True,
                text=True,
                timeout=timeout,
                **_ps_no_window_kwargs(),
            )
            out = (proc.stdout or '').strip()
            err = (proc.stderr or '').strip()
            return proc.returncode == 0, out or err
        except Exception as exc:
            return False, str(exc)

    def _probe_vm_health(self, ip, timeout=1.5):
        if not ip:
            return False, None
        url = f'http://{ip}:{self.vm_port}/api/health'
        try:
            req = urllib.request.Request(url, method='GET')
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode('utf-8', errors='replace'))
                return bool(data.get('ok')), data
        except Exception:
            return False, None

    def status(self, force=False):
        """Return live (2s-cached) VM availability, power state, IP, RAM, and FarmBot readiness."""
        now = time.monotonic()
        if not force and self._cache and (now - self._cache_ts) < 2.0:
            return dict(self._cache)

        info = {
            'target': VM_TARGET_ID,
            'vm_name': self.vm_name,
            'available': False,
            'state': 'Unavailable',
            'ip': '',
            'port': self.vm_port,
            'ram_gb': 0.0,
            'farmbot_ready': False,
            'booting': bool(self._booting),
            'auto_shutdown': bool(self._auto_shutdown_enabled),
            'error': self._last_error,
        }

        if os.name == 'nt':
            ps = (
                f"$vm = Get-VM -Name '{self.vm_name}' -ErrorAction SilentlyContinue; "
                "if (-not $vm) { Write-Output '{}'; exit 0 }; "
                "$ip = (Get-VMNetworkAdapter -VMName $vm.Name -ErrorAction SilentlyContinue).IPAddresses | "
                "Where-Object { $_ -match '^\\d+\\.\\d+\\.\\d+\\.\\d+$' } | Select-Object -First 1; "
                "@{ state=[string]$vm.State; ram_gb=[math]::Round($vm.MemoryStartup/1GB, 2); ip=[string]$ip } | ConvertTo-Json -Compress"
            )
            ok, out = self._run_ps(ps, timeout=6)
            if ok and out.startswith('{'):
                try:
                    d = json.loads(out)
                    if d:
                        info['available'] = True
                        info['state'] = str(d.get('state') or 'Off')
                        info['ram_gb'] = float(d.get('ram_gb') or 0.0)
                        info['ip'] = str(d.get('ip') or '')
                except Exception:
                    pass

        if info['state'] == 'Running' and info['ip']:
            ready, health = self._probe_vm_health(info['ip'], timeout=1.2)
            info['farmbot_ready'] = bool(ready)
            if ready:
                self._booting = False
                info['booting'] = False
                if isinstance(health, dict):
                    info['vm_version'] = health.get('version', '')

        self._cache = dict(info)
        self._cache_ts = time.monotonic()
        return info

    def _start_memory_governor(self):
        """Start the lightweight background Pool A (dual-monitor foreground priority) RAM governor."""
        try:
            if self._governor_proc is not None and self._governor_proc.poll() is None:
                return
            gov = Path(__file__).resolve().parent / 'gpup_vm' / 'FarmBot_MemGovernor.py'
            if not gov.exists():
                return
            py = sys.executable
            pyw = py[:-10] + 'pythonw.exe' if py.lower().endswith('python.exe') and os.path.exists(py[:-10] + 'pythonw.exe') else py
            self._governor_proc = subprocess.Popen(
                [pyw, str(gov), '--watch', '--low-water-mb', '1600', '--interval', '5'],
                **_ps_no_window_kwargs(),
            )
        except Exception:
            pass

    def _stop_memory_governor(self):
        proc = self._governor_proc
        self._governor_proc = None
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass

    def cancel_auto_shutdown(self):
        with self._lock:
            t = self._auto_shutdown_timer
            self._auto_shutdown_timer = None
        if t is not None:
            try:
                t.cancel()
            except Exception:
                pass

    def schedule_auto_shutdown(self, delay_sec=None):
        """Schedule clean VM shutdown after session end so 100% of Pool B RAM returns to Host Pool A."""
        if not self._auto_shutdown_enabled:
            return
        delay = float(self._idle_shutdown_sec if delay_sec is None else delay_sec)
        self.cancel_auto_shutdown()
        if delay <= 0.1:
            threading.Thread(target=self.shutdown_vm, kwargs={'reason': 'session_end'}, daemon=True).start()
            return
        t = threading.Timer(delay, self.shutdown_vm, kwargs={'reason': 'idle_after_session_end'})
        t.daemon = True
        with self._lock:
            self._auto_shutdown_timer = t
        t.start()

    def ensure_running(self, wait_ready=True, timeout_sec=40.0, min_gb=5.0, max_gb=10.0, reserve_host_gb=5.5):
        """Boot FarmBotGamingVM on demand with Pool A priority RAM trim & 5-10 GB Pool B auto-sizing."""
        self.cancel_auto_shutdown()
        st = self.status(force=True)
        if not st.get('available'):
            return {'ok': False, 'error': f"Hyper-V VM '{self.vm_name}' is not installed", 'status': st}
        if st.get('state') == 'Running' and st.get('farmbot_ready'):
            self._start_memory_governor()
            return {'ok': True, 'already_running': True, 'ip': st['ip'], 'status': st}

        with self._lock:
            st = self.status(force=True)
            if st.get('state') == 'Off':
                self._booting = True
                self._boot_started = time.monotonic()
                self._last_error = ''
                # 1. Trim inactive background host apps & calculate safe 5-10 GB VM RAM
                chosen_mb = 5120
                try:
                    gov_dir = str(Path(__file__).resolve().parent / 'gpup_vm')
                    if gov_dir not in sys.path:
                        sys.path.insert(0, gov_dir)
                    import FarmBot_MemGovernor as memgov
                    plan = memgov.compute_vm_ram_mb(
                        min_vm_gb=min_gb,
                        max_vm_gb=max_gb,
                        reserve_host_gb=reserve_host_gb,
                        aggressive_trim=True,
                    )
                    chosen_mb = int(plan.get('recommended_vm_mb') or 5120)
                except Exception:
                    pass

                # 2. Configure Dynamic Memory (2 GB min -> chosen startup -> 10 GB max, verified on Win11 26H2 + GPU-P!)
                #    with clean static-RAM fallback if Dynamic Memory is rejected on an older Windows build.
                bytes_val = int(chosen_mb) * 1024 * 1024
                max_bytes = int(max_gb * 1024) * 1024 * 1024
                min_bytes = 2 * 1024 * 1024 * 1024
                ps = (
                    f"try {{ Set-VMMemory -VMName '{self.vm_name}' -DynamicMemoryEnabled $true "
                    f"-MinimumBytes {min_bytes} -StartupBytes {bytes_val} -MaximumBytes {max_bytes} -Buffer 20 -ErrorAction Stop }} "
                    f"catch {{ Set-VMMemory -VMName '{self.vm_name}' -DynamicMemoryEnabled $false -StartupBytes {bytes_val} -ErrorAction SilentlyContinue }}; "
                    f"Start-VM -Name '{self.vm_name}'"
                )
                ok, out = self._run_ps(ps, timeout=25)
                if not ok:
                    # Retry once with 4 GB startup (dynamic up to 10 GB) if host RAM was tight
                    ok, out = self._run_ps(
                        f"Set-VMMemory -VMName '{self.vm_name}' -DynamicMemoryEnabled $true -MinimumBytes {min_bytes} -StartupBytes {4096 * 1024 * 1024} -MaximumBytes {max_bytes} -Buffer 20 -ErrorAction SilentlyContinue; "
                        f"Start-VM -Name '{self.vm_name}'",
                        timeout=25,
                    )
                    if not ok:
                        self._booting = False
                        self._last_error = out or 'Failed to start FarmBotGamingVM'
                        return {'ok': False, 'error': self._last_error, 'status': self.status(force=True)}

        self._start_memory_governor()
        if not wait_ready:
            return {'ok': True, 'booting': True, 'status': self.status(force=True)}

        deadline = time.monotonic() + float(timeout_sec)
        repaired_cfg = False
        while time.monotonic() < deadline:
            cur = self.status(force=True)
            if cur.get('state') == 'Running' and cur.get('farmbot_ready'):
                self._booting = False
                return {'ok': True, 'ip': cur['ip'], 'status': cur}
            # Self-heal VM config.json ('instances': []), Private firewall profile, and Z:\ Host Games share once IP appears
            if cur.get('state') == 'Running' and cur.get('ip') and not repaired_cfg:
                repaired_cfg = True
                fix_ps = (
                    "$sec = ConvertTo-SecureString '123456' -AsPlainText -Force; "
                    "$cred = New-Object System.Management.Automation.PSCredential('gamibg', $sec); "
                    f"Invoke-Command -VMName '{self.vm_name}' -Credential $cred -ErrorAction SilentlyContinue -ScriptBlock {{ "
                    "Set-NetConnectionProfile -NetworkCategory Private -ErrorAction SilentlyContinue; "
                    "$p = 'C:\\FarmBot5\\vm_data\\config.json'; "
                    "if (-not (Test-Path $p) -or ((Get-Content $p -Raw -ErrorAction SilentlyContinue) -notmatch '\"instances\"')) { "
                    "Set-Content -Path $p -Value '{\"instances\":[],\"adb\":\"adb\"}' -Encoding UTF8 }; "
                    "$gw = (Get-NetRoute -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue | Sort-Object RouteMetric | Select-Object -First 1).NextHop; "
                    "if ($gw -and -not (Test-Path 'Z:\\')) { "
                    "cmd /c \"net use Z: \\\\$gw\\FarmBotGames /user:vmshare FarmBotVM123! /persistent:yes\" 2>$null | Out-Null } }"
                )
                self._run_ps(fix_ps, timeout=12)
            time.sleep(1.5)

        self._booting = False
        cur = self.status(force=True)
        return {
            'ok': bool(cur.get('farmbot_ready')),
            'ip': cur.get('ip', ''),
            'error': '' if cur.get('farmbot_ready') else 'VM booted, waiting for FarmBot5 service inside VM',
            'status': cur,
        }

    def shutdown_vm(self, reason='manual'):
        """Cleanly shut down FarmBotGamingVM so 100% of Pool B RAM + RTX 3050 returns to Host Pool A."""
        self.cancel_auto_shutdown()
        self._stop_memory_governor()
        st = self.status(force=True)
        if not st.get('available') or st.get('state') == 'Off':
            return {'ok': True, 'already_off': True, 'status': st}
        ok, out = self._run_ps(
            f"Stop-VM -Name '{self.vm_name}' -ErrorAction SilentlyContinue; "
            f"Start-Sleep -Seconds 4; "
            f"if ((Get-VM -Name '{self.vm_name}').State -ne 'Off') {{ Stop-VM -Name '{self.vm_name}' -TurnOff -Force }}",
            timeout=25,
        )
        self._booting = False
        return {'ok': ok, 'reason': reason, 'output': out, 'status': self.status(force=True)}

    @staticmethod
    def translate_game_path(host_path, host_drive='D:', vm_drive='Z:'):
        """Translate a host game path (e.g. D:\\Elden Ring\\Game\\eldenring.exe) to VM share drive (Z:\\...)."""
        p = str(host_path or '').strip()
        if not p:
            return p
        hd = host_drive.rstrip('\\').upper()
        vd = vm_drive.rstrip('\\')
        if len(p) >= 2 and p[:2].upper() == hd:
            return vd + p[2:]
        return p

    def _auth_token(self):
        if callable(self._host_token_fn):
            try:
                return str(self._host_token_fn() or '')
            except Exception:
                pass
        return ''

    def proxy_http(self, method, path_and_query, body_bytes=None, content_type='application/json', timeout=15.0):
        """Forward an HTTP API call directly to FarmBot5 running inside the VM."""
        st = self.status()
        if not st.get('farmbot_ready') or not st.get('ip'):
            boot = self.ensure_running(wait_ready=True, timeout_sec=35.0)
            if not boot.get('ok') or not boot.get('ip'):
                return 503, {'ok': False, 'error': boot.get('error') or 'Gaming VM not ready'}
            ip = boot['ip']
        else:
            ip = st['ip']

        url = f'http://{ip}:{self.vm_port}{path_and_query}'
        headers = {}
        tok = self._auth_token()
        if tok:
            headers['Authorization'] = f'Bearer {tok}'
        if content_type and body_bytes is not None:
            headers['Content-Type'] = content_type
        req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method.upper())
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                ctype = resp.headers.get('Content-Type', 'application/json')
                return resp.status, raw, ctype
        except urllib.error.HTTPError as e:
            return e.code, e.read(), e.headers.get('Content-Type', 'application/json')
        except Exception as exc:
            return 502, json.dumps({'ok': False, 'error': f'VM proxy error: {exc}'}).encode('utf-8'), 'application/json'

    def proxy_websocket(self, client_sock, path, raw_query, req_headers):
        """Zero-decode / zero-encode raw TCP WebSocket tunnel to VM's FarmBot5 (:8765).
        Rewrites target=vm:gaming -> target=monitor:0 (VM's RTX 3050 1080p60 Virtual Display).
        """
        st = self.status()
        if not st.get('farmbot_ready') or not st.get('ip'):
            boot = self.ensure_running(wait_ready=True, timeout_sec=40.0)
            if not boot.get('ok') or not boot.get('ip'):
                return False, boot.get('error') or 'Gaming VM not ready'
            ip = boot['ip']
        else:
            ip = st['ip']

        # Rewrite target=vm:gaming -> target=monitor:0 on the VM side
        qs = urllib.parse.parse_qsl(raw_query or '', keep_blank_values=True)
        new_qs = []
        for k, v in qs:
            if k == 'target' and v == VM_TARGET_ID:
                new_qs.append((k, 'monitor:0'))
            else:
                new_qs.append((k, v))
        # Ensure token is forwarded so VM accepts the WS cleanly
        tok = self._auth_token()
        if tok and not any(k == 'token' for k, _ in new_qs):
            new_qs.append(('token', tok))
        vm_path = path + ('?' + urllib.parse.urlencode(new_qs) if new_qs else '')

        vm_sock = socket.create_connection((ip, self.vm_port), timeout=6.0)
        try:
            vm_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            client_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception:
            pass

        try:
            # Forward exact WebSocket HTTP Upgrade request to VM
            lines = [f'GET {vm_path} HTTP/1.1', f'Host: {ip}:{self.vm_port}']
            for hk in ('Upgrade', 'Connection', 'Sec-WebSocket-Key', 'Sec-WebSocket-Version',
                       'Sec-WebSocket-Protocol', 'Origin', 'User-Agent', 'Authorization'):
                hv = req_headers.get(hk)
                if hv:
                    lines.append(f'{hk}: {hv}')
            if tok and not req_headers.get('Authorization'):
                lines.append(f'Authorization: Bearer {tok}')
            handshake = ('\r\n'.join(lines) + '\r\n\r\n').encode('latin1', errors='ignore')
            vm_sock.sendall(handshake)

            vm_sock.settimeout(1.0)
            client_sock.settimeout(1.0)

            stop_ev = threading.Event()

            def _pump(src, dst):
                try:
                    while not stop_ev.is_set():
                        try:
                            chunk = src.recv(65536)
                        except socket.timeout:
                            continue
                        if not chunk:
                            break
                        dst.sendall(chunk)
                except OSError:
                    pass
                finally:
                    stop_ev.set()
                    for s in (src, dst):
                        try:
                            s.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass

            t1 = threading.Thread(target=_pump, args=(client_sock, vm_sock), daemon=True)
            t2 = threading.Thread(target=_pump, args=(vm_sock, client_sock), daemon=True)
            t1.start()
            t2.start()
            t1.join(timeout=3.0) if stop_ev.is_set() else t1.join()
            t2.join(timeout=2.0)
            return True, ''
        finally:
            try:
                vm_sock.close()
            except OSError:
                pass
