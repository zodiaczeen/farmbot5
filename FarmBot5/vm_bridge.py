r"""FarmBot 7 Headless GPU-P Gaming VM Bridge (Zero-Focus-Loss, Zero-Host-Encode Proxy).

Manages the Hyper-V GPU-P Gaming VM ('FarmBotGamingVM') on demand:
  - Target ID: 'vm:gaming' (selectable alongside 'monitor:0' and 'monitor:1' from Android APK & PC EXE)
  - On-demand boot with Pool A (dual-monitor host priority) / Pool B (3-8 GiB VM) adaptive memory sizing
  - Zero-decode / zero-encode raw TCP WebSocket tunneling to VM's FarmBot5 (:8765) at <0.4 ms
  - Transparent HTTP proxying for /api/gaming/* & /api/screenshot targeting 'vm:gaming'
  - Automatic host -> VM game path translation (D:\... -> Z:\...) over the 10 Gbps internal vSwitch
  - Clean VM shutdown on session end so 100% of Pool B RAM + RTX 3050 returns to the host immediately
"""
import base64
import hashlib
import json
import os
import select
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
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

    def __init__(self, vm_name=DEFAULT_VM_NAME, vm_port=DEFAULT_VM_PORT, host_token_fn=None, event_cb=None, telemetry_sink=None):
        self.vm_name = str(vm_name or DEFAULT_VM_NAME)
        self.vm_port = int(vm_port or DEFAULT_VM_PORT)
        self.vm_user = os.environ.get('FARMBOT_VM_USER', 'gamibg')
        self.vm_pass = os.environ.get('FARMBOT_VM_PASS', '123456')
        self._host_token_fn = host_token_fn
        self._event_cb = event_cb
        self._telemetry_sink = telemetry_sink
        self._active_run_id = ''
        self._last_backup_ref = ''
        self._session_proxy_stats = {}
        self._lock = threading.RLock()
        self._boot_cond = threading.Condition(self._lock)
        self._boot_waiter_active = False
        self._boot_gen = 0
        self._saves_synced_gen = -1
        self._synced_root_ids = set()
        self._boot_save_baseline = {}
        self._active_game_hint = ''
        self._last_save_sync = {'verified': False, 'state': 'unverified', 'game': '', 'error': ''}
        self._cache = {}
        self._cache_ts = 0.0
        self._booting = False
        self._boot_started = 0.0
        self._last_error = ''
        self._auto_shutdown_timer = None
        self._auto_shutdown_enabled = True
        self._idle_shutdown_sec = 45.0
        self._governor_proc = None
        self._vswitch_ip_cache = ''
        self._vswitch_ip_ts = 0.0
        self._games_share_mounted_ip = ''
        self._games_share_user = os.environ.get('FARMBOT_SHARE_USER', 'vmshare')
        self._games_share_pass = os.environ.get('FARMBOT_SHARE_PASS', 'FarmBotVM123!')
        try:
            import vm_governor as _vmg
            self._orchestrator = _vmg.DualOsResourceOrchestrator(vm_name=self.vm_name)
        except Exception:
            self._orchestrator = None

    def set_active_run_id(self, run_id):
        with self._lock:
            self._active_run_id = str(run_id or '').strip()

    def _emit_event(self, operation, event_code, severity='info', outcome='', expected=None, actual=None,
                    duration_ms=None, details=None, error=None, run_id='', sync_fsync=False):
        cb = self._event_cb
        if not callable(cb):
            return
        rid = str(run_id or self._active_run_id or '').strip()
        if not rid:
            return
        try:
            cb(
                rid,
                operation=operation,
                event_code=event_code,
                severity=severity,
                outcome=outcome,
                expected=expected,
                actual=actual,
                duration_ms=duration_ms,
                target=VM_TARGET_ID,
                guest_target='monitor:0',
                details=details,
                error=error,
                sync_fsync=sync_fsync,
            )
        except Exception:
            # Keep diagnostic failures completely separate from save safety checks!
            pass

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

    def _run_in_vm(self, guest_script, timeout=15):
        """Execute a PowerShell script block inside the Hyper-V guest via PowerShell Direct (VMBus)."""
        if os.name != 'nt':
            return False, 'Non-Windows host'
        import base64 as _b64
        b64 = _b64.b64encode(str(guest_script or '').encode('utf-8')).decode('ascii')
        u = str(self.vm_user or 'gamibg').replace("'", "''")
        p = str(self.vm_pass or '123456').replace("'", "''")
        vmn = str(self.vm_name or DEFAULT_VM_NAME).replace("'", "''")
        host_cmd = (
            f"$pw = ConvertTo-SecureString '{p}' -AsPlainText -Force; "
            f"$cred = New-Object System.Management.Automation.PSCredential('{u}', $pw); "
            f"$code = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{b64}')); "
            f"$sb = [scriptblock]::Create($code); "
            f"Invoke-Command -VMName '{vmn}' -Credential $cred -ScriptBlock $sb"
        )
        return self._run_ps(host_cmd, timeout=timeout)

    def sync_guest_streaming_runtime(self):
        """Sync updated native_worker/farmbot7_nvenc.exe & streaming Python modules into C:\\FarmBot5 once per VM boot."""
        with self._lock:
            synced_gen = getattr(self, '_runtime_synced_gen', -1)
            if synced_gen == self._boot_gen and self._boot_gen > 0:
                return {'ok': True, 'skipped': True}
            gen = self._boot_gen
        base_dir = Path(__file__).resolve().parent
        pairs = [
            (base_dir / 'bin' / 'farmbot7_nvenc.exe', r'C:\FarmBot5\bin\farmbot7_nvenc.exe', False),
            (base_dir / 'host.py', r'C:\FarmBot5\host.py', True),
            (base_dir / 'session_report.py', r'C:\FarmBot5\session_report.py', True),
            (base_dir / 'report_book.py', r'C:\FarmBot5\report_book.py', True),
            (base_dir / 'telemetry_journal.py', r'C:\FarmBot5\telemetry_journal.py', True),
            (base_dir / 'cloudflare_tunnel.py', r'C:\FarmBot5\cloudflare_tunnel.py', True),
            (base_dir / 'mini_qr.py', r'C:\FarmBot5\mini_qr.py', True),
            (base_dir / 'udp_p2p.py', r'C:\FarmBot5\udp_p2p.py', True),
            (base_dir / 'native_nvenc_encoder.py', r'C:\FarmBot5\native_nvenc_encoder.py', True),
            (base_dir / 'cloudflare_turn.py', r'C:\FarmBot5\cloudflare_turn.py', True),
            (base_dir / 'stream_runtime.py', r'C:\FarmBot5\stream_runtime.py', True),
            (base_dir / 'resource_network_agent.py', r'C:\FarmBot5\resource_network_agent.py', True),
            (base_dir / 'vm_governor.py', r'C:\FarmBot5\vm_governor.py', True),
            (base_dir / 'vm_bridge.py', r'C:\FarmBot5\vm_bridge.py', True),
            (base_dir / 'gaming_room.py', r'C:\FarmBot5\gaming_room.py', True),
        ]
        items_ps = []
        for src, dst, is_py in pairs:
            if src.exists():
                s_esc = str(src).replace("'", "''")
                d_esc = dst.replace("'", "''")
                items_ps.append(f"@{{ src='{s_esc}'; dst='{d_esc}'; py={'$true' if is_py else '$false'} }}")
        if not items_ps:
            return {'ok': True, 'updated': 0}
        u_esc = str(self.vm_user or 'gamibg').replace("'", "''")
        p_esc = str(self.vm_pass or '123456').replace("'", "''")
        vmn_esc = str(self.vm_name or DEFAULT_VM_NAME).replace("'", "''")
        arr_ps = ', '.join(items_ps)
        ps = (
            f"$sec = ConvertTo-SecureString '{p_esc}' -AsPlainText -Force; "
            f"$cred = New-Object System.Management.Automation.PSCredential('{u_esc}', $sec); "
            f"$s = New-PSSession -VMName '{vmn_esc}' -Credential $cred -ErrorAction Stop; "
            "try { "
            f"$items = @({arr_ps}); $updated = 0; $pyChanged = $false; "
            "foreach ($it in $items) { "
            "  $lh = (Get-FileHash -Path $it.src -Algorithm SHA256).Hash; "
            "  $rh = Invoke-Command -Session $s -ArgumentList $it.dst -ScriptBlock { param($p) if (Test-Path $p) { (Get-FileHash -Path $p -Algorithm SHA256).Hash } else { '' } }; "
            "  if ($lh -ne $rh) { "
            "    if ($it.dst -like '*farmbot7_nvenc.exe') { "
            "      Invoke-Command -Session $s -ScriptBlock { Get-Process farmbot7_nvenc -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue } "
            "    }; "
            "    Copy-Item -Path $it.src -Destination $it.dst -ToSession $s -Force -ErrorAction Stop; "
            "    $updated++; if ($it.py) { $pyChanged = $true } "
            "  } "
            "}; "
            "if ($pyChanged) { "
            "  Invoke-Command -Session $s -ScriptBlock { "
            "    $oldPids = @(Get-CimInstance Win32_Process -Filter \"Name like 'python%'\" | Where-Object { $_.CommandLine -like '*host.py*' -and $_.CommandLine -notlike '*host_service.py*' } | Select-Object -ExpandProperty ProcessId); "
            "    foreach ($op in $oldPids) { Stop-Process -Id $op -Force -ErrorAction SilentlyContinue }; "
            "    Start-Sleep -Milliseconds 1800; "
            "    for ($w = 0; $w -lt 20; $w++) { "
            "      $curPids = @(Get-CimInstance Win32_Process -Filter \"Name like 'python%'\" | Where-Object { $_.CommandLine -like '*host.py*' -and $_.CommandLine -notlike '*host_service.py*' } | Select-Object -ExpandProperty ProcessId); "
            "      $newPid = $curPids | Where-Object { $oldPids -notcontains $_ } | Select-Object -First 1; "
            "      if ($newPid) { try { $h = Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:8765/api/health' -TimeoutSec 2; if ($h.StatusCode -eq 200) { break } } catch {} }; "
            "      Start-Sleep -Milliseconds 500 "
            "    } "
            "  } "
            "}; "
            "Write-Output \"updated=$updated pyChanged=$pyChanged\" "
            "} finally { Remove-PSSession $s -ErrorAction SilentlyContinue }"
        )
        ok, out = self._run_ps(ps, timeout=45)
        if ok:
            with self._lock:
                self._runtime_synced_gen = gen
            if 'pyChanged=True' in (out or ''):
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    if self.status(force=True).get('farmbot_ready'):
                        break
                    time.sleep(0.5)
        return {'ok': ok, 'detail': (out or '').strip()}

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
        with self._lock:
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
                "Where-Object { $_ -match '^\\d+\\.\\d+\\.\\d+\\.\\d+$' -and $_ -notlike '169.254.*' } | Select-Object -First 1; "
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
        if info['state'] == 'Off':
            with self._lock:
                self._last_save_sync = {'verified': False, 'state': 'unverified', 'game': '', 'error': ''}
        with self._lock:
            info['save_sync'] = dict(self._last_save_sync)
        if info['state'] == 'Off' and self._orchestrator is not None and self._orchestrator.snapshot().get('active'):
            self._stop_memory_governor()
        elif info['state'] == 'Running' and self._orchestrator is not None and not self._orchestrator.snapshot().get('active'):
            self._start_memory_governor()
        if self._orchestrator is not None:
            info['orchestrator'] = self._orchestrator.snapshot()

        with self._lock:
            self._cache = dict(info)
            self._cache_ts = time.monotonic()
        return info

    def _start_memory_governor(self):
        """Start safe Dual-OS CPU Priority & EcoQoS Orchestrator (zero EmptyWorkingSet / zero page-thrashing)."""
        if self._orchestrator is not None:
            try:
                self._orchestrator.start()
            except Exception:
                pass

    def _stop_memory_governor(self):
        if self._orchestrator is not None:
            try:
                self._orchestrator.stop()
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

    @staticmethod
    def _host_free_ram_gb():
        try:
            import ctypes
            import ctypes.wintypes as wt
            class _MS(ctypes.Structure):
                _fields_ = [
                    ('dwLength', wt.DWORD), ('dwMemoryLoad', wt.DWORD),
                    ('ullTotalPhys', ctypes.c_uint64), ('ullAvailPhys', ctypes.c_uint64),
                    ('ullTotalPageFile', ctypes.c_uint64), ('ullAvailPageFile', ctypes.c_uint64),
                    ('ullTotalVirtual', ctypes.c_uint64), ('ullAvailVirtual', ctypes.c_uint64),
                    ('ullAvailExtendedVirtual', ctypes.c_uint64),
                ]
            st = _MS()
            st.dwLength = ctypes.sizeof(_MS)
            if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
                return 0.0
            return st.ullAvailPhys / (1024.0 ** 3)
        except Exception:
            return 0.0

    def memory_plan(self, min_gb=3.0, max_gb=8.0, reserve_host_gb=2.6, prepare=False):
        """Use the same budget on Play and at launch. Only launch may reclaim memory."""
        import math
        if not all(math.isfinite(x) and x >= 0 for x in (min_gb, max_gb, reserve_host_gb)) or max_gb < min_gb:
            raise ValueError('Invalid VM memory limits')
        reserve = max(2.6, reserve_host_gb)
        minimum = max(3.0, math.ceil(min_gb * 2) / 2)
        if minimum > min(8.0, max_gb):
            raise ValueError('VM memory limits must allow a 3–8 GiB allocation in 512 MiB steps')
        agent = None
        try:
            import resource_network_agent as manager
            agent = manager.get_orchestrator(auto_start=prepare).ram
        except (ImportError, AttributeError, RuntimeError, OSError):
            pass
        if agent and prepare:
            try:
                agent.prepare_for_vm_boot(min_target_free_gb=max(6.5, minimum + reserve))
            except (OSError, RuntimeError, AttributeError):
                pass
        # Read again after the optional trim. Never round free RAM up before sizing.
        free = self._host_free_ram_gb()
        if agent:
            chosen = agent.recommend_vm_ram_mb(free, reserve, minimum, max_gb)
        else:
            chosen = int(minimum * 1024) if free >= minimum + reserve else 0
        stats = agent.snapshot() if agent else {}
        return {
            'manager': 'advanced' if agent else 'fallback',
            'monitoring': stats.get('running', False),
            'pressure': stats.get('pressure_state') if stats.get('running') else None,
            'reclaimed_mb': stats.get('last_reclaimed_mb', 0),
            'available_gb': round(free, 2) if free > 0 else None,
            'reserve_gb': reserve, 'required_gb': minimum + reserve,
            'planned_mb': chosen, 'can_boot': chosen > 0,
            'remaining_gb': round(free - chosen / 1024, 2) if chosen else None,
        }

    def host_ram_report(self):
        """On-demand admin diagnostic. Never run a process scan in the stream loop."""
        report = dict(self.memory_plan(), apps=[])
        ok, raw = self._run_ps(
            "Get-CimInstance Win32_PerfFormattedData_PerfProc_Process -ErrorAction Stop | "
            "Where-Object { $_.IDProcess -gt 0 -and $_.IDProcess -ne $PID } | "
            "Select-Object Name,WorkingSetPrivate | ConvertTo-Json -Compress", timeout=6)
        try:
            rows = json.loads(raw) if ok else []
            totals = {}
            for row in rows if isinstance(rows, list) else [rows]:
                name = str(row['Name']).rsplit('#', 1)[0]
                totals[name] = totals.get(name, 0) + int(row['WorkingSetPrivate'])
            report['apps'] = [{'name': name, 'mb': round(size / 1048576)}
                              for name, size in sorted(totals.items(), key=lambda pair: -pair[1])[:6]]
        except (ValueError, TypeError, KeyError):
            pass
        return report

    def ensure_running(self, wait_ready=True, timeout_sec=40.0, min_gb=3.0, max_gb=8.0,
                       reserve_host_gb=2.6, require_save_sync=False, game_hint='',
                       force_host_save_overwrite=False):
        """Boot FarmBotGamingVM safely with strict host-RAM protection (never starves VS Code/Windows).

        When require_save_sync=True (used before launching a game), save import MUST succeed
        with verified SHA-256 content before returning ok=True so a game never boots into a
        fresh/stale playthrough.
        """
        self.cancel_auto_shutdown()
        st = self.status(force=True)
        if not st.get('available'):
            return {'ok': False, 'error': f"Hyper-V VM '{self.vm_name}' is not installed", 'status': st}
        if st.get('state') == 'Running' and st.get('farmbot_ready'):
            self._start_memory_governor()
            sr = self._ensure_saves_imported(
                game_hint=game_hint,
                require_save_sync=require_save_sync,
                force_host_overwrite=force_host_save_overwrite,
            )
            if require_save_sync and not sr.get('ok'):
                return {
                    'ok': False,
                    'already_running': True,
                    'ip': st['ip'],
                    'error': sr.get('error') or 'Game save sync failed before launch',
                    'save_sync': sr,
                    'status': st,
                }
            return {'ok': True, 'already_running': True, 'ip': st['ip'], 'save_sync': sr, 'status': st}

        # Single-flight boot coordination: concurrent Video/Control/Audio WS requests share ONE boot/repair pass!
        with self._boot_cond:
            if self._boot_waiter_active and wait_ready:
                deadline_w = time.monotonic() + float(timeout_sec)
                while self._boot_waiter_active:
                    rem = deadline_w - time.monotonic()
                    if rem <= 0:
                        break
                    self._boot_cond.wait(timeout=min(1.0, rem))
                cur = self.status(force=True)
                if not cur.get('farmbot_ready'):
                    return {
                        'ok': False,
                        'ip': cur.get('ip', ''),
                        'error': self._last_error or 'Gaming VM not ready',
                        'status': cur,
                    }
                sr = self._ensure_saves_imported(
                    game_hint=game_hint,
                    require_save_sync=require_save_sync,
                    force_host_overwrite=force_host_save_overwrite,
                )
                if require_save_sync and not sr.get('ok'):
                    return {
                        'ok': False,
                        'ip': cur.get('ip', ''),
                        'error': sr.get('error') or 'Game save sync failed before launch',
                        'save_sync': sr,
                        'status': cur,
                    }
                return {'ok': True, 'ip': cur.get('ip', ''), 'save_sync': sr, 'status': cur}
            st = self.status(force=True)
            if st.get('state') == 'Running' and st.get('farmbot_ready'):
                self._start_memory_governor()
                sr = self._ensure_saves_imported(
                    game_hint=game_hint,
                    require_save_sync=require_save_sync,
                    force_host_overwrite=force_host_save_overwrite,
                )
                if require_save_sync and not sr.get('ok'):
                    return {
                        'ok': False,
                        'already_running': True,
                        'ip': st['ip'],
                        'error': sr.get('error') or 'Game save sync failed before launch',
                        'save_sync': sr,
                        'status': st,
                    }
                return {'ok': True, 'already_running': True, 'ip': st['ip'], 'save_sync': sr, 'status': st}
            if st.get('state') == 'Off':
                plan = self.memory_plan(min_gb, max_gb, reserve_host_gb, prepare=True)
                if not plan['can_boot']:
                    free = plan['available_gb']
                    self._last_error = ('Unable to measure available PC RAM' if free is None else
                        f"Gaming VM needs {plan['required_gb']:.2f} GiB free including the Windows reserve. "
                        f"{free:.2f} GiB available. Close unused apps or choose a direct monitor.")
                    return {'ok': False, 'error': self._last_error, 'status': st, 'memory': plan}
                self._booting = True
                self._boot_started = time.monotonic()
                self._boot_gen += 1
                self._synced_root_ids.clear()
                self._boot_save_baseline.clear()
                self._last_error = ''
                chosen_mb = plan['planned_mb']
                startup_bytes = int(chosen_mb) * 1024 * 1024
                ps = (
                    f"Set-VM -Name '{self.vm_name}' -AutomaticStartAction Nothing -ErrorAction SilentlyContinue; "
                    f"Set-VMProcessor -VMName '{self.vm_name}' -Count 6 -Maximum 70 -RelativeWeight 50 -ErrorAction SilentlyContinue; "
                    f"Set-VMMemory -VMName '{self.vm_name}' -DynamicMemoryEnabled $false -StartupBytes {startup_bytes} -ErrorAction Stop; "
                    f"Start-VM -Name '{self.vm_name}' -ErrorAction Stop"
                )
                ok, out = self._run_ps(ps, timeout=25)
                if not ok:
                    self._booting = False
                    self._last_error = out or 'Failed to start FarmBotGamingVM'
                    return {'ok': False, 'error': self._last_error, 'status': self.status(force=True)}
            if wait_ready:
                self._boot_waiter_active = True

        self._start_memory_governor()
        if not wait_ready:
            return {'ok': True, 'booting': True, 'status': self.status(force=True)}

        try:
            deadline = time.monotonic() + float(timeout_sec)
            repaired_cfg = False
            while time.monotonic() < deadline:
                cur = self.status(force=True)
                if cur.get('state') == 'Running' and cur.get('farmbot_ready'):
                    self._booting = False
                    self.ensure_guest_games_share()
                    try:
                        self.sync_guest_streaming_runtime()
                    except Exception:
                        pass
                    sr = self._ensure_saves_imported(
                        game_hint=game_hint,
                        require_save_sync=require_save_sync,
                        force_host_overwrite=force_host_save_overwrite,
                    )
                    if require_save_sync and not sr.get('ok'):
                        return {
                            'ok': False,
                            'ip': cur['ip'],
                            'error': sr.get('error') or 'Game save sync failed before launch',
                            'save_sync': sr,
                            'status': cur,
                        }
                    return {'ok': True, 'ip': cur['ip'], 'save_sync': sr, 'status': cur}
                # Self-heal VM config.json ('instances': []), Private firewall profile, and latest gaming_room.py once IP appears
                if cur.get('state') == 'Running' and cur.get('ip') and not repaired_cfg:
                    repaired_cfg = True
                    gr_local = str(Path(__file__).resolve().parent / 'gaming_room.py')
                    tok_esc = self._auth_token().replace("'", "''")
                    u_esc = self.vm_user.replace("'", "''")
                    p_esc = self.vm_pass.replace("'", "''")
                    fix_ps = (
                        f"$sec = ConvertTo-SecureString '{p_esc}' -AsPlainText -Force; "
                        f"$cred = New-Object System.Management.Automation.PSCredential('{u_esc}', $sec); "
                        f"$s = New-PSSession -VMName '{self.vm_name}' -Credential $cred -ErrorAction SilentlyContinue; "
                        "if ($s) { "
                        f"if (Test-Path '{gr_local}') {{ Copy-Item -Path '{gr_local}' -Destination 'C:\\FarmBot5\\gaming_room.py' -ToSession $s -Force -ErrorAction SilentlyContinue }}; "
                        f"Invoke-Command -Session $s -ErrorAction SilentlyContinue -ArgumentList '{tok_esc}' -ScriptBlock {{ param($htok) "
                        "Set-NetConnectionProfile -NetworkCategory Private -ErrorAction SilentlyContinue; "
                        "Get-PnpDevice -Class Display -FriendlyName 'Microsoft Hyper-V Video' -ErrorAction SilentlyContinue | Where-Object { $_.Status -eq 'OK' } | Disable-PnpDevice -Confirm:$false -ErrorAction SilentlyContinue; "
                        "$p = 'C:\\FarmBot5\\vm_data\\config.json'; "
                        "if (-not (Test-Path $p) -or ((Get-Content $p -Raw -ErrorAction SilentlyContinue) -notmatch '\"instances\"')) { "
                        "Set-Content -Path $p -Value '{\"instances\":[],\"adb\":\"adb\"}' -Encoding UTF8 }; "
                        "$hp = 'C:\\FarmBot5\\vm_data\\farmbot5_host.json'; "
                        "$hraw = (Get-Content $hp -Raw -ErrorAction SilentlyContinue); "
                        "$needHost = (-not $hraw) -or ($hraw -notmatch '\"token\"') -or ($htok -and $hraw -notmatch [regex]::Escape($htok)); "
                        "if ($needHost -and $htok) { "
                        "  $obj = @{ token=$htok; remote_desktop=$true; cloudflare_enabled=$false; pc_name='FarmBotGamingVM' } | ConvertTo-Json; "
                        "  Set-Content -Path $hp -Value $obj -Encoding UTF8 } }; "
                        "Remove-PSSession $s -ErrorAction SilentlyContinue }"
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
        finally:
            with self._boot_cond:
                self._boot_waiter_active = False
                self._boot_cond.notify_all()

    def _ensure_saves_imported(self, game_hint='', require_save_sync=False, force_host_overwrite=False):
        """Ensure scoped game saves are content-verified in the VM for this boot generation."""
        # Room pre-warm and media connections have no selected game. Importing every
        # profile here races the subsequent scoped import and can cache stale data.
        if not game_hint and not require_save_sync and not force_host_overwrite:
            return {'ok': True, 'synced': 0, 'deferred': True}
        specs = self._save_sync_specs(game_hint=game_hint)
        want_ids = {s['id'] for s in specs}
        with self._lock:
            cur_gen = self._boot_gen
            already_done = (
                self._saves_synced_gen == cur_gen
                and want_ids.issubset(self._synced_root_ids)
                and (not require_save_sync or bool(want_ids))
            )
            if game_hint and already_done and not force_host_overwrite:
                self._active_game_hint = str(game_hint)
        if already_done and not force_host_overwrite:
            return {'ok': True, 'synced': 0, 'cached': True}
        sr = self.sync_saves_host_to_vm(game_hint=game_hint, force_host_overwrite=force_host_overwrite)
        if sr.get('ok'):
            with self._lock:
                self._saves_synced_gen = cur_gen
                self._synced_root_ids.update(want_ids)
                if game_hint:
                    self._active_game_hint = str(game_hint)
                self._last_save_sync = {
                    'verified': True,
                    'state': 'verified',
                    'game': str(game_hint or ''),
                    'error': '',
                }
        else:
            with self._lock:
                self._last_save_sync = {
                    'verified': False,
                    'state': 'conflict' if sr.get('conflict') else 'failed',
                    'game': str(game_hint or ''),
                    'error': str(sr.get('error') or ''),
                }
        return sr

    @staticmethod
    def _backup_root_dir():
        hp = os.environ.get('USERPROFILE') or str(Path.home())
        return Path(hp) / 'FarmBotSaveBackups'

    @classmethod
    def _manifest_path(cls):
        return cls._backup_root_dir() / 'sync_manifest.json'

    @classmethod
    def _load_sync_manifest(cls):
        p = cls._manifest_path()
        try:
            if p.is_file():
                data = json.loads(p.read_text(encoding='utf-8'))
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
        return {}

    @classmethod
    def _save_sync_manifest(cls, manifest):
        p = cls._manifest_path()
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(f'.tmp_{uuid.uuid4().hex[:8]}')
            tmp.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding='utf-8')
            os.replace(str(tmp), str(p))
        except Exception:
            pass

    @staticmethod
    def _file_sha256(path):
        h = hashlib.sha256()
        with open(path, 'rb') as f:
            while True:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest().upper()

    @staticmethod
    def parse_elden_ring_sl2_summary(path):
        """Parse Elden Ring BND4 .sl2 USER_DATA_10 character slot summary (active slots, levels, playtime)."""
        try:
            p = Path(path)
            size = p.stat().st_size
            if size < 0x1903400:
                return {'valid': False, 'active_slots': 0, 'total_seconds': 0, 'max_level': 0, 'names': []}
            with open(p, 'rb') as f:
                magic = f.read(4)
                if magic != b'BND4':
                    return {'valid': False, 'active_slots': 0, 'total_seconds': 0, 'max_level': 0, 'names': []}
                f.seek(0x1901D04)
                flags = f.read(10)
                if len(flags) < 10:
                    return {'valid': False, 'active_slots': 0, 'total_seconds': 0, 'max_level': 0, 'names': []}
                active_slots = 0
                total_seconds = 0
                max_level = 0
                names = []
                for idx in range(10):
                    if flags[idx] != 1:
                        continue
                    active_slots += 1
                    f.seek(0x1901D0E + idx * 0x24C)
                    entry = f.read(0x30)
                    if len(entry) >= 0x2A:
                        raw_name = entry[:0x20]
                        try:
                            nm = raw_name.decode('utf-16le', errors='ignore').split('\x00', 1)[0].strip()
                        except Exception:
                            nm = ''
                        lvl = struct.unpack_from('<I', entry, 0x22)[0]
                        secs = struct.unpack_from('<I', entry, 0x26)[0]
                        if lvl < 1000:
                            max_level = max(max_level, int(lvl))
                        if secs < 100_000_000:
                            total_seconds += int(secs)
                        if nm:
                            names.append(nm)
                return {
                    'valid': True,
                    'active_slots': active_slots,
                    'total_seconds': total_seconds,
                    'max_level': max_level,
                    'names': names,
                }
        except Exception:
            return {'valid': False, 'active_slots': 0, 'total_seconds': 0, 'max_level': 0, 'names': []}

    @staticmethod
    def _is_save_file_included(filename, size_bytes):
        """Include real save files AND matching .bak recovery files; exclude temp/log/backup and per-machine graphics configs."""
        low = str(filename or '').lower()
        base = os.path.basename(low)
        if size_bytes >= 41943040:
            return False
        if low.endswith('.farmbot_backup') or low.endswith('.log') or low.endswith('.tmp'):
            return False
        if '.fb_tmp_' in low or '.fb_in_' in low or '.vm_incoming' in low:
            return False
        # Per-machine graphics/display settings naturally diverge between Host and Gaming VM
        # and must never trigger a 409 save-progress conflict or overwrite VM display tuning.
        if base in (
            'graphicsconfig.xml',
            'gameusersettings.ini',
            'displaysettings.xml',
            'videoconfig.txt',
            'graphics.ini',
        ):
            return False
        return True

    @staticmethod
    def _save_sync_specs(game_hint=''):
        """Game-scoped Host <-> Guest save mappings using dynamic guest profile env resolution (no hardcoded user)."""
        hp = os.environ.get('USERPROFILE') or str(Path.home())
        roam = os.environ.get('APPDATA') or str(Path(hp) / 'AppData' / 'Roaming')
        loc = os.environ.get('LOCALAPPDATA') or str(Path(hp) / 'AppData' / 'Local')
        all_specs = [
            {'id': 'elden_ring', 'host': os.path.join(roam, 'EldenRing'), 'env': 'APPDATA', 'sub': 'EldenRing', 'scope': 'elden'},
            {'id': 'b1', 'host': os.path.join(loc, 'b1', 'Saved', 'SaveGames'), 'env': 'LOCALAPPDATA', 'sub': r'b1\Saved\SaveGames', 'scope': 'wukong'},
            {'id': 'kcd2', 'host': os.path.join(hp, 'Saved Games', 'kingdomcome2', 'saves'), 'env': 'USERPROFILE', 'sub': r'Saved Games\kingdomcome2\saves', 'scope': 'kcd2'},
            {'id': 'goldberg_steam', 'host': os.path.join(roam, 'Goldberg SteamEmu Saves'), 'env': 'APPDATA', 'sub': 'Goldberg SteamEmu Saves', 'scope': 'emu'},
            {'id': 'goldberg_socialclub', 'host': os.path.join(roam, 'Goldberg SocialClub Emu Saves'), 'env': 'APPDATA', 'sub': 'Goldberg SocialClub Emu Saves', 'scope': 'emu'},
            {'id': 'goldberg_uplay', 'host': os.path.join(roam, 'Goldberg UplayEmu Saves'), 'env': 'APPDATA', 'sub': 'Goldberg UplayEmu Saves', 'scope': 'emu'},
            {'id': 'gse_saves', 'host': os.path.join(roam, 'GSE Saves'), 'env': 'APPDATA', 'sub': 'GSE Saves', 'scope': 'emu'},
            {'id': 'onlinefix', 'host': r'C:\Users\Public\Documents\OnlineFix', 'env': 'PUBLIC_DOCS', 'sub': 'OnlineFix', 'scope': 'emu'},
            {'id': 'empress', 'host': r'C:\Users\Public\Documents\EMPRESS', 'env': 'PUBLIC_DOCS', 'sub': 'EMPRESS', 'scope': 'emu'},
        ]
        hint = str(game_hint or '').lower()
        if not hint:
            return all_specs
        if 'elden' in hint:
            return [s for s in all_specs if s['id'] == 'elden_ring']
        basename = hint.replace('\\', '/').rsplit('/', 1)[-1]
        if ('wukong' in hint or '\\b1\\' in hint or '/b1/' in hint or 'black myth' in hint
                or basename in ('b1', 'b1.exe', 'b1-win64-shipping.exe')):
            return [s for s in all_specs if s['id'] == 'b1']
        if 'resident evil requiem' in hint or basename in ('re9', 're9.exe'):
            # Use the installation's existing app-specific save directory. Keep
            # other layouts on the generic mapping when this one isn't present.
            sub = os.path.join('GSE Saves', '3764200')
            host_root = os.path.join(roam, sub)
            if os.path.isdir(host_root):
                return [{'id': 're9', 'host': host_root, 'env': 'APPDATA',
                         'sub': sub, 'scope': 're9'}]
        if 'kingdomcome' in hint or 'kingdom come' in hint or 'kcd' in hint:
            return [s for s in all_specs if s['id'] == 'kcd2']
        # Unrecognized game: only touch generic emulator save dirs, never unrelated dedicated games!
        return [s for s in all_specs if s['scope'] == 'emu']

    @staticmethod
    def _save_manifest_key(rid, rel):
        # Preserve the original three-way sync baseline across the RE9 scope change.
        if rid == 're9':
            return 'gse_saves/' + os.path.join('3764200', rel.lower())
        return f'{rid}/{rel.lower()}'

    @staticmethod
    def _save_sync_pairs():
        """Legacy helper returning (host_dir, guest_default_dir) pairs for compatibility."""
        vm_u = os.environ.get('FARMBOT_VM_PROFILE') or os.path.join(r'C:\Users', os.environ.get('FARMBOT_VM_USER', 'gamibg'))
        env_map = {
            'APPDATA': os.path.join(vm_u, r'AppData\Roaming'),
            'LOCALAPPDATA': os.path.join(vm_u, r'AppData\Local'),
            'USERPROFILE': vm_u,
            'PUBLIC_DOCS': r'C:\Users\Public\Documents',
        }
        return [(s['host'], os.path.join(env_map[s['env']], s['sub'])) for s in VmGamingBridge._save_sync_specs()]

    def _ps_cred_preamble(self):
        u_esc = self.vm_user.replace("'", "''")
        p_esc = self.vm_pass.replace("'", "''")
        prof_override = os.environ.get('FARMBOT_VM_PROFILE', '').replace("'", "''")
        return (
            f"$sec = ConvertTo-SecureString '{p_esc}' -AsPlainText -Force; "
            f"$cred = New-Object System.Management.Automation.PSCredential('{u_esc}', $sec); "
            f"$profOverride = '{prof_override}'; "
        )

    @staticmethod
    def _guest_resolve_roots_ps_snippet():
        """PowerShell snippet run inside the guest session to resolve dynamic profile paths for every spec."""
        return (
            "function Resolve-GuestRoot($spec, $profOverride) { "
            "  $up = if ($profOverride) { $profOverride } else { $env:USERPROFILE }; "
            "  $ap = if ($profOverride) { Join-Path $profOverride 'AppData\\Roaming' } else { $env:APPDATA }; "
            "  $lp = if ($profOverride) { Join-Path $profOverride 'AppData\\Local' } else { $env:LOCALAPPDATA }; "
            "  switch ($spec.env) { "
            "    'APPDATA' { return Join-Path $ap $spec.sub } "
            "    'LOCALAPPDATA' { return Join-Path $lp $spec.sub } "
            "    'USERPROFILE' { return Join-Path $up $spec.sub } "
            "    'PUBLIC_DOCS' { return Join-Path 'C:\\Users\\Public\\Documents' $spec.sub } "
            "    default { return Join-Path $up $spec.sub } "
            "  } "
            "}; "
        )

    def _inventory_guest_saves(self, specs, settle_check=False):
        """Query guest VM over PowerShell Direct for SHA-256 inventory of scoped save roots.
        Wraps specs in a JSON object {"specs": [...]} so PowerShell 5.1 handles 0, 1, and N items identically.
        """
        specs_b64 = base64.b64encode(json.dumps({'specs': list(specs)}).encode('utf-8')).decode('ascii')
        settle_flag = '$true' if settle_check else '$false'
        ps = (
            self._ps_cred_preamble()
            + f"$s = New-PSSession -VMName '{self.vm_name}' -Credential $cred -ErrorAction SilentlyContinue; "
            + "if (-not $s) { Write-Output '{\"ok\":false,\"error\":\"NO_SESSION\"}'; exit 1 }; "
            + "try { "
            + f"  $res = Invoke-Command -Session $s -ErrorAction Stop -ArgumentList '{specs_b64}','{os.environ.get('FARMBOT_VM_PROFILE', '').replace(chr(39), chr(39)*2)}',{settle_flag} -ScriptBlock {{ "
            + "    param($b64, $profOverride, $doSettle) "
            + self._guest_resolve_roots_ps_snippet()
            + "    $raw = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($b64)); "
            + "    $obj = $raw | ConvertFrom-Json; "
            + "    $specArr = @(); foreach ($item in $obj.specs) { if ($item) { $specArr += $item } }; "
            + "    $rootsMap = @{}; "
            + "    foreach ($sp in $specArr) { $rootsMap[[string]$sp.id] = (Resolve-GuestRoot $sp $profOverride) }; "
            + "    function Scan-Once { "
            + "      $snap = @{}; "
            + "      foreach ($sp in $specArr) { "
            + "        $vd = $rootsMap[$sp.id]; "
            + "        if (Test-Path $vd) { "
            + "          foreach ($f in @(Get-ChildItem -Path $vd -Recurse -File -ErrorAction SilentlyContinue)) { "
            + "            $low = $f.Name.ToLower(); "
            + "            if ($f.Length -ge 41943040 -or $low.EndsWith('.farmbot_backup') -or $low.EndsWith('.log') -or $low.EndsWith('.tmp') -or $low.Contains('.fb_tmp_') -or $low.Contains('.fb_in_') -or $low.Contains('.vm_incoming')) { continue }; "
            + "            $rel = $f.FullName.Substring($vd.Length).TrimStart('\\'); "
            + "            $k = $sp.id + '/' + $rel.ToLower(); "
            + "            $snap[$k] = [string]$f.Length + ':' + [string]$f.LastWriteTimeUtc.Ticks "
            + "          } "
            + "        } "
            + "      }; return $snap "
            + "    }; "
            + "    if ($doSettle) { "
            + "      $prev = Scan-Once; "
            + "      for ($attempt = 0; $attempt -lt 5; $attempt++) { "
            + "        Start-Sleep -Milliseconds 600; "
            + "        $cur = Scan-Once; "
            + "        $same = ($prev.Count -eq $cur.Count); "
            + "        if ($same) { foreach ($k in $cur.Keys) { if (-not $prev.ContainsKey($k) -or $prev[$k] -ne $cur[$k]) { $same = $false; break } } }; "
            + "        if ($same) { break }; "
            + "        $prev = $cur "
            + "      } "
            + "    }; "
            + "    $files = @(); "
            + "    foreach ($sp in $specArr) { "
            + "      $vd = $rootsMap[$sp.id]; "
            + "      if (Test-Path $vd) { "
            + "        foreach ($f in @(Get-ChildItem -Path $vd -Recurse -File -ErrorAction SilentlyContinue)) { "
            + "          $low = $f.Name.ToLower(); "
            + "          if ($f.Length -ge 41943040 -or $low.EndsWith('.farmbot_backup') -or $low.EndsWith('.log') -or $low.EndsWith('.tmp') -or $low.Contains('.fb_tmp_') -or $low.Contains('.fb_in_') -or $low.Contains('.vm_incoming')) { continue }; "
            + "          $rel = $f.FullName.Substring($vd.Length).TrimStart('\\'); "
            + "          $hash = (Get-FileHash -Path $f.FullName -Algorithm SHA256 -ErrorAction Stop).Hash.ToUpper(); "
            + "          $files += [PSCustomObject]@{ id=$sp.id; rel=$rel; full=$f.FullName; size=[long]$f.Length; ticks=[long]$f.LastWriteTimeUtc.Ticks; sha256=$hash } "
            + "        } "
            + "      } "
            + "    }; "
            + "    @{ ok=$true; profile=$env:USERPROFILE; roots=$rootsMap; files=@($files) } | ConvertTo-Json -Depth 5 -Compress "
            + "  }; "
            + "  Write-Output $res "
            + "} catch { "
            + "  @{ ok=$false; error=$_.Exception.Message } | ConvertTo-Json -Compress; exit 1 "
            + "} finally { Remove-PSSession $s -ErrorAction SilentlyContinue }"
        )
        ok, out = self._run_ps(ps, timeout=45)
        try:
            # Parse last JSON line in case PowerShell emitted warnings earlier
            for line in reversed((out or '').splitlines()):
                line = line.strip()
                if line.startswith('{') and line.endswith('}'):
                    data = json.loads(line)
                    if isinstance(data, dict):
                        if isinstance(data.get('files'), dict):
                            data['files'] = [data['files']]
                        elif data.get('files') is None:
                            data['files'] = []
                        return bool(ok and data.get('ok')), data
        except Exception:
            pass
        return False, {'ok': False, 'error': out or 'Guest inventory failed'}

    def _copy_file_host_to_guest_verified(self, host_src, guest_dst, expected_sha256):
        """Copy one file Host -> Guest via unique temp path + guest SHA-256 verification + atomic rename."""
        h_esc = str(host_src).replace("'", "''")
        g_esc = str(guest_dst).replace("'", "''")
        sha_esc = str(expected_sha256).upper().replace("'", "''")
        ps = (
            self._ps_cred_preamble()
            + f"$s = New-PSSession -VMName '{self.vm_name}' -Credential $cred -ErrorAction SilentlyContinue; "
            + "if (-not $s) { Write-Output 'NO_SESSION'; exit 1 }; "
            + "try { "
            + f"  $dst = '{g_esc}'; $tmp = $dst + '.fb_tmp_' + [guid]::NewGuid().ToString('N'); "
            + "  $dstDir = Split-Path $dst -Parent; "
            + "  Invoke-Command -Session $s -ErrorAction Stop -ArgumentList $dstDir -ScriptBlock { param($d) New-Item -ItemType Directory -Path $d -Force | Out-Null }; "
            + f"  Copy-Item -Path '{h_esc}' -Destination $tmp -ToSession $s -Force -ErrorAction Stop; "
            + f"  $okHash = Invoke-Command -Session $s -ErrorAction Stop -ArgumentList $tmp,$dst,'{sha_esc}' -ScriptBlock {{ "
            + "    param($t, $d, $want) "
            + "    if (-not (Test-Path $t)) { throw 'TEMP_MISSING' }; "
            + "    $got = (Get-FileHash -Path $t -Algorithm SHA256 -ErrorAction Stop).Hash.ToUpper(); "
            + "    if ($got -ne $want) { Remove-Item -Path $t -Force -ErrorAction SilentlyContinue; throw \"HASH_MISMATCH:$got!=$want\" }; "
            + "    Move-Item -Path $t -Destination $d -Force -ErrorAction Stop; "
            + "    $finalHash = (Get-FileHash -Path $d -Algorithm SHA256 -ErrorAction Stop).Hash.ToUpper(); "
            + "    if ($finalHash -ne $want) { throw \"FINAL_HASH_MISMATCH:$finalHash!=$want\" }; "
            + "    return 'OK' "
            + "  }; "
            + "  Write-Output $okHash "
            + "} catch { Write-Output ('ERR:' + $_.Exception.Message); exit 1 } "
            + "finally { Remove-PSSession $s -ErrorAction SilentlyContinue }"
        )
        ok, out = self._run_ps(ps, timeout=30)
        return bool(ok and 'OK' in (out or '').splitlines()[-1:]), out

    def _copy_file_guest_to_host_verified(self, guest_src, host_tmp_dst, expected_sha256):
        """Copy one file Guest -> unique Host temp path with strict ErrorAction Stop + SHA-256 verification."""
        g_esc = str(guest_src).replace("'", "''")
        t_esc = str(host_tmp_dst).replace("'", "''")
        ps = (
            self._ps_cred_preamble()
            + f"$s = New-PSSession -VMName '{self.vm_name}' -Credential $cred -ErrorAction SilentlyContinue; "
            + "if (-not $s) { Write-Output 'NO_SESSION'; exit 1 }; "
            + "try { "
            + f"  Copy-Item -Path '{g_esc}' -Destination '{t_esc}' -FromSession $s -ErrorAction Stop; "
            + "  Write-Output 'OK' "
            + "} catch { Write-Output ('ERR:' + $_.Exception.Message); exit 1 } "
            + "finally { Remove-PSSession $s -ErrorAction SilentlyContinue }"
        )
        ok, out = self._run_ps(ps, timeout=30)
        if not ok or not os.path.isfile(host_tmp_dst):
            try:
                if os.path.exists(host_tmp_dst):
                    os.remove(host_tmp_dst)
            except OSError:
                pass
            return False, out or 'COPY_FAILED'
        try:
            got = self._file_sha256(host_tmp_dst)
        except Exception as exc:
            try:
                os.remove(host_tmp_dst)
            except OSError:
                pass
            return False, str(exc)
        if got != str(expected_sha256).upper():
            try:
                os.remove(host_tmp_dst)
            except OSError:
                pass
            return False, f'HASH_MISMATCH:{got}!={expected_sha256}'
        return True, 'OK'

    def _make_immutable_backup(self, src_path, run_tag, category, root_id, rel_path, expected_sha256):
        """Write a collision-free, hash-verified immutable backup copy. Never overwrites an existing backup."""
        bak_dst = self._backup_root_dir() / run_tag / category / root_id / rel_path
        bak_dst.parent.mkdir(parents=True, exist_ok=True)
        if bak_dst.exists():
            bak_dst = bak_dst.with_name(f'{bak_dst.name}.{uuid.uuid4().hex[:6]}')
        shutil.copy2(str(src_path), str(bak_dst))
        got = self._file_sha256(str(bak_dst))
        if got != str(expected_sha256).upper():
            raise IOError(f'Backup hash mismatch for {bak_dst}: {got} != {expected_sha256}')
        return str(bak_dst)

    def sync_saves_host_to_vm(self, game_hint='', force_host_overwrite=False):
        """Content-verified, game-scoped Host -> VM save import with 3-way conflict protection."""
        if os.name != 'nt':
            return {'ok': False, 'synced': 0, 'error': 'Non-Windows host'}
        specs = self._save_sync_specs(game_hint=game_hint)
        if not specs:
            return {'ok': True, 'synced': 0}

        ok_inv, inv = self._inventory_guest_saves(specs, settle_check=False)
        if not ok_inv:
            return {'ok': False, 'synced': 0, 'error': inv.get('error') or 'Guest save inventory failed', 'detail': inv}

        guest_roots = inv.get('roots') or {}
        guest_files = {}
        for gf in inv.get('files') or []:
            key = (str(gf.get('id') or ''), str(gf.get('rel') or '').lower())
            guest_files[key] = gf

        manifest = self._load_sync_manifest()
        run_tag = datetime.now().strftime('%Y%m%d_%H%M%S_%f')[:-3] + '_' + uuid.uuid4().hex[:6]
        synced = 0
        failed = []
        conflicts = []
        new_baseline = {}

        for sp in specs:
            rid = sp['id']
            h_root = sp['host']
            v_root = guest_roots.get(rid, '')
            if not os.path.isdir(h_root) or not v_root:
                continue
            for dirpath, _, filenames in os.walk(h_root):
                for fn in filenames:
                    h_full = os.path.join(dirpath, fn)
                    try:
                        st = os.stat(h_full)
                    except OSError as exc:
                        failed.append({'file': h_full, 'error': str(exc)})
                        continue
                    if not self._is_save_file_included(fn, st.st_size):
                        continue
                    rel = os.path.relpath(h_full, h_root)
                    key = (rid, rel.lower())
                    mkey = self._save_manifest_key(rid, rel)
                    try:
                        h_sha = self._file_sha256(h_full)
                    except OSError as exc:
                        failed.append({'file': h_full, 'error': str(exc)})
                        continue
                    h_ticks = int(st.st_mtime_ns // 100) + 116444736000000000
                    gf = guest_files.get(key)
                    if gf and str(gf.get('sha256') or '').upper() == h_sha:
                        new_baseline[mkey] = {'sha256': h_sha, 'size': st.st_size, 'host_ticks': h_ticks}
                        manifest[mkey] = new_baseline[mkey]
                        continue

                    dst_guest = os.path.join(v_root, rel)
                    if gf is not None:
                        g_sha = str(gf.get('sha256') or '').upper()
                        g_ticks = int(gf.get('ticks') or 0)
                        prev_sha = str((manifest.get(mkey) or {}).get('sha256') or '').upper()
                        guest_diverged = bool(prev_sha and g_sha != prev_sha)
                        guest_newer = (g_ticks > h_ticks + 20_000_000)

                        # ALWAYS take a verified immutable backup of the guest copy before replacing it!
                        bak_tmp = str(self._backup_root_dir() / run_tag / 'guest_pre_import' / rid / rel)
                        Path(bak_tmp).parent.mkdir(parents=True, exist_ok=True)
                        ok_bk, bk_err = self._copy_file_guest_to_host_verified(gf['full'], bak_tmp, g_sha)
                        if not ok_bk:
                            failed.append({'file': dst_guest, 'error': f'Guest pre-import backup failed: {bk_err}'})
                            continue

                        if not force_host_overwrite and (guest_diverged or guest_newer):
                            # Clean fast-forward: if ONLY Guest advanced since last verified sync (e.g., unclean PC reboot
                            # after playing in VM) and Host did NOT change, safely back up Host and pull Guest -> Host
                            # (with strict .sl2 playtime/slot non-regression check) instead of dead-ending with 409!
                            host_unchanged = bool(prev_sha and h_sha == prev_sha)
                            can_ff = host_unchanged
                            if can_ff and h_full.lower().endswith('.sl2'):
                                h_sum = self.parse_elden_ring_sl2_summary(h_full)
                                g_sum = self.parse_elden_ring_sl2_summary(bak_tmp)
                                if not (g_sum.get('valid') and h_sum.get('valid')
                                        and g_sum.get('active_slots', 0) >= h_sum.get('active_slots', 0)
                                        and g_sum.get('total_seconds', 0) >= h_sum.get('total_seconds', 0)):
                                    can_ff = False
                            if can_ff:
                                try:
                                    self._make_immutable_backup(h_full, run_tag, 'host_pre_fastforward', rid, rel, h_sha)
                                    tmp_h = f'{h_full}.fb_in_{uuid.uuid4().hex}'
                                    shutil.copy2(bak_tmp, tmp_h)
                                    if self._file_sha256(tmp_h) == g_sha:
                                        os.replace(tmp_h, h_full)
                                        st_ff = os.stat(h_full)
                                        ff_ticks = int(st_ff.st_mtime_ns // 100) + 116444736000000000
                                        new_baseline[mkey] = {'sha256': g_sha, 'size': st_ff.st_size, 'host_ticks': ff_ticks}
                                        manifest[mkey] = new_baseline[mkey]
                                        synced += 1
                                        continue
                                    try:
                                        os.remove(tmp_h)
                                    except OSError:
                                        pass
                                except Exception:
                                    pass
                            conflicts.append({
                                'id': rid,
                                'rel': rel,
                                'reason': 'GUEST_SAVE_NEWER_OR_DIVERGED',
                                'guest_backup': bak_tmp,
                            })
                            continue

                    ok_cp, cp_err = self._copy_file_host_to_guest_verified(h_full, dst_guest, h_sha)
                    if not ok_cp:
                        failed.append({'file': dst_guest, 'error': cp_err})
                        continue
                    synced += 1
                    new_baseline[mkey] = {'sha256': h_sha, 'size': st.st_size, 'host_ticks': h_ticks}
                    manifest[mkey] = new_baseline[mkey]

        if not failed and not conflicts:
            with self._lock:
                self._boot_save_baseline.update(new_baseline)
            self._save_sync_manifest(manifest)

        ok_all = (len(failed) == 0 and len(conflicts) == 0)
        err_msg = ''
        if conflicts:
            err_msg = f"Guest has newer/diverged save ({conflicts[0]['id']}/{conflicts[0]['rel']}); backed up to {conflicts[0]['guest_backup']}"
            self._last_backup_ref = str(conflicts[0].get('guest_backup') or '')
        elif failed:
            err_msg = f"Save import failed for {failed[0]['file']}: {failed[0]['error']}"
        self._emit_event(
            'save_import',
            'host_to_vm_sync',
            severity='info' if ok_all else ('warn' if conflicts else 'error'),
            outcome='verified' if ok_all else ('conflict' if conflicts else 'failed'),
            expected='all_scoped_saves_verified',
            actual=f'synced={synced},failed={len(failed)},conflicts={len(conflicts)}',
            details={
                'direction': 'host_to_vm',
                'game_hint': str(game_hint or ''),
                'synced_files': synced,
                'failed_count': len(failed),
                'conflict_count': len(conflicts),
                'last_backup_ref': self._last_backup_ref,
                'note': 'file_equality_verified_not_game_load',
            },
            error={'chain': [err_msg], 'final_outcome': 'blocked'} if err_msg else None,
            sync_fsync=True,
        )
        return {
            'ok': ok_all,
            'synced': synced,
            'failed': failed,
            'conflicts': conflicts,
            'error': err_msg,
        }

    def sync_saves_vm_to_host(self, game_hint=''):
        """Safely export modified game save progress from VM back to Host PC before shutdown.

        Ironclad data-safety invariants:
          1. NEVER runs if Host->VM boot sync did not succeed for this boot generation.
          2. Only exports roots scoped to the current session, AFTER verifying guest files settled.
          3. 3-way SHA-256 provenance: only exports files actually modified in VM while Host remained unchanged.
          4. Parses Elden Ring BND4 .sl2 character slots + playtime and refuses progress regressions.
          5. Writes collision-free, hash-verified immutable backups BEFORE replacing any Host file.
        """
        if os.name != 'nt':
            return {'ok': False, 'synced': 0, 'error': 'Non-Windows host'}
        with self._lock:
            if self._saves_synced_gen != self._boot_gen:
                return {'ok': False, 'synced': 0, 'detail': 'SKIPPED_HOST_SYNC_NOT_VERIFIED', 'error': 'Host->VM sync not verified for this boot'}
            scoped_ids = set(self._synced_root_ids)
            baseline = dict(self._boot_save_baseline)
            hint = game_hint or self._active_game_hint

        specs = self._save_sync_specs(game_hint=hint)
        if scoped_ids:
            specs = [s for s in specs if s['id'] in scoped_ids]
        if not specs:
            return {'ok': True, 'synced': 0, 'detail': 'NO_GAMES_SYNCED'}

        ok_inv, inv = self._inventory_guest_saves(specs, settle_check=True)
        if not ok_inv:
            return {'ok': False, 'synced': 0, 'error': inv.get('error') or 'Guest save inventory failed', 'detail': inv}

        spec_by_id = {s['id']: s for s in specs}
        manifest = self._load_sync_manifest()
        run_tag = datetime.now().strftime('%Y%m%d_%H%M%S_%f')[:-3] + '_' + uuid.uuid4().hex[:6]
        synced = 0
        failed = []
        conflicts = []

        for gf in inv.get('files') or []:
            rid = str(gf.get('id') or '')
            rel = str(gf.get('rel') or '')
            v_full = str(gf.get('full') or '')
            v_sha = str(gf.get('sha256') or '').upper()
            sp = spec_by_id.get(rid)
            if not sp or not rel or not v_full or not v_sha:
                continue
            if not self._is_save_file_included(rel, int(gf.get('size') or 0)):
                continue

            mkey = self._save_manifest_key(rid, rel)
            dst = os.path.join(sp['host'], rel)
            h_exists = os.path.isfile(dst)
            h_sha = ''
            if h_exists:
                try:
                    h_sha = self._file_sha256(dst)
                except OSError as exc:
                    failed.append({'file': dst, 'error': str(exc)})
                    continue
                if h_sha == v_sha:
                    continue

            base_sha = str((baseline.get(mkey) or {}).get('sha256') or '').upper()
            # If Guest did NOT change the file since boot import, do NOT touch Host!
            if base_sha and v_sha == base_sha:
                continue

            # Ensure destination dir exists and pull Guest file to a UNIQUE temp path first
            Path(dst).parent.mkdir(parents=True, exist_ok=True)
            tmp_dst = f'{dst}.fb_in_{uuid.uuid4().hex}'
            ok_cp, cp_err = self._copy_file_guest_to_host_verified(v_full, tmp_dst, v_sha)
            if not ok_cp:
                failed.append({'file': dst, 'error': f'Guest->Host copy failed: {cp_err}'})
                continue

            try:
                # 3-way conflict check: did Host ALSO change while the VM was running?
                if h_exists and base_sha and h_sha != base_sha:
                    conf_path = self._make_immutable_backup(tmp_dst, run_tag, 'conflicts', rid, rel, v_sha)
                    os.remove(tmp_dst)
                    conflicts.append({'id': rid, 'rel': rel, 'reason': 'HOST_MODIFIED_CONCURRENTLY', 'guest_copy': conf_path})
                    continue

                # Structured Elden Ring .sl2 progress regression guard (character slots + playtime)
                if h_exists and dst.lower().endswith('.sl2'):
                    h_sl2 = self.parse_elden_ring_sl2_summary(dst)
                    v_sl2 = self.parse_elden_ring_sl2_summary(tmp_dst)
                    if h_sl2.get('valid') and v_sl2.get('valid'):
                        h_slots = h_sl2['active_slots']
                        v_slots = v_sl2['active_slots']
                        h_secs = h_sl2['total_seconds']
                        v_secs = v_sl2['total_seconds']
                        if (h_slots > 0 and v_slots == 0) or (h_slots > v_slots) or (h_secs > 60 and v_secs + 30 < h_secs):
                            blk_path = self._make_immutable_backup(tmp_dst, run_tag, 'blocked_regression', rid, rel, v_sha)
                            os.remove(tmp_dst)
                            conflicts.append({
                                'id': rid,
                                'rel': rel,
                                'reason': f'SL2_REGRESSION_BLOCKED(host_slots={h_slots}/secs={h_secs}, vm_slots={v_slots}/secs={v_secs})',
                                'guest_copy': blk_path,
                            })
                            continue

                # Write collision-free, hash-verified immutable backup of Host file BEFORE moving!
                if h_exists:
                    self._last_backup_ref = self._make_immutable_backup(dst, run_tag, 'host_pre_export', rid, rel, h_sha)

                os.replace(tmp_dst, dst)
                final_sha = self._file_sha256(dst)
                if final_sha != v_sha:
                    raise IOError(f'Final destination hash mismatch: {final_sha} != {v_sha}')
                synced += 1
                entry = {'sha256': v_sha, 'size': os.path.getsize(dst), 'host_ticks': int(os.stat(dst).st_mtime_ns // 100) + 116444736000000000}
                manifest[mkey] = entry
                with self._lock:
                    self._boot_save_baseline[mkey] = entry
            except Exception as exc:
                try:
                    if os.path.exists(tmp_dst):
                        os.remove(tmp_dst)
                except OSError:
                    pass
                failed.append({'file': dst, 'error': str(exc)})

        self._save_sync_manifest(manifest)
        ok_all = (len(failed) == 0 and len(conflicts) == 0)
        err_msg = ''
        if failed:
            err_msg = f"Save export failed for {failed[0]['file']}: {failed[0]['error']}"
        elif conflicts:
            err_msg = f"Save export conflict for {conflicts[0]['id']}/{conflicts[0]['rel']}: {conflicts[0]['reason']}"
        self._emit_event(
            'save_export',
            'vm_to_host_sync',
            severity='info' if ok_all else ('warn' if conflicts else 'error'),
            outcome='verified' if ok_all else ('conflict' if conflicts else 'failed'),
            expected='modified_guest_saves_exported',
            actual=f'synced={synced},failed={len(failed)},conflicts={len(conflicts)}',
            details={
                'direction': 'vm_to_host',
                'game_hint': str(hint or ''),
                'synced_files': synced,
                'failed_count': len(failed),
                'conflict_count': len(conflicts),
                'last_backup_ref': self._last_backup_ref,
            },
            error={'chain': [err_msg], 'final_outcome': 'kept_vm_safe'} if err_msg else None,
            sync_fsync=True,
        )
        return {
            'ok': ok_all,
            'synced': synced,
            'failed': failed,
            'conflicts': conflicts,
            'error': err_msg,
        }

    def shutdown_vm(self, reason='manual', force_poweroff=False):
        """Sync game saves back to Host, then cleanly shut down FarmBotGamingVM so 100% RAM + RTX 3050 returns to Host.

        If save export fails for a session that imported saves, refuses to hard power-off unless force_poweroff=True.
        """
        self.cancel_auto_shutdown()
        st = self.status(force=True)
        if not st.get('available') or st.get('state') == 'Off':
            self._stop_memory_governor()
            return {'ok': True, 'already_off': True, 'status': st}

        save_export = None
        with self._lock:
            had_synced_saves = (self._saves_synced_gen == self._boot_gen and bool(self._synced_root_ids))
        if had_synced_saves:
            try:
                save_export = self.sync_saves_vm_to_host()
            except Exception as exc:
                save_export = {'ok': False, 'synced': 0, 'error': str(exc)}
            if not save_export.get('ok') and not force_poweroff:
                self._emit_event(
                    'vm_shutdown',
                    'shutdown_blocked_save_export',
                    severity='error',
                    outcome='blocked',
                    expected='save_export_verified',
                    actual=save_export.get('error') or 'export_failed',
                    details={'reason': reason, 'force_poweroff': False},
                    sync_fsync=True,
                )
                return {
                    'ok': False,
                    'reason': reason,
                    'error': f"Refusing to power off VM because save export did not complete cleanly: {save_export.get('error') or 'unknown error'}",
                    'save_export': save_export,
                    'status': self.status(force=True),
                }

        self._stop_memory_governor()
        ok, out = self._run_ps(
            f"Stop-VM -Name '{self.vm_name}' -ErrorAction SilentlyContinue; "
            f"$dl = (Get-Date).AddSeconds(30); "
            f"while ((Get-Date) -lt $dl) {{ "
            f"  if ((Get-VM -Name '{self.vm_name}' -ErrorAction SilentlyContinue).State -eq 'Off') {{ break }}; "
            f"  Start-Sleep -Seconds 1 "
            f"}}; "
            f"if ((Get-VM -Name '{self.vm_name}' -ErrorAction SilentlyContinue).State -ne 'Off') {{ Stop-VM -Name '{self.vm_name}' -TurnOff -Force }}",
            timeout=40,
        )
        self._booting = False
        return {'ok': ok, 'reason': reason, 'save_export': save_export, 'output': out, 'status': self.status(force=True)}

    def _host_vswitch_ip(self):
        """Return Host's IPv4 on vEthernet (Default Switch) (30s cached) so VM can open UNC \\\\<ip>\\FarmBotGames directly."""
        now = time.monotonic()
        with self._lock:
            if self._vswitch_ip_cache and (now - self._vswitch_ip_ts) < 30.0:
                return self._vswitch_ip_cache
        ok, out = self._run_ps(
            "(Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.InterfaceAlias -match 'Default Switch' } | Select-Object -First 1).IPAddress",
            timeout=4,
        )
        ip = (out or '').strip()
        if ok and ip.count('.') == 3:
            with self._lock:
                self._vswitch_ip_cache = ip
                self._vswitch_ip_ts = now
            return ip
        return ''

    @staticmethod
    def translate_game_path(host_path, host_drive='D:', vm_drive='Z:', unc_root=''):
        """Translate a host game path (e.g. D:\\Elden Ring\\Game\\eldenring.exe) to VM UNC share or Z:\\."""
        p = str(host_path or '').strip()
        if not p:
            return p
        hd = host_drive.rstrip('\\').upper()
        if len(p) >= 2 and p[:2].upper() == hd:
            if unc_root:
                return unc_root.rstrip('\\') + p[2:]
            return vm_drive.rstrip('\\') + p[2:]
        return p

    def ensure_guest_games_share(self, force=False):
        """Auto-register vmshare credentials & mount Z:\\ inside FarmBotGamingVM for the current Default Switch IP.
        Hyper-V Default Switch rotates its 172.x.x.1 IP on every host reboot; without re-adding cmdkey/net use,
        games on D:\\ fail to launch inside the VM after a PC restart."""
        if os.name != 'nt':
            return False
        gw = self._host_vswitch_ip()
        if not gw:
            return False
        with self._lock:
            if not force and self._games_share_mounted_ip == gw:
                return True
        user = str(self._games_share_user or 'vmshare').replace("'", "''")
        pwd = str(self._games_share_pass or 'FarmBotVM123!').replace("'", "''")
        ps = (
            f"$gw = '{gw}'; $u = '{user}'; $p = '{pwd}'; "
            "if (-not (Test-Path \"\\\\$gw\\FarmBotGames\")) { "
            "  cmdkey /add:$gw /user:$u /pass:$p | Out-Null; "
            "  net use Z: /delete /y 2>$null | Out-Null; "
            "  net use Z: \"\\\\$gw\\FarmBotGames\" $p /user:$u /persistent:yes 2>$null | Out-Null; "
            "}; "
            "if (Test-Path \"\\\\$gw\\FarmBotGames\") { Write-Output 'MOUNT_OK' }"
        )
        ok, out = self._run_in_vm(ps, timeout=12)
        if ok and 'MOUNT_OK' in (out or ''):
            with self._lock:
                self._games_share_mounted_ip = gw
            return True
        return False

    def translate_for_live_vm(self, host_path):
        """Prefer session-independent UNC \\\\<host-default-switch-ip>\\FarmBotGames\\... so Session 1 never hits Z: Unavailable."""
        gw = self._host_vswitch_ip()
        if gw:
            self.ensure_guest_games_share()
            return self.translate_game_path(host_path, unc_root=f'\\\\{gw}\\FarmBotGames')
        return self.translate_game_path(host_path)

    def _auth_token(self):
        if callable(self._host_token_fn):
            try:
                return str(self._host_token_fn() or '')
            except Exception:
                pass
        return ''

    def proxy_http(self, method, path_and_query, body_bytes=None, content_type='application/json', timeout=15.0, auto_boot=True):
        """Forward an HTTP API call directly to FarmBot5 running inside the VM. Always returns (code, bytes, ctype)."""
        if auto_boot:
            self.cancel_auto_shutdown()
        st = self.status()
        if not st.get('farmbot_ready') or not st.get('ip'):
            if not auto_boot:
                err_b = json.dumps({'ok': False, 'vm_off': True, 'error': 'Gaming VM is not running'}).encode('utf-8')
                return 503, err_b, 'application/json'
            boot = self.ensure_running(wait_ready=True, timeout_sec=35.0)
            if not boot.get('ok') or not boot.get('ip'):
                err_b = json.dumps({'ok': False, 'error': boot.get('error') or 'Gaming VM not ready'}).encode('utf-8')
                return 503, err_b, 'application/json'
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

    def _get_or_create_proxy_bucket_unlocked(self, session_key):
        key = str(session_key or '').strip() or '_unscoped'
        bucket = self._session_proxy_stats.get(key)
        if bucket is None:
            if len(self._session_proxy_stats) >= 32:
                oldest = next(iter(self._session_proxy_stats))
                self._session_proxy_stats.pop(oldest, None)
            bucket = {
                'run_id': key,
                'tx_bytes': 0,
                'rx_bytes': 0,
                'write_stalls': 0,
                'max_write_stall_ms': 0.0,
                'connections': 0,
                'channels': {},
            }
            self._session_proxy_stats[key] = bucket
        return bucket

    def get_proxy_stats(self, run_id=''):
        """Return an isolated copy of proxy stats for a specific run_id (never mixes sessions)."""
        key = str(run_id or '').strip()
        with self._lock:
            b = self._session_proxy_stats.get(key) if key else None
            if not b:
                return {'run_id': key, 'tx_bytes': 0, 'rx_bytes': 0, 'write_stalls': 0, 'max_write_stall_ms': 0.0, 'connections': 0, 'channels': {}}
            return {
                'run_id': b['run_id'],
                'tx_bytes': b['tx_bytes'],
                'rx_bytes': b['rx_bytes'],
                'write_stalls': b['write_stalls'],
                'max_write_stall_ms': b['max_write_stall_ms'],
                'connections': b['connections'],
                'channels': {ck: dict(cv) for ck, cv in b['channels'].items()},
            }

    def proxy_websocket(self, client_sock, path, raw_query, req_headers, client_is_lan=None):
        """Zero-decode / zero-encode raw TCP WebSocket tunnel to VM's FarmBot5 (:8765).
        Rewrites target=vm:gaming -> target=monitor:0 (VM's RTX 3050 1080p60 Virtual Display).
        Forwards true host client link classification (LAN vs WAN) so VM selects proper bitrate.
        """
        self.cancel_auto_shutdown()
        st = self.status()
        if not st.get('farmbot_ready') or not st.get('ip'):
            boot = self.ensure_running(wait_ready=True, timeout_sec=40.0)
            if not boot.get('ok') or not boot.get('ip'):
                return False, boot.get('error') or 'Gaming VM not ready'
            ip = boot['ip']
        else:
            ip = st['ip']

        # Rewrite target=vm:gaming -> target=monitor:0 and strip client-specific token (auth via Authorization header!)
        qs = urllib.parse.parse_qsl(raw_query or '', keep_blank_values=True)
        new_qs = []
        ws_run_id = ''
        is_control_ws = any(k == 'mode' and v.lower() == 'control' for k, v in qs)
        is_video_ws = (path == '/ws/stream' and not is_control_ws)
        channel_name = 'audio' if path == '/ws/audio' else ('control' if is_control_ws else 'video')
        for k, v in qs:
            if k == 'token':
                continue
            if k == 'run_id' and v:
                ws_run_id = str(v).strip()
            if k == 'target' and v == VM_TARGET_ID:
                new_qs.append((k, 'monitor:0'))
            else:
                new_qs.append((k, v))
        if ws_run_id:
            self.set_active_run_id(ws_run_id)
        conn_stats_key = ws_run_id or f'conn_{uuid.uuid4().hex[:10]}'
        with self._lock:
            bkt = self._get_or_create_proxy_bucket_unlocked(conn_stats_key)
            bkt['connections'] += 1
            ch = bkt['channels'].setdefault(channel_name, {'tx_bytes': 0, 'rx_bytes': 0, 'write_stalls': 0, 'max_write_stall_ms': 0.0, 'connections': 0})
            ch['connections'] += 1
        tok = self._auth_token()
        vm_path = path + ('?' + urllib.parse.urlencode(new_qs) if new_qs else '')

        # Preserve true LAN vs WAN classification across the Host->VM private vSwitch hop!
        hdr_proxied = bool(req_headers.get('CF-Connecting-IP') or req_headers.get('X-Forwarded-For'))
        if client_is_lan is None:
            effective_is_lan = not hdr_proxied
        else:
            effective_is_lan = bool(client_is_lan) and (not hdr_proxied)

        vm_sock = socket.create_connection((ip, self.vm_port), timeout=6.0)
        if is_video_ws:
            self._adjust_gaming_stream_refs(+1)
        try:
            vm_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            client_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception:
            pass

        try:
            # Forward ONLY safe WS upgrade headers (NEVER forward client Origin or host-scoped device Authorization,
            # which cause VM 400 Cross-Origin or 401 Unknown Device!). Host already verified auth + origin.
            lines = [f'GET {vm_path} HTTP/1.1', f'Host: {ip}:{self.vm_port}']
            for hk in ('Upgrade', 'Connection', 'Sec-WebSocket-Key', 'Sec-WebSocket-Version',
                       'Sec-WebSocket-Protocol', 'User-Agent'):
                hv = req_headers.get(hk)
                if hv:
                    lines.append(f'{hk}: {hv}')
            lines.append(f'X-FarmBot-Client-Link: {"lan" if effective_is_lan else "wan"}')
            if not effective_is_lan:
                for fwd_hk in ('CF-Connecting-IP', 'X-Forwarded-For'):
                    fwd_hv = req_headers.get(fwd_hk)
                    if fwd_hv:
                        lines.append(f'{fwd_hk}: {fwd_hv}')
            if tok:
                lines.append(f'Authorization: Bearer {tok}')
            handshake = ('\r\n'.join(lines) + '\r\n\r\n').encode('latin1', errors='ignore')
            vm_sock.sendall(handshake)

            # Keep generous 10s send timeout so Wi-Fi/WAN micro-pauses NEVER kill the WS stream,
            # while select() polls readability every 0.5s for clean shutdown!
            vm_sock.settimeout(10.0)
            client_sock.settimeout(10.0)

            stop_ev = threading.Event()

            def _pump(src, dst, is_rx=False):
                pending_bytes = 0
                field = 'rx_bytes' if is_rx else 'tx_bytes'
                try:
                    while not stop_ev.is_set():
                        try:
                            r, _, _ = select.select([src], [], [], 0.5)
                        except (OSError, ValueError):
                            break
                        if not r:
                            continue
                        try:
                            chunk = src.recv(65536)
                        except socket.timeout:
                            continue
                        if not chunk:
                            break
                        t_w0 = time.monotonic()
                        dst.sendall(chunk)
                        w_ms = (time.monotonic() - t_w0) * 1000.0
                        pending_bytes += len(chunk)
                        if pending_bytes >= 65536 or w_ms >= 150.0:
                            with self._lock:
                                b = self._get_or_create_proxy_bucket_unlocked(conn_stats_key)
                                b[field] += pending_bytes
                                c_b = b['channels'].setdefault(channel_name, {'tx_bytes': 0, 'rx_bytes': 0, 'write_stalls': 0, 'max_write_stall_ms': 0.0, 'connections': 1})
                                c_b[field] += pending_bytes
                                if w_ms >= 150.0:
                                    b['write_stalls'] += 1
                                    if w_ms > b['max_write_stall_ms']:
                                        b['max_write_stall_ms'] = round(w_ms, 2)
                                    c_b['write_stalls'] += 1
                                    if w_ms > c_b['max_write_stall_ms']:
                                        c_b['max_write_stall_ms'] = round(w_ms, 2)
                            pending_bytes = 0
                        if w_ms >= 150.0:
                            self._emit_event(
                                'proxy_forward',
                                'ws_write_stall',
                                severity='warn',
                                outcome='delayed',
                                duration_ms=w_ms,
                                details={'run_id': ws_run_id, 'channel': channel_name, 'direction': 'vm_to_client' if is_rx else 'client_to_vm', 'chunk_bytes': len(chunk)},
                            )
                except OSError:
                    pass
                finally:
                    if pending_bytes > 0:
                        with self._lock:
                            b = self._get_or_create_proxy_bucket_unlocked(conn_stats_key)
                            b[field] += pending_bytes
                            c_b = b['channels'].setdefault(channel_name, {'tx_bytes': 0, 'rx_bytes': 0, 'write_stalls': 0, 'max_write_stall_ms': 0.0, 'connections': 1})
                            c_b[field] += pending_bytes
                    stop_ev.set()
                    for s in (src, dst):
                        try:
                            s.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass

            t1 = threading.Thread(target=_pump, args=(client_sock, vm_sock, False), daemon=True)
            t2 = threading.Thread(target=_pump, args=(vm_sock, client_sock, True), daemon=True)
            t1.start()
            t2.start()

            # Periodically checkpoint guest host_metrics/host_timeline while the VM stream is live
            t_ckpt = None
            if is_video_ws and ws_run_id and self._telemetry_sink is not None:
                def _checkpoint_loop():
                    while not stop_ev.wait(10.0):
                        self._pull_guest_telemetry_checkpoint(ws_run_id)
                    # Final checkpoint right when the stream closes while VM is still up
                    self._pull_guest_telemetry_checkpoint(ws_run_id)
                t_ckpt = threading.Thread(target=_checkpoint_loop, daemon=True, name='VM-TelemetryCheckpoint')
                t_ckpt.start()

            t1.join(timeout=3.0) if stop_ev.is_set() else t1.join()
            t2.join(timeout=2.0)
            if t_ckpt is not None:
                t_ckpt.join(timeout=2.5)
            return True, ''
        finally:
            if is_video_ws:
                self._adjust_gaming_stream_refs(-1)
            try:
                vm_sock.close()
            except OSError:
                pass

    def _pull_guest_telemetry_checkpoint(self, run_id):
        """Fetch guest host_metrics + host_timeline for exact run_id while VM is alive & store on Host."""
        sink = self._telemetry_sink
        if sink is None or not run_id:
            return False
        try:
            qs_vm = urllib.parse.urlencode({'sid': run_id, 'target': 'monitor:0'})
            code, raw, _ = self.proxy_http('GET', f'/api/session-reports/host-telemetry?{qs_vm}', timeout=2.5, auto_boot=False)
            if code == 200 and raw:
                tel = json.loads(raw.decode('utf-8', errors='replace'))
                if isinstance(tel, dict) and tel.get('matched_exact'):
                    hm = tel.get('host_metrics') or {}
                    htl = tel.get('host_timeline') or []
                    if hm or htl:
                        hm_copy = dict(hm)
                        hm_copy['proxy_stats'] = self.get_proxy_stats(run_id)
                        sink.record_host_metrics(VM_TARGET_ID, hm_copy, session_id=run_id, timeline=htl)
                        sink.set_guest_telemetry_status(run_id, 'matched', 'live_checkpoint')
                        return True
                sink.set_guest_telemetry_status(run_id, 'mismatched', 'guest_sid_not_found')
            else:
                sink.set_guest_telemetry_status(run_id, 'rejected', f'guest_http_{code}')
        except socket.timeout:
            sink.set_guest_telemetry_status(run_id, 'timed_out', 'checkpoint_timeout')
        except Exception as exc:
            sink.set_guest_telemetry_status(run_id, 'unavailable', type(exc).__name__)
        return False

    def _adjust_gaming_stream_refs(self, delta):
        """Ref-counted GAMING_ACTIVE governor lock using self._orchestrator (safe across reconnects)."""
        with self._lock:
            cur = max(0, int(getattr(self, '_gaming_stream_refs', 0)) + int(delta))
            self._gaming_stream_refs = cur
            orch = getattr(self, '_orchestrator', None)
        if orch is not None and callable(getattr(orch, 'set_gaming_active', None)):
            try:
                orch.set_gaming_active(cur > 0)
            except Exception:
                pass

    def close_direct_p2p_session(self, session_id):
        """Close a VM-owned direct P2P session cleanly so farmbot7_nvenc.exe immediately resumes stdout."""
        sid = str(session_id or '').strip()
        if not sid:
            return False
        vm_sid = ''
        with self._lock:
            smap = getattr(self, '_vm_p2p_sids', None)
            if isinstance(smap, dict):
                vm_sid = smap.pop(sid, '')
        if not vm_sid:
            return False
        try:
            body = json.dumps({'session_id': vm_sid}).encode('utf-8')
            self.proxy_http('POST', '/api/p2p/close', body_bytes=body, content_type='application/json', timeout=2.0, auto_boot=False)
            return True
        except Exception:
            return False

    @staticmethod
    def _is_vm_ip_on_host_lan(vm_ip, host_lan_ips):
        """Return True only when vm_ip is a routable non-ICS IPv4 sharing a /24 with a real host LAN adapter."""
        ip = str(vm_ip or '').strip()
        if not ip or ip.count('.') != 3:
            return False
        if ip.startswith((
            '127.', '169.254.', '192.168.137.',
            '172.16.', '172.17.', '172.18.', '172.19.',
            '172.20.', '172.21.', '172.22.', '172.23.',
            '172.24.', '172.25.', '172.26.', '172.27.',
            '172.28.', '172.29.', '172.30.', '172.31.',
        )):
            return False
        vm_prefix = ip.rsplit('.', 1)[0]
        for hip in (host_lan_ips or []):
            h = str(hip or '').strip()
            if h.count('.') == 3 and not h.startswith(('127.', '169.254.', '192.168.137.')) and h.rsplit('.', 1)[0] == vm_prefix:
                return True
        return False

    def detect_direct_udp_route(self):
        """Detect zero-host-bridge VM-to-phone direct UDP paths (External vSwitch or Kernel WinNAT 47998)."""
        now = time.monotonic()
        cached = getattr(self, '_direct_route_cache', None)
        if cached and (now - cached[0]) < 30.0:
            return dict(cached[1])
        info = {'mode': 'default_switch', 'kernel_nat_port': 0, 'kernel_nat_internal_ip': '', 'vm_direct_lan_ips': []}
        # 1. Verify External vSwitch explicitly (never assume arbitrary internal/ICS/NAT IPs are externally reachable)
        try:
            st = self.status()
            vm_ip = str(st.get('ip') or '').strip()
            is_external = False
            if vm_ip and os.name == 'nt':
                ps_sw = (
                    f"$nic = Get-VMNetworkAdapter -VMName '{self.vm_name}' -ErrorAction SilentlyContinue | Select-Object -First 1; "
                    "if ($nic -and $nic.SwitchName) { "
                    "$sw = Get-VMSwitch -Name $nic.SwitchName -ErrorAction SilentlyContinue; "
                    "if ($sw -and [string]$sw.SwitchType -eq 'External') { Write-Output 'EXTERNAL' } }"
                )
                r_sw = subprocess.run(
                    ['powershell', '-NoProfile', '-Command', ps_sw],
                    capture_output=True, text=True, timeout=3.0,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                )
                if r_sw.returncode == 0 and 'EXTERNAL' in (r_sw.stdout or ''):
                    is_external = True
            if not is_external and vm_ip:
                try:
                    import udp_p2p as _u2p
                    host_ips = _u2p._get_local_ipv4s()
                except Exception:
                    host_ips = []
                if self._is_vm_ip_on_host_lan(vm_ip, host_ips) and os.name != 'nt':
                    is_external = True
            if is_external and vm_ip:
                info['mode'] = 'external_vswitch'
                info['vm_direct_lan_ips'] = [vm_ip]
        except Exception:
            pass
        # 2. Check for Windows Kernel WinNAT static UDP mapping (FarmBotDirectNat -> 47998)
        if info['mode'] == 'default_switch' and os.name == 'nt':
            try:
                ps = (
                    "$m = Get-NetNatStaticMapping -NatName 'FarmBotDirectNat' -ErrorAction SilentlyContinue | "
                    "Where-Object { $_.Protocol -eq 'UDP' } | Select-Object -First 1 ExternalPort, InternalPort, InternalIPAddress; "
                    "if ($m) { Write-Output ($m | ConvertTo-Json -Compress) }"
                )
                r = subprocess.run(
                    ['powershell', '-NoProfile', '-Command', ps],
                    capture_output=True, text=True, timeout=3.0,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                )
                txt = (r.stdout or '').strip()
                if r.returncode == 0 and txt.startswith('{'):
                    d = json.loads(txt)
                    ep = int(d.get('ExternalPort') or 0)
                    iip = str(d.get('InternalIPAddress') or '').strip()
                    if ep > 0:
                        info['mode'] = 'kernel_winnat'
                        info['kernel_nat_port'] = ep
                        info['kernel_nat_internal_ip'] = iip
            except Exception:
                pass
        self._direct_route_cache = (now, info)
        return dict(info)

    def create_direct_p2p_offer(self, cfg, p2p_mgr=None):
        """Forward /api/p2p/offer directly to VM's native C++ farmbot7_nvenc.exe UDP engine."""
        st = self.status()
        if not st.get('farmbot_ready') or not st.get('ip'):
            return None
        vm_ip = str(st['ip'])
        route = self.detect_direct_udp_route()
        vm_cfg = dict(cfg or {})
        vm_cfg['target'] = 'monitor:0'
        is_lan_req = bool(vm_cfg.get('prefer_lan') or vm_cfg.get('client_is_lan', False))
        vm_cfg['client_is_lan'] = is_lan_req
        vm_cfg['prefer_lan'] = is_lan_req
        if route['mode'] == 'kernel_winnat' and route['kernel_nat_port'] > 0:
            # Always bind the WinNAT static UDP port (47998) even when HTTP signalling arrived over Cloudflare WAN:
            # if the phone is actually on the same Wi-Fi/hotspot, Android races LAN first (350ms head start)
            # and upgrades straight to 2ms direct LAN UDP; if truly on WAN, STUN public IP punches cleanly!
            vm_cfg['bind_port'] = int(route['kernel_nat_port'])
            if route.get('kernel_nat_internal_ip'):
                vm_cfg['bind_ip'] = str(route['kernel_nat_internal_ip'])
        body = json.dumps(vm_cfg).encode('utf-8')
        code, raw, _ = self.proxy_http('POST', '/api/p2p/offer', body_bytes=body, content_type='application/json', timeout=5.0, auto_boot=False)
        if code != 200 or not raw:
            return None
        try:
            resp = json.loads(raw.decode('utf-8', errors='replace'))
        except ValueError:
            return None
        if not isinstance(resp, dict) or not resp.get('ok'):
            return None
        vm_port = int(resp.get('host_port') or 0)
        vm_sid = str(resp.get('session_id') or '')
        token_hex = str(resp.get('token') or '')
        if vm_port <= 0 or not token_hex:
            return None

        def _track_vm_sid(ext_sid):
            if ext_sid and vm_sid:
                with self._lock:
                    smap = getattr(self, '_vm_p2p_sids', None)
                    if smap is None:
                        smap = {}
                        self._vm_p2p_sids = smap
                    if len(smap) >= 16:
                        smap.pop(next(iter(smap)), None)
                    smap[ext_sid] = vm_sid

        if route['mode'] == 'external_vswitch' and route['vm_direct_lan_ips']:
            resp['host_lan_ips'] = route['vm_direct_lan_ips']
            resp['direct_vm'] = True
            resp['direct_mode'] = 'external_vswitch'
            _track_vm_sid(vm_sid)
            return resp
        if route['mode'] == 'kernel_winnat' and route['kernel_nat_port'] > 0 and vm_port == route['kernel_nat_port']:
            import udp_p2p as _u2p
            resp['host_lan_ips'] = _u2p._get_local_ipv4s()
            resp['host_port'] = route['kernel_nat_port']
            resp['direct_vm'] = True
            resp['direct_mode'] = 'kernel_winnat'
            _track_vm_sid(vm_sid)
            return resp
        # WAN direct STUN / Cloudflare TURN hole-punch straight into VM's native C++ UDP socket!
        if (not is_lan_req) and resp.get('host_public_ip') and int(resp.get('host_public_port') or 0) > 0:
            resp['host_lan_ips'] = []
            resp['direct_vm'] = True
            resp['direct_mode'] = 'wan_turn_direct' if resp.get('turn_relay') else 'wan_stun_direct'
            _track_vm_sid(vm_sid)
            return resp
        # Unconfigured Default Switch on LAN: zero-decode raw UDP datagram forwarder to VM's C++ UDP socket
        if p2p_mgr is not None:
            relay = p2p_mgr.create_raw_vm_relay(vm_ip, vm_port, token_hex)
            relay['direct_vm'] = False
            relay['direct_mode'] = 'default_switch_raw_udp'
            relay['vm_transport_engine'] = resp.get('transport_engine', 'native_cpp_udp')
            _track_vm_sid(relay.get('session_id', ''))
            return relay
        return None
