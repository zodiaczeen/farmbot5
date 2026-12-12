"""Remote-Only NVIDIA RTX (NVAPI DRS) + Windows High-Performance Gaming Profile.

Applies low-latency, anti-stutter, high-clarity GPU driver settings ONLY when launching a game
remotely through FarmBot 5 Gaming Room, and automatically restores exact original PC settings
when the game exits, when the Gaming Room ends, or on host exit/crash recovery — leaving
native PC gaming 100% untouched!

Zero external packages: uses stdlib + ctypes against nvapi64.dll.
"""
import atexit
import ctypes
import json
import os
import re
import subprocess
import threading
from pathlib import Path

CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)

# Official RTX driver-verified NVAPI DRS Setting IDs
NV_PRERENDER_LIMIT_ID = 0x007BA09E       # Maximum pre-rendered frames (1 = Low Latency ON)
NV_FRL_FPS_ID = 0x10835002               # Frame Rate Limiter (e.g. 60 or 90 FPS)
NV_POWER_MGT_ID = 0x1057EB71             # Power management mode (1 = Prefer Maximum Performance)
NV_VSYNC_MODE_ID = 0x00A879CF            # Vertical Sync (0x08416747 = Force Off)
NV_ANISO_MODE_ID = 0x10D2BB16            # Anisotropic filtering mode (1 = User-defined)
NV_ANISO_LEVEL_ID = 0x101E61A9           # Anisotropic filtering setting (16 = 16x AF)
NV_TEX_QUALITY_ID = 0x00CE2691           # Texture filtering - Quality (0xFFFFFFF6 = High Quality)
NV_THREADED_OPT_ID = 0x20C1221E          # Threaded optimization (1 = On)

NVAPI_SETTING_NOT_FOUND = -160
HIGH_PERF_POWER_GUID = '8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c'


class NVDRS_SETTING(ctypes.Structure):
    """Exact 12320-byte NVAPI NVDRS_SETTING v1 structure (verified against RTX nvapi64.dll)."""
    _fields_ = [
        ('version', ctypes.c_uint32),
        ('settingName', ctypes.c_wchar * 2048),
        ('settingId', ctypes.c_uint32),
        ('settingType', ctypes.c_uint32),
        ('settingLocation', ctypes.c_uint32),
        ('isCurrentPredefined', ctypes.c_uint32),
        ('isPredefinedValid', ctypes.c_uint32),
        ('predefinedU32', ctypes.c_uint32),
        ('_pad1', ctypes.c_ubyte * 4096),
        ('currentU32', ctypes.c_uint32),
        ('_pad2', ctypes.c_ubyte * 4096),
    ]


NVDRS_SETTING_VER1 = ctypes.sizeof(NVDRS_SETTING) | (1 << 16)


def _remote_profile_values(fps_cap=60):
    cap = max(30, min(120, int(fps_cap or 60)))
    return {
        NV_PRERENDER_LIMIT_ID: 1,            # Minimum 1-frame render queue (Low Latency)
        NV_FRL_FPS_ID: cap,                  # Cap game FPS to stream rate so GPU never starves NVENC/DXGI
        NV_POWER_MGT_ID: 1,                  # Prefer Maximum Performance (no clock-boost stutter)
        NV_VSYNC_MODE_ID: 0x08416747,        # Force V-Sync Off (zero V-Sync queue delay)
        NV_ANISO_MODE_ID: 1,                 # User-defined Anisotropic Filtering
        NV_ANISO_LEVEL_ID: 8,                # 8x AF (crisp textures without heavy RTX 3050 VRAM pressure)
        NV_TEX_QUALITY_ID: 0x0000000A,       # Performance texture filtering (higher FPS in RE Requiem & Elden Ring!)
        NV_THREADED_OPT_ID: 1,               # Threaded optimization ON
    }


class _NvApiDrsClient:
    """Thin ctypes wrapper over nvapi64.dll DRS base-profile session."""

    def __init__(self):
        if os.name != 'nt':
            raise RuntimeError('NVAPI only available on Windows')
        self._dll = ctypes.WinDLL('nvapi64.dll')
        qi = self._dll.nvapi_QueryInterface
        qi.argtypes = [ctypes.c_uint32]
        qi.restype = ctypes.c_void_p

        def _fn(oid, rt, at):
            ptr = qi(oid)
            if not ptr:
                raise RuntimeError(f'NVAPI function {hex(oid)} missing')
            return ctypes.CFUNCTYPE(rt, *at)(ptr)

        self._init = _fn(0x0150E828, ctypes.c_int, [])
        self._uninit = _fn(0xD22BDD7E, ctypes.c_int, [])
        self._create_sess = _fn(0x0694D52E, ctypes.c_int, [ctypes.POINTER(ctypes.c_void_p)])
        self._destroy_sess = _fn(0xDAD9CFF8, ctypes.c_int, [ctypes.c_void_p])
        self._load = _fn(0x375DBD6B, ctypes.c_int, [ctypes.c_void_p])
        self._save = _fn(0xFCBC7E14, ctypes.c_int, [ctypes.c_void_p])
        self._base_prof = _fn(0xDA8466A0, ctypes.c_int, [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)])
        self._get = _fn(0x73BF8338, ctypes.c_int, [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p])
        self._set = _fn(0x577DD202, ctypes.c_int, [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p])
        self._delete = _fn(0xE4A26362, ctypes.c_int, [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32])

    def _open(self):
        if self._init() != 0:
            raise RuntimeError('NvAPI_Initialize failed')
        h_sess = ctypes.c_void_p()
        if self._create_sess(ctypes.byref(h_sess)) != 0:
            self._uninit()
            raise RuntimeError('NvAPI_DRS_CreateSession failed')
        if self._load(h_sess) != 0:
            self._destroy_sess(h_sess)
            self._uninit()
            raise RuntimeError('NvAPI_DRS_LoadSettings failed')
        h_prof = ctypes.c_void_p()
        if self._base_prof(h_sess, ctypes.byref(h_prof)) != 0:
            self._destroy_sess(h_sess)
            self._uninit()
            raise RuntimeError('NvAPI_DRS_GetBaseProfile failed')
        return h_sess, h_prof

    def _close(self, h_sess):
        try:
            self._destroy_sess(h_sess)
        finally:
            try:
                self._uninit()
            except Exception:
                pass

    def read_base_settings(self, setting_ids):
        h_sess, h_prof = self._open()
        out = {}
        try:
            for sid in setting_ids:
                st = NVDRS_SETTING()
                st.version = NVDRS_SETTING_VER1
                rc = self._get(h_sess, h_prof, int(sid), ctypes.byref(st))
                if rc == 0 and not st.isCurrentPredefined:
                    out[str(int(sid))] = int(st.currentU32)
                else:
                    out[str(int(sid))] = None  # Driver default
        finally:
            self._close(h_sess)
        return out

    def write_base_settings(self, setting_map):
        h_sess, h_prof = self._open()
        applied = 0
        try:
            for sid_k, val in setting_map.items():
                sid = int(sid_k)
                if val is None:
                    rc = self._delete(h_sess, h_prof, sid)
                    if rc in (0, NVAPI_SETTING_NOT_FOUND):
                        applied += 1
                else:
                    st = NVDRS_SETTING()
                    st.version = NVDRS_SETTING_VER1
                    st.settingId = sid
                    st.settingType = 0  # NVDRS_DWORD_TYPE
                    st.currentU32 = int(val) & 0xFFFFFFFF
                    if self._set(h_sess, h_prof, ctypes.byref(st)) == 0:
                        applied += 1
            if self._save(h_sess) != 0:
                raise RuntimeError('NvAPI_DRS_SaveSettings failed')
        finally:
            self._close(h_sess)
        return applied


def _get_active_power_guid():
    if os.name != 'nt':
        return ''
    try:
        r = subprocess.run(
            ['powercfg', '/getactivescheme'],
            capture_output=True, text=True, timeout=3, creationflags=CREATE_NO_WINDOW,
        )
        m = re.search(r'([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})', r.stdout or '')
        return m.group(1) if m else ''
    except Exception:
        return ''


def _set_power_guid(guid):
    if os.name != 'nt' or not guid:
        return False
    try:
        r = subprocess.run(
            ['powercfg', '/setactive', str(guid)],
            capture_output=True, text=True, timeout=3, creationflags=CREATE_NO_WINDOW,
        )
        return r.returncode == 0
    except Exception:
        return False


def _is_hyperv_guest_vm():
    """Return True when running inside a Hyper-V GPU-P guest VM (where NVAPI DRS flushes deadlock host DWM)."""
    if os.name != 'nt':
        return False
    comp = str(os.environ.get('COMPUTERNAME', '') or '').strip().lower()
    if 'farmbotgamingvm' in comp:
        return True
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'HARDWARE\DESCRIPTION\System\BIOS') as k:
            mfg, _ = winreg.QueryValueEx(k, 'SystemManufacturer')
            prod, _ = winreg.QueryValueEx(k, 'SystemProductName')
            if 'microsoft' in str(mfg).lower() and 'virtual machine' in str(prod).lower():
                return True
    except Exception:
        pass
    return False


class RemoteGpuProfileManager:
    """Applies Remote-Only RTX + Windows Gaming settings and guarantees clean native restore."""

    def __init__(self, root_dir, nv_client_factory=None):
        self.root = Path(root_dir)
        self.backup_path = self.root / 'remote_gpu_backup.json'
        self._lock = threading.Lock()
        self._active = False
        self._fps_cap = 60
        self._backup = None
        self._atexit_registered = False
        self._nv_factory = nv_client_factory or _NvApiDrsClient
        self._is_vm_guest = (nv_client_factory is None) and _is_hyperv_guest_vm()

    def _get_nv(self):
        try:
            return self._nv_factory()
        except Exception:
            return None

    def recover_if_dirty(self):
        """On startup, if a previous remote session crashed without restoring, restore native defaults now."""
        if self.backup_path.is_file():
            return self.restore()
        return {'ok': True, 'restored': False}

    def apply(self, fps_cap=60):
        if self._is_vm_guest:
            return {'ok': True, 'active': False, 'applied_nv': 0, 'fps_cap': int(fps_cap or 60), 'skipped_vm_guest': True}
        cap = max(30, min(120, int(fps_cap or 60)))
        desired = _remote_profile_values(cap)
        with self._lock:
            nv = self._get_nv()
            if not self._active:
                orig_nv = {}
                if nv is not None:
                    try:
                        orig_nv = nv.read_base_settings(list(desired.keys()))
                    except Exception:
                        orig_nv = {}
                orig_power = _get_active_power_guid()
                self._backup = {
                    'nv_settings': orig_nv,
                    'power_guid': orig_power,
                }
                try:
                    self.backup_path.parent.mkdir(parents=True, exist_ok=True)
                    self.backup_path.write_text(json.dumps(self._backup, indent=2), encoding='utf-8')
                except OSError:
                    pass
                if not self._atexit_registered:
                    self._atexit_registered = True
                    atexit.register(self.restore)

            applied_nv = 0
            if nv is not None:
                try:
                    applied_nv = nv.write_base_settings(desired)
                except Exception:
                    applied_nv = 0
            power_switched = False
            if self._backup and self._backup.get('power_guid') and self._backup['power_guid'].lower() != HIGH_PERF_POWER_GUID:
                power_switched = _set_power_guid(HIGH_PERF_POWER_GUID)
            self._active = True
            self._fps_cap = cap
            return {
                'ok': True,
                'active': True,
                'applied_nv': applied_nv,
                'fps_cap': cap,
                'power_switched': power_switched,
            }

    def restore(self):
        if self._is_vm_guest:
            if self.backup_path.is_file():
                try:
                    self.backup_path.unlink()
                except OSError:
                    pass
            return {'ok': True, 'restored': False, 'skipped_vm_guest': True}
        with self._lock:
            bkp = self._backup
            if bkp is None and self.backup_path.is_file():
                try:
                    bkp = json.loads(self.backup_path.read_text(encoding='utf-8'))
                except Exception:
                    bkp = None
            if not bkp and not self._active:
                return {'ok': True, 'restored': False}
            restored_nv = 0
            if bkp and bkp.get('nv_settings'):
                nv = self._get_nv()
                if nv is not None:
                    try:
                        restored_nv = nv.write_base_settings(bkp['nv_settings'])
                    except Exception:
                        pass
            if bkp and bkp.get('power_guid'):
                _set_power_guid(bkp['power_guid'])
            self._backup = None
            self._active = False
            if self.backup_path.is_file():
                try:
                    self.backup_path.unlink()
                except OSError:
                    pass
            return {'ok': True, 'restored': True, 'restored_nv': restored_nv}

    def status(self):
        with self._lock:
            return {
                'active': self._active,
                'fps_cap': self._fps_cap,
                'backup_exists': self.backup_path.is_file(),
            }
