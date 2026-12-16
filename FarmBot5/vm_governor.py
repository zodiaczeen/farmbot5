r"""FarmBot 7 Dual-OS Resource Orchestrator (Kernel-Safe CPU Priority & EcoQoS Governor).

Inspired by OS foreground-boost schedulers and Intel hybrid P-core/E-core scheduling:
  - Runs ONLY while FarmBotGamingVM is active; stops and restores every process cleanly on VM shutdown.
  - NEVER calls EmptyWorkingSet() or forces memory paging (zero page-fault thrashing, zero audio/mouse DPC stalls).
  - Pure Win32 ctypes telemetry every 2.5s (<0.1% CPU):
      * GetLastInputInfo() -> exact host user idle time
      * GetForegroundWindow() -> active host app (VS Code / IDE / Terminal / Browser)
      * GetSystemTimes() -> live host CPU utilization
      * GlobalMemoryStatusEx() -> live host available RAM
  - Hysteresis state machine (changes Set-VMProcessor ONLY on state transition, >= 5s cooldown):
      * HOST_CODING : host active (<6s idle) or IDE foreground or host CPU >= 55% -> VM 60% cap, weight 40
      * BALANCED    : host idle 6-18s -> VM 75% cap, weight 70
      * GUEST_BURST : host idle >18s & host CPU < 35% -> VM 85% cap, weight 100
  - Official Windows 11 EcoQoS (SetProcessInformation ProcessPowerThrottling) + BELOW_NORMAL priority
    on a strict allowlist of background bloat processes while gaming, restored immediately on stop().
"""
import ctypes
import ctypes.wintypes as wt
import os
import subprocess
import threading
import time

# Strict allowlist of non-interactive background agents safe to park on Efficiency (E) cores during gaming.
# NEVER includes IDEs, browsers, DWM, audiodg, explorer, FarmBot5, or Hyper-V processes.
ECO_QOS_ALLOWLIST = frozenset({
    'dell.techhub.instrumentation.subagent.exe',
    'supportassistagent.exe',
    'ddpm.subagent.user.exe',
    'awperformance.scsubagent.exe',
    'phoneexperiencehost.exe',
    'crossdeviceresume.exe',
    'whatsapp.root.exe',
    'searchhost.exe',
    'nvidia overlay.exe',
})

IDE_PROCESSES = frozenset({
    'code.exe',
    'cursor.exe',
    'devenv.exe',
    'pycharm64.exe',
    'idea64.exe',
    'windowsterminal.exe',
    'powershell.exe',
    'pwsh.exe',
    'cmd.exe',
    'antigravity.exe',
})

MODE_PROFILES = {
    'HOST_CODING': {'count': 6, 'max_pct': 60, 'weight': 40},
    'BALANCED': {'count': 6, 'max_pct': 75, 'weight': 70},
    'GUEST_BURST': {'count': 6, 'max_pct': 85, 'weight': 100},
    'GAMING_ACTIVE': {'count': 6, 'max_pct': 100, 'weight': 100},
}

PROCESS_SET_INFORMATION = 0x0200
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
NORMAL_PRIORITY_CLASS = 0x00000020
PROCESS_POWER_THROTTLING_INFO_CLASS = 4
PROCESS_POWER_THROTTLING_CURRENT_VERSION = 1
PROCESS_POWER_THROTTLING_EXECUTION_SPEED = 0x1
TH32CS_SNAPPROCESS = 0x00000002


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [('cbSize', wt.UINT), ('dwTime', wt.DWORD)]


class _FILETIME(ctypes.Structure):
    _fields_ = [('dwLowDateTime', wt.DWORD), ('dwHighDateTime', wt.DWORD)]


class _MEMSTAT(ctypes.Structure):
    _fields_ = [
        ('dwLength', wt.DWORD), ('dwMemoryLoad', wt.DWORD),
        ('ullTotalPhys', ctypes.c_uint64), ('ullAvailPhys', ctypes.c_uint64),
        ('ullTotalPageFile', ctypes.c_uint64), ('ullAvailPageFile', ctypes.c_uint64),
        ('ullTotalVirtual', ctypes.c_uint64), ('ullAvailVirtual', ctypes.c_uint64),
        ('ullAvailExtendedVirtual', ctypes.c_uint64),
    ]


class _POWER_THROTTLING_STATE(ctypes.Structure):
    _fields_ = [
        ('Version', wt.ULONG),
        ('ControlMask', wt.ULONG),
        ('StateMask', wt.ULONG),
    ]


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ('dwSize', wt.DWORD),
        ('cntUsage', wt.DWORD),
        ('th32ProcessID', wt.DWORD),
        ('th32DefaultHeapID', ctypes.c_void_p),
        ('th32ModuleID', wt.DWORD),
        ('cntThreads', wt.DWORD),
        ('th32ParentProcessID', wt.DWORD),
        ('pcPriClassBase', wt.LONG),
        ('dwFlags', wt.DWORD),
        ('szExeFile', wt.WCHAR * 260),
    ]


def _ps_no_window_kwargs():
    kw = {}
    if os.name == 'nt':
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        kw['startupinfo'] = si
        kw['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
    return kw


_K32 = None
_U32 = None


def _win_libs():
    """Return private kernel32/user32 handles with explicit 64-bit argtypes/restype (never truncates 64-bit HANDLEs)."""
    global _K32, _U32
    if _K32 is None and os.name == 'nt':
        k32 = ctypes.WinDLL('kernel32', use_last_error=True)
        u32 = ctypes.WinDLL('user32', use_last_error=True)
        k32.GetTickCount.argtypes = []
        k32.GetTickCount.restype = wt.DWORD
        k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        k32.OpenProcess.restype = wt.HANDLE
        k32.CloseHandle.argtypes = [wt.HANDLE]
        k32.CloseHandle.restype = wt.BOOL
        k32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
        k32.QueryFullProcessImageNameW.restype = wt.BOOL
        k32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(_MEMSTAT)]
        k32.GlobalMemoryStatusEx.restype = wt.BOOL
        k32.GetSystemTimes.argtypes = [ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME)]
        k32.GetSystemTimes.restype = wt.BOOL
        k32.GetProcessTimes.argtypes = [wt.HANDLE, ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME)]
        k32.GetProcessTimes.restype = wt.BOOL
        k32.GetPriorityClass.argtypes = [wt.HANDLE]
        k32.GetPriorityClass.restype = wt.DWORD
        k32.SetPriorityClass.argtypes = [wt.HANDLE, wt.DWORD]
        k32.SetPriorityClass.restype = wt.BOOL
        k32.SetProcessInformation.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
        k32.SetProcessInformation.restype = wt.BOOL
        k32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
        k32.CreateToolhelp32Snapshot.restype = wt.HANDLE
        k32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        k32.Process32FirstW.restype = wt.BOOL
        k32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        k32.Process32NextW.restype = wt.BOOL
        u32.GetLastInputInfo.argtypes = [ctypes.POINTER(_LASTINPUTINFO)]
        u32.GetLastInputInfo.restype = wt.BOOL
        u32.GetForegroundWindow.argtypes = []
        u32.GetForegroundWindow.restype = wt.HWND
        u32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
        u32.GetWindowThreadProcessId.restype = wt.DWORD
        _K32, _U32 = k32, u32
    return _K32, _U32


def get_host_idle_sec():
    """Return seconds since last keyboard/mouse input on Host Windows."""
    if os.name != 'nt':
        return 0.0
    try:
        k32, u32 = _win_libs()
        lii = _LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if u32.GetLastInputInfo(ctypes.byref(lii)):
            tick = k32.GetTickCount() & 0xFFFFFFFF
            diff_ms = (tick - (lii.dwTime & 0xFFFFFFFF)) & 0xFFFFFFFF
            return round(diff_ms / 1000.0, 1)
    except Exception:
        pass
    return 0.0


def get_foreground_app_name():
    """Return lowercase executable basename of the active Host foreground window."""
    if os.name != 'nt':
        return ''
    try:
        k32, u32 = _win_libs()
        hwnd = u32.GetForegroundWindow()
        if not hwnd:
            return ''
        pid = wt.DWORD(0)
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return ''
        hproc = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if not hproc:
            return ''
        try:
            buf = ctypes.create_unicode_buffer(520)
            sz = wt.DWORD(520)
            if k32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(sz)):
                return os.path.basename(buf.value).lower()
        finally:
            k32.CloseHandle(hproc)
    except Exception:
        pass
    return ''


def get_host_ram_stats():
    """Return (free_gb, memory_load_pct) via GlobalMemoryStatusEx."""
    if os.name != 'nt':
        return 8.0, 50
    try:
        k32, _ = _win_libs()
        st = _MEMSTAT()
        st.dwLength = ctypes.sizeof(_MEMSTAT)
        if k32.GlobalMemoryStatusEx(ctypes.byref(st)):
            return round(st.ullAvailPhys / (1024.0 ** 3), 2), int(st.dwMemoryLoad)
    except Exception:
        pass
    return 8.0, 50


def _ft_to_int(ft):
    return (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)


def read_system_times():
    """Return (idle_ticks, kernel_ticks, user_ticks) via GetSystemTimes."""
    if os.name != 'nt':
        return (0, 0, 0)
    try:
        k32, _ = _win_libs()
        idle, kern, user = _FILETIME(), _FILETIME(), _FILETIME()
        if k32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user)):
            return (_ft_to_int(idle), _ft_to_int(kern), _ft_to_int(user))
    except Exception:
        pass
    return (0, 0, 0)


def compute_cpu_pct(prev_times, cur_times):
    """Compute host CPU utilization % between two GetSystemTimes snapshots."""
    if not prev_times or not cur_times:
        return 0.0
    di = max(0, cur_times[0] - prev_times[0])
    dk = max(0, cur_times[1] - prev_times[1])
    du = max(0, cur_times[2] - prev_times[2])
    total = dk + du
    if total <= 0:
        return 0.0
    busy = max(0, total - di)
    return round(min(100.0, 100.0 * busy / total), 1)


def select_orchestrator_mode(host_idle_sec, host_cpu_pct, foreground_app, prev_mode='HOST_CODING', gaming_active=False):
    """Pure policy function with hysteresis so VM CPU priority never flaps."""
    fg = (foreground_app or '').lower()
    is_ide = fg in IDE_PROCESSES
    if gaming_active:
        # Dedicated GAMING_ACTIVE mode: allow up to 100% assigned vCPU when host has headroom,
        # avoiding unnecessary profile switching during active gameplay.
        if is_ide and host_idle_sec < 6.0 and host_cpu_pct >= 65.0:
            return 'BALANCED'
        if host_cpu_pct >= 88.0:
            return 'GUEST_BURST'
        if prev_mode == 'GAMING_ACTIVE' and host_cpu_pct < 88.0:
            return 'GAMING_ACTIVE'
        if host_cpu_pct < 80.0:
            return 'GAMING_ACTIVE'
        return 'GUEST_BURST'
    # Immediate host preemption when user actively interacts or host CPU is busy
    if host_idle_sec < 6.0 or host_cpu_pct >= 55.0 or (is_ide and host_idle_sec < 12.0):
        return 'HOST_CODING'
    # Require sustained idle (>18s) and calm host CPU (<35%) before giving Guest full burst
    if host_idle_sec >= 18.0 and host_cpu_pct < 35.0:
        return 'GUEST_BURST'
    # Hysteresis band: stay in GUEST_BURST until host CPU >= 42% or user returns
    if prev_mode == 'GUEST_BURST' and host_idle_sec >= 12.0 and host_cpu_pct < 42.0:
        return 'GUEST_BURST'
    return 'BALANCED'


def _apply_eco_qos(pid, enable=True, expected_create_time=None, restore_priority=NORMAL_PRIORITY_CLASS):
    """Apply or clear Windows 11 Efficiency Mode (EcoQoS) + priority on a single PID with PID-reuse verification.
    When enable=True, returns (create_time_int, orig_priority_class) on success else None.
    When enable=False, verifies create_time matches before restoring original priority class.
    """
    if os.name != 'nt' or not pid:
        return None if enable else False
    try:
        k32, _ = _win_libs()
        hproc = k32.OpenProcess(PROCESS_SET_INFORMATION | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not hproc:
            return None if enable else False
        try:
            ct, et, kt, ut = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
            ct_int = 0
            if k32.GetProcessTimes(hproc, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)):
                ct_int = _ft_to_int(ct)
            if not enable and expected_create_time is not None and ct_int != expected_create_time:
                return False
            orig_prio = int(k32.GetPriorityClass(hproc) or NORMAL_PRIORITY_CLASS)
            pts = _POWER_THROTTLING_STATE()
            pts.Version = PROCESS_POWER_THROTTLING_CURRENT_VERSION
            pts.ControlMask = PROCESS_POWER_THROTTLING_EXECUTION_SPEED
            pts.StateMask = PROCESS_POWER_THROTTLING_EXECUTION_SPEED if enable else 0
            k32.SetProcessInformation(
                hproc,
                PROCESS_POWER_THROTTLING_INFO_CLASS,
                ctypes.byref(pts),
                ctypes.sizeof(pts),
            )
            target_prio = BELOW_NORMAL_PRIORITY_CLASS if enable else (restore_priority or NORMAL_PRIORITY_CLASS)
            k32.SetPriorityClass(hproc, target_prio)
            return (ct_int, orig_prio) if enable else True
        finally:
            k32.CloseHandle(hproc)
    except Exception:
        return None if enable else False


def _enum_allowlisted_pids(foreground_app=''):
    """Enumerate (pid, exe_name) matching ECO_QOS_ALLOWLIST (skipping active foreground app)."""
    if os.name != 'nt':
        return []
    fg = (foreground_app or '').lower()
    out = []
    invalid_h = ctypes.c_void_p(-1).value
    try:
        k32, _ = _win_libs()
        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap or snap == invalid_h:
            return []
        try:
            pe = _PROCESSENTRY32W()
            pe.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            ok = k32.Process32FirstW(snap, ctypes.byref(pe))
            while ok:
                name = (pe.szExeFile or '').lower()
                if name in ECO_QOS_ALLOWLIST and name != fg:
                    out.append((int(pe.th32ProcessID), name))
                ok = k32.Process32NextW(snap, ctypes.byref(pe))
        finally:
            k32.CloseHandle(snap)
    except Exception:
        pass
    return out


class DualOsResourceOrchestrator:
    """Thread-safe Dual-OS foreground-boost & EcoQoS orchestrator for FarmBotGamingVM."""

    def __init__(self, vm_name='FarmBotGamingVM', poll_sec=2.5, apply_vm_cpu_fn=None):
        self.vm_name = str(vm_name or 'FarmBotGamingVM')
        self.poll_sec = max(1.0, float(poll_sec))
        self._apply_vm_cpu_fn = apply_vm_cpu_fn or self._default_apply_vm_cpu
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._active = False
        self._gaming_active = False
        self._mode = 'IDLE'
        self._applied_mode = ''
        self._last_apply_ts = 0.0
        self._transitions = 0
        self._parked_pids = {}  # pid -> (exe_name, create_time_int, orig_priority)
        self._prev_times = None
        self._telemetry = {
            'host_idle_sec': 0.0,
            'host_cpu_pct': 0.0,
            'host_free_ram_gb': 0.0,
            'host_ram_load_pct': 0,
            'foreground_app': '',
        }

    def _default_apply_vm_cpu(self, vm_name, count, max_pct, weight):
        if os.name != 'nt':
            return True
        ps = (
            f"Set-VMProcessor -VMName '{vm_name}' "
            f"-Maximum {int(max_pct)} -RelativeWeight {int(weight)} -ErrorAction Stop"
        )
        try:
            proc = subprocess.run(
                ['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', ps],
                capture_output=True, text=True, timeout=6, **_ps_no_window_kwargs(),
            )
            return proc.returncode == 0
        except Exception:
            return False

    def start(self):
        with self._lock:
            if self._active and self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._active = True
            self._mode = 'HOST_CODING'
            self._applied_mode = ''
            self._last_apply_ts = 0.0
            self._prev_times = read_system_times()
            self._thread = threading.Thread(target=self._loop, name='DualOsOrchestrator', daemon=True)
            self._thread.start()

    def set_gaming_active(self, active):
        """Enable or disable dedicated 100%-vCPU GAMING_ACTIVE lock during active VM gameplay."""
        with self._lock:
            self._gaming_active = bool(active)

    def stop(self):
        self._stop.set()
        with self._lock:
            t = self._thread
            self._active = False
            self._gaming_active = False
            self._mode = 'IDLE'
            self._applied_mode = ''
        if t is not None and t.is_alive():
            t.join(timeout=7.0)
        with self._lock:
            parked = list(self._parked_pids.items())
            self._parked_pids.clear()
        # Cleanly restore every parked background process out of EcoQoS (verified by create_time)
        for pid, (_exe, ct, orig_prio) in parked:
            _apply_eco_qos(pid, enable=False, expected_create_time=ct, restore_priority=orig_prio)

    def step_once(self):
        """Run one telemetry + policy + actuator cycle (also directly unit-testable)."""
        if self._stop.is_set():
            return
        idle_s = get_host_idle_sec()
        fg = get_foreground_app_name()
        free_gb, ram_pct = get_host_ram_stats()
        cur_times = read_system_times()
        with self._lock:
            if self._stop.is_set():
                return
            cpu_pct = compute_cpu_pct(self._prev_times, cur_times)
            self._prev_times = cur_times
            prev_mode = self._mode if self._mode in MODE_PROFILES else 'HOST_CODING'
            gaming_on = bool(self._gaming_active)
            next_mode = select_orchestrator_mode(idle_s, cpu_pct, fg, prev_mode=prev_mode, gaming_active=gaming_on)
            self._mode = next_mode
            self._telemetry = {
                'host_idle_sec': idle_s,
                'host_cpu_pct': cpu_pct,
                'host_free_ram_gb': free_gb,
                'host_ram_load_pct': ram_pct,
                'foreground_app': fg,
            }
            now = time.monotonic()
            min_cd = 12.0 if (gaming_on and self._applied_mode == 'GAMING_ACTIVE') else 5.0
            need_apply = (next_mode != self._applied_mode) and ((now - self._last_apply_ts) >= min_cd or not self._applied_mode)
            if need_apply:
                self._last_apply_ts = now

        if need_apply and not self._stop.is_set():
            prof = MODE_PROFILES[next_mode]
            if self._apply_vm_cpu_fn(self.vm_name, prof['count'], prof['max_pct'], prof['weight']):
                with self._lock:
                    if not self._stop.is_set():
                        self._applied_mode = next_mode
                        self._transitions += 1

        if self._stop.is_set():
            return

        # Un-park any previously parked allowlisted app if user brought it to foreground!
        if fg:
            with self._lock:
                to_unpark = [(pid, meta) for pid, meta in self._parked_pids.items() if meta[0] == fg]
                for pid, _ in to_unpark:
                    self._parked_pids.pop(pid, None)
            for pid, (_exe, ct, orig_prio) in to_unpark:
                _apply_eco_qos(pid, enable=False, expected_create_time=ct, restore_priority=orig_prio)

        # Park any newly spawned background bloat processes on E-cores (strict allowlist only)
        allow_entries = _enum_allowlisted_pids(foreground_app=fg)
        with self._lock:
            new_entries = [
                (p, n) if isinstance(item, tuple) else (item, '')
                for item in allow_entries
                for p, n in [(item if isinstance(item, tuple) else (item, ''))]
                if p not in self._parked_pids
            ]
        for pid, exe_name in new_entries:
            if self._stop.is_set():
                break
            meta = _apply_eco_qos(pid, enable=True)
            if meta:
                with self._lock:
                    if not self._stop.is_set():
                        self._parked_pids[pid] = (exe_name, meta[0], meta[1])
                    else:
                        _apply_eco_qos(pid, enable=False, expected_create_time=meta[0], restore_priority=meta[1])

    def _loop(self):
        while not self._stop.is_set():
            try:
                self.step_once()
            except Exception:
                pass
            self._stop.wait(self.poll_sec)

    def snapshot(self):
        with self._lock:
            prof = MODE_PROFILES.get(self._applied_mode, {'count': 6, 'max_pct': None, 'weight': None})
            return {
                'active': bool(self._active),
                'gaming_active': bool(self._gaming_active),
                'mode': self._mode,
                'applied_mode': self._applied_mode,
                'vm_cpu_max': prof['max_pct'] if self._active else 0,
                'vm_cpu_weight': prof['weight'] if self._active else 0,
                'eco_parked_count': len(self._parked_pids),
                'transitions': int(self._transitions),
                **self._telemetry,
            }
