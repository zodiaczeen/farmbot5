"""Ultra-fast Windows multi-monitor BitBlt, LDPlayer PrintWindow, and multi-monitor input engine.

Zero external packages beyond numpy + cv2 + stdlib ctypes.
Supports Per-Monitor V2 DPI awareness so Monitor 1 (0,0) and Monitor 2 (1920,0)
capture and accept touch/mouse coordinates at full physical 1920x1080 resolution.
"""
import atexit
import ctypes
import ctypes.wintypes as wt
from datetime import datetime
import os
import re
import sys
import threading
import time
import cv2
import numpy as np

_DPI_DONE = False
_TIMER_1MS = False
_GDI_SIGS_DONE = False
_WIN32_LOCK = threading.Lock()
_DISPLAY_AWAKE_REFS = 0
_STABLE_MONITOR_ORDER = []
_SAVED_PRIMARY_DEVICE = ''
_ATEXIT_PRIMARY_REGISTERED = False


def _init_gdi_signatures():
    """Set exact 64-bit Win32 HANDLE argtypes/restypes to prevent signed 32-bit HDC truncation."""
    global _GDI_SIGS_DONE
    if _GDI_SIGS_DONE or os.name != 'nt':
        return
    try:
        u32 = ctypes.windll.user32
        g32 = ctypes.windll.gdi32
        u32.GetDC.argtypes = [wt.HWND]
        u32.GetDC.restype = wt.HDC
        u32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
        u32.ReleaseDC.restype = ctypes.c_int
        u32.PrintWindow.argtypes = [wt.HWND, wt.HDC, wt.UINT]
        u32.PrintWindow.restype = wt.BOOL
        g32.CreateCompatibleDC.argtypes = [wt.HDC]
        g32.CreateCompatibleDC.restype = wt.HDC
        g32.CreateCompatibleBitmap.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int]
        g32.CreateCompatibleBitmap.restype = wt.HBITMAP
        g32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
        g32.SelectObject.restype = wt.HGDIOBJ
        g32.BitBlt.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HDC, ctypes.c_int, ctypes.c_int, wt.DWORD]
        g32.BitBlt.restype = wt.BOOL
        g32.GetDIBits.argtypes = [wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p, ctypes.c_void_p, wt.UINT]
        g32.GetDIBits.restype = ctypes.c_int
        g32.DeleteObject.argtypes = [wt.HGDIOBJ]
        g32.DeleteObject.restype = wt.BOOL
        g32.DeleteDC.argtypes = [wt.HDC]
        g32.DeleteDC.restype = wt.BOOL
        _GDI_SIGS_DONE = True
    except Exception as exc:
        raise RuntimeError('Cannot initialize Windows capture API: ' + str(exc)) from exc


def capture_error(operation):
    """Preserve the actual Windows failure; a BitBlt failure does not prove a lock."""
    code = ctypes.windll.kernel32.GetLastError()
    detail = ctypes.FormatError(code).strip() if code else 'no Windows error code'
    return RuntimeError('{} failed (Win32 {}: {}). Check the host desktop session and permissions; restart the host from Windows if needed.'.format(operation, code, detail))


def _log_dxgi(msg):
    ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]
    sys.stderr.write(f'[{ts}] [fast_capture] {msg}\n')


def _import_dxcam():
    import dxcam
    cam_cls = getattr(dxcam, 'DXCamera', None)
    if cam_cls is not None and not getattr(cam_cls, '_fb_safe_del', False):
        try:
            if not hasattr(cam_cls, 'is_capturing'):
                cam_cls.is_capturing = False
            orig_del = getattr(cam_cls, '__del__', None)
            if callable(orig_del):
                def _safe_del(self):
                    try:
                        if hasattr(self, '_DXCamera__frame_available'):
                            orig_del(self)
                    except Exception:
                        pass
                cam_cls.__del__ = _safe_del

            # CRITICAL: DXCam's stock _on_output_change() spins in an infinite `while True` retry loop
            # on DXGI_ERROR_ACCESS_LOST, hanging the capture thread forever when DXGI returns 0x887A0004!
            # Raise immediately so capture_monitor_dxgi_meta() drops to WGC (2ms) and background recovery handles it.
            def _fail_fast_output_change(self):
                raise RuntimeError('DXGI_ERROR_ACCESS_LOST: output changed')

            cam_cls._on_output_change = _fail_fast_output_change
            cam_cls._fb_safe_del = True
        except Exception:
            pass
    return dxcam


def notify_display_change():
    """Signal all per-monitor DXGI recovery workers that display topology/mode changed."""
    global _DXGI_DISPLAY_GEN
    _DXGI_DISPLAY_GEN += 1
    with _DXGI_WORKERS_GUARD:
        for idx, ev in list(_DXGI_WAKES.items()):
            _DXGI_RETRY_AT.pop(idx, None)
            _DXGI_UNSUPPORTED_STREAK.pop(idx, None)
            _DXGI_TRANSIENT_STREAK.pop(idx, None)
            ev.set()


def reset_capture():
    """Discard stale DXGI & GDI handles and cleanly recreate dxcam's Singleton DXFactory after a Primary switch.

    Strict lock hierarchy: NEVER nest _mon_lock and _DXGI_FACTORY_LOCK.
    """
    global _DXGI_DISPLAY_GEN
    # 1. Release per-monitor cameras under each _mon_lock ONLY (never holding _DXGI_FACTORY_LOCK).
    for midx in list(_DXGI_CAMS.keys()):
        with _mon_lock(midx):
            _release_monitor_dxgi_unlocked(midx)
    _DXGI_LAST.clear()
    _DXGI_LAST_TS.clear()
    _DXGI_RETRY_AT.clear()
    _DXGI_LAST_ERROR.clear()
    _DXGI_UNSUPPORTED_STREAK.clear()
    _DXGI_TRANSIENT_STREAK.clear()
    _DXGI_LAST_TOPO_SIG.clear()
    # 2. Refresh dxcam's singleton DXFactory under _DXGI_FACTORY_LOCK ONLY.
    with _DXGI_FACTORY_LOCK:
        _refresh_dxcam_factory_unlocked()
    # 3. Close WGC sessions under _WGC_LOCK ONLY and bump generation to discard in-flight warmups.
    global _WGC_GEN
    with _WGC_LOCK:
        _WGC_GEN += 1
        for cap in _WGC_CAPS.values():
            try:
                cap.close()
            except Exception:
                pass
        _WGC_CAPS.clear()
        _WGC_RETRY_AT.clear()
    # 4. Close pooled GDI resources under _GDI_POOLS_LOCK ONLY.
    with _GDI_POOLS_LOCK:
        for pool in _GDI_POOLS.values():
            try:
                pool.close()
            except Exception:
                pass
        _GDI_POOLS.clear()
    # 5. Wake any background recovery workers so they re-bind to the new topology.
    notify_display_change()


def set_stream_display_awake(delta):
    """Ref-counted Windows keep-display-awake guard while Live Console is streaming."""
    global _DISPLAY_AWAKE_REFS
    if os.name != 'nt':
        return
    with _WIN32_LOCK:
        _DISPLAY_AWAKE_REFS = max(0, _DISPLAY_AWAKE_REFS + int(delta))
        try:
            k32 = ctypes.windll.kernel32
            if _DISPLAY_AWAKE_REFS > 0:
                # ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED
                k32.SetThreadExecutionState(0x80000000 | 0x00000001 | 0x00000002)
            else:
                # ES_CONTINUOUS (restore normal Windows power policy)
                k32.SetThreadExecutionState(0x80000000)
        except Exception:
            pass


_DXGI_FACTORY_LOCK = threading.Lock()
_MON_LOCKS_GUARD = threading.Lock()
_MON_LOCKS = {}
_DXGI_CAMS = {}
_DXGI_CAM_KEYS = {}
_DXGI_LAST = {}
_DXGI_LAST_TS = {}
_DXGI_RETRY_AT = {}
_DXGI_LAST_MODE = {}
_DXGI_LAST_ERROR = {}
_DXGI_FAIL_COUNT = {}
_DXGI_UNSUPPORTED_STREAK = {}
_DXGI_TRANSIENT_STREAK = {}
_DXGI_LAST_TOPO_SIG = {}
_DXGI_WORKERS_GUARD = threading.Lock()
_DXGI_WORKERS = {}
_DXGI_WAKES = {}
_DXGI_DISPLAY_GEN = 0
_WGC_LOCK = threading.Lock()
_WGC_CAPS = {}
_WGC_RETRY_AT = {}
_WGC_WORKERS = {}
_WGC_GEN = 0
_GDI_POOLS_LOCK = threading.Lock()
_GDI_POOLS = {}


def _mon_lock(mon_idx):
    idx = int(mon_idx)
    with _MON_LOCKS_GUARD:
        lk = _MON_LOCKS.get(idx)
        if lk is None:
            lk = threading.Lock()
            _MON_LOCKS[idx] = lk
        return lk


def _format_dxgi_exc(exc):
    """Extract HRESULT / WinError if present so the original Windows failure code is never lost."""
    hr = getattr(exc, 'hresult', None)
    if hr is None:
        hr = getattr(exc, 'winerror', None)
    if hr is None and getattr(exc, 'args', None):
        a0 = exc.args[0]
        if isinstance(a0, int) and abs(a0) > 255:
            hr = a0
    hr_str = f'0x{hr & 0xFFFFFFFF:08X} ' if isinstance(hr, int) else ''
    return f'{type(exc).__name__}({hr_str}{exc})'


def _is_dxgi_unsupported_err(err_str):
    s = str(err_str or '').lower()
    return '0x887a0004' in s or '-2005270524' in s or 'dxgi_error_unsupported' in s


def get_capture_mode(mon_idx):
    """Return last active capture path ('dxgi' or 'gdi') for monitor index."""
    return _DXGI_LAST_MODE.get(int(mon_idx), 'unknown')


def get_last_dxgi_error(mon_idx):
    """Return the last recorded DXGI initialization/grab error for monitor index (empty if healthy)."""
    return _DXGI_LAST_ERROR.get(int(mon_idx), '')


def get_dxgi_fail_count(mon_idx):
    """Return cumulative DXGI init/grab failure count for monitor index."""
    return int(_DXGI_FAIL_COUNT.get(int(mon_idx), 0))


def reset_dxgi_fail_count(mon_idx):
    _DXGI_FAIL_COUNT[int(mon_idx)] = 0


class POINT(ctypes.Structure):
    _fields_ = [('x', wt.LONG), ('y', wt.LONG)]


def _release_monitor_dxgi_unlocked(mon_idx):
    """Release ONLY mon_idx's DXGI camera without disturbing other monitors (caller holds _mon_lock(mon_idx))."""
    idx = int(mon_idx)
    old = _DXGI_CAMS.pop(idx, None)
    cam_key = _DXGI_CAM_KEYS.pop(idx, None)
    _DXGI_LAST.pop(idx, None)
    _DXGI_LAST_TS.pop(idx, None)
    if old is not None:
        try:
            old.release()
        except Exception:
            pass
    if cam_key is not None:
        # cam_key may be (luid_hi, luid_lo, dev_idx, out_idx, dname) or (dev_idx, out_idx)
        inst_key = (cam_key[2], cam_key[3]) if len(cam_key) >= 4 else cam_key
        try:
            dxcam = _import_dxcam()
            factory = getattr(dxcam, '__factory', None)
            if factory is not None and hasattr(factory, '_camera_instances'):
                factory._camera_instances.pop(inst_key, None)
        except Exception:
            pass


_dxcam_missing_logged = False


def _refresh_dxcam_factory_unlocked():
    global _dxcam_missing_logged
    try:
        dxcam = _import_dxcam()
        old_f = getattr(dxcam, '__factory', None)
        if old_f is not None:
            if hasattr(old_f, 'clean_up'):
                try:
                    old_f.clean_up()
                except Exception:
                    pass
            if hasattr(old_f, '_camera_instances'):
                try:
                    old_f._camera_instances.clear()
                except Exception:
                    pass
        # Critical: DXFactory uses metaclass=Singleton; clear _instances so DXFactory() actually re-enumerates!
        singleton_cls = getattr(dxcam, 'Singleton', None)
        if singleton_cls is not None and hasattr(singleton_cls, '_instances'):
            singleton_cls._instances.pop(getattr(dxcam, 'DXFactory', None), None)
        if hasattr(dxcam, 'DXFactory'):
            dxcam.__factory = dxcam.DXFactory()
            return dxcam.__factory
    except ModuleNotFoundError as exc:
        if not _dxcam_missing_logged:
            _dxcam_missing_logged = True
            _log_dxgi(f'DXFactory refresh skipped (dxcam not installed): {_format_dxgi_exc(exc)}')
    except Exception as exc:
        _log_dxgi(f'DXFactory refresh error: {_format_dxgi_exc(exc)}')
    return None


def _monitor_topo_sig(monitors):
    return tuple(
        (m.get('device', ''), int(m.get('x', 0)), int(m.get('y', 0)),
         int(m.get('width', 0)), int(m.get('height', 0)), bool(m.get('primary', False)))
        for m in (monitors or [])
    )


def _attempt_dxgi_create(mon_idx, allow_factory_refresh=False):
    """Attempt to attach a DXGI duplicator for mon_idx. Runs ONLY on background recovery worker!

    Never nests _mon_lock(mon_idx) and _DXGI_FACTORY_LOCK.
    """
    if os.name != 'nt':
        return False
    idx = int(mon_idx)
    try:
        dxcam = _import_dxcam()
        monitors = list_monitors()
        if not (0 <= idx < len(monitors)):
            # Park worker cleanly until a display-change event wakes it (15s bounded fallback).
            _DXGI_LAST_ERROR[idx] = f'monitor {idx} not present'
            _DXGI_RETRY_AT[idx] = time.monotonic() + 15.0
            return False
        topo_sig = _monitor_topo_sig(monitors)
        prev_sig = _DXGI_LAST_TOPO_SIG.get(idx)
        topo_changed = (prev_sig is not None and prev_sig != topo_sig)
        _DXGI_LAST_TOPO_SIG[idx] = topo_sig

        mon = monitors[idx]
        wanted_dev = (mon.get('device') or '').lower()
        wanted_rect = (mon['x'], mon['y'], mon['x'] + mon['width'], mon['y'] + mon['height'])

        cam = None
        cam_key = None
        err_msg = ''

        need_global_refresh = topo_changed
        # Acquire ONLY _DXGI_FACTORY_LOCK while probing & creating on dxcam.__factory.
        def _run_probe():
            with _DXGI_FACTORY_LOCK:
                def _try_attach():
                    exact_probes = []
                    rect_probes = []
                    factory = getattr(dxcam, '__factory', None)
                    if factory is not None and hasattr(factory, 'outputs'):
                        devs = getattr(factory, 'devices', []) or []
                        for di, outs in enumerate(factory.outputs):
                            luid_hi, luid_lo = 0, 0
                            if di < len(devs):
                                try:
                                    luid = devs[di].desc.AdapterLuid
                                    luid_hi, luid_lo = int(luid.HighPart), int(luid.LowPart)
                                except Exception:
                                    pass
                            for oi, out in enumerate(outs):
                                try:
                                    desc = out.desc
                                    dname = str(desc.DeviceName).lower()
                                    r = desc.DesktopCoordinates
                                    rect = (int(r.left), int(r.top), int(r.right), int(r.bottom))
                                    if wanted_dev and dname == wanted_dev:
                                        exact_probes.append((luid_hi, luid_lo, di, oi, dname))
                                    elif not wanted_dev and rect == wanted_rect:
                                        rect_probes.append((luid_hi, luid_lo, di, oi, dname))
                                except Exception:
                                    continue
                    probes = exact_probes or rect_probes
                    last_err = ''
                    for luid_hi, luid_lo, dev_idx, out_idx, dname in probes:
                        try:
                            c_obj = dxcam.create(device_idx=dev_idx, output_idx=out_idx, output_color='BGRA')
                            if c_obj is not None:
                                return c_obj, (luid_hi, luid_lo, dev_idx, out_idx, dname), ''
                        except Exception as exc:
                            last_err = (
                                f'dev={dev_idx} out={out_idx} luid=({luid_hi},{luid_lo}) '
                                f'({dname}): {_format_dxgi_exc(exc)}'
                            )
                            _log_dxgi(f'DXGI create failed mon={idx} {last_err}')
                            if factory is not None and hasattr(factory, '_camera_instances'):
                                factory._camera_instances.pop((dev_idx, out_idx), None)
                    return None, None, last_err or f'no DXGI output matched {wanted_dev} {wanted_rect}'
                return _try_attach()

        def _coordinated_global_factory_refresh():
            # Coordinate safely: invalidate ALL live monitor camera refs under each _mon_lock(k) FIRST
            # (never nested with _DXGI_FACTORY_LOCK!) so no other monitor ever retains a camera released by clean_up().
            affected = list(_DXGI_CAMS.keys())
            for k in affected:
                with _mon_lock(k):
                    _release_monitor_dxgi_unlocked(k)
            with _DXGI_FACTORY_LOCK:
                _refresh_dxcam_factory_unlocked()
            # Re-trigger background recovery for any previously live other monitors (WGC serves them seamlessly meanwhile).
            for k in affected:
                if k != idx:
                    _trigger_dxgi_recovery(k, reset_backoff=True)

        if need_global_refresh:
            _coordinated_global_factory_refresh()
        cam, cam_key, err_msg = _run_probe()
        if cam is None and ('no DXGI output matched' in err_msg or (allow_factory_refresh and not _is_dxgi_unsupported_err(err_msg))):
            other_live = [k for k in list(_DXGI_CAMS.keys()) if k != idx]
            if not other_live or 'no DXGI output matched' in err_msg:
                _coordinated_global_factory_refresh()
                cam, cam_key, err_msg = _run_probe()

        if cam is not None:
            # Attach under _mon_lock(idx) ONLY (after _DXGI_FACTORY_LOCK is released).
            with _mon_lock(idx):
                old = _DXGI_CAMS.get(idx)
                _DXGI_CAMS[idx] = cam
                _DXGI_CAM_KEYS[idx] = cam_key
                _DXGI_RETRY_AT.pop(idx, None)
                _DXGI_LAST_ERROR.pop(idx, None)
                _DXGI_UNSUPPORTED_STREAK.pop(idx, None)
                _DXGI_TRANSIENT_STREAK.pop(idx, None)
            if old is not None and old is not cam:
                try:
                    old.release()
                except Exception:
                    pass
            # Release any WGC fallback session for this monitor now that DXGI is live!
            wgc_old = None
            with _WGC_LOCK:
                wgc_old = _WGC_CAPS.pop(idx, None)
            if wgc_old is not None:
                try:
                    wgc_old.close()
                except Exception:
                    pass
            _log_dxgi(f'DXGI attached mon={idx} key={cam_key}')
            return True

        _DXGI_FAIL_COUNT[idx] = int(_DXGI_FAIL_COUNT.get(idx, 0)) + 1
        _DXGI_LAST_ERROR[idx] = err_msg
        if _is_dxgi_unsupported_err(err_msg):
            streak = int(_DXGI_UNSUPPORTED_STREAK.get(idx, 0)) + 1
            _DXGI_UNSUPPORTED_STREAK[idx] = streak
            delay = min(15.0, 2.0 * (2 ** min(3, streak - 1)))
        else:
            streak = int(_DXGI_TRANSIENT_STREAK.get(idx, 0)) + 1
            _DXGI_TRANSIENT_STREAK[idx] = streak
            delay = min(5.0, 0.5 * (2 ** min(3, streak - 1)))
        _DXGI_RETRY_AT[idx] = time.monotonic() + delay
        return False
    except Exception as exc:
        err_msg = _format_dxgi_exc(exc)
        _DXGI_FAIL_COUNT[idx] = int(_DXGI_FAIL_COUNT.get(idx, 0)) + 1
        _DXGI_LAST_ERROR[idx] = err_msg
        _log_dxgi(f'DXGI init error mon={idx}: {err_msg}')
        streak = int(_DXGI_TRANSIENT_STREAK.get(idx, 0)) + 1
        _DXGI_TRANSIENT_STREAK[idx] = streak
        _DXGI_RETRY_AT[idx] = time.monotonic() + min(5.0, 0.5 * (2 ** min(3, streak - 1)))
        return False


def _dxgi_recovery_loop(mon_idx):
    """Single background DXGI recovery worker per monitor output (never stalls frame delivery!)."""
    idx = int(mon_idx)
    ev = _DXGI_WAKES[idx]
    last_gen = _DXGI_DISPLAY_GEN
    while True:
        # Wait until woken or backoff timer expires
        now = time.monotonic()
        retry_at = _DXGI_RETRY_AT.get(idx, 0.0)
        wait_s = max(0.0, retry_at - now)
        if _DXGI_CAMS.get(idx) is not None:
            ev.wait(timeout=2.0)
            ev.clear()
            continue
        if wait_s > 0.0:
            ev.wait(timeout=min(wait_s, 1.0))
            ev.clear()
            # Re-check display topology/gen in case display mode changed while sleeping
            if _DXGI_DISPLAY_GEN != last_gen:
                last_gen = _DXGI_DISPLAY_GEN
                _DXGI_RETRY_AT.pop(idx, None)
            elif time.monotonic() < _DXGI_RETRY_AT.get(idx, 0.0):
                continue
        else:
            ev.clear()
        if _DXGI_CAMS.get(idx) is not None:
            continue
        first_try = (_DXGI_UNSUPPORTED_STREAK.get(idx, 0) == 0 and _DXGI_TRANSIENT_STREAK.get(idx, 0) == 0)
        _attempt_dxgi_create(idx, allow_factory_refresh=first_try)
        # Safety net: guarantee a bounded retry deadline so no failure mode can ever hot-spin.
        if _DXGI_CAMS.get(idx) is None and _DXGI_RETRY_AT.get(idx, 0.0) <= time.monotonic():
            _DXGI_RETRY_AT[idx] = time.monotonic() + 1.0
        last_gen = _DXGI_DISPLAY_GEN


def _trigger_dxgi_recovery(mon_idx, reset_backoff=False):
    """Non-blocking nudge to ensure mon_idx's background DXGI recovery worker is running."""
    if os.name != 'nt':
        return
    idx = int(mon_idx)
    with _DXGI_WORKERS_GUARD:
        ev = _DXGI_WAKES.get(idx)
        if ev is None:
            ev = threading.Event()
            _DXGI_WAKES[idx] = ev
        if reset_backoff:
            _DXGI_RETRY_AT.pop(idx, None)
            _DXGI_UNSUPPORTED_STREAK.pop(idx, None)
            _DXGI_TRANSIENT_STREAK.pop(idx, None)
        t = _DXGI_WORKERS.get(idx)
        if t is None or not t.is_alive():
            t = threading.Thread(target=_dxgi_recovery_loop, args=(idx,), daemon=True, name=f'DXGIRecover-M{idx}')
            _DXGI_WORKERS[idx] = t
            ev.set()
            t.start()
        elif reset_backoff or time.monotonic() >= _DXGI_RETRY_AT.get(idx, 0.0):
            ev.set()


def capture_monitor_dxgi_meta(mon_idx=0):
    """Grab Monitor 0/1 straight from GPU VRAM via DXGI (~1-2ms).

    NEVER performs inline DXGI initialization or DXFactory rebuilds on the capture thread!
    If DXGI is not yet attached, nudges the per-monitor background recovery worker and returns
    (None, False, 0.0) immediately so pooled GDI keeps delivering frames smoothly.
    """
    ensure_1ms_timer()
    idx = int(mon_idx)
    if os.name != 'nt':
        return None, False, 0.0
    try:
        with _mon_lock(idx):
            cur_cam = _DXGI_CAMS.get(idx)
            if cur_cam is None:
                _trigger_dxgi_recovery(idx)
                return None, False, 0.0
            frame = cur_cam.grab()
        if frame is not None:
            try:
                frame.setflags(write=False)
            except Exception:
                pass
            now_ts = time.monotonic()
            _DXGI_LAST[idx] = frame
            _DXGI_LAST_TS[idx] = now_ts
            _DXGI_LAST_MODE[idx] = 'dxgi'
            return frame, True, now_ts
        cached = _DXGI_LAST.get(idx)
        if cached is not None:
            _DXGI_LAST_MODE[idx] = 'dxgi'
            return cached, False, _DXGI_LAST_TS.get(idx, time.monotonic())
        return None, False, 0.0
    except Exception as exc:
        err_msg = f'grab: {_format_dxgi_exc(exc)}'
        _DXGI_FAIL_COUNT[idx] = int(_DXGI_FAIL_COUNT.get(idx, 0)) + 1
        _DXGI_LAST_ERROR[idx] = err_msg
        _log_dxgi(f'DXGI grab failed mon={idx}: {err_msg}')
        with _mon_lock(idx):
            _release_monitor_dxgi_unlocked(idx)
            _DXGI_RETRY_AT[idx] = time.monotonic() + 0.5
        _trigger_dxgi_recovery(idx, reset_backoff=False)
        return None, False, 0.0


def _wgc_init_worker(mon_idx, expected_gen):
    """Initialize WGC off the frame-delivery thread and attach only after the first usable frame arrives."""
    idx = int(mon_idx)
    cap = None
    try:
        import wgc_capture as _wgc
        if not _wgc.is_supported():
            with _WGC_LOCK:
                _WGC_RETRY_AT[idx] = time.monotonic() + 300.0
            return
        mons = list_monitors()
        if not (0 <= idx < len(mons)):
            with _WGC_LOCK:
                _WGC_RETRY_AT[idx] = time.monotonic() + 15.0
            return
        m = mons[idx]
        cap = _wgc.WgcMonitorCapturer(m['x'], m['y'], m['width'], m['height'])
        # Wait up to 1.0s off-thread for the first usable GPU frame before switching over from GDI!
        deadline = time.monotonic() + 1.0
        ready = False
        while time.monotonic() < deadline:
            if _WGC_GEN != expected_gen or _DXGI_CAMS.get(idx) is not None:
                cap.close()
                return
            f, _, _ = cap.grab_meta()
            if f is not None:
                ready = True
                break
            time.sleep(0.02)
        if not ready:
            cap.close()
            with _WGC_LOCK:
                _WGC_RETRY_AT[idx] = time.monotonic() + 3.0
            return
        old = None
        with _WGC_LOCK:
            if _WGC_GEN != expected_gen or _DXGI_CAMS.get(idx) is not None:
                cap.close()
                return
            old = _WGC_CAPS.get(idx)
            _WGC_CAPS[idx] = cap
            _WGC_RETRY_AT.pop(idx, None)
        if old is not None and old is not cap:
            try:
                old.close()
            except Exception:
                pass
        _log_dxgi(f'WGC fallback ready mon={idx} ({cap.width}x{cap.height})')
    except Exception as exc:
        _log_dxgi(f'WGC init failed mon={idx}: {_format_dxgi_exc(exc)}')
        if cap is not None:
            try:
                cap.close()
            except Exception:
                pass
        with _WGC_LOCK:
            _WGC_RETRY_AT[idx] = time.monotonic() + 3.0


def _trigger_wgc_init(mon_idx):
    """Non-blocking nudge to start WGC warmup on a background thread (never blocks capture!)."""
    idx = int(mon_idx)
    now = time.monotonic()
    with _WGC_LOCK:
        if _WGC_CAPS.get(idx) is not None:
            return
        if now < _WGC_RETRY_AT.get(idx, 0.0):
            return
        t = _WGC_WORKERS.get(idx)
        if t is not None and t.is_alive():
            return
        gen = _WGC_GEN
        t = threading.Thread(target=_wgc_init_worker, args=(idx, gen), daemon=True, name=f'WGCInit-M{idx}')
        _WGC_WORKERS[idx] = t
        t.start()


def capture_monitor_wgc_meta(mon_idx=0):
    """60 FPS Windows Graphics Capture (WGC) GPU fallback (~2-3ms) when DXGI returns 0x887A0004 on Optimus.

    NEVER initializes WGC inline on the frame-delivery thread! Launches off-thread warmup and
    returns (None, False, 0.0) immediately until the first usable WGC frame is ready.
    """
    if os.name != 'nt':
        return None, False, 0.0
    idx = int(mon_idx)
    with _WGC_LOCK:
        cap = _WGC_CAPS.get(idx)
    if cap is None:
        _trigger_wgc_init(idx)
        return None, False, 0.0
    try:
        frame, is_fresh, cap_ts = cap.grab_meta()
        if frame is not None:
            _DXGI_LAST_MODE[idx] = 'wgc'
            return frame, is_fresh, cap_ts
        return None, False, 0.0
    except Exception as exc:
        _log_dxgi(f'WGC grab failed mon={idx}: {_format_dxgi_exc(exc)}')
        with _WGC_LOCK:
            old = _WGC_CAPS.pop(idx, None)
            _WGC_RETRY_AT[idx] = time.monotonic() + 3.0
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        return None, False, 0.0


def capture_monitor_dxgi_bgra(mon_idx=0):
    """Backwards-compatible DXGI grab returning BGRA ndarray or None."""
    frame, _, _ = capture_monitor_dxgi_meta(mon_idx)
    return frame


def wait_for_dxgi_ready(mon_idx, timeout=1.5):
    """Wait with a bounded deadline for background DXGI attach after a Primary Display switch.

    Never clears retry cooldown in a tight loop, and aborts early if DXGI_ERROR_UNSUPPORTED (0x887A0004)
    is reported so game launch is not stalled.
    """
    if os.name != 'nt':
        return False
    idx = int(mon_idx)
    deadline = time.monotonic() + max(0.15, float(timeout))
    _trigger_dxgi_recovery(idx, reset_backoff=True)
    time.sleep(0.12)
    while time.monotonic() < deadline:
        if _DXGI_CAMS.get(idx) is not None:
            frame, _, _ = capture_monitor_dxgi_meta(idx)
            if frame is not None:
                return True
        if _is_dxgi_unsupported_err(_DXGI_LAST_ERROR.get(idx, '')):
            return False
        time.sleep(0.06)
    return False


def get_hwnd_screen_rect_if_visible(hwnd):
    """Return (mon_idx, rel_x, rel_y, w, h) if hwnd is visible & unobscured on a monitor for 1ms DXGI crop!"""
    if os.name != 'nt' or not hwnd:
        return None
    ensure_dpi_v2()
    user32 = ctypes.windll.user32
    if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
        return None
    rect = wt.RECT()
    if not user32.GetClientRect(hwnd, ctypes.byref(rect)):
        return None
    w = int(rect.right - rect.left)
    h = int(rect.bottom - rect.top)
    if w < 160 or h < 90:
        return None
    pt = POINT(0, 0)
    if not user32.ClientToScreen(hwnd, ctypes.byref(pt)):
        return None
    sx, sy = int(pt.x), int(pt.y)
    # Verify hwnd (or its top-level owner) is actually topmost at 3 sample points (not covered by Chrome/etc.)
    top_owner = user32.GetAncestor(hwnd, 2)  # GA_ROOT = 2
    for rx, ry in ((w // 2, h // 2), (w // 4, h // 4), (3 * w // 4, 3 * h // 4)):
        hit = user32.WindowFromPoint(POINT(sx + rx, sy + ry))
        if not hit:
            return None
        if hit != hwnd and user32.GetAncestor(hit, 2) != top_owner:
            return None
    mons = list_monitors()
    for m in mons:
        mx, my, mw, mh = m['x'], m['y'], m['width'], m['height']
        if sx >= mx and sy >= my and (sx + w) <= (mx + mw) and (sy + h) <= (my + mh):
            return m['index'], sx - mx, sy - my, w, h
    return None


def capture_hwnd_fast_bgra(hwnd, reuse=None):
    """60 FPS DXGI crop of LDPlayer RenderWindow when visible (~1ms!), with automatic PrintWindow fallback if covered!"""
    vis = get_hwnd_screen_rect_if_visible(hwnd)
    if vis is not None:
        mon_idx, rx, ry, w, h = vis
        full = capture_monitor_dxgi_bgra(mon_idx)
        if full is not None and ry + h <= full.shape[0] and rx + w <= full.shape[1]:
            return full[ry:ry + h, rx:rx + w]
    return capture_hwnd_bgra_into(hwnd, reuse=reuse)


def ensure_1ms_timer():
    """Set Windows multimedia timer resolution to 1ms so 60 FPS pacing (16.6ms) is exact."""
    global _TIMER_1MS
    if _TIMER_1MS or os.name != 'nt':
        return
    _TIMER_1MS = True
    try:
        ctypes.windll.winmm.timeBeginPeriod(1)
    except Exception:
        pass

SRCCOPY = 0x00CC0020
CAPTUREBLT = 0x40000000
DIB_RGB_COLORS = 0
BI_RGB = 0
PW_RENDERFULLCONTENT = 0x00000002

MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ('biSize', wt.DWORD),
        ('biWidth', wt.LONG),
        ('biHeight', wt.LONG),
        ('biPlanes', wt.WORD),
        ('biBitCount', wt.WORD),
        ('biCompression', wt.DWORD),
        ('biSizeImage', wt.DWORD),
        ('biXPelsPerMeter', wt.LONG),
        ('biYPelsPerMeter', wt.LONG),
        ('biClrUsed', wt.DWORD),
        ('biClrImportant', wt.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ('bmiHeader', BITMAPINFOHEADER),
        ('bmiColors', wt.DWORD * 3),
    ]


def ensure_dpi_v2():
    """Enable Per-Monitor V2 DPI awareness so multi-monitor coordinates are exact physical pixels."""
    global _DPI_DONE
    if _DPI_DONE or os.name != 'nt':
        return
    _DPI_DONE = True
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def list_monitors():
    """Return list of physical monitors: [{'index': 0, 'name': 'Monitor 1', 'x': 0, 'y': 0, 'width': 1920, 'height': 1080, 'primary': True}, ...]"""
    if os.name != 'nt':
        return [{'index': 0, 'name': 'Monitor 1', 'x': 0, 'y': 0, 'width': 1920, 'height': 1080, 'primary': True}]
    ensure_dpi_v2()
    raw = []
    MONITORENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_int, wt.HMONITOR, wt.HDC, ctypes.POINTER(wt.RECT), wt.LPARAM)

    def _cb(hmon, hdc, lprect, lparam):
        r = lprect.contents
        class MONITORINFOEX(ctypes.Structure):
            _fields_ = [('cbSize', wt.DWORD), ('rcMonitor', wt.RECT),
                        ('rcWork', wt.RECT), ('dwFlags', wt.DWORD), ('szDevice', wt.WCHAR * 32)]
        info = MONITORINFOEX()
        info.cbSize = ctypes.sizeof(info)
        get_info = ctypes.windll.user32.GetMonitorInfoW
        get_info.argtypes = [wt.HMONITOR, ctypes.c_void_p]
        get_info.restype = wt.BOOL
        get_info(hmon, ctypes.byref(info))
        raw.append({
            'device': info.szDevice,
            'x': int(r.left),
            'y': int(r.top),
            'width': int(r.right - r.left),
            'height': int(r.bottom - r.top),
            'primary': (r.left == 0 and r.top == 0),
        })
        return 1

    ctypes.windll.user32.EnumDisplayMonitors(0, 0, MONITORENUMPROC(_cb), 0)
    # Lock physical monitor index ordering on first discovery so monitor:0 stays Monitor 1
    # and monitor:1 stays Monitor 2 EVEN when Gaming Room temporarily promotes Monitor 2 to Primary!
    with _WIN32_LOCK:
        if not _STABLE_MONITOR_ORDER:
            raw.sort(key=lambda m: (0 if m['primary'] else 1, m['x'], m['y']))
            _STABLE_MONITOR_ORDER.extend(m['device'].lower() for m in raw if m.get('device'))
        else:
            order_map = {dev: i for i, dev in enumerate(_STABLE_MONITOR_ORDER)}
            raw.sort(key=lambda m: (order_map.get((m.get('device') or '').lower(), 999), m['x'], m['y']))
            for m in raw:
                dl = (m.get('device') or '').lower()
                if dl and dl not in order_map:
                    order_map[dl] = len(_STABLE_MONITOR_ORDER)
                    _STABLE_MONITOR_ORDER.append(dl)
    out = []
    for idx, m in enumerate(raw):
        m['index'] = idx
        m['name'] = f'Monitor {idx + 1}' + (' (Primary)' if m['primary'] else '')
        out.append(m)
    return out


class _POINTL(ctypes.Structure):
    _fields_ = [('x', wt.LONG), ('y', wt.LONG)]


class _DEVMODEW(ctypes.Structure):
    _fields_ = [
        ('dmDeviceName', wt.WCHAR * 32),
        ('dmSpecVersion', wt.WORD),
        ('dmDriverVersion', wt.WORD),
        ('dmSize', wt.WORD),
        ('dmDriverExtra', wt.WORD),
        ('dmFields', wt.DWORD),
        ('dmPosition', _POINTL),
        ('dmDisplayOrientation', wt.DWORD),
        ('dmDisplayFixedOutput', wt.DWORD),
        ('dmColor', ctypes.c_short),
        ('dmDuplex', ctypes.c_short),
        ('dmYResolution', ctypes.c_short),
        ('dmTTOption', ctypes.c_short),
        ('dmCollate', ctypes.c_short),
        ('dmFormName', wt.WCHAR * 32),
        ('dmLogPixels', wt.WORD),
        ('dmBitsPerPel', wt.DWORD),
        ('dmPelsWidth', wt.DWORD),
        ('dmPelsHeight', wt.DWORD),
        ('dmDisplayFlags', wt.DWORD),
        ('dmDisplayFrequency', wt.DWORD),
        ('dmICMMethod', wt.DWORD),
        ('dmICMIntent', wt.DWORD),
        ('dmMediaType', wt.DWORD),
        ('dmDitherType', wt.DWORD),
        ('dmReserved1', wt.DWORD),
        ('dmReserved2', wt.DWORD),
        ('dmPanningWidth', wt.DWORD),
        ('dmPanningHeight', wt.DWORD),
    ]


def _apply_primary_device(target_device):
    """Atomically promote target_device (e.g. '\\\\.\\DISPLAY1') to Windows Primary (0, 0)."""
    if os.name != 'nt' or not target_device:
        return {'ok': False, 'changed': False, 'error': 'Unsupported OS or empty device'}
    ensure_dpi_v2()
    mons = list_monitors()
    if len(mons) < 2:
        return {'ok': True, 'changed': False, 'primary_device': mons[0]['device'] if mons else ''}

    u32 = ctypes.windll.user32
    u32.EnumDisplaySettingsW.argtypes = [wt.LPCWSTR, wt.DWORD, ctypes.POINTER(_DEVMODEW)]
    u32.EnumDisplaySettingsW.restype = wt.BOOL
    u32.ChangeDisplaySettingsExW.argtypes = [
        wt.LPCWSTR, ctypes.POINTER(_DEVMODEW), wt.HWND, wt.DWORD, ctypes.c_void_p,
    ]
    u32.ChangeDisplaySettingsExW.restype = wt.LONG

    ENUM_CURRENT_SETTINGS = 0xFFFFFFFF
    DM_POSITION = 0x00000020
    CDS_UPDATEREGISTRY = 0x00000001
    CDS_SET_PRIMARY = 0x00000010
    CDS_NORESET = 0x10000000

    modes = []
    target_mode = None
    cur_primary_dev = ''
    for m in mons:
        dev = m.get('device') or ''
        if not dev:
            continue
        dm = _DEVMODEW()
        dm.dmSize = ctypes.sizeof(_DEVMODEW)
        if not u32.EnumDisplaySettingsW(dev, ENUM_CURRENT_SETTINGS, ctypes.byref(dm)):
            continue
        if dm.dmPosition.x == 0 and dm.dmPosition.y == 0:
            cur_primary_dev = dev
        modes.append((dev, dm))
        if dev.lower() == target_device.lower():
            target_mode = dm

    if target_mode is None:
        return {'ok': False, 'changed': False, 'error': f'Monitor device {target_device} not found'}
    if target_mode.dmPosition.x == 0 and target_mode.dmPosition.y == 0:
        return {'ok': True, 'changed': False, 'primary_device': target_device, 'previous_primary': cur_primary_dev}

    dx = int(target_mode.dmPosition.x)
    dy = int(target_mode.dmPosition.y)
    staged = []
    for dev, dm in modes:
        dm.dmFields = DM_POSITION
        is_target = (dev.lower() == target_device.lower())
        if is_target:
            dm.dmPosition.x = 0
            dm.dmPosition.y = 0
            flags = CDS_SET_PRIMARY | CDS_UPDATEREGISTRY | CDS_NORESET
        else:
            dm.dmPosition.x = int(dm.dmPosition.x) - dx
            dm.dmPosition.y = int(dm.dmPosition.y) - dy
            flags = CDS_UPDATEREGISTRY | CDS_NORESET
        staged.append((is_target, dev, dm, flags))
    staged.sort(key=lambda item: 0 if item[0] else 1)

    for _, dev, dm, flags in staged:
        rc = u32.ChangeDisplaySettingsExW(dev, ctypes.byref(dm), None, flags, None)
        if rc != 0:
            return {'ok': False, 'changed': False, 'error': f'ChangeDisplaySettingsExW({dev}) returned {rc}'}

    rc_commit = u32.ChangeDisplaySettingsExW(None, None, None, 0, None)
    if rc_commit != 0:
        return {'ok': False, 'changed': False, 'error': f'Display commit returned {rc_commit}'}
    reset_capture()
    return {'ok': True, 'changed': True, 'primary_device': target_device, 'previous_primary': cur_primary_dev}


def set_primary_monitor(mon_idx):
    """Temporarily set monitor index (e.g. 1 = Monitor 2) as Windows Primary so DX12 games launch there!"""
    global _SAVED_PRIMARY_DEVICE, _ATEXIT_PRIMARY_REGISTERED
    if os.name != 'nt':
        return {'ok': False, 'changed': False}
    mons = list_monitors()
    idx = int(mon_idx)
    if not (0 <= idx < len(mons)):
        return {'ok': False, 'changed': False, 'error': f'Monitor {idx} not found'}
    target_dev = mons[idx].get('device') or ''
    cur_prim = next((m.get('device', '') for m in mons if m.get('primary')), '')
    with _WIN32_LOCK:
        if not _SAVED_PRIMARY_DEVICE and cur_prim and cur_prim.lower() != target_dev.lower():
            _SAVED_PRIMARY_DEVICE = cur_prim
            if not _ATEXIT_PRIMARY_REGISTERED:
                _ATEXIT_PRIMARY_REGISTERED = True
                atexit.register(restore_primary_monitor)
    return _apply_primary_device(target_dev)


def restore_primary_monitor():
    """Restore original Windows Primary monitor ONLY if this session actually swapped it (M3)."""
    global _SAVED_PRIMARY_DEVICE
    with _WIN32_LOCK:
        orig = _SAVED_PRIMARY_DEVICE
        _SAVED_PRIMARY_DEVICE = ''
    if not orig:
        return {'ok': True, 'changed': False}
    return _apply_primary_device(orig)


def get_primary_swap_state():
    """Return whether Gaming Room has temporarily promoted a secondary monitor to Primary."""
    with _WIN32_LOCK:
        saved = _SAVED_PRIMARY_DEVICE
    return {'swapped': bool(saved), 'saved_primary': saved}


def detect_virtual_displays():
    """Detect whether a signed Windows Virtual Display Driver (IDD / VDD) is installed & active."""
    mons = list_monitors()
    virtual_drivers = []
    if os.name == 'nt':
        try:
            import subprocess as _sp
            out = _sp.check_output(
                ['powershell', '-NoProfile', '-Command',
                 "Get-CimInstance Win32_VideoController | Select-Object -ExpandProperty Name"],
                stderr=_sp.DEVNULL, timeout=3.0, text=True,
                creationflags=getattr(_sp, 'CREATE_NO_WINDOW', 0),
            )
            for ln in out.splitlines():
                s = ln.strip()
                low = s.lower()
                if any(k in low for k in ('virtual display', 'idd', 'mttvdd', 'parsec', 'indirect display', 'suda')):
                    virtual_drivers.append(s)
        except Exception:
            pass
    return {
        'installed': bool(virtual_drivers),
        'drivers': virtual_drivers,
        'monitor_count': len(mons),
        'monitors': mons,
        'recommended_driver_url': 'https://github.com/VirtualDrivers/Virtual-Display-Driver/releases/latest',
        'note': 'A Virtual Display (IDD) frees both physical monitors visually; Windows 11 Home still shares one foreground focus.',
    }


def _encode_bgr(bgr, quality='1080', jpeg_q=76):
    h, w = bgr.shape[:2]
    max_w, max_h = (1920, 1080) if str(quality) == '1080' else (1280, 720)
    if w > max_w or h > max_h:
        scale = min(max_w / float(w), max_h / float(h))
        bgr = cv2.resize(bgr, (max(1, int(w * scale)), max(1, int(h * scale))), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode('.jpg', bgr, [cv2.IMWRITE_JPEG_QUALITY, int(jpeg_q)])
    if not ok:
        raise ValueError('JPEG encode failed')
    return buf.tobytes()


class _GdiMonitorPool:
    """Retains GDI DC/HBITMAP per monitor + 3-buffer BGRA ring with explicit release ownership."""

    def __init__(self, ring_size=3):
        self._lock = threading.Lock()
        self._ring_size = max(2, int(ring_size))
        self._w = 0
        self._h = 0
        self._hdc_screen = None
        self._hdc_mem = None
        self._hbmp = None
        self._old_obj = None
        self._ring = []
        self._in_use = []
        self._bmi = None

    def _destroy_gdi_unlocked(self):
        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32
        if self._hdc_mem and self._old_obj:
            try:
                gdi32.SelectObject(self._hdc_mem, self._old_obj)
            except Exception:
                pass
        if self._hbmp:
            try:
                gdi32.DeleteObject(self._hbmp)
            except Exception:
                pass
        if self._hdc_mem:
            try:
                gdi32.DeleteDC(self._hdc_mem)
            except Exception:
                pass
        if self._hdc_screen:
            try:
                user32.ReleaseDC(None, self._hdc_screen)
            except Exception:
                pass
        self._hdc_screen = None
        self._hdc_mem = None
        self._hbmp = None
        self._old_obj = None

    def _ensure_gdi_unlocked(self, w, h):
        if self._hdc_screen and self._hdc_mem and self._hbmp and self._w == w and self._h == h:
            return
        self._destroy_gdi_unlocked()
        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32
        hdc_screen = user32.GetDC(None)
        if not hdc_screen:
            raise capture_error('GetDC')
        hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
        if not hdc_mem:
            err = capture_error('CreateCompatibleDC')
            user32.ReleaseDC(None, hdc_screen)
            raise err
        hbmp = gdi32.CreateCompatibleBitmap(hdc_screen, w, h)
        if not hbmp:
            err = capture_error('CreateCompatibleBitmap')
            gdi32.DeleteDC(hdc_mem)
            user32.ReleaseDC(None, hdc_screen)
            raise err
        old_obj = gdi32.SelectObject(hdc_mem, hbmp)
        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB
        self._w, self._h = w, h
        self._hdc_screen = hdc_screen
        self._hdc_mem = hdc_mem
        self._hbmp = hbmp
        self._old_obj = old_obj
        self._bmi = bmi
        self._ring = [np.empty((h, w, 4), dtype=np.uint8) for _ in range(self._ring_size)]
        self._in_use = [False] * self._ring_size

    def capture_owned(self, x, y, w, h, external_buf=None):
        """Capture into an owned pooled BGRA buffer (or external_buf) and return (buf, release_fn)."""
        gdi32 = ctypes.windll.gdi32
        with self._lock:
            self._ensure_gdi_unlocked(w, h)
            try:
                ok = gdi32.BitBlt(self._hdc_mem, 0, 0, w, h, self._hdc_screen, x, y, SRCCOPY | CAPTUREBLT)
                if not ok:
                    ok = gdi32.BitBlt(self._hdc_mem, 0, 0, w, h, self._hdc_screen, x, y, SRCCOPY)
                if not ok:
                    self._destroy_gdi_unlocked()
                    raise capture_error('BitBlt')
                slot_idx = -1
                if external_buf is not None and external_buf.shape == (h, w, 4):
                    buf = external_buf
                else:
                    for i, busy in enumerate(self._in_use):
                        if not busy:
                            self._in_use[i] = True
                            slot_idx = i
                            buf = self._ring[i]
                            break
                    else:
                        buf = np.empty((h, w, 4), dtype=np.uint8)
                gdi32.SelectObject(self._hdc_mem, self._old_obj)
                rows = gdi32.GetDIBits(
                    self._hdc_mem, self._hbmp, 0, h,
                    buf.ctypes.data_as(ctypes.c_void_p), ctypes.byref(self._bmi), DIB_RGB_COLORS,
                )
                gdi32.SelectObject(self._hdc_mem, self._hbmp)
                if rows == 0:
                    if slot_idx >= 0:
                        self._in_use[slot_idx] = False
                    self._destroy_gdi_unlocked()
                    raise capture_error('GetDIBits')
            except Exception:
                raise

        if slot_idx < 0:
            return buf, None

        released = [False]

        def _release():
            with self._lock:
                if not released[0]:
                    released[0] = True
                    if slot_idx < len(self._in_use):
                        self._in_use[slot_idx] = False

        return buf, _release

    def close(self):
        with self._lock:
            self._destroy_gdi_unlocked()
            self._ring = []
            self._in_use = []
            self._w = 0
            self._h = 0


def _get_gdi_pool(mon_idx):
    idx = int(mon_idx)
    with _GDI_POOLS_LOCK:
        pool = _GDI_POOLS.get(idx)
        if pool is None:
            pool = _GdiMonitorPool(ring_size=3)
            _GDI_POOLS[idx] = pool
        return pool


def capture_monitor_gdi_owned(monitor_index=0):
    """Pooled GDI fallback returning (bgra, mon_dict, release_fn) with zero per-frame DC/bitmap allocation."""
    if os.name != 'nt':
        raise ValueError('Windows capture unavailable')
    ensure_dpi_v2()
    _init_gdi_signatures()
    mons = list_monitors()
    if not mons:
        raise ValueError('No monitors detected')
    idx = int(monitor_index)
    if not 0 <= idx < len(mons):
        raise ValueError(f'Monitor {idx} not found (have {len(mons)})')
    _DXGI_LAST_MODE[idx] = 'gdi'
    m = mons[idx]
    x, y, w, h = m['x'], m['y'], m['width'], m['height']
    if w <= 0 or h <= 0:
        raise ValueError('Invalid monitor geometry')
    pool = _get_gdi_pool(idx)
    buf, rel_fn = pool.capture_owned(x, y, w, h)
    return buf, m, rel_fn


def capture_monitor_bgra_into(monitor_index=0, reuse=None):
    """Pooled-DC BGRA capture of Monitor 0/1 reusing pre-allocated numpy buffer when provided."""
    if os.name != 'nt':
        raise ValueError('Windows capture unavailable')
    ensure_dpi_v2()
    _init_gdi_signatures()
    mons = list_monitors()
    if not mons:
        raise ValueError('No monitors detected')
    idx = int(monitor_index)
    if not 0 <= idx < len(mons):
        raise ValueError(f'Monitor {idx} not found (have {len(mons)})')
    _DXGI_LAST_MODE[idx] = 'gdi'
    m = mons[idx]
    x, y, w, h = m['x'], m['y'], m['width'], m['height']
    if w <= 0 or h <= 0:
        raise ValueError('Invalid monitor geometry')
    pool = _get_gdi_pool(idx)
    target_buf = reuse if (reuse is not None and reuse.shape == (h, w, 4)) else np.empty((h, w, 4), dtype=np.uint8)
    buf, _ = pool.capture_owned(x, y, w, h, external_buf=target_buf)
    return buf, m


def capture_hwnd_bgra_into(hwnd, reuse=None):
    """Zero-allocation BGRA capture of an LDPlayer window via PrintWindow (~5-7ms)."""
    if os.name != 'nt' or not hwnd:
        return None
    ensure_dpi_v2()
    _init_gdi_signatures()
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    if user32.IsIconic(hwnd):
        return None
    rect = wt.RECT()
    if not user32.GetClientRect(hwnd, ctypes.byref(rect)):
        return None
    w = int(rect.right - rect.left)
    h = int(rect.bottom - rect.top)
    if w < 160 or h < 90:
        return None

    hdc_win = user32.GetDC(hwnd)
    if not hdc_win:
        return None
    hdc_mem = gdi32.CreateCompatibleDC(hdc_win)
    hbmp = gdi32.CreateCompatibleBitmap(hdc_win, w, h)
    old = gdi32.SelectObject(hdc_mem, hbmp)
    try:
        ok = user32.PrintWindow(hwnd, hdc_mem, PW_RENDERFULLCONTENT)
        if not ok:
            ok = gdi32.BitBlt(hdc_mem, 0, 0, w, h, hdc_win, 0, 0, SRCCOPY)
        if not ok:
            return None
        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB
        buf = reuse if (reuse is not None and reuse.shape == (h, w, 4)) else np.empty((h, w, 4), dtype=np.uint8)
        rows = gdi32.GetDIBits(hdc_mem, hbmp, 0, h, buf.ctypes.data_as(ctypes.c_void_p), ctypes.byref(bmi), DIB_RGB_COLORS)
        if rows == 0:
            return None
        if int(buf[::16, ::16, :3].max()) < 6:
            return None
        # Auto-trim trailing pure-black DPI padding strip on right/bottom (e.g. mixed-DPI secondary monitor PrintWindow)
        if w > 320 and int(buf[::16, int(w * 0.95):, :3].max()) < 4:
            col_max = buf[::16, :, :3].max(axis=(0, 2))
            nz = np.where(col_max >= 6)[0]
            if len(nz) > 0 and 320 <= int(nz[-1]) + 1 < w - 16:
                cw = (int(nz[-1]) + 1) & ~1
                ch = min(h, int(round(cw * 9 / 16))) & ~1
                if ch >= 180:
                    return np.ascontiguousarray(buf[:ch, :cw])
        return buf
    finally:
        gdi32.SelectObject(hdc_mem, old)
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(hwnd, hdc_win)


def capture_monitor_bgr(monitor_index=0):
    bgra, mon = capture_monitor_bgra_into(monitor_index)
    return bgra[:, :, :3].copy(), mon


def capture_monitor_jpeg(monitor_index=0, quality='1080', jpeg_q=None):
    bgr, mon = capture_monitor_bgr(monitor_index)
    q = jpeg_q if jpeg_q is not None else (76 if str(quality) == '1080' else 68)
    return _encode_bgr(bgr, quality=quality, jpeg_q=q), mon


def find_ldplayer_hwnd(window_title):
    """Locate the inner RenderWindow (TheRender) or top-level HWND for an LDPlayer instance."""
    if os.name != 'nt' or not window_title:
        return None
    ensure_dpi_v2()
    user32 = ctypes.windll.user32
    found_top = []
    EnumProc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def _top_cb(hwnd, lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        if buf.value.strip().lower() == window_title.strip().lower():
            found_top.append(hwnd)
            return False
        return True

    user32.EnumWindows(EnumProc(_top_cb), 0)
    if not found_top:
        return None
    top_hwnd = found_top[0]

    # Prefer the exact OpenGL/DirectX game canvas child ('TheRender' / 'RenderWindow')
    render_children = []

    def _child_cb(chwnd, lparam):
        cls_buf = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(chwnd, cls_buf, 128)
        title_buf = ctypes.create_unicode_buffer(128)
        user32.GetWindowTextW(chwnd, title_buf, 128)
        if cls_buf.value == 'RenderWindow' or title_buf.value == 'TheRender':
            rect = wt.RECT()
            user32.GetClientRect(chwnd, ctypes.byref(rect))
            if (rect.right - rect.left) >= 200 and (rect.bottom - rect.top) >= 120:
                render_children.append((chwnd, (rect.right - rect.left) * (rect.bottom - rect.top)))
        return True

    user32.EnumChildWindows(top_hwnd, EnumProc(_child_cb), 0)
    if render_children:
        render_children.sort(key=lambda pair: pair[1], reverse=True)
        return render_children[0][0]
    return top_hwnd


def capture_hwnd_bgr(hwnd):
    raw = capture_hwnd_bgra_into(hwnd)
    return None if raw is None else raw[:, :, :3].copy()


def capture_hwnd_jpeg(hwnd, quality='1080', jpeg_q=76):
    """Capture an LDPlayer window at 20-30 FPS via Win32 PrintWindow (works even behind other windows!)."""
    bgr = capture_hwnd_bgr(hwnd)
    if bgr is None:
        return None
    return _encode_bgr(bgr, quality=quality, jpeg_q=jpeg_q)


def monitor_to_abs(monitor_index, x_norm, y_norm):
    """Convert normalized (0..1, 0..1) coordinates on a specific monitor to physical desktop (X, Y)."""
    mons = list_monitors()
    idx = int(monitor_index)
    if not 0 <= idx < len(mons):
        raise ValueError(f'Unknown monitor {idx}')
    m = mons[idx]
    x = max(0.0, min(1.0, float(x_norm)))
    y = max(0.0, min(1.0, float(y_norm)))
    px = m['x'] + int(round(x * (m['width'] - 1)))
    py = m['y'] + int(round(y * (m['height'] - 1)))
    return px, py, m


def mouse_click_monitor(monitor_index, x_norm, y_norm, button='left', clicks=1):
    """Click accurately on Monitor 1 OR Monitor 2 using Win32 SetCursorPos + mouse_event."""
    if os.name != 'nt':
        raise ValueError('Windows mouse control unavailable')
    ensure_dpi_v2()
    px, py, _ = monitor_to_abs(monitor_index, x_norm, y_norm)
    user32 = ctypes.windll.user32
    down = MOUSEEVENTF_RIGHTDOWN if button == 'right' else MOUSEEVENTF_LEFTDOWN
    up = MOUSEEVENTF_RIGHTUP if button == 'right' else MOUSEEVENTF_LEFTUP
    with _WIN32_LOCK:
        user32.SetCursorPos(px, py)
        for i in range(max(1, min(2, int(clicks)))):
            user32.mouse_event(down, 0, 0, 0, 0)
            user32.mouse_event(up, 0, 0, 0, 0)
            if i + 1 < clicks:
                time.sleep(0.08)
    return px, py


def mouse_drag_monitor(monitor_index, x1, y1, x2, y2, button='left'):
    """Smooth touchscreen drag across Monitor 1 or Monitor 2."""
    if os.name != 'nt':
        raise ValueError('Windows mouse control unavailable')
    ensure_dpi_v2()
    px1, py1, _ = monitor_to_abs(monitor_index, x1, y1)
    px2, py2, _ = monitor_to_abs(monitor_index, x2, y2)
    user32 = ctypes.windll.user32
    down = MOUSEEVENTF_RIGHTDOWN if button == 'right' else MOUSEEVENTF_LEFTDOWN
    up = MOUSEEVENTF_RIGHTUP if button == 'right' else MOUSEEVENTF_LEFTUP
    with _WIN32_LOCK:
        user32.SetCursorPos(px1, py1)
        user32.mouse_event(down, 0, 0, 0, 0)
        steps = 8
        for i in range(1, steps + 1):
            nx = int(round(px1 + (px2 - px1) * (i / steps)))
            ny = int(round(py1 + (py2 - py1) * (i / steps)))
            user32.SetCursorPos(nx, ny)
            time.sleep(0.012)
        user32.mouse_event(up, 0, 0, 0, 0)
    return px1, py1, px2, py2


def mouse_down_monitor(monitor_index, x_norm, y_norm, button='left'):
    """Instant real-time mouse button press on Monitor 0/1 (< 1ms)."""
    if os.name != 'nt':
        raise ValueError('Windows mouse control unavailable')
    ensure_dpi_v2()
    px, py, _ = monitor_to_abs(monitor_index, x_norm, y_norm)
    user32 = ctypes.windll.user32
    down = MOUSEEVENTF_RIGHTDOWN if button == 'right' else MOUSEEVENTF_LEFTDOWN
    with _WIN32_LOCK:
        user32.SetCursorPos(px, py)
        user32.mouse_event(down, 0, 0, 0, 0)
    return px, py


def mouse_move_monitor(monitor_index, x_norm, y_norm):
    """Instant real-time mouse cursor move on Monitor 0/1 (< 1ms)."""
    if os.name != 'nt':
        raise ValueError('Windows mouse control unavailable')
    ensure_dpi_v2()
    px, py, _ = monitor_to_abs(monitor_index, x_norm, y_norm)
    with _WIN32_LOCK:
        ctypes.windll.user32.SetCursorPos(px, py)
    return px, py


def set_clipboard_text_and_paste(text, do_paste=True):
    """Copy UTF-8/Unicode text to the Windows clipboard and optionally send Ctrl+V."""
    if os.name != 'nt':
        raise ValueError('Windows clipboard unavailable')
    val = str(text or '')
    if not val:
        return False
    u32 = ctypes.windll.user32
    k32 = ctypes.windll.kernel32
    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002
    k32.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
    k32.GlobalAlloc.restype = wt.HGLOBAL
    k32.GlobalLock.argtypes = [wt.HGLOBAL]
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalUnlock.argtypes = [wt.HGLOBAL]
    k32.GlobalFree.argtypes = [wt.HGLOBAL]
    u32.OpenClipboard.argtypes = [wt.HWND]
    u32.SetClipboardData.argtypes = [wt.UINT, wt.HANDLE]
    u32.SetClipboardData.restype = wt.HANDLE

    encoded = (val + '\0').encode('utf-16-le')
    with _WIN32_LOCK:
        opened = False
        for _ in range(5):
            if u32.OpenClipboard(None):
                opened = True
                break
            time.sleep(0.015)
        if not opened:
            raise OSError('Could not open Windows clipboard')
        hmem = None
        try:
            u32.EmptyClipboard()
            hmem = k32.GlobalAlloc(GMEM_MOVEABLE, len(encoded))
            if not hmem:
                raise MemoryError('GlobalAlloc failed')
            ptr = k32.GlobalLock(hmem)
            if not ptr:
                raise OSError('GlobalLock failed')
            try:
                ctypes.memmove(ptr, encoded, len(encoded))
            finally:
                k32.GlobalUnlock(hmem)
            if not u32.SetClipboardData(CF_UNICODETEXT, hmem):
                raise OSError('SetClipboardData failed')
            hmem = None  # Windows owns handle now
        finally:
            if hmem:
                k32.GlobalFree(hmem)
            u32.CloseClipboard()
        if do_paste:
            VK_CONTROL = 0x11
            VK_V = 0x56
            KEYEVENTF_KEYUP = 0x0002
            u32.keybd_event(VK_CONTROL, 0, 0, 0)
            u32.keybd_event(VK_V, 0, 0, 0)
            u32.keybd_event(VK_V, 0, KEYEVENTF_KEYUP, 0)
            u32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)
    return True


def mouse_up_monitor(monitor_index, x_norm, y_norm, button='left'):
    """Instant real-time mouse button release on Monitor 0/1 (< 1ms)."""
    if os.name != 'nt':
        raise ValueError('Windows mouse control unavailable')
    ensure_dpi_v2()
    px, py, _ = monitor_to_abs(monitor_index, x_norm, y_norm)
    user32 = ctypes.windll.user32
    up = MOUSEEVENTF_RIGHTUP if button == 'right' else MOUSEEVENTF_LEFTUP
    with _WIN32_LOCK:
        user32.SetCursorPos(px, py)
        user32.mouse_event(up, 0, 0, 0, 0)
    return px, py


def probe_text_cursor(monitor_index, x_norm, y_norm):
    """Move cursor to (x_norm, y_norm) and detect if Windows shows an I-beam text cursor or active caret."""
    if os.name != 'nt':
        return False
    ensure_dpi_v2()
    px, py, _ = monitor_to_abs(monitor_index, x_norm, y_norm)
    user32 = ctypes.windll.user32
    with _WIN32_LOCK:
        user32.SetCursorPos(px, py)
    # Give Electron / Chrome / WhatsApp Web / VS Code ~45ms to update WM_SETCURSOR to IDC_IBEAM
    time.sleep(0.045)
    try:
        class CURSORINFO(ctypes.Structure):
            _fields_ = [
                ('cbSize', wt.DWORD),
                ('flags', wt.DWORD),
                ('hCursor', wt.HANDLE),
                ('ptScreenPos', POINT),
            ]
        ci = CURSORINFO()
        ci.cbSize = ctypes.sizeof(CURSORINFO)
        user32.LoadCursorW.argtypes = [wt.HINSTANCE, ctypes.c_void_p]
        user32.LoadCursorW.restype = wt.HANDLE
        user32.GetCursorInfo.argtypes = [ctypes.POINTER(CURSORINFO)]
        user32.GetCursorInfo.restype = wt.BOOL
        ibeam = user32.LoadCursorW(None, ctypes.c_void_p(32513))  # IDC_IBEAM
        if user32.GetCursorInfo(ctypes.byref(ci)) and ci.hCursor and ibeam and ci.hCursor == ibeam:
            return True
    except Exception:
        pass
    try:
        class GUITHREADINFO(ctypes.Structure):
            _fields_ = [
                ('cbSize', wt.DWORD),
                ('flags', wt.DWORD),
                ('hwndActive', wt.HWND),
                ('hwndFocus', wt.HWND),
                ('hwndCapture', wt.HWND),
                ('hwndMenuOwner', wt.HWND),
                ('hwndMoveSize', wt.HWND),
                ('hwndCaret', wt.HWND),
                ('rcCaret', wt.RECT),
            ]
        gti = GUITHREADINFO()
        gti.cbSize = ctypes.sizeof(GUITHREADINFO)
        if user32.GetGUIThreadInfo(0, ctypes.byref(gti)) and gti.hwndCaret:
            # Verify point is inside the focused window that owns the text caret
            hit = user32.WindowFromPoint(POINT(px, py))
            if hit and (hit == gti.hwndCaret or hit == gti.hwndFocus or
                        user32.GetAncestor(hit, 2) == user32.GetAncestor(gti.hwndCaret, 2)):
                return True
    except Exception:
        pass
    try:
        # Check 3: Windows native UI Automation (how Windows 11 detects WhatsApp Web, Chrome, Edge,
        # YouTube search, Discord, and any contenteditable textbox that uses a custom I-beam cursor!)
        import comtypes
        import comtypes.client
        comtypes.CoInitialize()
        uia = getattr(probe_text_cursor, '_uia_mod', None)
        if uia is None:
            uia = comtypes.client.GetModule('UIAutomationCore.dll')
            probe_text_cursor._uia_mod = uia
        auto = comtypes.client.CreateObject('{ff48dba4-60ef-4201-aa87-54103eef594e}', interface=uia.IUIAutomation)
        el = auto.ElementFromPoint(wt.POINT(px, py))
        if el is not None:
            ctype = int(el.CurrentControlType)
            # 50004 = UIA_EditControlTypeId (covers <input>, <textarea>, WhatsApp contenteditable role="textbox")
            if ctype == 50004:
                return True
            walker = auto.ControlViewWalker
            parent = walker.GetParentElement(el)
            if parent is not None and int(parent.CurrentControlType) == 50004:
                return True
            if bool(el.GetCurrentPropertyValue(30149)):
                return True
    except Exception:
        pass
    return False


def release_mouse(button='left'):
    """Release without moving the pointer, including after monitor removal."""
    if os.name == 'nt':
        with _WIN32_LOCK:
            ctypes.windll.user32.mouse_event(
                MOUSEEVENTF_RIGHTUP if button == 'right' else MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
    release_pen()


# ---------- Native Windows 11 Ink Synthetic Pen (Wacom / S Pen Pressure + Tilt + Hover) ----------

PT_PEN = 3
POINTER_FEEDBACK_INDIRECT = 2
POINTER_FLAG_INRANGE = 0x00000002
POINTER_FLAG_INCONTACT = 0x00000004
POINTER_FLAG_FIRSTBUTTON = 0x00000010
POINTER_FLAG_SECONDBUTTON = 0x00000020
POINTER_FLAG_PRIMARY = 0x00002000
POINTER_FLAG_CANCELED = 0x00008000
POINTER_FLAG_DOWN = 0x00010000
POINTER_FLAG_UPDATE = 0x00020000
POINTER_FLAG_UP = 0x00040000

PEN_FLAG_BARREL = 0x00000001
PEN_FLAG_INVERTED = 0x00000002
PEN_FLAG_ERASER = 0x00000004
PEN_MASK_PRESSURE = 0x00000001
PEN_MASK_TILT_X = 0x00000004
PEN_MASK_TILT_Y = 0x00000008

TOUCH_MASK_CONTACTAREA = 0x00000001
TOUCH_MASK_ORIENTATION = 0x00000002
TOUCH_MASK_PRESSURE = 0x00000004


class _POINTER_INFO(ctypes.Structure):
    _fields_ = [
        ('pointerType', wt.DWORD),
        ('pointerId', wt.UINT),
        ('frameId', wt.UINT),
        ('pointerFlags', wt.UINT),
        ('sourceDevice', wt.HANDLE),
        ('hwndTarget', wt.HWND),
        ('ptPixelLocation', wt.POINT),
        ('ptHimetricLocation', wt.POINT),
        ('ptPixelLocationRaw', wt.POINT),
        ('ptHimetricLocationRaw', wt.POINT),
        ('dwTime', wt.DWORD),
        ('historyCount', wt.UINT),
        ('InputData', ctypes.c_int32),
        ('dwKeyStates', wt.DWORD),
        ('PerformanceCount', ctypes.c_uint64),
        ('ButtonChangeType', ctypes.c_int),
    ]


class _POINTER_TOUCH_INFO(ctypes.Structure):
    _fields_ = [
        ('pointerInfo', _POINTER_INFO), ('touchFlags', wt.UINT), ('touchMask', wt.UINT),
        ('rcContact', wt.RECT), ('rcContactRaw', wt.RECT),
        ('orientation', wt.UINT), ('pressure', wt.UINT),
    ]


class DesktopTouch:
    """One Windows touch frame contains every finger, including fingers lifting."""

    def __init__(self, monitor):
        _, _, self.bounds = monitor_to_abs(monitor, 0, 0)
        self.points = {}
        self.just_pressed = set()

    def update(self, contacts, cancel=False):
        if not isinstance(contacts, list) or len(contacts) > 10:
            raise ValueError('Expected up to ten touch contacts')
        m = self.bounds
        points = {}
        for contact in contacts:
            finger = int(contact['id']) + 1
            x, y = float(contact['x']), float(contact['y'])
            if finger in points or not 0 < finger <= 0xffffffff or not (0 <= x <= 1 and 0 <= y <= 1):
                raise ValueError('Invalid touch contact')
            points[finger] = (m['x'] + round(x * (m['width'] - 1)),
                              m['y'] + round(y * (m['height'] - 1)))
        self._frame(points, cancel)

    def _frame(self, points, cancel=False):
        fingers = sorted(self.points.keys() | points.keys())
        if not fingers:
            return
        if len(fingers) > 10:
            raise ValueError('Too many simultaneous touch contacts')
        if self.just_pressed - points.keys():
            self.hold()  # UP must follow an update at the last known position.
        frame = (_POINTER_TOUCH_INFO * len(fingers))()
        for finger, record in zip(fingers, frame):
            if finger in points:
                x, y = points[finger]
                phase = POINTER_FLAG_UPDATE if finger in self.points else POINTER_FLAG_DOWN
                flags = phase | POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT
                record.touchMask = TOUCH_MASK_CONTACTAREA | TOUCH_MASK_ORIENTATION | TOUCH_MASK_PRESSURE
                record.rcContact = wt.RECT(x - 2, y - 2, x + 2, y + 2)
                record.orientation = 90
                record.pressure = 512
            else:
                # Win32 requires UP at exactly the last injected pixel.
                x, y = self.points[finger]
                flags = POINTER_FLAG_UP | (POINTER_FLAG_CANCELED if cancel else 0)
            info = record.pointerInfo
            info.pointerType, info.pointerId, info.pointerFlags = 2, finger, flags
            info.ptPixelLocation = wt.POINT(x, y)
        _inject_touch_frame(frame)
        self.just_pressed = points.keys() - self.points.keys()
        self.points = points

    def hold(self):
        self._frame(self.points)

    def cancel(self):
        self._frame({}, cancel=True)


_touch_api = None


def _inject_touch_frame(frame):
    global _touch_api
    if _touch_api is None:
        if os.name != 'nt':
            raise ValueError('Touchscreen control requires a Windows host')
        api = ctypes.WinDLL('user32', use_last_error=True)
        api.InitializeTouchInjection.argtypes = [wt.UINT, wt.DWORD]
        api.InitializeTouchInjection.restype = wt.BOOL
        api.InjectTouchInput.argtypes = [wt.UINT, ctypes.POINTER(_POINTER_TOUCH_INFO)]
        api.InjectTouchInput.restype = wt.BOOL
        if not api.InitializeTouchInjection(10, 1):
            raise ctypes.WinError(ctypes.get_last_error())
        _touch_api = api
    for attempt in range(3):
        if _touch_api.InjectTouchInput(len(frame), frame):
            return
        error = ctypes.get_last_error()
        if error != 21 or attempt == 2:  # ERROR_NOT_READY: Win32 needs a distinct frame timestamp.
            raise ctypes.WinError(error)
        time.sleep(0.001)


class _POINTER_PEN_INFO(ctypes.Structure):
    _fields_ = [
        ('pointerInfo', _POINTER_INFO),
        ('penFlags', wt.UINT),
        ('penMask', wt.UINT),
        ('pressure', wt.UINT),
        ('rotation', wt.UINT),
        ('tiltX', ctypes.c_int32),
        ('tiltY', ctypes.c_int32),
    ]


class _PTI_UNION(ctypes.Union):
    _fields_ = [
        ('penInfo', _POINTER_PEN_INFO),
        ('_pad', ctypes.c_byte * 144),
    ]


class _POINTER_TYPE_INFO(ctypes.Structure):
    _fields_ = [
        ('type', wt.DWORD),
        ('u', _PTI_UNION),
    ]


_PEN_LOCK = threading.Lock()
_PEN_HANDLE = None
_PEN_UNAVAILABLE = False
_PEN_IN_CONTACT = False
_PEN_LAST_XY = (0, 0)
_PEN_SIGS_DONE = False


def _ensure_pen_device():
    global _PEN_HANDLE, _PEN_UNAVAILABLE, _PEN_SIGS_DONE
    if os.name != 'nt' or _PEN_UNAVAILABLE:
        return None
    if _PEN_HANDLE:
        return _PEN_HANDLE
    try:
        u32 = ctypes.windll.user32
        if not _PEN_SIGS_DONE:
            u32.CreateSyntheticPointerDevice.argtypes = [wt.DWORD, wt.ULONG, wt.DWORD]
            u32.CreateSyntheticPointerDevice.restype = wt.HANDLE
            u32.DestroySyntheticPointerDevice.argtypes = [wt.HANDLE]
            u32.InjectSyntheticPointerInput.argtypes = [wt.HANDLE, ctypes.POINTER(_POINTER_TYPE_INFO), wt.UINT]
            u32.InjectSyntheticPointerInput.restype = wt.BOOL
            _PEN_SIGS_DONE = True
        h = u32.CreateSyntheticPointerDevice(PT_PEN, 1, POINTER_FEEDBACK_INDIRECT)
        if not h:
            _PEN_UNAVAILABLE = True
            return None
        _PEN_HANDLE = h
        return _PEN_HANDLE
    except Exception:
        _PEN_UNAVAILABLE = True
        return None


def _inject_pen_struct(h, px, py, pflags, pressure_1024, tx, ty, barrel, eraser):
    pti = _POINTER_TYPE_INFO()
    pti.type = PT_PEN
    pi = pti.u.penInfo
    pi.pointerInfo.pointerType = PT_PEN
    pi.pointerInfo.pointerId = 1
    pi.pointerInfo.pointerFlags = pflags
    pi.pointerInfo.ptPixelLocation.x = int(px)
    pi.pointerInfo.ptPixelLocation.y = int(py)
    pen_flags = 0
    if barrel:
        pen_flags |= PEN_FLAG_BARREL
    if eraser:
        pen_flags |= PEN_FLAG_ERASER | PEN_FLAG_INVERTED
    pi.penFlags = pen_flags
    pi.penMask = PEN_MASK_PRESSURE | PEN_MASK_TILT_X | PEN_MASK_TILT_Y
    pi.pressure = int(pressure_1024)
    pi.tiltX = int(tx)
    pi.tiltY = int(ty)
    return bool(ctypes.windll.user32.InjectSyntheticPointerInput(h, ctypes.byref(pti), 1))


def _inject_pen_raw(px, py, action, pressure=0.5, tilt_x=0, tilt_y=0, barrel=False, eraser=False):
    global _PEN_IN_CONTACT, _PEN_LAST_XY
    with _PEN_LOCK:
        h = _ensure_pen_device()
        _PEN_LAST_XY = (int(px), int(py))
        if not h:
            u32 = ctypes.windll.user32
            u32.SetCursorPos(int(px), int(py))
            if action == 'down':
                u32.mouse_event(MOUSEEVENTF_RIGHTDOWN if barrel else MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
                _PEN_IN_CONTACT = True
            elif action in ('up', 'cancel') and _PEN_IN_CONTACT:
                u32.mouse_event(MOUSEEVENTF_RIGHTUP if barrel else MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
                _PEN_IN_CONTACT = False
            return False

        p_val = max(0, min(1024, int(round(float(pressure) * 1024.0))))
        tx = max(-90, min(90, int(round(float(tilt_x)))))
        ty = max(-90, min(90, int(round(float(tilt_y)))))

        pflags = POINTER_FLAG_PRIMARY
        if action == 'hover':
            if _PEN_IN_CONTACT:
                _inject_pen_struct(h, px, py, POINTER_FLAG_PRIMARY | POINTER_FLAG_INRANGE | POINTER_FLAG_UP, 0, tx, ty, barrel, eraser)
                _PEN_IN_CONTACT = False
            pflags |= POINTER_FLAG_INRANGE | POINTER_FLAG_UPDATE
            p_val = 0
        elif action == 'hover_exit':
            if _PEN_IN_CONTACT:
                _inject_pen_struct(h, px, py, POINTER_FLAG_PRIMARY | POINTER_FLAG_INRANGE | POINTER_FLAG_UP, 0, tx, ty, barrel, eraser)
                _PEN_IN_CONTACT = False
            pflags |= POINTER_FLAG_UPDATE
            p_val = 0
        elif action == 'down':
            pflags |= POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT | POINTER_FLAG_DOWN | POINTER_FLAG_FIRSTBUTTON
            if barrel:
                pflags |= POINTER_FLAG_SECONDBUTTON
            _PEN_IN_CONTACT = True
        elif action == 'move':
            if _PEN_IN_CONTACT:
                pflags |= POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT | POINTER_FLAG_UPDATE | POINTER_FLAG_FIRSTBUTTON
                if barrel:
                    pflags |= POINTER_FLAG_SECONDBUTTON
            else:
                pflags |= POINTER_FLAG_INRANGE | POINTER_FLAG_UPDATE
                p_val = 0
        elif action == 'up':
            pflags |= POINTER_FLAG_INRANGE | POINTER_FLAG_UP
            _PEN_IN_CONTACT = False
            p_val = 0
        else:
            pflags |= POINTER_FLAG_CANCELED | POINTER_FLAG_UP
            _PEN_IN_CONTACT = False
            p_val = 0

        ok = _inject_pen_struct(h, px, py, pflags, p_val, tx, ty, barrel, eraser)
        if not ok:
            ctypes.windll.user32.SetCursorPos(int(px), int(py))
        return bool(ok)


def inject_pen_monitor(monitor_index, x_norm, y_norm, action, pressure=0.5, tilt_x=0, tilt_y=0, barrel=False, eraser=False):
    """Inject Windows Ink S Pen hover/contact/pressure/tilt onto Monitor 0/1."""
    if os.name != 'nt':
        return False
    ensure_dpi_v2()
    mons = list_monitors()
    idx = int(monitor_index)
    if not 0 <= idx < len(mons):
        return False
    m = mons[idx]
    px = int(m['x'] + round(max(0.0, min(1.0, float(x_norm))) * max(1, m['width'] - 1)))
    py = int(m['y'] + round(max(0.0, min(1.0, float(y_norm))) * max(1, m['height'] - 1)))
    return _inject_pen_raw(px, py, action, pressure=pressure, tilt_x=tilt_x, tilt_y=tilt_y, barrel=barrel, eraser=eraser)


def release_pen():
    """Safely lift synthetic pen contact on disconnect so Photoshop brush never stays stuck."""
    global _PEN_IN_CONTACT
    if os.name != 'nt' or not _PEN_IN_CONTACT:
        return
    px, py = _PEN_LAST_XY
    try:
        _inject_pen_raw(px, py, 'up', pressure=0.0)
    except Exception:
        _PEN_IN_CONTACT = False


def mouse_scroll_monitor(monitor_index, amount, x_norm=None, y_norm=None):
    """Scroll mouse wheel on Monitor 1 or Monitor 2."""
    if os.name != 'nt':
        raise ValueError('Windows mouse control unavailable')
    ensure_dpi_v2()
    user32 = ctypes.windll.user32
    delta = int(max(-12, min(12, int(amount)))) * 120
    # list_monitors() takes _WIN32_LOCK, so resolve coordinates before locking input.
    position = None
    if x_norm is not None and y_norm is not None:
        position = monitor_to_abs(monitor_index, x_norm, y_norm)[:2]
    with _WIN32_LOCK:
        if position is not None:
            user32.SetCursorPos(*position)
        user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, ctypes.c_int32(delta), 0)


MOUSEEVENTF_HWHEEL = 0x01000


def mouse_scroll_smooth_monitor(monitor_index, dy_units, dx_units=0, x_norm=None, y_norm=None):
    """High-resolution sub-notch Precision Wheel scroll (pixel-smooth like phone YouTube / touchpad!)."""
    if os.name != 'nt':
        raise ValueError('Windows mouse control unavailable')
    ensure_dpi_v2()
    user32 = ctypes.windll.user32
    dy = int(max(-960, min(960, int(dy_units))))
    dx = int(max(-960, min(960, int(dx_units))))
    # list_monitors() takes _WIN32_LOCK, so resolve coordinates before locking input.
    position = None
    if x_norm is not None and y_norm is not None:
        position = monitor_to_abs(monitor_index, x_norm, y_norm)[:2]
    with _WIN32_LOCK:
        if position is not None:
            user32.SetCursorPos(*position)
        if dy != 0:
            user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, ctypes.c_int32(dy), 0)
        if dx != 0:
            user32.mouse_event(MOUSEEVENTF_HWHEEL, 0, 0, ctypes.c_int32(dx), 0)
