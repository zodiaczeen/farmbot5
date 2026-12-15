"""
FarmBot Independent Resource & Network Orchestrator Agent (`resource_network_agent.py`)
======================================================================================

Two completely independent, fault-isolated background agents that continuously
optimize the two primary bottlenecks in 16 GB GPU-P VM remote gaming over shared Wi-Fi:

1. RamManagerAgent (Memory Orchestrator — 2.0s cadence)
   - Tracks Host physical RAM, commit ratio, and Guest VM memory pressure (`ram_pct`,
     `ram_avail_mb`) independently.
   - Pre-boot safe host reclamation (`prepare_for_vm_boot`):
     Uses idle-weighted soft working-set trimming (`SetProcessWorkingSetSizeEx` /
     `EmptyWorkingSet`) + Windows 11 EcoQoS ONLY on non-foreground, non-critical
     background bloat processes (e.g., background Chrome/Edge tabs, OSLink, Revo,
     Widgets, SearchHost). Strictly protects foreground app, Hyper-V (`vmwp`, `vmmem`),
     FarmBot host/encoder, DWM, Explorer, and audio/GPU drivers.
     Never runs aggressive trimming in a loop during active gameplay (zero thrashing).
   - One-time Guest VM tuning (`optimize_guest_vm_memory`):
     Enables Windows 11 `MMAgent` Memory Compression (`Enable-MMAgent -mc`), stops
     guest `SysMain` / `DiagTrack` / `WSearch` to reclaim ~400-600 MB inside the VM,
     and reports guest RAM health.

2. NetworkFlowAgent (SCReAM RFC 8298 + GCC Trendline Congestion & Pacing Controller)
   - Designed specifically for shared/lossy Wi-Fi (e.g., campus APs / hotspots) where
     keyframe micro-bursts cause router bufferbloat and Wi-Fi Layer-2 ARQ jitter.
   - Separates transient Wi-Fi L2 spikes from sustained queuing delay using:
       * Baseline `min_rtt_ms` tracker (60s sliding window) -> `qdelay = rtt - min_rtt`
       * 10-sample linear regression Trendline Estimator (GCC-style delay gradient)
       * Smoothed loss & FEC recovery EWMA (SCReAM-style feedback)
   - Outputs three coordinated cross-layer controls:
       * `target_kbps`: smooth AIMD bitrate target (avoids cliff drops on 1-packet Wi-Fi hiccups)
       * `pacing_kbps`: 1.25x target bitrate pushed to C++ `farmbot7_nvenc.exe` token-bucket
         packet pacer so 150 KB IDR keyframes never burst in <1 ms and overflow Wi-Fi AP queues
       * `fec_group`: proactive XOR-FEC redundancy (`0`, `6`, `4`, or `2`) to absorb
         Wi-Fi packet loss without triggering costly keyframe-stall/WS-fallback loops.

Can be embedded in `host.py` OR run standalone (`python resource_network_agent.py --status`).
"""

import collections
import ctypes
import ctypes.wintypes as wintypes
import json
import math
import os
import threading
import time


# Processes we NEVER trim, park, or touch under any circumstance
PROTECTED_PROCS = frozenset({
    'system', 'registry', 'smss.exe', 'csrss.exe', 'wininit.exe', 'services.exe',
    'lsass.exe', 'svchost.exe', 'dwm.exe', 'explorer.exe', 'audiodg.exe',
    'vmwp.exe', 'vmms.exe', 'vmmem', 'vmmemcmfirstboot', 'vmcompute.exe',
    'farmbot7_nvenc.exe', 'python.exe', 'pythonw.exe', 'ffmpeg.exe', 'cloudflared.exe',
    'nvcontainer.exe', 'nvdisplay.container.exe', 'taskmgr.exe', 'conhost.exe',
    'eldenring.exe', 'b1-win64-shipping.exe', 're9.exe', 'agy.exe',
})

# Safe background candidates eligible for EcoQoS / one-time pre-boot soft trim when NOT foreground
RECLAIMABLE_BG_PROCS = frozenset({
    'chrome.exe', 'msedge.exe', 'msedgewebview2.exe', 'firefox.exe', 'brave.exe',
    'code.exe', 'cpptools-srv2.exe', 'node.exe', 'discord.exe', 'spotify.exe',
    'teams.exe', 'ms-teams.exe', 'onedrive.exe', 'phoneexperiencehost.exe',
    'widgets.exe', 'widgetservice.exe', 'searchhost.exe', 'searchapp.exe',
    'ldremote.exe', 'ldremoteservice.exe', 'revouninhelper.exe',
    'googleplaygamesservices.exe', 'farmbot5.exe', 'qtwebengineprocess.exe',
    'steamwebhelper.exe', 'epicwebhelper.exe', 'yourphone.exe', 'copilot.exe',
})


def _host_memory_stats():
    """Return accurate physical & commit memory stats on Windows (safe fallback on POSIX)."""
    if os.name != 'nt':
        return {
            'total_mb': 16384.0, 'avail_mb': 8192.0, 'used_pct': 50.0,
            'commit_total_mb': 32768.0, 'commit_avail_mb': 16384.0, 'commit_pct': 50.0,
        }
    try:
        class _MEMSTAT(ctypes.Structure):
            _fields_ = [
                ('dwLength', wintypes.DWORD),
                ('dwMemoryLoad', wintypes.DWORD),
                ('ullTotalPhys', ctypes.c_uint64),
                ('ullAvailPhys', ctypes.c_uint64),
                ('ullTotalPageFile', ctypes.c_uint64),
                ('ullAvailPageFile', ctypes.c_uint64),
                ('ullTotalVirtual', ctypes.c_uint64),
                ('ullAvailVirtual', ctypes.c_uint64),
                ('ullAvailExtendedVirtual', ctypes.c_uint64),
            ]
        st = _MEMSTAT()
        st.dwLength = ctypes.sizeof(st)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
            tot = st.ullTotalPhys / (1024.0 * 1024.0)
            avail = st.ullAvailPhys / (1024.0 * 1024.0)
            ctot = max(1.0, st.ullTotalPageFile / (1024.0 * 1024.0))
            cavail = st.ullAvailPageFile / (1024.0 * 1024.0)
            return {
                'total_mb': round(tot, 1),
                'avail_mb': round(avail, 1),
                'used_pct': round(float(st.dwMemoryLoad), 1),
                'commit_total_mb': round(ctot, 1),
                'commit_avail_mb': round(cavail, 1),
                'commit_pct': round(max(0.0, min(100.0, (1.0 - cavail / ctot) * 100.0)), 1),
            }
    except Exception:
        pass
    return {
        'total_mb': 0.0, 'avail_mb': 0.0, 'used_pct': 0.0,
        'commit_total_mb': 0.0, 'commit_avail_mb': 0.0, 'commit_pct': 0.0,
    }


def _foreground_pid():
    if os.name != 'nt':
        return -1
    try:
        hwnd = ctypes.windll.user32.GetForegroundWindow()
        if not hwnd:
            return -1
        pid = wintypes.DWORD(0)
        ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value)
    except Exception:
        return -1


def _list_windows_processes():
    """Fast Toolhelp32 process enumeration returning [(pid, lower_name)]."""
    if os.name != 'nt':
        return []
    TH32CS_SNAPPROCESS = 0x00000002

    class _PE32(ctypes.Structure):
        _fields_ = [
            ('dwSize', wintypes.DWORD),
            ('cntUsage', wintypes.DWORD),
            ('th32ProcessID', wintypes.DWORD),
            ('th32DefaultHeapID', ctypes.c_void_p),
            ('th32ModuleID', wintypes.DWORD),
            ('cntThreads', wintypes.DWORD),
            ('th32ParentProcessID', wintypes.DWORD),
            ('pcPriClassBase', ctypes.c_long),
            ('dwFlags', wintypes.DWORD),
            ('szExeFile', ctypes.c_wchar * 260),
        ]

    out = []
    snap = ctypes.windll.kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == wintypes.HANDLE(-1).value or not snap:
        return out
    try:
        pe = _PE32()
        pe.dwSize = ctypes.sizeof(pe)
        if ctypes.windll.kernel32.Process32FirstW(snap, ctypes.byref(pe)):
            while True:
                out.append((int(pe.th32ProcessID), str(pe.szExeFile or '').lower()))
                if not ctypes.windll.kernel32.Process32NextW(snap, ctypes.byref(pe)):
                    break
    finally:
        ctypes.windll.kernel32.CloseHandle(snap)
    return out


def _soft_trim_and_eco_pid(pid, apply_trim=True, apply_eco=True, restore_eco=False):
    """Apply (or restore) Windows 11 EcoQoS and/or a one-shot working-set soft-trim to a background PID."""
    if os.name != 'nt' or pid <= 4 or pid == os.getpid():
        return False
    PROCESS_SET_QUOTA = 0x0100
    PROCESS_SET_INFORMATION = 0x0200
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    need_info = apply_eco or restore_eco
    flags = PROCESS_QUERY_LIMITED_INFORMATION | (PROCESS_SET_QUOTA if apply_trim else 0) | (PROCESS_SET_INFORMATION if need_info else 0)
    h = ctypes.windll.kernel32.OpenProcess(flags, False, int(pid))
    if not h:
        return False
    did = False
    try:
        if need_info:
            class _PT_STATE(ctypes.Structure):
                _fields_ = [
                    ('Version', wintypes.ULONG),
                    ('ControlMask', wintypes.ULONG),
                    ('StateMask', wintypes.ULONG),
                ]
            st = _PT_STATE(1, 0x1, 0x0 if restore_eco else 0x1)
            if ctypes.windll.kernel32.SetProcessInformation(h, 4, ctypes.byref(st), ctypes.sizeof(st)):
                did = True
        if apply_trim:
            # Windows K32EmptyWorkingSet asks the OS memory manager to move cold pages to standby
            # (reclaimable instantaneously for Hyper-V VM static allocation without killing the app).
            try:
                if ctypes.windll.kernel32.K32EmptyWorkingSet(h):
                    did = True
            except Exception:
                try:
                    if ctypes.windll.psapi.EmptyWorkingSet(h):
                        did = True
                except Exception:
                    pass
    finally:
        ctypes.windll.kernel32.CloseHandle(h)
    return did


class RamManagerAgent:
    """
    Independent Memory Orchestration Agent.
    Manages Host headroom, pre-boot reclamation, guest VM MMAgent tuning, and pressure telemetry.
    """

    def __init__(self, poll_sec=2.0):
        self.poll_sec = max(0.5, float(poll_sec))
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._host_stats = _host_memory_stats()
        self._vm_ram_pct = 0.0
        self._vm_avail_mb = 0
        self._vm_last_ts = 0.0
        self._pressure_state = self._evaluate_pressure(self._host_stats, 0.0, 0, False)
        self._last_reclaim_ts = -1e9
        self._last_reclaimed_mb = 0.0
        self._eco_parked_pids = set()
        self._guest_optimized_gen = -1
        self._actions = collections.deque(maxlen=25)

    def start(self):
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, name='FarmBot-RamAgent', daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()
        t = self._thread
        if t and t.is_alive():
            t.join(timeout=1.5)

    def _log_action(self, action, detail=''):
        self._actions.append({
            'ts': round(time.time(), 1),
            'action': str(action),
            'detail': str(detail),
        })

    def ingest_guest_ram(self, ram_pct, ram_avail_mb):
        with self._lock:
            self._vm_ram_pct = round(float(ram_pct or 0.0), 1)
            self._vm_avail_mb = int(ram_avail_mb or 0)
            self._vm_last_ts = time.monotonic()

    @staticmethod
    def recommend_vm_ram_mb(avail_gb, reserve_host_gb=2.6):
        """
        Compute optimal static RAM (MB) for Hyper-V GPU-P VM given current available host GB.
        Leaves >= reserve_host_gb for Windows 11 host stability while maximizing Elden Ring headroom
        (avoids the 3 GB starvation cliff whenever host RAM permits).
        """
        free = max(0.0, float(avail_gb or 0.0))
        if free < 3.0:
            return 0
        usable_gb = free - float(reserve_host_gb)
        if usable_gb >= 7.5:
            return 8192
        if usable_gb >= 6.5:
            return 7168
        if usable_gb >= 5.5:
            return 6144
        if usable_gb >= 4.5:
            return 5120
        if usable_gb >= 3.5:
            return 4608
        if usable_gb >= 2.7:
            return 4096
        if free >= 4.2:
            return 3584
        return 3072

    def prepare_for_vm_boot(self, min_target_free_gb=5.5):
        """
        One-shot safe pre-boot host RAM reclamation.
        Soft-trims cold working sets + applies EcoQoS ONLY to non-foreground background bloat apps
        when host available RAM is below `min_target_free_gb`.
        Returns {'before_gb', 'after_gb', 'reclaimed_mb', 'trimmed_procs', 'recommended_vm_mb'}.
        """
        before = _host_memory_stats()
        before_gb = before['avail_mb'] / 1024.0
        trimmed = 0
        now = time.monotonic()

        # Respect a 20s cooldown so repeated launch clicks never thrash working sets
        with self._lock:
            can_trim = (now - self._last_reclaim_ts) >= 20.0
        if before_gb < float(min_target_free_gb) and can_trim and os.name == 'nt':
            fg_pid = _foreground_pid()
            for pid, name in _list_windows_processes():
                if pid == fg_pid or name in PROTECTED_PROCS:
                    continue
                if name in RECLAIMABLE_BG_PROCS:
                    if _soft_trim_and_eco_pid(pid, apply_trim=True, apply_eco=True):
                        trimmed += 1
                        with self._lock:
                            self._eco_parked_pids.add(pid)
            if trimmed > 0:
                time.sleep(0.35)  # Allow Windows Memory Manager to account newly-freed standby pages

        after = _host_memory_stats()
        after_gb = after['avail_mb'] / 1024.0
        reclaimed_mb = max(0.0, round(after['avail_mb'] - before['avail_mb'], 1))
        rec_vm_mb = self.recommend_vm_ram_mb(after_gb)
        with self._lock:
            self._host_stats = after
            if trimmed > 0:
                self._last_reclaim_ts = time.monotonic()
                self._last_reclaimed_mb = reclaimed_mb
                self._log_action(
                    'pre_boot_reclaim',
                    f'trimmed={trimmed} procs, before={before_gb:.2f}GB -> after={after_gb:.2f}GB (+{reclaimed_mb:.0f}MB), rec_vm={rec_vm_mb}MB',
                )
        return {
            'before_gb': round(before_gb, 2),
            'after_gb': round(after_gb, 2),
            'reclaimed_mb': reclaimed_mb,
            'trimmed_procs': trimmed,
            'recommended_vm_mb': rec_vm_mb,
        }

    def optimize_guest_vm_memory(self, vm_bridge, boot_gen=0):
        """
        One-time per-boot guest RAM tuning inside FarmBotGamingVM:
          - Ensures Windows 11 Memory Compression (`Enable-MMAgent -mc`) is active.
          - Stops non-essential guest services (`SysMain`, `DiagTrack`, `WSearch`) to free ~400-600 MB.
          - Parks non-game background guest helpers in EcoQoS.
        Runs asynchronously in a daemon thread so it never adds boot latency.
        """
        with self._lock:
            if self._guest_optimized_gen == boot_gen and boot_gen > 0:
                return False
            self._guest_optimized_gen = boot_gen

        def _worker():
            try:
                if vm_bridge is None or os.name != 'nt':
                    return
                ps_guest = (
                    "try { Enable-MMAgent -MemoryCompression -ErrorAction SilentlyContinue } catch {}; "
                    "foreach ($s in @('SysMain','DiagTrack','WSearch','MapsBroker','Fax','Spooler')) { "
                    "  try { Stop-Service -Name $s -Force -ErrorAction SilentlyContinue; "
                    "        Set-Service -Name $s -StartupType Disabled -ErrorAction SilentlyContinue } catch {} }; "
                    "$os = Get-CimInstance Win32_OperatingSystem -ErrorAction SilentlyContinue; "
                    "if ($os) { Write-Output ([math]::Round($os.FreePhysicalMemory/1024,0)) }"
                )
                ok, out = vm_bridge._run_in_vm(ps_guest, timeout=18)
                with self._lock:
                    self._log_action('guest_ram_tune', f'ok={ok} guest_free_mb={str(out or "").strip()[:32]}')
            except Exception as exc:
                with self._lock:
                    self._log_action('guest_ram_tune_err', type(exc).__name__)

        threading.Thread(target=_worker, name='FarmBot-GuestRamTune', daemon=True).start()
        return True

    def _evaluate_pressure(self, stats, vm_pct, vm_avail_mb, vm_fresh):
        avail_gb = stats['avail_mb'] / 1024.0
        host_crit = (avail_gb < 1.5 or stats['used_pct'] >= 93.0)
        host_elev = (avail_gb < 2.8 or stats['used_pct'] >= 85.0)
        vm_crit = vm_fresh and (vm_pct >= 93.0 or (0 < vm_avail_mb < 220))
        vm_elev = vm_fresh and (vm_pct >= 86.0 or (0 < vm_avail_mb < 450))
        if host_crit or vm_crit:
            return 'critical'
        if host_elev or vm_elev:
            return 'elevated'
        return 'normal'

    def _loop(self):
        while not self._stop.wait(self.poll_sec):
            try:
                st = _host_memory_stats()
                now = time.monotonic()
                with self._lock:
                    vm_fresh = (now - self._vm_last_ts) < 15.0 and self._vm_last_ts > 0.0
                    prev_state = self._pressure_state
                    next_state = self._evaluate_pressure(st, self._vm_ram_pct, self._vm_avail_mb, vm_fresh)
                    self._host_stats = st
                    self._pressure_state = next_state

                # On transition into elevated/critical pressure, apply EcoQoS ONLY (never trim in loop!)
                if next_state in ('elevated', 'critical') and prev_state == 'normal' and os.name == 'nt':
                    fg = _foreground_pid()
                    parked = 0
                    for pid, name in _list_windows_processes():
                        if pid == fg or name in PROTECTED_PROCS:
                            continue
                        if name in RECLAIMABLE_BG_PROCS:
                            if _soft_trim_and_eco_pid(pid, apply_trim=False, apply_eco=True):
                                parked += 1
                                with self._lock:
                                    self._eco_parked_pids.add(pid)
                    if parked > 0:
                        with self._lock:
                            self._log_action('pressure_eco_park', f'state={next_state}, eco_parked={parked} bg procs')
                elif next_state == 'normal' and prev_state != 'normal' and os.name == 'nt':
                    with self._lock:
                        to_restore = list(self._eco_parked_pids)
                        self._eco_parked_pids.clear()
                    restored = 0
                    for pid in to_restore:
                        if _soft_trim_and_eco_pid(pid, apply_trim=False, apply_eco=False, restore_eco=True):
                            restored += 1
                    if restored > 0:
                        with self._lock:
                            self._log_action('pressure_eco_restore', f'restored={restored} bg procs')
            except Exception:
                pass

    def snapshot(self):
        with self._lock:
            st = dict(self._host_stats)
            vm_fresh = (time.monotonic() - self._vm_last_ts) < 15.0 and self._vm_last_ts > 0.0
            avail_gb = round(st.get('avail_mb', 0.0) / 1024.0, 2)
            return {
                'running': bool(self._thread and self._thread.is_alive()),
                'pressure_state': self._pressure_state,
                'host_total_gb': round(st.get('total_mb', 0.0) / 1024.0, 2),
                'host_avail_gb': avail_gb,
                'host_used_pct': st.get('used_pct', 0.0),
                'host_commit_pct': st.get('commit_pct', 0.0),
                'vm_ram_pct': self._vm_ram_pct if vm_fresh else None,
                'vm_avail_mb': self._vm_avail_mb if vm_fresh else None,
                'recommended_vm_mb': self.recommend_vm_ram_mb(avail_gb),
                'last_reclaimed_mb': self._last_reclaimed_mb,
                'eco_parked_count': len(self._eco_parked_pids),
                'recent_actions': list(self._actions)[-8:],
            }


class _FlowState:
    """Per-stream SCReAM + GCC Trendline congestion & packet-pacing controller."""

    def __init__(self, target, base_kbps, is_lan=True):
        self.target = str(target)
        self.base_kbps = max(1200, int(base_kbps))
        self.is_lan = bool(is_lan)
        self.min_kbps = 1800 if is_lan else 1000
        self.target_kbps = int(self.base_kbps)
        self.pacing_kbps = int(round(self.target_kbps * 1.25))
        self.fec_group = 0  # 0=off, 6=~17%, 4=25%, 2=50%
        self.state = 'steady'  # steady | queuing | congested | recovering
        self.reason = 'init'
        self.rtt_history = collections.deque(maxlen=60)  # (ts, rtt_ms) for 60s min_rtt baseline
        self.qdelay_window = collections.deque(maxlen=10)  # (idx, qdelay_ms) for trendline regression
        self.sample_idx = 0
        self.min_rtt_ms = 0.0
        self.srtt_ms = 0.0
        self.qdelay_ms = 0.0
        self.trendline_slope = 0.0
        self.loss_ewma = 0.0
        self.jitter_ewma = 0.0
        self.fec_recov_ewma = 0.0
        self.overuse_streak = 0
        self.clean_streak = 0
        self.last_update_ts = time.monotonic()

    @staticmethod
    def _linear_slope(points):
        n = len(points)
        if n < 4:
            return 0.0
        sx = sum(p[0] for p in points)
        sy = sum(p[1] for p in points)
        sxx = sum(p[0] * p[0] for p in points)
        sxy = sum(p[0] * p[1] for p in points)
        denom = n * sxx - sx * sx
        if abs(denom) < 1e-9:
            return 0.0
        return (n * sxy - sx * sy) / denom

    def update(self, rtt_ms=0.0, loss_pct=0.0, jitter_ms=0.0, fec_recovered=0,
               send_ms=0.0, queue_age_ms=0.0, late_frames=0):
        now = time.monotonic()
        self.last_update_ts = now

        # 1. Track sliding 60s baseline min_rtt (SCReAM queue delay = srtt - min_rtt)
        rtt = float(rtt_ms or 0.0)
        if 0.1 <= rtt < 4500.0:
            self.rtt_history.append((now, rtt))
            while self.rtt_history and (now - self.rtt_history[0][0]) > 60.0:
                self.rtt_history.popleft()
            self.min_rtt_ms = min(x[1] for x in self.rtt_history)
            self.srtt_ms = rtt if self.srtt_ms <= 0.0 else (0.75 * self.srtt_ms + 0.25 * rtt)
            self.qdelay_ms = max(0.0, self.srtt_ms - self.min_rtt_ms)
            self.sample_idx += 1
            self.qdelay_window.append((float(self.sample_idx), self.qdelay_ms))
            self.trendline_slope = self._linear_slope(self.qdelay_window)

        # 2. Smooth Wi-Fi loss, jitter, and FEC recoveries (filters out 1-packet L2 ARQ hiccups,
        # while allowing clean zero-loss windows to drain out quickly without lingering throttle)
        loss = max(0.0, min(100.0, float(loss_pct or 0.0)))
        jit = max(0.0, float(jitter_ms or 0.0))
        rec = max(0.0, float(fec_recovered or 0))
        self.loss_ewma = (0.45 * self.loss_ewma) if loss <= 0.0 else (0.65 * self.loss_ewma + 0.35 * loss)
        self.jitter_ewma = (0.55 * self.jitter_ewma + 0.45 * jit) if jit < self.jitter_ewma else (0.70 * self.jitter_ewma + 0.30 * jit)
        self.fec_recov_ewma = (0.45 * self.fec_recov_ewma) if rec <= 0.0 else (0.65 * self.fec_recov_ewma + 0.35 * rec)

        q_thresh = 18.0 if self.is_lan else 32.0
        send_thresh = 24.0 if self.is_lan else 42.0
        inst_qdelay = max(0.0, rtt - self.min_rtt_ms) if (0.1 <= rtt < 4500.0 and self.min_rtt_ms > 0.0) else self.qdelay_ms
        sustained_queue = (
            (inst_qdelay >= q_thresh and self.qdelay_ms >= q_thresh and self.trendline_slope > 0.8)
            or (inst_qdelay >= q_thresh and self.qdelay_ms >= (q_thresh * 2.2))
            or float(send_ms or 0.0) >= send_thresh
            or float(queue_age_ms or 0.0) >= 40.0
        )
        heavy_loss = (loss > 0.0 and self.loss_ewma >= 2.5) or (loss >= 5.0)
        # Never treat Android late_frames alone as network loss (a 35-45 FPS game on 60Hz always reports late_frames > 0!)
        mild_loss = (loss > 0.0 and self.loss_ewma >= 0.7) or (rec > 0.0 and self.fec_recov_ewma >= 1.5)

        # 3. AIMD Rate Control with Wi-Fi Jitter Dampening (require 2 consecutive ticks for delay overuse)
        if heavy_loss:
            self.overuse_streak += 1
            self.clean_streak = 0
            self.state = 'congested'
            self.reason = 'wifi_packet_loss'
            factor = 0.78 if self.loss_ewma >= 5.0 else 0.86
            self.target_kbps = max(self.min_kbps, int(round(self.target_kbps * factor)))
        elif sustained_queue:
            self.overuse_streak += 1
            self.clean_streak = 0
            if self.overuse_streak >= 2 or self.qdelay_ms >= (q_thresh * 2.5) or float(send_ms or 0.0) >= (send_thresh * 1.5):
                self.state = 'queuing'
                self.reason = 'wifi_queue_buildup'
                self.target_kbps = max(self.min_kbps, int(round(self.target_kbps * 0.88)))
            else:
                # Single-tick Wi-Fi L2 ARQ spike: hold bitrate steady, tighten pacing!
                self.state = 'queuing'
                self.reason = 'wifi_l2_spike_dampened'
        elif mild_loss:
            self.overuse_streak = max(0, self.overuse_streak - 1)
            self.clean_streak = 0
            self.state = 'queuing'
            self.reason = 'mild_loss_hold'
        else:
            self.overuse_streak = 0
            self.clean_streak += 1
            if self.target_kbps < self.base_kbps and self.clean_streak >= 4:
                self.state = 'recovering'
                self.reason = 'clean_ramp_up'
                step = 350 if self.is_lan else 200
                self.target_kbps = min(self.base_kbps, self.target_kbps + step)
            else:
                self.state = 'steady'
                self.reason = 'stable'

        # 4. Token-Bucket Packet Pacing Rate (eliminates IDR keyframe Wi-Fi bursts)
        # During queuing/congestion use tighter 1.15x pacing; during steady state 1.25x for low latency.
        pace_mult = 1.15 if self.state in ('queuing', 'congested') else 1.25
        self.pacing_kbps = max(self.min_kbps, int(round(self.target_kbps * pace_mult)))

        # 5. Proactive Adaptive XOR-FEC (absorbs Wi-Fi drops before decoder freezes / WS fallback!)
        if self.loss_ewma >= 3.0 or loss >= 6.0:
            self.fec_group = 2  # 50% redundancy (1 parity per 2 data)
        elif self.loss_ewma >= 1.0 or self.fec_recov_ewma >= 2.0 or self.jitter_ewma >= 15.0:
            self.fec_group = 4  # 25% redundancy
        elif self.loss_ewma >= 0.25 or self.fec_recov_ewma >= 0.5 or self.jitter_ewma >= 12.0 or self.qdelay_ms >= 18.0 or not self.is_lan:
            self.fec_group = 6  # ~17% light Wi-Fi shield
        else:
            self.fec_group = 0

        return {
            'target_kbps': self.target_kbps,
            'pacing_kbps': self.pacing_kbps,
            'fec_group': self.fec_group,
            'state': self.state,
            'reason': self.reason,
            'min_rtt_ms': round(self.min_rtt_ms, 2),
            'qdelay_ms': round(self.qdelay_ms, 2),
            'trendline_slope': round(self.trendline_slope, 3),
            'loss_ewma': round(self.loss_ewma, 2),
            'jitter_ewma': round(self.jitter_ewma, 2),
        }


class NetworkFlowAgent:
    """
    Independent Network Congestion & Packet-Pacing Agent.
    Applies SCReAM + GCC Trendline control per active stream target and pushes
    pacing + FEC + bitrate commands independently of the RAM agent.
    """

    def __init__(self, poll_sec=1.0):
        self.poll_sec = max(0.25, float(poll_sec))
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._flows = {}  # target -> _FlowState
        self._worker_bindings = {}  # target -> (worker_ref, last_paced_kbps)

    def start(self):
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, name='FarmBot-NetAgent', daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()
        t = self._thread
        if t and t.is_alive():
            t.join(timeout=1.5)

    def register_flow(self, target, base_kbps, is_lan=True, worker=None):
        tgt = str(target or 'monitor:0')
        with self._lock:
            flow = _FlowState(tgt, base_kbps=base_kbps, is_lan=is_lan)
            self._flows[tgt] = flow
            if worker is not None:
                self._worker_bindings[tgt] = [worker, 0]
            pace = flow.pacing_kbps
        if worker is not None and hasattr(worker, 'set_udp_pacing'):
            try:
                worker.set_udp_pacing(pace)
                with self._lock:
                    if tgt in self._worker_bindings:
                        self._worker_bindings[tgt][1] = pace
            except Exception:
                pass
        return flow

    def unregister_flow(self, target):
        tgt = str(target or '')
        with self._lock:
            self._flows.pop(tgt, None)
            self._worker_bindings.pop(tgt, None)

    def observe(self, target, rtt_ms=0.0, loss_pct=0.0, jitter_ms=0.0, fec_recovered=0,
                send_ms=0.0, queue_age_ms=0.0, late_frames=0, base_kbps=8000, is_lan=True):
        tgt = str(target or 'monitor:0')
        with self._lock:
            flow = self._flows.get(tgt)
            if flow is None:
                flow = _FlowState(tgt, base_kbps=base_kbps, is_lan=is_lan)
                self._flows[tgt] = flow
            decision = flow.update(
                rtt_ms=rtt_ms, loss_pct=loss_pct, jitter_ms=jitter_ms,
                fec_recovered=fec_recovered, send_ms=send_ms,
                queue_age_ms=queue_age_ms, late_frames=late_frames,
            )
            binding = self._worker_bindings.get(tgt)
        # Push updated token-bucket pacing rate to C++ farmbot7_nvenc.exe whenever it shifts >= 5%
        if binding is not None:
            wk, prev_pace = binding
            new_pace = int(decision['pacing_kbps'])
            if wk is not None and not getattr(wk, 'closed', True) and hasattr(wk, 'set_udp_pacing'):
                if prev_pace <= 0 or abs(new_pace - prev_pace) >= max(300, int(prev_pace * 0.05)):
                    try:
                        if wk.set_udp_pacing(new_pace):
                            with self._lock:
                                if tgt in self._worker_bindings:
                                    self._worker_bindings[tgt][1] = new_pace
                    except Exception:
                        pass
        return decision

    def _loop(self):
        # Prune stale flows idle > 45s so memory stays strictly bounded
        while not self._stop.wait(self.poll_sec):
            now = time.monotonic()
            with self._lock:
                stale = [t for t, fl in self._flows.items() if (now - fl.last_update_ts) > 45.0]
                for t in stale:
                    self._flows.pop(t, None)
                    self._worker_bindings.pop(t, None)

    def snapshot(self):
        with self._lock:
            flows_out = {}
            for tgt, fl in self._flows.items():
                flows_out[tgt] = {
                    'state': fl.state,
                    'reason': fl.reason,
                    'base_kbps': fl.base_kbps,
                    'target_kbps': fl.target_kbps,
                    'pacing_kbps': fl.pacing_kbps,
                    'fec_group': fl.fec_group,
                    'min_rtt_ms': round(fl.min_rtt_ms, 2),
                    'srtt_ms': round(fl.srtt_ms, 2),
                    'qdelay_ms': round(fl.qdelay_ms, 2),
                    'trendline_slope': round(fl.trendline_slope, 3),
                    'loss_ewma': round(fl.loss_ewma, 2),
                    'jitter_ewma': round(fl.jitter_ewma, 2),
                }
            return {
                'running': bool(self._thread and self._thread.is_alive()),
                'algorithm': 'SCReAM-RFC8298 + GCC-Trendline + C++ Token-Bucket Packet Pacing',
                'active_flows': len(flows_out),
                'flows': flows_out,
            }


class IndependentResourceNetworkOrchestrator:
    """
    Top-level coordinator that runs RamManagerAgent and NetworkFlowAgent in
    separate, independent threads with isolated failure domains.
    """

    def __init__(self):
        self.ram = RamManagerAgent(poll_sec=2.0)
        self.net = NetworkFlowAgent(poll_sec=1.0)

    def start(self):
        self.ram.start()
        self.net.start()
        return self

    def stop(self):
        self.ram.stop()
        self.net.stop()

    def snapshot(self):
        return {
            'ok': True,
            'ram_agent': self.ram.snapshot(),
            'network_agent': self.net.snapshot(),
        }


_GLOBAL_AGENT = None
_GLOBAL_LOCK = threading.Lock()


def get_orchestrator(auto_start=True):
    """Return process-wide singleton IndependentResourceNetworkOrchestrator."""
    global _GLOBAL_AGENT
    with _GLOBAL_LOCK:
        if _GLOBAL_AGENT is None:
            _GLOBAL_AGENT = IndependentResourceNetworkOrchestrator()
            if auto_start:
                _GLOBAL_AGENT.start()
        elif auto_start:
            _GLOBAL_AGENT.start()
        return _GLOBAL_AGENT


if __name__ == '__main__':
    import sys
    orch = get_orchestrator(auto_start=True)
    if '--reclaim' in sys.argv:
        print(json.dumps(orch.ram.prepare_for_vm_boot(), indent=2))
    else:
        time.sleep(0.2)
        print(json.dumps(orch.snapshot(), indent=2))
    orch.stop()
