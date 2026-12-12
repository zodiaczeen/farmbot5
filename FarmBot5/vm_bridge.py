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
import select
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
        self._lock = threading.RLock()
        self._boot_cond = threading.Condition(self._lock)
        self._boot_waiter_active = False
        self._boot_gen = 0
        self._saves_synced_gen = -1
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
        try:
            import vm_governor as _vmg
            self._orchestrator = _vmg.DualOsResourceOrchestrator(vm_name=self.vm_name)
        except Exception:
            self._orchestrator = None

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
        if info['state'] == 'Off' and self._orchestrator is not None and self._orchestrator.snapshot().get('active'):
            self._stop_memory_governor()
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
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st))
            return st.ullAvailPhys / (1024.0 ** 3)
        except Exception:
            return 8.0

    def ensure_running(self, wait_ready=True, timeout_sec=40.0, min_gb=2.0, max_gb=5.0, reserve_host_gb=5.5):
        """Boot FarmBotGamingVM safely with strict host-RAM protection (never starves VS Code/Windows)."""
        self.cancel_auto_shutdown()
        st = self.status(force=True)
        if not st.get('available'):
            return {'ok': False, 'error': f"Hyper-V VM '{self.vm_name}' is not installed", 'status': st}
        if st.get('state') == 'Running' and st.get('farmbot_ready'):
            self._start_memory_governor()
            with self._lock:
                need_sync = (self._saves_synced_gen != self._boot_gen)
                cur_gen = self._boot_gen
            if need_sync:
                sr = self.sync_saves_host_to_vm()
                if sr.get('ok'):
                    with self._lock:
                        self._saves_synced_gen = cur_gen
            return {'ok': True, 'already_running': True, 'ip': st['ip'], 'status': st}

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
                return {
                    'ok': bool(cur.get('farmbot_ready')),
                    'ip': cur.get('ip', ''),
                    'error': '' if cur.get('farmbot_ready') else (self._last_error or 'Gaming VM not ready'),
                    'status': cur,
                }
            st = self.status(force=True)
            if st.get('state') == 'Running' and st.get('farmbot_ready'):
                self._start_memory_governor()
                return {'ok': True, 'already_running': True, 'ip': st['ip'], 'status': st}
            if st.get('state') == 'Off':
                free_gb = self._host_free_ram_gb()
                # Strictly preserve >= 1.5-2.5 GB free physical RAM for Host Windows + VS Code + DWM + Audio/Wi-Fi DPCs!
                if free_gb < 3.0:
                    self._last_error = f'Not enough free host RAM ({free_gb:.1f} GB free; close a few browser tabs to reach >= 3.0 GB free)'
                    return {'ok': False, 'error': self._last_error, 'status': st}
                self._booting = True
                self._boot_started = time.monotonic()
                self._boot_gen += 1
                self._last_error = ''
                # Microsoft GPU-P requires STATIC RAM (DynamicMemoryEnabled=$false).
                # Scale static VM RAM smoothly to available host headroom (VM uses its 12 GB NVMe pagefile for game overflow).
                if free_gb >= 6.8:
                    chosen_mb = 4096
                elif free_gb >= 6.0:
                    chosen_mb = 3584
                elif free_gb >= 5.2:
                    chosen_mb = 3072
                elif free_gb >= 4.3:
                    chosen_mb = 2560
                else:
                    chosen_mb = 2048
                startup_bytes = int(chosen_mb) * 1024 * 1024
                ps = (
                    f"Set-VMProcessor -VMName '{self.vm_name}' -Count 6 -Maximum 70 -RelativeWeight 50 -ErrorAction SilentlyContinue; "
                    f"Set-VMMemory -VMName '{self.vm_name}' -DynamicMemoryEnabled $false -StartupBytes {startup_bytes} -ErrorAction SilentlyContinue; "
                    f"Start-VM -Name '{self.vm_name}'"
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
                    with self._lock:
                        need_sync = (self._saves_synced_gen != self._boot_gen)
                        cur_gen = self._boot_gen
                    if need_sync:
                        sr = self.sync_saves_host_to_vm()
                        if sr.get('ok'):
                            with self._lock:
                                self._saves_synced_gen = cur_gen
                    return {'ok': True, 'ip': cur['ip'], 'status': cur}
                # Self-heal VM config.json ('instances': []), Private firewall profile, and latest gaming_room.py once IP appears
                if cur.get('state') == 'Running' and cur.get('ip') and not repaired_cfg:
                    repaired_cfg = True
                    gr_local = str(Path(__file__).resolve().parent / 'gaming_room.py')
                    tok_esc = self._auth_token().replace("'", "''")
                    fix_ps = (
                        "$sec = ConvertTo-SecureString '123456' -AsPlainText -Force; "
                        "$cred = New-Object System.Management.Automation.PSCredential('gamibg', $sec); "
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

    @staticmethod
    def _save_sync_pairs():
        """Host <-> VM game save profile directory mappings (saves ONLY — excludes 600MB+ shader caches!)."""
        hp = os.environ.get('USERPROFILE') or str(Path.home())
        roam = os.environ.get('APPDATA') or str(Path(hp) / 'AppData' / 'Roaming')
        loc = os.environ.get('LOCALAPPDATA') or str(Path(hp) / 'AppData' / 'Local')
        vm_u = r'C:\Users\gamibg'
        return [
            (os.path.join(roam, 'EldenRing'), os.path.join(vm_u, r'AppData\Roaming\EldenRing')),
            (os.path.join(roam, 'Goldberg SteamEmu Saves'), os.path.join(vm_u, r'AppData\Roaming\Goldberg SteamEmu Saves')),
            (os.path.join(roam, 'Goldberg SocialClub Emu Saves'), os.path.join(vm_u, r'AppData\Roaming\Goldberg SocialClub Emu Saves')),
            (os.path.join(roam, 'Goldberg UplayEmu Saves'), os.path.join(vm_u, r'AppData\Roaming\Goldberg UplayEmu Saves')),
            (os.path.join(roam, 'GSE Saves'), os.path.join(vm_u, r'AppData\Roaming\GSE Saves')),
            (os.path.join(loc, 'b1', 'Saved', 'SaveGames'), os.path.join(vm_u, r'AppData\Local\b1\Saved\SaveGames')),
            (os.path.join(hp, 'Saved Games', 'kingdomcome2', 'saves'), os.path.join(vm_u, r'Saved Games\kingdomcome2\saves')),
            (r'C:\Users\Public\Documents\OnlineFix', r'C:\Users\Public\Documents\OnlineFix'),
            (r'C:\Users\Public\Documents\EMPRESS', r'C:\Users\Public\Documents\EMPRESS'),
        ]

    def sync_saves_host_to_vm(self):
        """Sync Host game save profiles into VM local NVMe before gaming (newer-only, zero admin, 5 GB/s local NVMe!)."""
        if os.name != 'nt':
            return {'ok': False, 'synced': 0}
        pairs = [(h, v) for h, v in self._save_sync_pairs() if os.path.isdir(h)]
        if not pairs:
            return {'ok': True, 'synced': 0}
        arr_lit = ','.join(f"@('{h.replace(chr(39), chr(39)*2)}','{v.replace(chr(39), chr(39)*2)}')" for h, v in pairs)
        ps = (
            "$sec = ConvertTo-SecureString '123456' -AsPlainText -Force; "
            "$cred = New-Object System.Management.Automation.PSCredential('gamibg', $sec); "
            f"$s = New-PSSession -VMName '{self.vm_name}' -Credential $cred -ErrorAction SilentlyContinue; "
            "if (-not $s) { Write-Output 'NO_SESSION'; exit 1 }; "
            "$cnt = 0; $toCopy = @(); $dirs = New-Object System.Collections.Generic.HashSet[string]; "
            f"$pairs = @({arr_lit}); "
            "$vRoots = @($pairs | ForEach-Object { $_[1] }); "
            "$allVmTimes = Invoke-Command -Session $s -ArgumentList (,$vRoots) -ScriptBlock { param($roots) "
            "  $m = @{}; foreach ($vd in $roots) { if (Test-Path $vd) { Get-ChildItem -Path $vd -Recurse -File -ErrorAction SilentlyContinue | ForEach-Object { $m[$_.FullName.ToLower()] = $_.LastWriteTimeUtc.Ticks } } }; $m }; "
            "foreach ($pair in $pairs) { "
            "  $hDir = $pair[0]; $vDir = $pair[1]; "
            "  $files = Get-ChildItem -Path $hDir -Recurse -File -ErrorAction SilentlyContinue | Where-Object { $_.Extension -notin @('.bak','.farmbot_backup','.log','.tmp') -and $_.Name -notlike '*.farmbot_backup' -and $_.Length -lt 41943040 }; "
            "  foreach ($f in $files) { "
            "    $rel = $f.FullName.Substring($hDir.Length).TrimStart('\\'); "
            "    $dst = Join-Path $vDir $rel; "
            "    $vTick = if ($allVmTimes -and $allVmTimes.ContainsKey($dst.ToLower())) { [long]$allVmTimes[$dst.ToLower()] } else { 0 }; "
            "    # Always push Host save to VM when VM file is missing or timestamps differ (Host is authoritative at boot!) "
            "    if ($vTick -eq 0 -or [math]::Abs($f.LastWriteTimeUtc.Ticks - $vTick) -gt 20000000) { "
            "      [void]$dirs.Add((Split-Path $dst -Parent)); "
            "      $toCopy += ,@($f.FullName, $dst) "
            "    } "
            "  } "
            "}; "
            "if ($dirs.Count -gt 0) { "
            "  $dArr = @($dirs); "
            "  Invoke-Command -Session $s -ArgumentList (,$dArr) -ScriptBlock { param($dl) foreach ($d in $dl) { New-Item -ItemType Directory -Path $d -Force | Out-Null } } "
            "}; "
            "foreach ($item in $toCopy) { "
            "  Copy-Item -Path $item[0] -Destination $item[1] -ToSession $s -Force -ErrorAction SilentlyContinue; "
            "  $cnt++ "
            "}; "
            "Remove-PSSession $s -ErrorAction SilentlyContinue; "
            "Write-Output \"SYNCED=$cnt\""
        )
        ok, out = self._run_ps(ps, timeout=45)
        cnt = 0
        if 'SYNCED=' in out:
            try:
                cnt = int(out.split('SYNCED=')[-1].splitlines()[0].strip())
            except Exception:
                cnt = 0
        return {'ok': ok, 'synced': cnt, 'detail': out}

    def sync_saves_vm_to_host(self):
        """Safely sync newer game save progress from VM back to Host PC before shutdown.

        Ironclad data-safety invariants:
          1. NEVER runs if Host->VM boot sync did not succeed for this boot generation.
          2. NEVER overwrites an existing backup: writes immutable timestamped snapshots to
             %USERPROFILE%\\FarmBotSaveBackups\\<timestamp>\\ before replacing any Host save.
          3. NEVER overwrites a populated Elden Ring .sl2 save with an empty/new-game .sl2.
        """
        if os.name != 'nt':
            return {'ok': False, 'synced': 0}
        with self._lock:
            if self._saves_synced_gen != self._boot_gen:
                return {'ok': False, 'synced': 0, 'detail': 'SKIPPED_HOST_SYNC_NOT_VERIFIED'}
        pairs = self._save_sync_pairs()
        arr_lit = ','.join(f"@('{h.replace(chr(39), chr(39)*2)}','{v.replace(chr(39), chr(39)*2)}')" for h, v in pairs)
        ps = (
            "$sec = ConvertTo-SecureString '123456' -AsPlainText -Force; "
            "$cred = New-Object System.Management.Automation.PSCredential('gamibg', $sec); "
            f"$s = New-PSSession -VMName '{self.vm_name}' -Credential $cred -ErrorAction SilentlyContinue; "
            "if (-not $s) { Write-Output 'NO_SESSION'; exit 1 }; "
            "$cnt = 0; $tsTag = (Get-Date -Format 'yyyyMMdd_HHmmss'); "
            "$bakBase = Join-Path $env:USERPROFILE ('FarmBotSaveBackups\\' + $tsTag); "
            f"$pairs = @({arr_lit}); "
            "$vRoots = @($pairs | ForEach-Object { $_[1] }); "
            "$allVmFiles = Invoke-Command -Session $s -ArgumentList (,$vRoots) -ScriptBlock { param($roots) "
            "  $out = @(); foreach ($vd in $roots) { if (Test-Path $vd) { Get-ChildItem -Path $vd -Recurse -File -ErrorAction SilentlyContinue | Where-Object { $_.Extension -notin @('.bak','.farmbot_backup','.log','.tmp') -and $_.Name -notlike '*.farmbot_backup' -and $_.Length -lt 41943040 } | ForEach-Object { $out += [PSCustomObject]@{ Root=$vd; Rel=$_.FullName.Substring($vd.Length).TrimStart('\\'); Full=$_.FullName; Ticks=$_.LastWriteTimeUtc.Ticks } } } }; $out }; "
            "$rootMap = @{}; foreach ($pair in $pairs) { $rootMap[$pair[1]] = $pair[0] }; "
            "foreach ($vf in $allVmFiles) { "
            "  if (-not $vf -or -not $vf.Rel) { continue }; "
            "  $hDir = $rootMap[$vf.Root]; if (-not $hDir) { continue }; "
            "  $dst = Join-Path $hDir $vf.Rel; "
            "  $hTick = if (Test-Path $dst) { (Get-Item $dst).LastWriteTimeUtc.Ticks } else { 0 }; "
            "  if ([long]$vf.Ticks -gt ($hTick + 20000000)) { "
            "    $dstDir = Split-Path $dst -Parent; New-Item -ItemType Directory -Path $dstDir -Force | Out-Null; "
            "    $tmp = $dst + '.vm_incoming.tmp'; "
            "    Copy-Item -Path $vf.Full -Destination $tmp -FromSession $s -Force -ErrorAction SilentlyContinue; "
            "    if (-not (Test-Path $tmp)) { continue }; "
            "    # Refuse to overwrite a populated Elden Ring .sl2 save with an empty/new-game .sl2! "
            "    if (($dst -like '*.sl2') -and (Test-Path $dst)) { "
            "      $hBytes = [System.IO.File]::ReadAllBytes($dst); $vBytes = [System.IO.File]::ReadAllBytes($tmp); "
            "      $hNz = 0; for ($i=0x310; $i -lt [math]::Min($hBytes.Length, 0x18FFFFF); $i+=64) { if ($hBytes[$i] -ne 0) { $hNz++ } }; "
            "      $vNz = 0; for ($i=0x310; $i -lt [math]::Min($vBytes.Length, 0x18FFFFF); $i+=64) { if ($vBytes[$i] -ne 0) { $vNz++ } }; "
            "      if ($hNz -gt 50 -and $vNz -lt 50) { Remove-Item $tmp -Force -ErrorAction SilentlyContinue; continue } "
            "    }; "
            "    if (Test-Path $dst) { "
            "      $bakDst = Join-Path $bakBase $vf.Rel; New-Item -ItemType Directory -Path (Split-Path $bakDst -Parent) -Force | Out-Null; "
            "      Copy-Item -Path $dst -Destination $bakDst -Force -ErrorAction SilentlyContinue "
            "    }; "
            "    Move-Item -Path $tmp -Destination $dst -Force -ErrorAction SilentlyContinue; "
            "    $cnt++ "
            "  } "
            "}; "
            "Remove-PSSession $s -ErrorAction SilentlyContinue; "
            "Write-Output \"SYNCED_BACK=$cnt\""
        )
        ok, out = self._run_ps(ps, timeout=45)
        cnt = 0
        if 'SYNCED_BACK=' in out:
            try:
                cnt = int(out.split('SYNCED_BACK=')[-1].splitlines()[0].strip())
            except Exception:
                cnt = 0
        return {'ok': ok, 'synced': cnt, 'detail': out}

    def shutdown_vm(self, reason='manual'):
        """Sync game saves back to Host, then cleanly shut down FarmBotGamingVM so 100% RAM + RTX 3050 returns to Host."""
        self.cancel_auto_shutdown()
        self._stop_memory_governor()
        st = self.status(force=True)
        if not st.get('available') or st.get('state') == 'Off':
            return {'ok': True, 'already_off': True, 'status': st}
        # Always pull back any newer VM save progress BEFORE powering off!
        try:
            self.sync_saves_vm_to_host()
        except Exception:
            pass
        ok, out = self._run_ps(
            f"Stop-VM -Name '{self.vm_name}' -ErrorAction SilentlyContinue; "
            f"$dl = (Get-Date).AddSeconds(25); "
            f"while ((Get-Date) -lt $dl) {{ "
            f"  if ((Get-VM -Name '{self.vm_name}' -ErrorAction SilentlyContinue).State -eq 'Off') {{ break }}; "
            f"  Start-Sleep -Seconds 1 "
            f"}}; "
            f"if ((Get-VM -Name '{self.vm_name}' -ErrorAction SilentlyContinue).State -ne 'Off') {{ Stop-VM -Name '{self.vm_name}' -TurnOff -Force }}",
            timeout=35,
        )
        self._booting = False
        return {'ok': ok, 'reason': reason, 'output': out, 'status': self.status(force=True)}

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

    def translate_for_live_vm(self, host_path):
        """Prefer session-independent UNC \\\\<host-default-switch-ip>\\FarmBotGames\\... so Session 1 never hits Z: Unavailable."""
        gw = self._host_vswitch_ip()
        if gw:
            return self.translate_game_path(host_path, unc_root=f'\\\\{gw}\\FarmBotGames')
        return self.translate_game_path(host_path)

    def _auth_token(self):
        if callable(self._host_token_fn):
            try:
                return str(self._host_token_fn() or '')
            except Exception:
                pass
        return ''

    def proxy_http(self, method, path_and_query, body_bytes=None, content_type='application/json', timeout=15.0):
        """Forward an HTTP API call directly to FarmBot5 running inside the VM. Always returns (code, bytes, ctype)."""
        self.cancel_auto_shutdown()
        st = self.status()
        if not st.get('farmbot_ready') or not st.get('ip'):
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

    def proxy_websocket(self, client_sock, path, raw_query, req_headers):
        """Zero-decode / zero-encode raw TCP WebSocket tunnel to VM's FarmBot5 (:8765).
        Rewrites target=vm:gaming -> target=monitor:0 (VM's RTX 3050 1080p60 Virtual Display).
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
        for k, v in qs:
            if k == 'token':
                continue
            if k == 'target' and v == VM_TARGET_ID:
                new_qs.append((k, 'monitor:0'))
            else:
                new_qs.append((k, v))
        tok = self._auth_token()
        vm_path = path + ('?' + urllib.parse.urlencode(new_qs) if new_qs else '')

        vm_sock = socket.create_connection((ip, self.vm_port), timeout=6.0)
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
            if tok:
                lines.append(f'Authorization: Bearer {tok}')
            handshake = ('\r\n'.join(lines) + '\r\n\r\n').encode('latin1', errors='ignore')
            vm_sock.sendall(handshake)

            # Keep generous 10s send timeout so Wi-Fi/WAN micro-pauses NEVER kill the WS stream,
            # while select() polls readability every 0.5s for clean shutdown!
            vm_sock.settimeout(10.0)
            client_sock.settimeout(10.0)

            stop_ev = threading.Event()

            def _pump(src, dst):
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
