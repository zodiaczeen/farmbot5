"""Zero-dependency Windows Graphics Capture (WGC) 60 FPS GPU fallback for Hybrid/Optimus displays.

Uses native Windows 10/11 WinRT COM (`combase.dll`, `d3d11.dll`, `user32.dll`) via stdlib `ctypes`.
Works on Python 3.8, Python 3.11, and frozen PyInstaller EXEs without extra packages.

Why WGC exists alongside DXGI Desktop Duplication:
On NVIDIA Optimus / Intel hybrid laptops, promoting an Intel-wired secondary monitor to Windows Primary
causes `IDXGIOutput1::DuplicateOutput()` to return `0x887A0004 (DXGI_ERROR_UNSUPPORTED)`.
Windows Graphics Capture (`Windows.Graphics.Capture`) captures hybrid displays across GPUs at 60 FPS
(~2-3 ms/frame) without falling back to slow 28ms GDI BitBlt!
"""
import ctypes
import ctypes.wintypes as wt
import os
import sys
import threading
import time
from datetime import datetime

import numpy as np


class _GUID(ctypes.Structure):
    _fields_ = [
        ('Data1', wt.DWORD),
        ('Data2', wt.WORD),
        ('Data3', wt.WORD),
        ('Data4', ctypes.c_ubyte * 8),
    ]


def _guid(s):
    import uuid
    u = uuid.UUID(s)
    b = u.bytes_le
    g = _GUID()
    ctypes.memmove(ctypes.byref(g), b, 16)
    return g


class _D3D11_TEXTURE2D_DESC(ctypes.Structure):
    _fields_ = [
        ('Width', ctypes.c_uint),
        ('Height', ctypes.c_uint),
        ('MipLevels', ctypes.c_uint),
        ('ArraySize', ctypes.c_uint),
        ('Format', ctypes.c_uint),
        ('SampleCount', ctypes.c_uint),
        ('SampleQuality', ctypes.c_uint),
        ('Usage', ctypes.c_uint),
        ('BindFlags', ctypes.c_uint),
        ('CPUAccessFlags', ctypes.c_uint),
        ('MiscFlags', ctypes.c_uint),
    ]


class _D3D11_MAPPED_SUBRESOURCE(ctypes.Structure):
    _fields_ = [
        ('pData', ctypes.c_void_p),
        ('RowPitch', ctypes.c_uint),
        ('DepthPitch', ctypes.c_uint),
    ]


class _SIZE_INT32(ctypes.Structure):
    _fields_ = [('Width', ctypes.c_int32), ('Height', ctypes.c_int32)]


IID_IDXGIDevice = _guid('{54EC77FA-1377-44E6-8C32-88FD5F44C84C}')
IID_ID3D11Texture2D = _guid('{6F15AAF2-D208-4E89-9AB4-489535D34F9C}')
IID_IGraphicsCaptureItemInterop = _guid('{3628E81B-3CAC-4C60-B7F4-23CE0E0C3356}')
IID_IGraphicsCaptureItem = _guid('{79C3F95B-31F7-4EC2-A464-632EF5D30760}')
IID_IDirect3D11CaptureFramePoolStatics2 = _guid('{589B103F-6BBC-5DF5-A991-02E28B3B66D5}')
IID_IDirect3DDxgiInterfaceAccess = _guid('{A9B3D012-3DF2-4EE3-B8D1-8695F457D3C1}')
IID_IGraphicsCaptureSession3 = _guid('{F2CDD966-22AE-5EA1-9596-3A289344C3BE}')
IID_IClosable = _guid('{30D5A829-7FA4-4026-83BB-D75BAE4EA99E}')

D3D_DRIVER_TYPE_HARDWARE = 1
D3D11_CREATE_DEVICE_BGRA_SUPPORT = 0x20
D3D11_SDK_VERSION = 7
D3D11_USAGE_STAGING = 3
D3D11_CPU_ACCESS_READ = 0x20000
D3D11_MAP_READ = 1
DXGI_FORMAT_B8G8R8A8_UNORM = 87
MONITOR_DEFAULTTONEAREST = 2


def _log_wgc(msg):
    ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]
    sys.stderr.write(f'[{ts}] [wgc_capture] {msg}\n')


def _vcall(ptr, slot, restype, *argtypes):
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    fn = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtbl[slot])
    return fn


def _com_qi(ptr, iid):
    if not ptr:
        return None
    out = ctypes.c_void_p()
    hr = _vcall(ptr, 0, ctypes.c_long, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p))(
        ptr, ctypes.byref(iid), ctypes.byref(out)
    )
    if hr < 0 or not out.value:
        return None
    return out.value


def _com_release(ptr):
    if ptr:
        try:
            _vcall(ptr, 2, ctypes.c_ulong)(ptr)
        except Exception:
            pass


def _com_close_and_release(ptr):
    if not ptr:
        return
    closable = _com_qi(ptr, IID_IClosable)
    if closable:
        try:
            _vcall(closable, 6, ctypes.c_long)(closable)
        except Exception:
            pass
        _com_release(closable)
    _com_release(ptr)


def _hstring(combase, text):
    hs = ctypes.c_void_p()
    hr = combase.WindowsCreateString(ctypes.c_wchar_p(text), len(text), ctypes.byref(hs))
    if hr < 0:
        raise OSError(f'WindowsCreateString({text}) failed: 0x{hr & 0xFFFFFFFF:08X}')
    return hs


def _ro_factory(combase, class_name, iid):
    hs = _hstring(combase, class_name)
    try:
        out = ctypes.c_void_p()
        hr = combase.RoGetActivationFactory(hs, ctypes.byref(iid), ctypes.byref(out))
        if hr < 0 or not out.value:
            raise OSError(f'RoGetActivationFactory({class_name}) failed: 0x{hr & 0xFFFFFFFF:08X}')
        return out.value
    finally:
        combase.WindowsDeleteString(hs)


def _hmonitor_for_rect(x, y, w, h):
    u32 = ctypes.windll.user32
    u32.MonitorFromRect.argtypes = [ctypes.POINTER(wt.RECT), wt.DWORD]
    u32.MonitorFromRect.restype = wt.HMONITOR
    rc = wt.RECT(int(x), int(y), int(x + w), int(y + h))
    return u32.MonitorFromRect(ctypes.byref(rc), MONITOR_DEFAULTTONEAREST)


def is_supported():
    if os.name != 'nt':
        return False
    try:
        return (
            hasattr(ctypes.windll.combase, 'RoGetActivationFactory')
            and hasattr(ctypes.windll.d3d11, 'CreateDirect3D11DeviceFromDXGIDevice')
        )
    except Exception:
        return False


class WgcMonitorCapturer:
    """Per-monitor Windows Graphics Capture session producing immutable BGRA numpy arrays."""

    def __init__(self, x, y, w, h):
        self._lock = threading.Lock()
        self._closed = False
        self._d3d_device = None
        self._d3d_ctx = None
        self._winrt_device = None
        self._item = None
        self._pool = None
        self._session = None
        self._staging = None
        self._staging_wh = (0, 0)
        self._last_frame = None
        self._last_ts = 0.0
        self.width = int(w)
        self.height = int(h)

        combase = ctypes.windll.combase
        combase.RoInitialize.argtypes = [ctypes.c_int]
        combase.RoInitialize.restype = ctypes.c_long
        combase.WindowsCreateString.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)]
        combase.WindowsCreateString.restype = ctypes.c_long
        combase.WindowsDeleteString.argtypes = [ctypes.c_void_p]
        combase.WindowsDeleteString.restype = ctypes.c_long
        combase.RoGetActivationFactory.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p),
        ]
        combase.RoGetActivationFactory.restype = ctypes.c_long

        hr_ro = combase.RoInitialize(1)  # RO_INIT_MULTITHREADED
        if hr_ro < 0 and (hr_ro & 0xFFFFFFFF) != 0x80010106:  # RPC_E_CHANGED_MODE is fine
            raise OSError(f'RoInitialize failed: 0x{hr_ro & 0xFFFFFFFF:08X}')

        hmon = _hmonitor_for_rect(x, y, w, h)
        if not hmon:
            raise OSError('MonitorFromRect returned NULL')

        # 1. Create D3D11 device + WinRT IDirect3DDevice wrapper
        d3d11 = ctypes.windll.d3d11
        d3d11.D3D11CreateDevice.argtypes = [
            ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint,
            ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint,
            ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        ]
        d3d11.D3D11CreateDevice.restype = ctypes.c_long
        d3d11.CreateDirect3D11DeviceFromDXGIDevice.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        d3d11.CreateDirect3D11DeviceFromDXGIDevice.restype = ctypes.c_long

        dev = ctypes.c_void_p()
        ctx = ctypes.c_void_p()
        hr = d3d11.D3D11CreateDevice(
            None, D3D_DRIVER_TYPE_HARDWARE, None, D3D11_CREATE_DEVICE_BGRA_SUPPORT,
            None, 0, D3D11_SDK_VERSION, ctypes.byref(dev), None, ctypes.byref(ctx),
        )
        if hr < 0 or not dev.value or not ctx.value:
            raise OSError(f'D3D11CreateDevice failed: 0x{hr & 0xFFFFFFFF:08X}')
        self._d3d_device = dev.value
        self._d3d_ctx = ctx.value

        dxgi_dev = _com_qi(self._d3d_device, IID_IDXGIDevice)
        if not dxgi_dev:
            self.close()
            raise OSError('QueryInterface(IDXGIDevice) failed')
        try:
            winrt_dev = ctypes.c_void_p()
            hr = d3d11.CreateDirect3D11DeviceFromDXGIDevice(dxgi_dev, ctypes.byref(winrt_dev))
            if hr < 0 or not winrt_dev.value:
                self.close()
                raise OSError(f'CreateDirect3D11DeviceFromDXGIDevice failed: 0x{hr & 0xFFFFFFFF:08X}')
            self._winrt_device = winrt_dev.value
        finally:
            _com_release(dxgi_dev)

        # Pin GraphicsCapture.dll in process memory so WinRT teardown never unloads it while a frame callback drains (prevents 0xc0000005).
        try:
            ctypes.windll.kernel32.LoadLibraryW('GraphicsCapture.dll')
        except Exception:
            pass
        # 2. Create GraphicsCaptureItem for this HMONITOR
        interop = _ro_factory(combase, 'Windows.Graphics.Capture.GraphicsCaptureItem', IID_IGraphicsCaptureItemInterop)
        try:
            item = ctypes.c_void_p()
            hr = _vcall(
                interop, 4, ctypes.c_long, wt.HMONITOR, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)
            )(interop, hmon, ctypes.byref(IID_IGraphicsCaptureItem), ctypes.byref(item))
            if hr < 0 or not item.value:
                self.close()
                raise OSError(f'CreateForMonitor failed: 0x{hr & 0xFFFFFFFF:08X}')
            self._item = item.value
        finally:
            _com_release(interop)

        sz = _SIZE_INT32()
        hr_sz = _vcall(self._item, 7, ctypes.c_long, ctypes.POINTER(_SIZE_INT32))(self._item, ctypes.byref(sz))
        if hr_sz >= 0 and sz.Width > 0 and sz.Height > 0:
            self.width, self.height = int(sz.Width), int(sz.Height)

        # 3. CreateFreeThreaded Direct3D11CaptureFramePool (2 buffers, BGRA8)
        pool_statics = _ro_factory(
            combase, 'Windows.Graphics.Capture.Direct3D11CaptureFramePool', IID_IDirect3D11CaptureFramePoolStatics2
        )
        try:
            pool = ctypes.c_void_p()
            packed_size = ((self.height & 0xFFFFFFFF) << 32) | (self.width & 0xFFFFFFFF)
            hr = _vcall(
                pool_statics, 6, ctypes.c_long,
                ctypes.c_void_p, ctypes.c_int32, ctypes.c_int32, ctypes.c_uint64,
                ctypes.POINTER(ctypes.c_void_p),
            )(pool_statics, self._winrt_device, DXGI_FORMAT_B8G8R8A8_UNORM, 2, packed_size, ctypes.byref(pool))
            if hr < 0 or not pool.value:
                self.close()
                raise OSError(f'CreateFreeThreaded failed: 0x{hr & 0xFFFFFFFF:08X}')
            self._pool = pool.value
        finally:
            _com_release(pool_statics)

        # 4. CreateCaptureSession + disable yellow border if supported + StartCapture()
        sess = ctypes.c_void_p()
        hr = _vcall(
            self._pool, 10, ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)
        )(self._pool, self._item, ctypes.byref(sess))
        if hr < 0 or not sess.value:
            self.close()
            raise OSError(f'CreateCaptureSession failed: 0x{hr & 0xFFFFFFFF:08X}')
        self._session = sess.value

        sess3 = _com_qi(self._session, IID_IGraphicsCaptureSession3)
        if sess3:
            try:
                _vcall(sess3, 7, ctypes.c_long, ctypes.c_ubyte)(sess3, 0)  # IsBorderRequired = False
            except Exception:
                pass
            _com_release(sess3)

        hr = _vcall(self._session, 6, ctypes.c_long)(self._session)
        if hr < 0:
            self.close()
            raise OSError(f'StartCapture failed: 0x{hr & 0xFFFFFFFF:08X}')

    def _ensure_staging_unlocked(self, w, h, fmt):
        if self._staging and self._staging_wh == (w, h):
            return
        if self._staging:
            _com_release(self._staging)
            self._staging = None
        desc = _D3D11_TEXTURE2D_DESC()
        desc.Width = w
        desc.Height = h
        desc.MipLevels = 1
        desc.ArraySize = 1
        desc.Format = fmt or DXGI_FORMAT_B8G8R8A8_UNORM
        desc.SampleCount = 1
        desc.SampleQuality = 0
        desc.Usage = D3D11_USAGE_STAGING
        desc.BindFlags = 0
        desc.CPUAccessFlags = D3D11_CPU_ACCESS_READ
        desc.MiscFlags = 0
        stg = ctypes.c_void_p()
        hr = _vcall(
            self._d3d_device, 5, ctypes.c_long,
            ctypes.POINTER(_D3D11_TEXTURE2D_DESC), ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        )(self._d3d_device, ctypes.byref(desc), None, ctypes.byref(stg))
        if hr < 0 or not stg.value:
            raise OSError(f'CreateTexture2D(staging) failed: 0x{hr & 0xFFFFFFFF:08X}')
        self._staging = stg.value
        self._staging_wh = (w, h)

    def grab_meta(self):
        """Return (bgra_frame, is_fresh, captured_at) or (None, False, 0.0) if no frame ready yet."""
        with self._lock:
            if self._closed or not self._pool:
                return None, False, 0.0
            # Drain to the latest available frame so capture latency stays minimal!
            latest_frame_ptr = None
            while True:
                fp = ctypes.c_void_p()
                hr = _vcall(self._pool, 7, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(
                    self._pool, ctypes.byref(fp)
                )
                if hr < 0:
                    if latest_frame_ptr:
                        _com_close_and_release(latest_frame_ptr)
                    self._last_frame = None
                    self._last_ts = 0.0
                    raise OSError(f'TryGetNextFrame failed: 0x{hr & 0xFFFFFFFF:08X}')
                if not fp.value:
                    break
                if latest_frame_ptr:
                    _com_close_and_release(latest_frame_ptr)
                latest_frame_ptr = fp.value

            if not latest_frame_ptr:
                if self._last_frame is not None:
                    return self._last_frame, False, self._last_ts
                return None, False, 0.0

            surf_ptr = None
            access_ptr = None
            tex_ptr = None
            try:
                sp = ctypes.c_void_p()
                hr = _vcall(latest_frame_ptr, 6, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(
                    latest_frame_ptr, ctypes.byref(sp)
                )
                if hr < 0 or not sp.value:
                    raise OSError(f'get_Surface failed: 0x{hr & 0xFFFFFFFF:08X}')
                surf_ptr = sp.value

                access_ptr = _com_qi(surf_ptr, IID_IDirect3DDxgiInterfaceAccess)
                if not access_ptr:
                    raise OSError('QueryInterface(IDirect3DDxgiInterfaceAccess) failed')

                tp = ctypes.c_void_p()
                hr = _vcall(
                    access_ptr, 3, ctypes.c_long, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)
                )(access_ptr, ctypes.byref(IID_ID3D11Texture2D), ctypes.byref(tp))
                if hr < 0 or not tp.value:
                    raise OSError(f'GetInterface(ID3D11Texture2D) failed: 0x{hr & 0xFFFFFFFF:08X}')
                tex_ptr = tp.value

                tdesc = _D3D11_TEXTURE2D_DESC()
                _vcall(tex_ptr, 10, None, ctypes.POINTER(_D3D11_TEXTURE2D_DESC))(tex_ptr, ctypes.byref(tdesc))
                tw, th = int(tdesc.Width), int(tdesc.Height)
                if tw <= 0 or th <= 0:
                    raise OSError('WGC texture had zero dimensions')

                self._ensure_staging_unlocked(tw, th, tdesc.Format)
                _vcall(self._d3d_ctx, 47, None, ctypes.c_void_p, ctypes.c_void_p)(
                    self._d3d_ctx, self._staging, tex_ptr
                )

                mapped = _D3D11_MAPPED_SUBRESOURCE()
                hr = _vcall(
                    self._d3d_ctx, 14, ctypes.c_long,
                    ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint,
                    ctypes.POINTER(_D3D11_MAPPED_SUBRESOURCE),
                )(self._d3d_ctx, self._staging, 0, D3D11_MAP_READ, 0, ctypes.byref(mapped))
                if hr < 0 or not mapped.pData:
                    raise OSError(f'D3D11 Map failed: 0x{hr & 0xFFFFFFFF:08X}')
                try:
                    row_bytes = tw * 4
                    pitch = int(mapped.RowPitch)
                    raw_view = np.ctypeslib.as_array(
                        ctypes.cast(mapped.pData, ctypes.POINTER(ctypes.c_uint8)),
                        shape=(th, pitch),
                    )
                    # Always copy into a newly allocated owned buffer BEFORE Unmap!
                    # (np.ascontiguousarray would return a view into mapped.pData when pitch == row_bytes!)
                    frame = np.empty((th, tw, 4), dtype=np.uint8)
                    np.copyto(frame.reshape((th, row_bytes)), raw_view[:, :row_bytes])
                    frame.setflags(write=False)
                finally:
                    _vcall(self._d3d_ctx, 15, None, ctypes.c_void_p, ctypes.c_uint)(
                        self._d3d_ctx, self._staging, 0
                    )
                now_ts = time.monotonic()
                self._last_frame = frame
                self._last_ts = now_ts
                return frame, True, now_ts
            finally:
                _com_release(tex_ptr)
                _com_release(access_ptr)
                _com_release(surf_ptr)
                _com_close_and_release(latest_frame_ptr)

    def close(self):
        with self._lock:
            self._closed = True
            _com_close_and_release(self._session)
            self._session = None
            _com_close_and_release(self._pool)
            self._pool = None
            time.sleep(0.05)
            _com_release(self._item)
            self._item = None
            _com_release(self._staging)
            self._staging = None
            _com_release(self._winrt_device)
            self._winrt_device = None
            _com_release(self._d3d_ctx)
            self._d3d_ctx = None
            _com_release(self._d3d_device)
            self._d3d_device = None
            self._last_frame = None
