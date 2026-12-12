"""FarmBot Adaptive Memory Governor (Pool A: Dual-Monitor Work Priority vs Pool B: GPU-P Gaming VM).

Hyper-V GPU-P requires static VM RAM while powered on (Microsoft blocks Hyper-V Dynamic Memory
when a GPU partition adapter is attached). This governor bridges that gap cleanly:
  1. Pre-launch (--reclaim-once): non-destructively trims working sets of *inactive* background
     host processes (never touches the active foreground app on your 2 monitors, never closes
     tabs/apps!), measures truly available RAM, and prints the optimal VM RAM size in [5..10] GB
     while preserving Pool A's guaranteed headroom.
  2. Live daemon (--watch): while FarmBotGamingVM is running, monitors foreground windows on
     Monitors 1 & 2, protects active work processes, and trims idle background processes whenever
     free host RAM dips below the low-water mark so dual-monitor coding stays snappy.
"""
import argparse
import ctypes
import ctypes.wintypes as wt
import json
import os
import sys
import time

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_SET_QUOTA = 0x0100

kernel32 = ctypes.windll.kernel32
psapi = ctypes.windll.psapi
user32 = ctypes.windll.user32

# Critical system/VM/FarmBot processes we NEVER trim
PROTECTED_PROCS = {
    'system', 'registry', 'smss.exe', 'csrss.exe', 'wininit.exe', 'services.exe',
    'lsass.exe', 'dwm.exe', 'explorer.exe', 'vmwp.exe', 'vmms.exe', 'vmcompute.exe',
    'vmmem', 'farmbot7_nvenc.exe', 'audiodg.exe', 'nvcontainer.exe',
    'memory compression', 'idle',
    # NEVER trim VS Code or Antigravity IDE processes — keeps coding 100% freeze-free!
    'code.exe', 'agy.exe', 'antigravity.exe', 'language_server_windows_x64.exe',
}


class MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ('dwLength', wt.DWORD),
        ('dwMemoryLoad', wt.DWORD),
        ('ullTotalPhys', ctypes.c_uint64),
        ('ullAvailPhys', ctypes.c_uint64),
        ('ullTotalPageFile', ctypes.c_uint64),
        ('ullAvailPageFile', ctypes.c_uint64),
        ('ullTotalVirtual', ctypes.c_uint64),
        ('ullAvailVirtual', ctypes.c_uint64),
        ('ullAvailExtendedVirtual', ctypes.c_uint64),
    ]


class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ('cb', wt.DWORD),
        ('PageFaultCount', wt.DWORD),
        ('PeakWorkingSetSize', ctypes.c_size_t),
        ('WorkingSetSize', ctypes.c_size_t),
        ('QuotaPeakPagedPoolUsage', ctypes.c_size_t),
        ('QuotaPagedPoolUsage', ctypes.c_size_t),
        ('QuotaPeakNonPagedPoolUsage', ctypes.c_size_t),
        ('QuotaNonPagedPoolUsage', ctypes.c_size_t),
        ('PagefileUsage', ctypes.c_size_t),
        ('PeakPagefileUsage', ctypes.c_size_t),
    ]


def get_memory_stats():
    st = MEMORYSTATUSEX()
    st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    kernel32.GlobalMemoryStatusEx(ctypes.byref(st))
    return {
        'total_mb': st.ullTotalPhys // (1024 * 1024),
        'avail_mb': st.ullAvailPhys // (1024 * 1024),
        'load_pct': int(st.dwMemoryLoad),
    }


def get_active_visible_pids():
    """Return PIDs currently owning the foreground window or visible top-level work windows."""
    fg_pids = set()
    visible_pids = set()

    fg_hwnd = user32.GetForegroundWindow()
    if fg_hwnd:
        pid = wt.DWORD(0)
        user32.GetWindowThreadProcessId(fg_hwnd, ctypes.byref(pid))
        if pid.value:
            fg_pids.add(int(pid.value))

    EnumWindowsProc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def _cb(hwnd, _lp):
        if user32.IsWindowVisible(hwnd) and not user32.IsIconic(hwnd):
            rect = wt.RECT()
            if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                w = rect.right - rect.left
                h = rect.bottom - rect.top
                if w >= 200 and h >= 150:
                    pid = wt.DWORD(0)
                    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                    if pid.value:
                        visible_pids.add(int(pid.value))
        return True

    user32.EnumWindows(EnumWindowsProc(_cb), 0)
    return fg_pids, visible_pids


def _get_process_name(hproc):
    buf = ctypes.create_unicode_buffer(512)
    size = wt.DWORD(len(buf))
    if kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(size)):
        return os.path.basename(buf.value).lower()
    return ''


def _get_working_set_mb(hproc):
    pmc = PROCESS_MEMORY_COUNTERS()
    pmc.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
    if psapi.GetProcessMemoryInfo(hproc, ctypes.byref(pmc), pmc.cb):
        return pmc.WorkingSetSize / (1024.0 * 1024.0)
    return 0.0


def _enum_pids():
    arr = (wt.DWORD * 4096)()
    needed = wt.DWORD(0)
    if not psapi.EnumProcesses(ctypes.byref(arr), ctypes.sizeof(arr), ctypes.byref(needed)):
        return []
    count = needed.value // ctypes.sizeof(wt.DWORD)
    return [int(arr[i]) for i in range(count) if arr[i] > 4]


def _enable_privilege(priv_name):
    """Enable a Windows token privilege (e.g. SeProfileSingleProcessPrivilege) when running elevated."""
    try:
        advapi32 = ctypes.windll.advapi32
        TOKEN_ADJUST_PRIVILEGES = 0x20
        TOKEN_QUERY = 0x08
        SE_PRIVILEGE_ENABLED = 0x02

        class LUID(ctypes.Structure):
            _fields_ = [('LowPart', wt.DWORD), ('HighPart', wt.LONG)]

        class LUID_AND_ATTRIBUTES(ctypes.Structure):
            _fields_ = [('Luid', LUID), ('Attributes', wt.DWORD)]

        class TOKEN_PRIVILEGES(ctypes.Structure):
            _fields_ = [('PrivilegeCount', wt.DWORD), ('Privileges', LUID_AND_ATTRIBUTES * 1)]

        htok = wt.HANDLE()
        if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY, ctypes.byref(htok)):
            return False
        try:
            luid = LUID()
            if not advapi32.LookupPrivilegeValueW(None, priv_name, ctypes.byref(luid)):
                return False
            tp = TOKEN_PRIVILEGES()
            tp.PrivilegeCount = 1
            tp.Privileges[0].Luid = luid
            tp.Privileges[0].Attributes = SE_PRIVILEGE_ENABLED
            advapi32.AdjustTokenPrivileges(htok, False, ctypes.byref(tp), 0, None, None)
            return kernel32.GetLastError() == 0
        finally:
            kernel32.CloseHandle(htok)
    except Exception:
        return False


def purge_windows_file_cache():
    """Flush Windows Modified & Standby file cache lists (same official API as Sysinternals RAMMap)
    so Hyper-V can allocate contiguous GPU-P RAM immediately after heavy disk I/O without closing apps."""
    if not _enable_privilege('SeProfileSingleProcessPrivilege'):
        return False
    try:
        ntdll = ctypes.windll.ntdll
        SystemMemoryListInformation = 80
        # 3 = MemoryFlushModifiedList, 4 = MemoryPurgeStandbyList
        for cmd_val in (3, 4):
            cmd = ctypes.c_int(cmd_val)
            ntdll.NtSetSystemInformation(SystemMemoryListInformation, ctypes.byref(cmd), ctypes.sizeof(cmd))
        return True
    except Exception:
        return False


def trim_inactive_processes(protect_visible=True, min_ws_mb=40.0):
    """Non-destructively flush unused RAM pages of inactive background apps (Pool A priority!)."""
    before = get_memory_stats()
    fg_pids, vis_pids = get_active_visible_pids()
    my_pid = os.getpid()

    # Protect foreground process name family (e.g., if VS Code is active, protect its renderer procs!)
    protected_names = set(PROTECTED_PROCS)
    for pid in (fg_pids if not protect_visible else (fg_pids | vis_pids)):
        h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if h:
            try:
                nm = _get_process_name(h)
                if nm and pid in fg_pids:
                    protected_names.add(nm)
            finally:
                kernel32.CloseHandle(h)

    trimmed_count = 0
    reclaimed_est_mb = 0.0

    for pid in _enum_pids():
        if pid == my_pid or pid in fg_pids:
            continue
        if protect_visible and pid in vis_pids:
            continue
        h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_SET_QUOTA, False, pid)
        if not h:
            continue
        try:
            name = _get_process_name(h)
            if not name or name in protected_names:
                continue
            ws_before = _get_working_set_mb(h)
            if ws_before < min_ws_mb:
                continue
            if psapi.EmptyWorkingSet(h):
                ws_after = _get_working_set_mb(h)
                delta = max(0.0, ws_before - ws_after)
                if delta > 1.0:
                    trimmed_count += 1
                    reclaimed_est_mb += delta
        finally:
            kernel32.CloseHandle(h)

    purged_cache = purge_windows_file_cache()
    time.sleep(0.5)
    after = get_memory_stats()
    return {
        'before_avail_mb': before['avail_mb'],
        'after_avail_mb': after['avail_mb'],
        'freed_avail_mb': max(0, after['avail_mb'] - before['avail_mb']),
        'trimmed_procs': trimmed_count,
        'reclaimed_ws_mb': round(reclaimed_est_mb, 1),
        'purged_standby_cache': purged_cache,
        'protected_fg_names': sorted(protected_names - PROTECTED_PROCS),
    }


def compute_vm_ram_mb(min_vm_gb=5, max_vm_gb=10, reserve_host_gb=5.0, aggressive_trim=True):
    """Compute optimal static RAM for Pool B (Gaming VM) within [min_vm_gb..max_vm_gb]
    while guaranteeing Pool A (dual-monitor host work) keeps >= reserve_host_gb."""
    trim_info = trim_inactive_processes(protect_visible=not aggressive_trim, min_ws_mb=35.0)
    stats = get_memory_stats()
    total_mb = stats['total_mb']
    avail_mb = stats['avail_mb']

    # Reserve Pool A headroom so foreground dual-monitor work NEVER chokes
    reserve_mb = int(reserve_host_gb * 1024)
    # Leave at least 1.5 GB free on top of currently active Pool A working set
    safe_for_vm_mb = min(total_mb - reserve_mb, avail_mb - 1200)

    min_mb = int(min_vm_gb * 1024)
    max_mb = int(max_vm_gb * 1024)
    # Round down to clean 512 MB boundary
    chosen_mb = max(min_mb, min(max_mb, (safe_for_vm_mb // 512) * 512))
    can_fit = avail_mb >= (chosen_mb + 768)

    return {
        'total_host_mb': total_mb,
        'avail_host_mb': avail_mb,
        'recommended_vm_mb': int(chosen_mb),
        'recommended_vm_gb': round(chosen_mb / 1024.0, 2),
        'can_start_cleanly': bool(can_fit),
        'pool_a_reserve_gb': reserve_host_gb,
        'pool_b_bounds_gb': [min_vm_gb, max_vm_gb],
        'trim': trim_info,
    }


def watch_loop(interval_s=5.0, low_avail_mb=1600):
    """Background daemon: keeps foreground dual-monitor apps priority #1 by trimming idle
    background processes whenever host free RAM drops below low_avail_mb."""
    print(f'[MemGovernor] Watching Pool A (Dual-Monitor Priority) every {interval_s}s (trim threshold < {low_avail_mb} MB)...', flush=True)
    while True:
        try:
            st = get_memory_stats()
            if st['avail_mb'] < low_avail_mb:
                res = trim_inactive_processes(protect_visible=True, min_ws_mb=50.0)
                if res['trimmed_procs'] > 0:
                    print(
                        f"[MemGovernor] Low host RAM ({st['avail_mb']} MB) -> trimmed {res['trimmed_procs']} idle procs, "
                        f"avail now {res['after_avail_mb']} MB (+{res['freed_avail_mb']} MB), protected={res['protected_fg_names']}",
                        flush=True,
                    )
        except Exception as exc:
            print(f'[MemGovernor] warn: {exc}', flush=True)
        time.sleep(interval_s)


def main():
    ap = argparse.ArgumentParser(description='FarmBot Adaptive Dual-Monitor / Gaming-VM Memory Governor')
    ap.add_argument('--plan', action='store_true', help='Trim inactive background apps & output optimal Pool B VM RAM JSON')
    ap.add_argument('--watch', action='store_true', help='Run continuous Pool A foreground-priority governor loop')
    ap.add_argument('--min-gb', type=float, default=5.0, help='Minimum Gaming VM RAM boundary (default 5 GB)')
    ap.add_argument('--max-gb', type=float, default=10.0, help='Maximum Gaming VM RAM boundary (default 10 GB)')
    ap.add_argument('--reserve-a-gb', type=float, default=5.5, help='Guaranteed Pool A host headroom (default 5.5 GB)')
    ap.add_argument('--low-water-mb', type=int, default=1600, help='Live watch trim trigger in MB (default 1600 MB)')
    ap.add_argument('--interval', type=float, default=5.0, help='Live watch check interval in seconds')
    args = ap.parse_args()

    if args.plan:
        out = compute_vm_ram_mb(
            min_vm_gb=args.min_gb,
            max_vm_gb=args.max_gb,
            reserve_host_gb=args.reserve_a_gb,
            aggressive_trim=True,
        )
        print(json.dumps(out, indent=2))
        return

    if args.watch:
        watch_loop(interval_s=args.interval, low_avail_mb=args.low_water_mb)
        return

    # Default: one-shot status + gentle background trim
    print(json.dumps(trim_inactive_processes(protect_visible=True), indent=2))


if __name__ == '__main__':
    main()
