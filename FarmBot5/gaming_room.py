"""Parsec-Arcade-style Cloud Gaming Room Manager for FarmBot 6 (Single Player & 2-4 Player Local Co-op).

Features:
- Single Player or Local Multiplayer (1..4 simultaneous native Xbox 360 XInput controllers via ViGEmBus)
- Controller-first pre-game lobby: plugs all Xbox 360 slots BEFORE launching Mortal Kombat / FIFA / WWE / Tekken
- Auto-launches games onto Monitor 2 (or chosen screen) in fullscreen, locked to Gamepad-Only (No Touch/Mouse!)
- Instant 0.1ms Virtual Seat Hot-Swap (King of the Hill: 3 friends playing 1v1 Mortal Kombat without restarting!)
- Per-player rumble forwarding (ViGEmBus force-feedback -> player's Android phone vibrator!)
- Persistent pinned Game Library (browse any PC .exe / .lnk / .url once, launch in 1 tap forever)
"""
import ctypes
import ctypes.wintypes as wt
from datetime import datetime
import logging
import os
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path

CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
_HERE = Path(__file__).resolve().parent


def _clean_external_game_env(base_env=None):
    """Build a clean environment for external games so PyInstaller's _internal VC++ DLLs never bleed into child games."""
    env = dict(os.environ if base_env is None else base_env)
    for key in ('_MEIPASS', '_MEIPASS2', 'PYTHONHOME', 'PYTHONPATH', 'TCL_LIBRARY', 'TK_LIBRARY'):
        env.pop(key, None)
    blocked = []
    meipass = getattr(sys, '_MEIPASS', '') or ''
    if meipass:
        blocked.append(os.path.normcase(os.path.abspath(meipass)))
    blocked.append(os.path.normcase(os.path.abspath(str(_HERE))))
    path_key = next((k for k in env.keys() if k.upper() == 'PATH'), 'PATH')
    raw_path = env.get(path_key, '')
    if raw_path:
        cleaned = []
        for entry in raw_path.split(os.pathsep):
            e_strip = entry.strip().strip('"')
            if not e_strip:
                continue
            low = os.path.normcase(e_strip)
            if 'farmbot5' in low or '\\_internal' in low or '/_internal' in low:
                continue
            try:
                norm = os.path.normcase(os.path.abspath(e_strip))
            except Exception:
                norm = low
            if any(norm == b or norm.startswith(b + os.sep) for b in blocked):
                continue
            cleaned.append(entry)
        env[path_key] = os.pathsep.join(cleaned)
    return env


_DLL_SPAWN_LOCK = threading.Lock()


def _get_dll_directory():
    if os.name != 'nt':
        return ''
    try:
        k32 = ctypes.windll.kernel32
        k32.GetDllDirectoryW.argtypes = [wt.DWORD, wt.LPWSTR]
        k32.GetDllDirectoryW.restype = wt.DWORD
        buf = ctypes.create_unicode_buffer(1024)
        n = k32.GetDllDirectoryW(len(buf), buf)
        return buf.value if n > 0 else ''
    except Exception:
        return ''


def _set_dll_directory(path_or_none):
    if os.name != 'nt':
        return False
    try:
        k32 = ctypes.windll.kernel32
        k32.SetDllDirectoryW.argtypes = [wt.LPCWSTR]
        k32.SetDllDirectoryW.restype = wt.BOOL
        return bool(k32.SetDllDirectoryW(path_or_none))
    except Exception:
        return False


def _spawn_external_game_isolated(argv, cwd, env=None):
    """Spawn an external game with clean PATH/env AND reset Windows SetDllDirectoryW(None)
    so PyInstaller's _internal VC++ DLLs are NEVER inherited by the child game process!
    """
    game_env = _clean_external_game_env(env)
    cflags = getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0) if os.name == 'nt' else 0
    if os.name != 'nt':
        return subprocess.Popen(argv, cwd=cwd, env=game_env, close_fds=True)
    with _DLL_SPAWN_LOCK:
        prev_dir = _get_dll_directory()
        _set_dll_directory(None)
        try:
            return subprocess.Popen(argv, cwd=cwd, env=game_env, close_fds=True, creationflags=cflags)
        finally:
            if getattr(sys, 'frozen', False) and prev_dir:
                _set_dll_directory(prev_dir)


def verify_child_dlls(pid):
    """Inspect loaded modules of a launched child game PID and log whether any FarmBot5/_internal DLL was loaded."""
    if os.name != 'nt' or not pid:
        return []
    TH32CS_SNAPMODULE = 0x00000008
    TH32CS_SNAPMODULE32 = 0x00000010
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class MODULEENTRY32W(ctypes.Structure):
        _fields_ = [
            ('dwSize', wt.DWORD),
            ('th32ModuleID', wt.DWORD),
            ('th32ProcessID', wt.DWORD),
            ('GlblcntUsage', wt.DWORD),
            ('ProccntUsage', wt.DWORD),
            ('modBaseAddr', ctypes.POINTER(ctypes.c_byte)),
            ('modBaseSize', wt.DWORD),
            ('hModule', wt.HMODULE),
            ('szModule', wt.WCHAR * 256),
            ('szExePath', wt.WCHAR * 260),
        ]

    bad = []
    try:
        k32 = ctypes.windll.kernel32
        k32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
        k32.CreateToolhelp32Snapshot.restype = wt.HANDLE
        k32.Module32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(MODULEENTRY32W)]
        k32.Module32FirstW.restype = wt.BOOL
        k32.Module32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(MODULEENTRY32W)]
        k32.Module32NextW.restype = wt.BOOL
        k32.CloseHandle.argtypes = [wt.HANDLE]
        k32.CloseHandle.restype = wt.BOOL
        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPMODULE | TH32CS_SNAPMODULE32, int(pid))
        if not snap or snap == INVALID_HANDLE_VALUE:
            return []
        try:
            me = MODULEENTRY32W()
            me.dwSize = ctypes.sizeof(MODULEENTRY32W)
            ok = k32.Module32FirstW(snap, ctypes.byref(me))
            while ok:
                mpath = str(me.szExePath or '')
                low = mpath.lower()
                if 'farmbot5' in low or '\\_internal\\' in low:
                    bad.append(mpath)
                ok = k32.Module32NextW(snap, ctypes.byref(me))
        finally:
            k32.CloseHandle(snap)
        ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]
        if bad:
            sys.stderr.write(f'[{ts}] [gaming_room] WARNING: child PID {pid} loaded FarmBot DLLs: {bad[:5]}\n')
        else:
            sys.stderr.write(f'[{ts}] [gaming_room] OK: child PID {pid} loaded 0 FarmBot DLLs\n')
    except Exception:
        pass
    return bad


_U32_SIGS_READY = False
_SKIP_WINDOW_TITLES = (
    'farmbot', 'program manager', 'windows input experience', 'settings',
    'task manager', 'microsoft text input', 'nvidia geforce overlay',
)


def _init_win32_move_sigs():
    global _U32_SIGS_READY
    if _U32_SIGS_READY or os.name != 'nt':
        return
    u32 = ctypes.windll.user32
    u32.IsWindowVisible.argtypes = [wt.HWND]
    u32.IsWindowVisible.restype = wt.BOOL
    u32.IsIconic.argtypes = [wt.HWND]
    u32.IsIconic.restype = wt.BOOL
    u32.IsZoomed.argtypes = [wt.HWND]
    u32.IsZoomed.restype = wt.BOOL
    u32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    u32.ShowWindow.restype = wt.BOOL
    u32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
    u32.SetWindowPos.restype = wt.BOOL
    u32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    u32.GetWindowRect.restype = wt.BOOL
    u32.SetForegroundWindow.argtypes = [wt.HWND]
    u32.SetForegroundWindow.restype = wt.BOOL
    u32.GetForegroundWindow.argtypes = []
    u32.GetForegroundWindow.restype = wt.HWND
    u32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
    u32.GetWindowLongW.restype = ctypes.c_long
    u32.GetWindowTextLengthW.argtypes = [wt.HWND]
    u32.GetWindowTextLengthW.restype = ctypes.c_int
    u32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    u32.GetWindowTextW.restype = ctypes.c_int
    u32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    u32.GetWindowThreadProcessId.restype = wt.DWORD
    u32.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
    u32.AttachThreadInput.restype = wt.BOOL
    u32.BringWindowToTop.argtypes = [wt.HWND]
    u32.BringWindowToTop.restype = wt.BOOL
    _U32_SIGS_READY = True


def _force_foreground_window(hwnd):
    """Reliably bring target window to foreground even when FarmBot5 is a background process."""
    if os.name != 'nt' or not hwnd:
        return False
    _init_win32_move_sigs()
    u32 = ctypes.windll.user32
    k32 = ctypes.windll.kernel32
    h = wt.HWND(int(hwnd))
    cur_tid = int(k32.GetCurrentThreadId())
    fg = u32.GetForegroundWindow()
    fg_tid = int(u32.GetWindowThreadProcessId(fg, None)) if fg else 0
    tgt_tid = int(u32.GetWindowThreadProcessId(h, None))
    attached_fg = False
    attached_tgt = False
    try:
        if fg_tid and fg_tid != cur_tid:
            attached_fg = bool(u32.AttachThreadInput(cur_tid, fg_tid, True))
        if tgt_tid and tgt_tid != cur_tid and tgt_tid != fg_tid:
            attached_tgt = bool(u32.AttachThreadInput(cur_tid, tgt_tid, True))
        u32.BringWindowToTop(h)
        u32.SetForegroundWindow(h)
        return True
    except Exception:
        return False
    finally:
        if attached_tgt:
            try:
                u32.AttachThreadInput(cur_tid, tgt_tid, False)
            except Exception:
                pass
        if attached_fg:
            try:
                u32.AttachThreadInput(cur_tid, fg_tid, False)
            except Exception:
                pass


def _window_rect(hwnd):
    if os.name != 'nt' or not hwnd:
        return None
    _init_win32_move_sigs()
    r = wt.RECT()
    if not ctypes.windll.user32.GetWindowRect(wt.HWND(int(hwnd)), ctypes.byref(r)):
        return None
    return (int(r.left), int(r.top), int(r.right - r.left), int(r.bottom - r.top))


def _is_on_monitor(rect, mon):
    if not rect or not mon:
        return False
    rx, ry, rw, rh = rect
    cx = rx + rw // 2
    cy = ry + rh // 2
    mx, my, mw, mh = int(mon['x']), int(mon['y']), int(mon['width']), int(mon['height'])
    return (mx <= cx < mx + mw) and (my <= cy < my + mh)


def _send_win_shift_arrow(direction='right'):
    """Send Windows native Win+Shift+Right/Left to shift DirectX/Vulkan fullscreen windows across monitors."""
    if os.name != 'nt':
        return
    u32 = ctypes.windll.user32
    VK_LWIN = 0x5B
    VK_LSHIFT = 0xA0
    VK_ARROW = 0x27 if direction == 'right' else 0x25
    KEYEVENTF_KEYUP = 0x0002
    u32.keybd_event(VK_LWIN, 0, 0, 0)
    u32.keybd_event(VK_LSHIFT, 0, 0, 0)
    u32.keybd_event(VK_ARROW, 0, 0, 0)
    time.sleep(0.03)
    u32.keybd_event(VK_ARROW, 0, KEYEVENTF_KEYUP, 0)
    u32.keybd_event(VK_LSHIFT, 0, KEYEVENTF_KEYUP, 0)
    u32.keybd_event(VK_LWIN, 0, KEYEVENTF_KEYUP, 0)


def _move_window_to_monitor(hwnd, mon):
    """Move a game window (windowed, borderless, or DirectX fullscreen) cleanly onto the target monitor."""
    if os.name != 'nt' or not hwnd or not mon:
        return False
    try:
        _init_win32_move_sigs()
        u32 = ctypes.windll.user32
        h = wt.HWND(int(hwnd))
        SW_RESTORE = 9
        SW_MAXIMIZE = 3
        GWL_STYLE = -16
        WS_CAPTION = 0x00C00000
        SWP_NOZORDER = 0x0004
        SWP_FRAMECHANGED = 0x0020
        SWP_SHOWWINDOW = 0x0040
        SWP_NOSENDCHANGING = 0x0400

        cur = _window_rect(hwnd)
        if _is_on_monitor(cur, mon) and cur[2] >= int(mon['width']) - 32:
            return True

        style = u32.GetWindowLongW(h, GWL_STYLE)
        has_caption = bool(style & WS_CAPTION)

        # Stage 1: Direct Win32 SetWindowPos with SWP_NOSENDCHANGING (bypasses WM_WINDOWPOSCHANGING clamping in DX12 borderless games)
        if u32.IsIconic(h) or u32.IsZoomed(h):
            u32.ShowWindow(h, SW_RESTORE)
            time.sleep(0.05)
        u32.SetWindowPos(
            h, wt.HWND(0),
            int(mon['x']), int(mon['y']),
            int(mon['width']), int(mon['height']),
            SWP_NOZORDER | SWP_FRAMECHANGED | SWP_SHOWWINDOW | SWP_NOSENDCHANGING,
        )
        if has_caption:
            u32.ShowWindow(h, SW_MAXIMIZE)
        _force_foreground_window(h)
        time.sleep(0.14)

        after = _window_rect(hwnd)
        if _is_on_monitor(after, mon):
            return True

        # Stage 2: DirectX/Vulkan fullscreen fallback -> AttachThreadInput focus + Windows DWM native Win+Shift+Arrow!
        _force_foreground_window(h)
        time.sleep(0.06)
        cur_x = after[0] if after else 0
        direction = 'right' if int(mon['x']) >= cur_x else 'left'
        _send_win_shift_arrow(direction)
        time.sleep(0.20)

        after2 = _window_rect(hwnd)
        if _is_on_monitor(after2, mon):
            if not has_caption:
                u32.SetWindowPos(
                    h, wt.HWND(0),
                    int(mon['x']), int(mon['y']),
                    int(mon['width']), int(mon['height']),
                    SWP_NOZORDER | SWP_FRAMECHANGED | SWP_SHOWWINDOW | SWP_NOSENDCHANGING,
                )
            return True

        # Stage 3: Exclusive DX fullscreen -> toggle Alt+Enter to borderless/windowed, shift, then fill target monitor!
        VK_MENU = 0x12
        VK_RETURN = 0x0D
        KEYEVENTF_KEYUP = 0x0002
        _force_foreground_window(h)
        u32.keybd_event(VK_MENU, 0, 0, 0)
        u32.keybd_event(VK_RETURN, 0, 0, 0)
        time.sleep(0.04)
        u32.keybd_event(VK_RETURN, 0, KEYEVENTF_KEYUP, 0)
        u32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
        time.sleep(0.35)
        u32.SetWindowPos(
            h, wt.HWND(0),
            int(mon['x']), int(mon['y']),
            int(mon['width']), int(mon['height']),
            SWP_NOZORDER | SWP_FRAMECHANGED | SWP_SHOWWINDOW | SWP_NOSENDCHANGING,
        )
        time.sleep(0.08)
        if _is_on_monitor(_window_rect(hwnd), mon):
            return True
        _force_foreground_window(h)
        _send_win_shift_arrow(direction)
        time.sleep(0.18)
        return _is_on_monitor(_window_rect(hwnd), mon)
    except Exception:
        return False


def _enum_visible_top_windows():
    """Return dict of {hwnd: (pid, title, rect)} for all visible top-level windows."""
    if os.name != 'nt':
        return {}
    _init_win32_move_sigs()
    out = {}
    u32 = ctypes.windll.user32
    WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def _cb(hwnd, lparam):
        if u32.IsWindowVisible(hwnd):
            n = u32.GetWindowTextLengthW(hwnd)
            if n > 0:
                buf = ctypes.create_unicode_buffer(n + 1)
                u32.GetWindowTextW(hwnd, buf, n + 1)
                pid = wt.DWORD(0)
                u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                rect = _window_rect(hwnd) or (0, 0, 0, 0)
                out[int(hwnd)] = (int(pid.value), buf.value, rect)
        return True

    u32.EnumWindows(WNDENUMPROC(_cb), 0)
    return out


def _get_process_identity(pid):
    """Return (exe_basename_lower, create_time_u64) for ownership verification (M1), or ('', 0) if unavailable."""
    if os.name != 'nt' or not pid:
        return ('', 0)
    try:
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        k32.OpenProcess.restype = wt.HANDLE
        k32.CloseHandle.argtypes = [wt.HANDLE]
        k32.CloseHandle.restype = wt.BOOL
        h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ('', 0)
        try:
            buf = ctypes.create_unicode_buffer(1024)
            sz = wt.DWORD(1024)
            exe_name = ''
            try:
                k32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
                k32.QueryFullProcessImageNameW.restype = wt.BOOL
                if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(sz)):
                    exe_name = Path(buf.value).name.lower()
            except Exception:
                pass
            ct = wt.FILETIME()
            et = wt.FILETIME()
            kt = wt.FILETIME()
            ut = wt.FILETIME()
            ctime = 0
            try:
                k32.GetProcessTimes.argtypes = [wt.HANDLE, ctypes.POINTER(wt.FILETIME), ctypes.POINTER(wt.FILETIME),
                                                ctypes.POINTER(wt.FILETIME), ctypes.POINTER(wt.FILETIME)]
                k32.GetProcessTimes.restype = wt.BOOL
                if k32.GetProcessTimes(h, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)):
                    ctime = (int(ct.dwHighDateTime) << 32) | int(ct.dwLowDateTime)
            except Exception:
                pass
            return (exe_name, ctime)
        finally:
            k32.CloseHandle(h)
    except Exception:
        return ('', 0)


def _is_candidate_game_window(title, rect, game_name=''):
    low = (title or '').strip().lower()
    if not low or any(tok in low for tok in _SKIP_WINDOW_TITLES):
        return False
    _, _, rw, rh = rect
    if rw < 360 or rh < 220:
        return False
    return True


class GamingRoomManager:
    """Manages the active Gaming Room, player seats (P1..P4 + Spectators), game library, and ViGEmBus pool."""

    def __init__(self, root_path, read_json, write_json, gamepad_pool, list_monitors_fn):
        self.root = Path(root_path)
        self._play_session = None
        self.lib_path = self.root / 'gaming_library.json'
        self.icon_cache_dir = self.root / 'game_icons'
        self._read = read_json
        self._write = write_json
        self.pool = gamepad_pool
        self._list_monitors = list_monitors_fn
        self.lock = threading.RLock()

        # Room state
        self.room_id = ''
        self.active = False
        self.mode = 'multiplayer'   # 'single' or 'multiplayer'
        self.state = 'idle'         # 'idle', 'lobby', 'playing'
        self.monitor = 'monitor:1'  # Default to Monitor 2 when available!
        self.max_slots = 2          # 1..4 active Xbox 360 controllers plugged into Windows
        self.locked_no_touch = True
        self.game_name = ''
        self.game_path = ''
        self.game_pid = 0
        self.created_at = 0.0
        self.controllers_ready = False
        self.remote_gpu_boost = True
        self.swap_primary_display = False  # Keep M1 (RTX) Primary so Optimus DX12 games (Elden Ring) never crash with 0xc0000005; move borderless window to M2!
        self.allow_kbd_fallback = False    # Disabled by default in Gaming Rooms (C3); opt-in P1 only
        self._gpu_prof = None
        self._watch_gen = 0
        self._relocate_gen = 0
        self._tearing_down = False
        self._tracked_pids = set()
        self._tracked_procs = {}    # pid -> (exe_name_lower, create_time) for M1 PID-reuse protection
        self._tracked_hwnds = set()
        self._tracked_exe = ''
        self._seat_gen = {1: 0, 2: 0, 3: 0, 4: 0}
        self._dispatch_locks = {1: threading.Lock(), 2: threading.Lock(), 3: threading.Lock(), 4: threading.Lock()}
        self._last_gp_seq = {}      # (device_id, seat, seat_gen) -> (epoch, last_seq, last_mono) (I1)

        # Players: device_id -> dict
        self.players = {}
        # Active WebSocket rumble listeners: device_id -> list of callable(large, small) (ref-counted for dual WS!)
        self._rumble_sinks = {}
        # Active WebSocket room event listeners: conn_id -> callable(event_dict)
        self._event_sinks = {}

        # Load pinned game library
        raw_lib = self._read(self.lib_path, [])
        self.library = raw_lib if isinstance(raw_lib, list) else []

        # Crash-recovery: if PC crashed while Remote RTX Profile was applied, restore native defaults now!
        if (self.root / 'remote_gpu_backup.json').is_file():
            try:
                self._gpu_profile().recover_if_dirty()
            except Exception:
                pass

        # Hook ViGEmBus force-feedback rumble -> route straight to whichever player owns `slot`!
        self.pool.set_rumble_callback(self._on_slot_rumble)

    def _gpu_profile(self):
        if self._gpu_prof is None:
            import remote_gpu_profile as rgp
            self._gpu_prof = rgp.RemoteGpuProfileManager(self.root)
        return self._gpu_prof

    def _pick_default_monitor(self):
        try:
            mons = self._list_monitors() or []
            if len(mons) >= 2:
                return 'monitor:1'
        except Exception:
            pass
        return 'monitor:0'

    def _on_slot_rumble(self, slot, large_motor, small_motor):
        target_sinks = []
        with self.lock:
            for dev_id, p in self.players.items():
                if p.get('seat') == slot:
                    sinks = self._rumble_sinks.get(dev_id) or []
                    if sinks:
                        target_sinks = [sinks[-1]]  # Deliver once to latest live socket for this player
                    break
        for fn in target_sinks:
            try:
                fn(large_motor, small_motor)
            except Exception:
                pass

    def register_rumble_sink(self, device_id, sink_fn):
        if not device_id or sink_fn is None:
            return
        did = str(device_id)
        with self.lock:
            lst = self._rumble_sinks.setdefault(did, [])
            if sink_fn not in lst:
                lst.append(sink_fn)

    def unregister_rumble_sink(self, device_id, sink_fn=None):
        if not device_id:
            return
        did = str(device_id)
        with self.lock:
            if sink_fn is None:
                self._rumble_sinks.pop(did, None)
            else:
                lst = self._rumble_sinks.get(did)
                if lst:
                    try:
                        lst.remove(sink_fn)
                    except ValueError:
                        pass
                    if not lst:
                        self._rumble_sinks.pop(did, None)

    def register_event_sink(self, conn_id, sink_fn):
        with self.lock:
            self._event_sinks[conn_id] = sink_fn

    def unregister_event_sink(self, conn_id):
        with self.lock:
            self._event_sinks.pop(conn_id, None)

    def _broadcast_event(self, payload):
        with self.lock:
            sinks = list(self._event_sinks.values())
        for fn in sinks:
            try:
                fn(payload)
            except Exception:
                pass

    # -------------------- Game Library, Shortcut Resolver & Icons --------------------

    def _catalog(self):
        import game_catalog as gc
        return gc

    def quick_folders(self):
        return self._catalog().quick_game_folders()

    def scan_games(self, limit=40):
        gc = self._catalog()
        found = gc.scan_installed_games(limit=limit)
        for g in found:
            png = gc.get_cached_icon_png(g['path'], self.icon_cache_dir,
                                         icon_path=g.get('icon_path', ''),
                                         icon_index=g.get('icon_index', 0))
            g['has_icon'] = bool(png)
        return found

    def get_icon_png(self, item_id='', path_str=''):
        gc = self._catalog()
        target_path = str(path_str or '').strip()
        icon_path = ''
        icon_index = 0
        if item_id:
            with self.lock:
                match = next((x for x in self.library if x.get('id') == item_id), None)
            if match:
                target_path = match.get('path', '') or target_path
                icon_path = match.get('icon_path', '')
                icon_index = int(match.get('icon_index', 0) or 0)
        if not target_path:
            return None
        return gc.get_cached_icon_png(target_path, self.icon_cache_dir,
                                      icon_path=icon_path, icon_index=icon_index)

    def test_rumble(self, device_id):
        """Send a crisp 350ms test vibration to the player's phone and verify their controller seat."""
        did = str(device_id or '').strip()
        with self.lock:
            sink = self._rumble_sinks.get(did)
            p = self.players.get(did)
            seat = int(p.get('seat', 0)) if p else (1 if not self.active else 0)
        if sink is not None:
            def _pulse():
                try:
                    sink(210, 140)
                    time.sleep(0.32)
                    sink(0, 0)
                except Exception:
                    pass
            threading.Thread(target=_pulse, daemon=True).start()
        return {'ok': True, 'seat': seat, 'vibrating': sink is not None}

    # Called with self.lock held. Keep the original item ID even if room
    # settings or the selected game change before the session closes.
    def track_play(self, path=''):
        previous = self._play_session
        self._play_session = None
        now = time.monotonic()
        changed = False
        for item in self.library:
            if previous and item.get('id') == previous[0]:
                item['play_seconds'] = self._elapsed_play(item, previous, now)
                changed = True
            if path and os.path.normcase(item.get('path', '')) == os.path.normcase(path):
                self._play_session = (item['id'], now)
                item['last_played'] = time.time()
                changed = True
        if changed:
            try:
                self._write(self.lib_path, self.library)
            except OSError:
                logging.exception('Unable to save gaming session time')

    @staticmethod
    def _elapsed_play(item, session, now):
        return int(item.get('play_seconds') or 0) + max(0, int(now - session[1]))

    def _library_snapshot(self):
        session = self._play_session
        now = time.monotonic()
        return [dict(item, play_seconds=self._elapsed_play(item, session, now))
                if session and session[0] == item.get('id') else dict(item)
                for item in self.library]

    def list_library(self):
        with self.lock:
            return list(self.library)

    def add_to_library(self, path_str, name=''):
        p = Path(str(path_str or '').strip())
        if not p.is_file():
            raise ValueError('Game file not found on PC')
        ext = p.suffix.lower()
        if ext not in ('.exe', '.lnk', '.url', '.bat', '.cmd'):
            raise ValueError('Select a game executable or shortcut (.exe, .lnk, .url)')
        gc = self._catalog()
        meta = gc.resolve_shortcut(str(p))
        raw_name = str(name or '').strip()
        if not raw_name or raw_name.lower() == p.stem.lower() or '- shortcut' in raw_name.lower():
            clean_name = str(meta.get('name') or raw_name or p.stem).strip()[:80] or p.stem
        else:
            clean_name = raw_name[:80]
        png = gc.get_cached_icon_png(str(p), self.icon_cache_dir,
                                     icon_path=meta.get('icon_path', ''),
                                     icon_index=meta.get('icon_index', 0))
        with self.lock:
            for item in self.library:
                if str(item.get('path', '')).lower() == str(p).lower():
                    item['name'] = clean_name
                    item['target'] = meta.get('target', str(p))
                    item['arguments'] = meta.get('arguments', '')
                    item['working_dir'] = meta.get('working_dir', str(p.parent))
                    item['kind'] = meta.get('kind', 'exe')
                    item['icon_path'] = meta.get('icon_path', '')
                    item['icon_index'] = int(meta.get('icon_index', 0) or 0)
                    item['has_icon'] = bool(png)
                    self._write(self.lib_path, self.library)
                    return item
            item = {
                'id': secrets.token_hex(6),
                'name': clean_name,
                'path': str(p),
                'target': meta.get('target', str(p)),
                'arguments': meta.get('arguments', ''),
                'working_dir': meta.get('working_dir', str(p.parent)),
                'kind': meta.get('kind', 'exe'),
                'icon_path': meta.get('icon_path', ''),
                'icon_index': int(meta.get('icon_index', 0) or 0),
                'has_icon': bool(png),
                'added_at': time.time(),
            }
            self.library.append(item)
            self._write(self.lib_path, self.library)
            return item

    def remove_from_library(self, item_id):
        with self.lock:
            self.library = [x for x in self.library if x.get('id') != item_id]
            self._write(self.lib_path, self.library)
            return {'ok': True}

    # -------------------- Room Lifecycle --------------------

    def open_room(self, admin_device_id, admin_name='Host (Admin)', mode='multiplayer',
                  monitor='', max_slots=2, game_path='', game_name='', remote_gpu_boost=None):
        with self.lock:
            self.room_id = secrets.token_hex(4).upper()
            self.active = True
            self.mode = 'single' if str(mode).lower() == 'single' else 'multiplayer'
            self.track_play()
            self.state = 'lobby'
            self.max_slots = 1 if self.mode == 'single' else max(2, min(4, int(max_slots or 2)))
            self.monitor = str(monitor or '').strip() or self._pick_default_monitor()
            if not (self.monitor.startswith('monitor:') or self.monitor == 'vm:gaming'):
                self.monitor = self._pick_default_monitor()
            self.locked_no_touch = True
            if remote_gpu_boost is not None:
                self.remote_gpu_boost = bool(remote_gpu_boost)
            self.game_path = str(game_path or '').strip()
            self.game_name = str(game_name or (Path(self.game_path).stem if self.game_path else '')).strip()
            self.game_pid = 0
            self._watch_gen += 1
            self._tracked_pids.clear()
            self._tracked_procs.clear()
            self._tracked_hwnds.clear()
            self._tracked_exe = ''
            self._last_gp_seq.clear()
            for s_k in self._seat_gen:
                self._seat_gen[s_k] += 1
            self.created_at = time.time()
            self.controllers_ready = False
            self.players = {}
            did = str(admin_device_id or 'admin')
            self.players[did] = {
                'id': did,
                'name': str(admin_name or 'Host (Admin)')[:50],
                'is_admin': True,
                'seat': 1,
                'controller_type': 'none',
                'controller_name': '',
                'ready': False,
                'ping_ms': 0,
                'last_seen': time.time(),
                'last_seen_mono': time.monotonic(),
            }
        # Pre-plug requested Xbox 360 controllers right away so Windows sees them before game starts!
        # When targeting headless vm:gaming, controllers live inside the VM — never plug zombie controllers on Host!
        if self.monitor == 'vm:gaming':
            prep = {'mode': 'vm', 'xinput_ready': True, 'plugged_slots': []}
        else:
            prep = self.prepare_controllers()
        self._broadcast_event({'type': 'gaming_room_update', 'room': self.snapshot()})
        return {'ok': True, 'room': self.snapshot(), 'controllers': prep}

    def join_player(self, device_id, name='Player', is_admin=False, controller_type='', controller_name=''):
        did = str(device_id or '').strip()
        if not did:
            raise ValueError('Missing device identity')
        with self.lock:
            if not self.active:
                raise ValueError('No active Gaming Room on this PC')
            now = time.time()
            existing = self.players.get(did)
            if existing is not None:
                if name:
                    existing['name'] = str(name)[:50]
                if controller_type:
                    existing['controller_type'] = str(controller_type)[:20]
                if controller_name:
                    existing['controller_name'] = str(controller_name)[:60]
                existing['last_seen'] = now
                existing['last_seen_mono'] = time.monotonic()
                snap = self.snapshot(for_device_id=did)
            else:
                # Assign next free active Xbox slot (1..max_slots), else Spectator (0)
                used_seats = {p['seat'] for p in self.players.values() if p.get('seat', 0) > 0}
                assigned = 0
                for s in range(1, self.max_slots + 1):
                    if s not in used_seats:
                        assigned = s
                        break
                self.players[did] = {
                    'id': did,
                    'name': str(name or 'Gaming Buddy')[:50],
                    'is_admin': bool(is_admin),
                    'seat': assigned,
                    'controller_type': str(controller_type or 'none')[:20],
                    'controller_name': str(controller_name or '')[:60],
                    'ready': False,
                    'ping_ms': 0,
                    'last_seen': now,
                    'last_seen_mono': time.monotonic(),
                }
                snap = self.snapshot(for_device_id=did)
        self._broadcast_event({'type': 'gaming_room_update', 'room': self.snapshot()})
        return {'ok': True, 'room': snap}

    def update_player_controller(self, device_id, controller_type=None, controller_name=None,
                                 ready=None, ping_ms=None):
        did = str(device_id or '').strip()
        with self.lock:
            p = self.players.get(did)
            if not p:
                return None
            if controller_type is not None:
                p['controller_type'] = str(controller_type)[:20]
            if controller_name is not None:
                p['controller_name'] = str(controller_name)[:60]
            if ready is not None:
                p['ready'] = bool(ready)
            if ping_ms is not None:
                p['ping_ms'] = max(0, int(ping_ms))
            p['last_seen'] = time.time()
            p['last_seen_mono'] = time.monotonic()
            snap = self.snapshot()
        self._broadcast_event({'type': 'gaming_room_update', 'room': snap})
        return snap

    def assign_seat(self, device_id, new_seat):
        """Instant 0.1ms Virtual Seat Hot-Swap with single-player guard (F6) and atomic generation bump (C4)."""
        did = str(device_id or '').strip()
        seat = int(new_seat)
        if seat < 0 or seat > 4:
            raise ValueError('Seat must be 0 (Spectator) or 1..4')
        with self.lock:
            if not self.active:
                raise ValueError('No active Gaming Room')
            if self.mode == 'single' and seat > 1:
                raise ValueError('Single-player mode allows only Seat 1 (P1); switch to Multiplayer first')
            player = self.players.get(did)
            if not player:
                raise ValueError('Player not found in Gaming Room')
            if seat > self.max_slots:
                self.max_slots = seat
            old_seat = int(player.get('seat', 0))
            if old_seat == seat:
                return {'ok': True, 'room': self.snapshot()}
            occupant = None
            if seat > 0:
                for oid, op in self.players.items():
                    if oid != did and op.get('seat') == seat:
                        occupant = op
                        break
            affected = sorted({s for s in (old_seat, seat) if s > 0})
            for s_k in affected:
                self._seat_gen[s_k] = self._seat_gen.get(s_k, 0) + 1
            player['seat'] = seat
            if occupant is not None:
                occupant['seat'] = old_seat
            # Clear stale sequence entries for affected slots
            for k in [k for k in self._last_gp_seq if k[1] in affected]:
                self._last_gp_seq.pop(k, None)
            snap = self.snapshot()
        # Reset affected slots under their dispatch locks so no in-flight route_gamepad lands post-swap (C4)
        for s_k in affected:
            with self._dispatch_locks[s_k]:
                if s_k == seat:
                    self.pool.ensure_slot(s_k)
                self.pool.reset_slot(s_k)
        self._broadcast_event({'type': 'gaming_room_update', 'room': snap})
        return {'ok': True, 'room': snap}

    def kick_player(self, device_id):
        did = str(device_id or '').strip()
        old_seat = 0
        with self.lock:
            p = self.players.pop(did, None)
            if p and p.get('seat', 0) > 0:
                old_seat = int(p['seat'])
                self._seat_gen[old_seat] = self._seat_gen.get(old_seat, 0) + 1
            for k in [k for k in self._last_gp_seq if k[0] == did]:
                self._last_gp_seq.pop(k, None)
            self._rumble_sinks.pop(did, None)
            snap = self.snapshot()
        if old_seat > 0:
            with self._dispatch_locks[old_seat]:
                self.pool.reset_slot(old_seat)
        self._broadcast_event({'type': 'gaming_room_update', 'room': snap})
        return {'ok': True, 'room': snap}

    def _evict_seats_above_limit_unlocked(self):
        """Move any seated players above self.max_slots to spectator and return their old slot numbers."""
        evicted_slots = []
        for p in self.players.values():
            s = int(p.get('seat', 0))
            if s > self.max_slots:
                evicted_slots.append(s)
                p['seat'] = 0
                self._seat_gen[s] = self._seat_gen.get(s, 0) + 1
        return evicted_slots

    def set_room_config(self, monitor=None, max_slots=None, mode=None, locked_no_touch=None,
                        game_path=None, game_name=None, remote_gpu_boost=None, swap_primary_display=None):
        evicted_slots = []
        switched_to_vm = False
        with self.lock:
            if not self.active:
                raise ValueError('No active Gaming Room')
            prev_mon = self.monitor
            if mode is not None:
                self.mode = 'single' if str(mode).lower() == 'single' else 'multiplayer'
                if self.mode == 'single':
                    self.max_slots = 1
            if monitor is not None and (str(monitor).startswith('monitor:') or str(monitor) == 'vm:gaming'):
                self.monitor = str(monitor)
                if self.monitor == 'vm:gaming' and prev_mon != 'vm:gaming':
                    switched_to_vm = True
                    self.controllers_ready = False
            if max_slots is not None:
                self.max_slots = 1 if self.mode == 'single' else max(1, min(4, int(max_slots)))
            evicted_slots = self._evict_seats_above_limit_unlocked()
            if locked_no_touch is not None:
                self.locked_no_touch = bool(locked_no_touch)
            if remote_gpu_boost is not None:
                self.remote_gpu_boost = bool(remote_gpu_boost)
            if swap_primary_display is not None:
                self.swap_primary_display = bool(swap_primary_display)
            if game_path is not None:
                self.game_path = str(game_path).strip()
                if not game_name and self.game_path:
                    self.game_name = Path(self.game_path).stem
            if game_name is not None:
                self.game_name = str(game_name).strip()[:80]
            snap = self.snapshot()
        for old_slot in evicted_slots:
            with self._dispatch_locks[old_slot]:
                self.pool.reset_slot(old_slot)
        if switched_to_vm:
            self.pool.unplug_all()
        self._broadcast_event({'type': 'gaming_room_update', 'room': snap})
        return {'ok': True, 'room': snap}

    def prepare_controllers(self, count=None):
        """Plug in all virtual Xbox 360 controllers FIRST so games detect P1..P4 on launch!"""
        with self.lock:
            n = int(count) if count is not None else max(1, self.max_slots)
            n = 1 if self.mode == 'single' else max(1, min(4, n))
            self.max_slots = n
            evicted_slots = self._evict_seats_above_limit_unlocked()
        for old_slot in evicted_slots:
            with self._dispatch_locks[old_slot]:
                self.pool.reset_slot(old_slot)
        res = self.pool.prepare_slots(n)
        with self.lock:
            self.controllers_ready = bool(res.get('xinput_ready'))
            snap = self.snapshot()
        self._broadcast_event({'type': 'gaming_room_update', 'room': snap})
        return res

    @staticmethod
    def _parse_monitor_idx(mon_str, default=0):
        s = str(mon_str or '').strip()
        if s.startswith('monitor:'):
            try:
                return max(0, int(s.split(':', 1)[1]))
            except ValueError:
                return int(default)
        return int(default)

    def launch_and_start(self, game_path='', game_name='', arguments='', working_dir=''):
        """Validate game path first (F7), prepare controllers, launch onto target monitor with strict ownership (M1)."""
        with self.lock:
            if not self.active:
                raise ValueError('Open a Gaming Room first')
            prev_state = self.state
            gp = str(game_path or self.game_path or '').strip()
            gn = str(game_name or self.game_name or (Path(gp).stem if gp else '')).strip()
            target_mon_idx = self._parse_monitor_idx(self.monitor, default=0)
            slots_needed = self.max_slots

        # F7: Validate game path & resolved shortcut BEFORE mutating state, display, or GPU profile!
        p = None
        meta = {}
        if gp:
            p = Path(gp)
            # If launching a host-shared game over Hyper-V UNC (\\<gw>\FarmBotGames\...) inside Gaming VM,
            # authenticate this interactive logon session BEFORE calling p.is_file() (which otherwise raises WinError 1326!).
            if os.name == 'nt' and gp.startswith('\\\\'):
                parts = [seg for seg in gp.lstrip('\\').split('\\') if seg]
                if len(parts) >= 2 and parts[1].lower() == 'farmbotgames':
                    share_root = f'\\\\{parts[0]}\\{parts[1]}'
                    need_auth = False
                    try:
                        need_auth = not p.is_file()
                    except OSError:
                        need_auth = True
                    if need_auth:
                        # Clear any stale conflicting SMB session first (prevents Error 1219)
                        try:
                            subprocess.run(
                                ['net', 'use', share_root, '/delete', '/y'],
                                capture_output=True, text=True, timeout=4,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000),
                            )
                        except Exception:
                            pass
                        for user_fmt in (f'{parts[0]}\\vmshare', 'vmshare'):
                            try:
                                r_net = subprocess.run(
                                    ['net', 'use', share_root, f'/user:{user_fmt}', 'FarmBotVM123!'],
                                    capture_output=True, text=True, timeout=6,
                                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000),
                                )
                                if r_net.returncode == 0:
                                    break
                            except Exception:
                                pass
            if not p.is_file():
                raise ValueError(f'Game file not found: {gp}')
            meta = self._catalog().resolve_shortcut(str(p))
            if p.suffix.lower() == '.lnk':
                rt = meta.get('target') or ''
                if rt and rt.lower().endswith('.exe') and not Path(rt).is_file():
                    raise ValueError(f'Shortcut target executable not found: {rt}')

        with self.lock:
            if gp:
                self.game_path = gp
                self.game_name = gn
            self.state = 'launching'

        gpu_applied = False
        primary_swapped_here = False
        try:
            # 1. Guarantee all virtual Xbox 360 controllers are plugged BEFORE starting the game!
            prep = self.pool.prepare_slots(slots_needed)
            with self.lock:
                self.controllers_ready = bool(prep.get('xinput_ready'))

            # 2. Apply Remote-Only NVIDIA RTX & Windows High-Performance Profile (auto-restores on game exit/end!)
            if os.name == 'nt' and gp and self.remote_gpu_boost:
                try:
                    self._gpu_profile().apply(fps_cap=60)
                    gpu_applied = True
                except Exception:
                    pass

            # 3. Only swap Windows Primary to Monitor 2 when explicitly opted in (`swap_primary_display=True`).
            if os.name == 'nt' and target_mon_idx > 0 and self.swap_primary_display:
                try:
                    import fast_capture as _fc
                    mons_pre = self._list_monitors() or []
                    if 0 <= target_mon_idx < len(mons_pre) and not mons_pre[target_mon_idx].get('primary'):
                        sw = _fc.set_primary_monitor(target_mon_idx)
                        if sw.get('changed'):
                            primary_swapped_here = True
                            if hasattr(_fc, 'wait_for_dxgi_ready'):
                                _fc.wait_for_dxgi_ready(target_mon_idx, timeout=2.0)
                            else:
                                time.sleep(0.45)
                except Exception:
                    pass

            # 4. Launch the game executable/shortcut (resolving .lnk/.url cleanly!) and watch for exit!
            launched = False
            if gp:
                before_hwnds = set(_enum_visible_top_windows().keys())
                if os.name == 'nt':
                    ext = p.suffix.lower()
                    resolved_target = meta.get('target') or ''
                    resolved_cwd = str(working_dir or meta.get('working_dir') or str(p.parent))
                    resolved_args = str(arguments or meta.get('arguments') or '')
                    proc = None
                    if ext == '.lnk' and resolved_target and Path(resolved_target).is_file() and Path(resolved_target).suffix.lower() == '.exe':
                        import shlex as _shlex
                        argv = [resolved_target] + (_shlex.split(resolved_args, posix=False) if resolved_args else [])
                        cwd = resolved_cwd if Path(resolved_cwd).is_dir() else str(Path(resolved_target).parent)
                        proc = _spawn_external_game_isolated(argv, cwd=cwd)
                        proc_pid = proc.pid
                    elif ext in ('.lnk', '.url'):
                        os.startfile(str(p))
                        proc_pid = 0
                    else:
                        import shlex as _shlex
                        argv = [str(p)] + (_shlex.split(resolved_args, posix=False) if resolved_args else [])
                        cwd = resolved_cwd if Path(resolved_cwd).is_dir() else str(p.parent)
                        proc = _spawn_external_game_isolated(argv, cwd=cwd)
                        proc_pid = proc.pid
                    if proc_pid:
                        def _audit_child_dlls(pid_chk=proc_pid):
                            time.sleep(2.5)
                            verify_child_dlls(pid_chk)
                        threading.Thread(target=_audit_child_dlls, daemon=True).start()
                    launched = True
                    exe_cand = Path(resolved_target).name if resolved_target else p.name
                    tracked_exe_low = exe_cand.lower() if exe_cand.lower().endswith('.exe') else ''
                    with self.lock:
                        self.game_pid = proc_pid
                        self._watch_gen += 1
                        self._relocate_gen += 1
                        my_watch_gen = self._watch_gen
                        my_relocate_gen = self._relocate_gen
                        self._tracked_pids = {proc_pid} if proc_pid else set()
                        self._tracked_procs = ({proc_pid: _get_process_identity(proc_pid)} if proc_pid else {})
                        self._tracked_hwnds = set()
                        self._tracked_exe = exe_cand if exe_cand.lower().endswith('.exe') else ''
                    tracked = {'pids': set(self._tracked_pids), 'hwnds': set(), 'seen_game': False}
                    game_tokens = [tok for tok in (gn.lower().replace('-', ' ').replace('_', ' ').split()) if len(tok) >= 3]

                    def _matches_launched_game(hwnd, wpid, wtitle):
                        """Strict M1 ownership check: never adopt unrelated newly opened windows like Notepad!"""
                        if proc_pid and wpid == proc_pid:
                            return True, 3
                        if wpid and wpid in tracked['pids']:
                            return True, 3
                        if tracked_exe_low and wpid:
                            p_exe, _ = _get_process_identity(wpid)
                            if p_exe and p_exe == tracked_exe_low:
                                return True, 3
                        title_low = (wtitle or '').lower()
                        is_new = hwnd not in before_hwnds
                        # Title match requires ALL meaningful tokens (or exact game name) AND a newly created window
                        # when proc_pid was unknown (e.g. .url launcher), never an unrelated editor sharing 1 word!
                        if game_tokens and is_new:
                            gn_low = gn.lower().strip()
                            if (gn_low and gn_low in title_low) or (len(game_tokens) >= 2 and all(t in title_low for t in game_tokens)):
                                return True, 2
                        return False, 0

                    def _relocate():
                        deadline = time.monotonic() + 45.0
                        moved_hwnds = {}
                        last_move_at = 0.0
                        while time.monotonic() < deadline and self._relocate_gen == my_relocate_gen:
                            time.sleep(0.45)
                            if self._relocate_gen != my_relocate_gen:
                                return
                            mons_now = self._list_monitors() or []
                            with self.lock:
                                cur_mon_idx = self._parse_monitor_idx(self.monitor, default=target_mon_idx)
                            target_mon = mons_now[cur_mon_idx] if 0 <= cur_mon_idx < len(mons_now) else (mons_now[0] if mons_now else None)
                            if target_mon is None:
                                continue
                            cur = _enum_visible_top_windows()
                            candidates = []
                            for hwnd, (wpid, wtitle, wrect) in cur.items():
                                if not _is_candidate_game_window(wtitle, wrect, gn):
                                    continue
                                owned, priority = _matches_launched_game(hwnd, wpid, wtitle)
                                if not owned:
                                    continue
                                tracked['hwnds'].add(hwnd)
                                if wpid:
                                    tracked['pids'].add(wpid)
                                    with self.lock:
                                        self._tracked_pids.add(wpid)
                                        if wpid not in self._tracked_procs:
                                            self._tracked_procs[wpid] = _get_process_identity(wpid)
                                        self._tracked_hwnds.add(hwnd)
                                tracked['seen_game'] = True
                                if _is_on_monitor(wrect, target_mon):
                                    moved_hwnds[hwnd] = time.monotonic()
                                    continue
                                area = wrect[2] * wrect[3]
                                candidates.append((priority, area, hwnd, wtitle))
                            if candidates:
                                candidates.sort(reverse=True)
                                _, _, best_hwnd, best_title = candidates[0]
                                ok_mv = _move_window_to_monitor(best_hwnd, target_mon)
                                rect_after = _window_rect(best_hwnd)
                                if not ok_mv and _is_on_monitor(rect_after, target_mon):
                                    ok_mv = True
                                ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]
                                sys.stderr.write(f'[{ts}] [gaming_room] relocate "{best_title}" -> {target_mon.get("name")} ok={ok_mv} rect={rect_after}\n')
                                if ok_mv:
                                    moved_hwnds[best_hwnd] = time.monotonic()
                                    last_move_at = time.monotonic()
                                else:
                                    last_move_at = 0.0
                            elif last_move_at and (time.monotonic() - last_move_at) >= 35.0:
                                return

                    def _pid_alive(pid):
                        if not pid:
                            return False
                        try:
                            k32 = ctypes.windll.kernel32
                            k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
                            k32.OpenProcess.restype = wt.HANDLE
                            k32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
                            k32.GetExitCodeProcess.restype = wt.BOOL
                            k32.CloseHandle.argtypes = [wt.HANDLE]
                            k32.CloseHandle.restype = wt.BOOL
                            h = k32.OpenProcess(0x1000, False, int(pid))
                            if not h:
                                return False
                            try:
                                code = wt.DWORD(0)
                                return bool(k32.GetExitCodeProcess(h, ctypes.byref(code)) and code.value == 259)
                            finally:
                                k32.CloseHandle(h)
                        except Exception:
                            return False

                    def _watch_game_exit():
                        """Auto-restore Primary + Native RTX Profile as soon as the launched game closes."""
                        u32 = ctypes.windll.user32
                        u32.IsWindow.argtypes = [wt.HWND]
                        u32.IsWindow.restype = wt.BOOL
                        started_at = time.monotonic()
                        gone_streak = 0
                        while self._watch_gen == my_watch_gen:
                            time.sleep(1.5)
                            if self._watch_gen != my_watch_gen:
                                return
                            alive = False
                            if proc is not None and proc.poll() is None:
                                alive = True
                                tracked['seen_game'] = True
                            if not alive:
                                for pid in list(tracked['pids']):
                                    if _pid_alive(pid):
                                        alive = True
                                        tracked['seen_game'] = True
                                        break
                            if not alive:
                                for hw in list(tracked['hwnds']):
                                    if u32.IsWindow(hw):
                                        alive = True
                                        tracked['seen_game'] = True
                                        break
                            if not alive and (tracked_exe_low or game_tokens):
                                cur_w = _enum_visible_top_windows()
                                for hw, (wpid, wtitle, wrect) in cur_w.items():
                                    if _is_candidate_game_window(wtitle, wrect, gn):
                                        owned, _ = _matches_launched_game(hw, wpid, wtitle)
                                        if owned:
                                            tracked['hwnds'].add(hw)
                                            if wpid:
                                                tracked['pids'].add(wpid)
                                                with self.lock:
                                                    self._tracked_pids.add(wpid)
                                                    if wpid not in self._tracked_procs:
                                                        self._tracked_procs[wpid] = _get_process_identity(wpid)
                                                    self._tracked_hwnds.add(hw)
                                            tracked['seen_game'] = True
                                            alive = True
                                            break
                            if alive:
                                gone_streak = 0
                                continue
                            if not tracked['seen_game'] and (time.monotonic() - started_at) < 25.0:
                                continue
                            gone_streak += 1
                            if gone_streak >= 2:
                                try:
                                    import fast_capture as _fc
                                    _fc.restore_primary_monitor()
                                except Exception:
                                    pass
                                try:
                                    self._gpu_profile().restore()
                                except Exception:
                                    pass
                                with self.lock:
                                    if self._watch_gen != my_watch_gen:
                                        return
                                    self.game_pid = 0
                                    self._tracked_pids.clear()
                                    self._tracked_procs.clear()
                                    self._tracked_hwnds.clear()
                                    if self.active and self.state == 'playing':
                                        self.track_play()
                                        self.state = 'lobby'
                                    snap_after = self.snapshot()
                                self._broadcast_event({'type': 'gaming_room_update', 'room': snap_after})
                                return

                    threading.Thread(target=_relocate, daemon=True).start()
                    threading.Thread(target=_watch_game_exit, daemon=True).start()

            with self.lock:
                self.track_play(gp if launched else '')
                self.state = 'playing'
                snap = self.snapshot()
            self._broadcast_event({'type': 'gaming_room_start', 'room': snap})
            return {'ok': True, 'launched': launched, 'controllers': prep, 'room': snap}
        except Exception:
            # F7 rollback: undo display swap, GPU profile, and state on launch failure!
            if primary_swapped_here:
                try:
                    import fast_capture as _fc
                    _fc.restore_primary_monitor()
                except Exception:
                    pass
            if gpu_applied:
                try:
                    self._gpu_profile().restore()
                except Exception:
                    pass
            with self.lock:
                self.state = prev_state
            raise

    def move_active_game_to_monitor(self, monitor='', swap_primary=None):
        """Authoritative 1-tap manual move (M1+M2): only move verified game windows, cancel stale relocation, update room target."""
        with self.lock:
            mon_str = str(monitor or self.monitor or 'monitor:1')
            if not mon_str.startswith('monitor:'):
                mon_str = self.monitor if str(self.monitor or '').startswith('monitor:') else 'monitor:1'
            gn = self.game_name or ''
            gpid = self.game_pid or 0
            tracked_pids = set(self._tracked_pids)
            if gpid:
                tracked_pids.add(gpid)
            tracked_hwnds = set(self._tracked_hwnds)
            tracked_exe_low = str(self._tracked_exe or '').strip().lower()
            do_swap = self.swap_primary_display if swap_primary is None else bool(swap_primary)
            # Cancel ONLY stale launch relocation loop — keep _watch_game_exit alive for auto-restore!
            self._relocate_gen += 1
        target_mon_idx = self._parse_monitor_idx(mon_str, default=1)
        if os.name == 'nt' and target_mon_idx > 0 and do_swap:
            try:
                import fast_capture as _fc
                mons_pre = self._list_monitors() or []
                if 0 <= target_mon_idx < len(mons_pre) and not mons_pre[target_mon_idx].get('primary'):
                    sw = _fc.set_primary_monitor(target_mon_idx)
                    if sw.get('changed'):
                        if hasattr(_fc, 'wait_for_dxgi_ready'):
                            _fc.wait_for_dxgi_ready(target_mon_idx, timeout=2.0)
                        else:
                            time.sleep(0.35)
            except Exception:
                pass
        mons = self._list_monitors() or []
        if not mons:
            return {'ok': False, 'error': 'No monitors detected'}
        target_mon = mons[target_mon_idx] if 0 <= target_mon_idx < len(mons) else mons[-1]
        cur = _enum_visible_top_windows()
        game_tokens = [tok for tok in (gn.lower().replace('-', ' ').replace('_', ' ').split()) if len(tok) >= 3]
        gn_low = gn.lower().strip()
        already_on_target = False
        ranked = []
        for hwnd, (wpid, wtitle, wrect) in cur.items():
            if not _is_candidate_game_window(wtitle, wrect, gn):
                continue
            tlow = wtitle.lower()
            score = 0
            if wpid and wpid in tracked_pids:
                score += 12
            elif hwnd in tracked_hwnds:
                score += 10
            elif tracked_exe_low and wpid and _get_process_identity(wpid)[0] == tracked_exe_low:
                score += 10
            elif gn_low and gn_low in tlow:
                score += 8
            elif len(game_tokens) >= 2 and all(tok in tlow for tok in game_tokens):
                score += 6
            # M1: Never consider unrelated desktop apps (Notepad, Chrome, VS Code, etc.)!
            if score <= 0:
                continue
            if _is_on_monitor(wrect, target_mon):
                already_on_target = True
                continue
            ranked.append((score, wrect[2] * wrect[3], hwnd, wtitle))
        if not ranked:
            if already_on_target:
                with self.lock:
                    if self.active:
                        self.monitor = mon_str
                    snap = self.snapshot()
                self._broadcast_event({'type': 'gaming_room_update', 'room': snap})
                return {'ok': True, 'moved': False, 'monitor': target_mon['name'], 'message': 'Game window is already on ' + target_mon['name'], 'room': snap}
            return {'ok': False, 'moved': False, 'error': 'No verified game window found to move'}
        ranked.sort(reverse=True)
        _, _, best_hwnd, best_title = ranked[0]
        ok = _move_window_to_monitor(best_hwnd, target_mon)
        snap = None
        if ok:
            with self.lock:
                if self.active:
                    self.monitor = mon_str
                snap = self.snapshot()
            self._broadcast_event({'type': 'gaming_room_update', 'room': snap})
        return {'ok': ok, 'moved': ok, 'title': best_title, 'monitor': target_mon['name'], 'room': snap}

    def restore_primary_display(self):
        """Manually restore Monitor 1 back to Windows Primary Display."""
        res = {'ok': True, 'changed': False}
        if os.name == 'nt':
            try:
                import fast_capture as _fc
                res = _fc.restore_primary_monitor()
            except Exception as exc:
                res = {'ok': False, 'error': str(exc)}
        snap = self.snapshot()
        self._broadcast_event({'type': 'gaming_room_update', 'room': snap})
        return {'ok': bool(res.get('ok', True)), 'changed': bool(res.get('changed', False)), 'room': snap}

    def close_active_game(self, end_session=False):
        """Gracefully close ONLY verified tracked game processes (M1: never close unrelated apps or blind /IM!)."""
        safe_skip_exes = {
            'explorer.exe', 'cmd.exe', 'powershell.exe', 'pwsh.exe', 'conhost.exe', 'notepad.exe',
            'steam.exe', 'epicgameslauncher.exe', 'farmbot5.exe', 'python.exe', 'pythonw.exe',
            'chrome.exe', 'msedge.exe', 'brave.exe', 'firefox.exe', 'code.exe',
        }
        with self.lock:
            self._watch_gen += 1
            pids = set(self._tracked_pids)
            if self.game_pid:
                pids.add(self.game_pid)
            tracked_procs = dict(self._tracked_procs)
            tracked_hwnds = set(self._tracked_hwnds)
            self.game_pid = 0
            self._tracked_pids.clear()
            self._tracked_procs.clear()
            self._tracked_hwnds.clear()
            self._tracked_exe = ''

        killed = 0
        if os.name == 'nt':
            cnw = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
            verified_pids = []
            for pid in sorted(pids):
                if not pid or pid == os.getpid():
                    continue
                cur_exe, cur_ct = _get_process_identity(pid)
                if cur_exe and cur_exe in safe_skip_exes:
                    continue
                expected = tracked_procs.get(pid)
                if expected and expected[1] and cur_ct and cur_ct != expected[1]:
                    # PID was reused by a different process after game exited — skip!
                    continue
                if expected and expected[0] and cur_exe and cur_exe != expected[0]:
                    continue
                verified_pids.append(int(pid))

            # Step 1: Request graceful WM_CLOSE on verified game windows first and allow save flush
            WM_CLOSE = 0x0010
            graceful_exits = 0
            if tracked_hwnds:
                try:
                    u32 = ctypes.windll.user32
                    for hw in list(tracked_hwnds):
                        if u32.IsWindow(wt.HWND(int(hw))):
                            u32.PostMessageW(wt.HWND(int(hw)), WM_CLOSE, 0, 0)
                except Exception:
                    pass

            # Wait up to 8.0s for tracked game processes to flush saves and exit cleanly
            remaining_pids = list(verified_pids)
            if remaining_pids:
                grace_deadline = time.monotonic() + 8.0
                while remaining_pids and time.monotonic() < grace_deadline:
                    still = []
                    for pid in remaining_pids:
                        cur_exe, cur_ct = _get_process_identity(pid)
                        expected = tracked_procs.get(pid)
                        alive = bool(cur_exe)
                        if alive and expected and expected[1] and cur_ct and cur_ct != expected[1]:
                            alive = False
                        if alive:
                            still.append(pid)
                        else:
                            graceful_exits += 1
                    remaining_pids = still
                    if remaining_pids:
                        time.sleep(0.25)

            # Step 2: Force-terminate ONLY verified tracked game PIDs still alive after graceful timeout
            for pid in remaining_pids:
                try:
                    r = subprocess.run(
                        ['taskkill', '/F', '/T', '/PID', str(pid)],
                        capture_output=True, timeout=3, creationflags=cnw,
                    )
                    if r.returncode == 0:
                        killed += 1
                except Exception:
                    pass
            try:
                import fast_capture as _fc
                _fc.restore_primary_monitor()
            except Exception:
                pass
            try:
                self._gpu_profile().restore()
            except Exception:
                pass

        if end_session:
            res = self.end_room()
            res['killed'] = killed
            return res

        with self.lock:
            if self.active and self.state == 'playing':
                self.track_play()
                self.state = 'lobby'
            snap = self.snapshot()
        self._broadcast_event({'type': 'gaming_room_update', 'room': snap})
        return {'ok': True, 'killed': killed, 'room': snap}

    def restore_gpu_profile(self):
        """Manually restore native NVIDIA RTX + Windows Power Plan settings."""
        res = {'ok': True, 'restored': False}
        if os.name == 'nt':
            try:
                res = self._gpu_profile().restore()
            except Exception as exc:
                res = {'ok': False, 'error': str(exc)}
        snap = self.snapshot()
        self._broadcast_event({'type': 'gaming_room_update', 'room': snap})
        return {'ok': bool(res.get('ok', True)), 'restored': bool(res.get('restored', False)), 'room': snap}

    def end_room(self):
        with self.lock:
            self._tearing_down = True
            self.active = False
            self.track_play()
            self.state = 'idle'
            self.monitor = self._pick_default_monitor()
            self.controllers_ready = False
            self.players.clear()
            self._rumble_sinks.clear()
            self.game_pid = 0
            self._watch_gen += 1
            self._relocate_gen += 1
            self._tracked_pids.clear()
            self._tracked_procs.clear()
            self._tracked_hwnds.clear()
            self._tracked_exe = ''
            self._last_gp_seq.clear()
            for s_k in self._seat_gen:
                self._seat_gen[s_k] += 1
        try:
            for s_k in (1, 2, 3, 4):
                with self._dispatch_locks[s_k]:
                    pass
            self.pool.unplug_all()
        finally:
            with self.lock:
                self._tearing_down = False
        if os.name == 'nt':
            try:
                import fast_capture as _fc
                _fc.restore_primary_monitor()
            except Exception:
                pass
            try:
                self._gpu_profile().restore()
            except Exception:
                pass
        snap = self.snapshot()
        self._broadcast_event({'type': 'gaming_room_ended', 'room': snap})
        return {'ok': True, 'room': snap}

    # -------------------- Zero-Delay Gamepad Routing --------------------

    def seat_for_device(self, device_id):
        did = str(device_id or '').strip()
        with self.lock:
            if not self.active:
                return 1
            p = self.players.get(did)
            if p is None:
                return 0
            s = int(p.get('seat', 0))
            return s if (0 < s <= self.max_slots) else 0

    def clear_device_seq(self, device_id):
        """Clear remembered gamepad sequence/epoch for a device on stream disconnect or reconnect."""
        did = str(device_id or '').strip()
        if not did:
            return
        with self.lock:
            for k in [k for k in self._last_gp_seq if k[0] == did]:
                self._last_gp_seq.pop(k, None)

    def route_gamepad(self, device_id, msg, is_admin=False):
        """Ultra-low-latency (<0.2ms) gamepad dispatch with sequence ordering (I1) and atomic seat generation (C4)."""
        did = str(device_id or '').strip()
        raw_seq = msg.get('seq')
        seq = int(raw_seq) & 0xFFFFFFFF if raw_seq is not None else None
        raw_epoch = msg.get('epoch')
        epoch = int(raw_epoch) & 0xFFFFFFFF if raw_epoch is not None else None
        now_mono = time.monotonic()
        with self.lock:
            if self._tearing_down:
                return {'ok': True, 'seat': 0, 'tearing_down': True}
            room_active = self.active
            allow_kbd = (not room_active) or (self.mode == 'single' and self.allow_kbd_fallback)
            if room_active:
                p = self.players.get(did)
                if p is None and is_admin and did:
                    # Auto-seat host/admin if they open a monitor stream while a Gaming Room is active.
                    # In single-player mode, if generic 'admin' placeholder holds Seat 1, transfer Seat 1 to this paired admin device!
                    taken = {int(v.get('seat', 0)) for v in self.players.values() if int(v.get('seat', 0)) > 0}
                    free_seat = next((s for s in range(1, self.max_slots + 1) if s not in taken), 0)
                    if free_seat == 0 and self.max_slots == 1 and 'admin' in self.players and did != 'admin':
                        if int(self.players['admin'].get('seat', 0)) == 1:
                            self.players['admin']['seat'] = 0
                            free_seat = 1
                    p = {
                        'id': did,
                        'name': 'Host (Admin)',
                        'is_admin': True,
                        'seat': free_seat,
                        'ready': True,
                        'controller_type': str(msg.get('source') or 'virtual')[:20],
                        'controller_name': '',
                        'active_buttons': 0,
                        'last_input_at': 0.0,
                        'last_seen': time.time(),
                        'last_seen_mono': now_mono,
                    }
                    self.players[did] = p
                if p is None:
                    return {'ok': False, 'seat': 0, 'error': 'Not seated in Gaming Room'}
                seat = int(p.get('seat', 0))
                if seat > self.max_slots:
                    p['seat'] = 0
                    seat = 0
                p['last_seen'] = time.time()
                p['last_seen_mono'] = now_mono
                btns = int(msg.get('buttons', 0) or 0)
                p['active_buttons'] = btns
                if btns:
                    p['last_input_at'] = time.time()
                if btns and not p.get('ready'):
                    p['ready'] = True
                    if p.get('controller_type') == 'none':
                        p['controller_type'] = str(msg.get('source') or 'physical')[:20]
            else:
                seat = 1
            if seat <= 0:
                return {'ok': True, 'seat': 0, 'spectator': True}
            sgen = self._seat_gen.get(seat, 0)
            if seq is not None:
                sk = (did, seat, sgen)
                prev = self._last_gp_seq.get(sk)
                if prev is not None:
                    prev_epoch, prev_seq, prev_mono = prev
                    # New stream epoch, idle gap (>2s), or fresh low sequence restart (legacy client reconnect) resets sequence baseline!
                    same_stream = (
                        (epoch == prev_epoch)
                        and ((now_mono - prev_mono) <= 2.0)
                        and not (epoch is None and seq <= 4 and prev_seq > 16)
                    )
                    if same_stream:
                        delta = (seq - prev_seq) & 0xFFFFFFFF
                        if delta == 0 or delta >= 0x80000000:
                            return {'ok': True, 'seat': seat, 'stale': True}
                self._last_gp_seq[sk] = (epoch, seq, now_mono)
        with self._dispatch_locks[seat]:
            # Re-verify seat ownership & generation inside dispatch lock so no post-swap/post-end input lands (C4)
            with self.lock:
                if self._tearing_down or self._seat_gen.get(seat, 0) != sgen:
                    return {'ok': True, 'seat': seat, 'stale_seat': True}
                if self.active:
                    p_now = self.players.get(did)
                    if p_now is None or int(p_now.get('seat', 0)) != seat:
                        return {'ok': True, 'seat': seat, 'stale_seat': True}
            try:
                return self.pool.apply_slot_state(
                    seat,
                    buttons=msg.get('buttons', 0),
                    lx=msg.get('lx', 0.0),
                    ly=msg.get('ly', 0.0),
                    rx=msg.get('rx', 0.0),
                    ry=msg.get('ry', 0.0),
                    lt=msg.get('lt', 0.0),
                    rt=msg.get('rt', 0.0),
                    allow_kbd_fallback=allow_kbd,
                )
            except TypeError:
                return self.pool.apply_slot_state(
                    seat,
                    buttons=msg.get('buttons', 0),
                    lx=msg.get('lx', 0.0),
                    ly=msg.get('ly', 0.0),
                    rx=msg.get('rx', 0.0),
                    ry=msg.get('ry', 0.0),
                    lt=msg.get('lt', 0.0),
                    rt=msg.get('rt', 0.0),
                )

    def snapshot(self, for_device_id=''):
        with self.lock:
            plist = sorted(
                self.players.values(),
                key=lambda x: (0 if x.get('seat', 0) > 0 else 1, x.get('seat', 99), x.get('name', '')),
            )
            my_seat = 0
            if for_device_id and str(for_device_id) in self.players:
                my_seat = int(self.players[str(for_device_id)].get('seat', 0))
            primary_swapped = False
            if os.name == 'nt':
                try:
                    import fast_capture as _fc
                    primary_swapped = bool(_fc.get_primary_swap_state().get('swapped'))
                except Exception:
                    pass
            gpu_profile_active = False
            if self._gpu_prof is not None:
                try:
                    gpu_profile_active = bool(self._gpu_prof.status().get('active'))
                except Exception:
                    pass
            return {
                'active': self.active,
                'room_id': self.room_id,
                'mode': self.mode,
                'state': self.state,
                'monitor': self.monitor,
                'max_slots': self.max_slots,
                'locked_no_touch': self.locked_no_touch,
                'remote_gpu_boost': self.remote_gpu_boost,
                'gpu_profile_active': gpu_profile_active,
                'game_name': self.game_name,
                'game_path': self.game_path,
                'controllers_ready': self.controllers_ready,
                'controllers': self.pool.status(),
                'players': [dict(p) for p in plist],
                'my_seat': my_seat,
                'library': self._library_snapshot(),
                'primary_swapped': primary_swapped,
            }
