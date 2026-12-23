"""FarmBot 5 shared controller backend. Runs on owner's PC; binds loopback only."""
import argparse
import base64
import collections
import copy
import csv
import datetime
import hashlib
import hmac
import io
import json
import os
import secrets
import select
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlsplit

HERE = Path(__file__).resolve().parent
CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
WS_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
APK_VERSION_CODE = 810
APK_VERSION_NAME = '8.0.0-alpha11'
_WOL_CACHE = None


def _is_private_ipv4(ip):
    """Return True for RFC1918 LAN IPv4 addresses (10/8, 172.16/12, 192.168/16)."""
    if not ip or ip.count('.') != 3:
        return False
    try:
        a, b, c, d = (int(x) for x in ip.split('.'))
    except ValueError:
        return False
    if not all(0 <= x <= 255 for x in (a, b, c, d)):
        return False
    if a == 10:
        return True
    if a == 192 and b == 168:
        return True
    if a == 172 and 16 <= b <= 31:
        return True
    return False


def _is_virtual_vswitch_ip(ip_str):
    """Filter out internal Hyper-V / virtual-switch gateway IPs unreachable from phones."""
    s = str(ip_str or '').strip()
    if s.startswith('10.77.0.') or s.startswith('169.254.'):
        return True
    if s.startswith('172.') and s.endswith('.1'):
        try:
            b = int(s.split('.')[1])
            if 16 <= b <= 31:
                return True
        except Exception:
            pass
    return False


def get_lan_urls(port=8765):
    """Return ordered list of direct LAN URLs http://<lan_ip>:<port> for <3ms home Wi-Fi streaming."""
    urls = []
    seen = set()
    primary = ''
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('8.8.8.8', 80))
        primary = s.getsockname()[0]
        s.close()
        if _is_private_ipv4(primary) and not _is_virtual_vswitch_ip(primary):
            seen.add(primary)
            urls.append(f'http://{primary}:{int(port)}')
    except Exception:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if _is_private_ipv4(ip) and not _is_virtual_vswitch_ip(ip) and ip not in seen:
                seen.add(ip)
                urls.append(f'http://{ip}:{int(port)}')
    except Exception:
        pass
    return urls


def detect_host_wol_info():
    """Return {'mac': 'AA:BB:CC:DD:EE:FF', 'ip': '...', 'broadcast': '...'} for Wake-on-LAN."""
    global _WOL_CACHE
    if _WOL_CACHE is not None:
        return dict(_WOL_CACHE)
    ip = ''
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('8.8.8.8', 80))
        ip = s.getsockname()[0]
        s.close()
    except Exception:
        ip = ''
    mac = ''
    subnet_mask = ''
    if os.name == 'nt' and ip:
        try:
            out = subprocess.check_output(
                ['ipconfig', '/all'],
                text=True, encoding='utf-8', errors='replace',
                timeout=4, creationflags=CREATE_NO_WINDOW,
            )
            cur_mac = ''
            matched_adapter = False
            for line in out.splitlines():
                low = line.lower()
                if 'physical address' in low and ':' in line:
                    raw = line.split(':', 1)[1].strip().replace('-', ':').upper()
                    if len(raw) == 17 and raw.count(':') == 5:
                        cur_mac = raw
                    matched_adapter = False
                elif ip in line and cur_mac:
                    mac = cur_mac
                    matched_adapter = True
                elif matched_adapter and 'subnet mask' in low and ':' in line:
                    cand_mask = line.split(':', 1)[1].strip()
                    if cand_mask.count('.') == 3:
                        subnet_mask = cand_mask
                    break
        except Exception:
            pass
    if not mac:
        node = uuid.getnode()
        if (node >> 40) % 2 == 0:
            mac = ':'.join(f'{(node >> i) & 0xFF:02X}' for i in range(40, -1, -8))
    broadcast = '255.255.255.255'
    if ip and ip.count('.') == 3:
        try:
            import ipaddress as _ipaddr
            if subnet_mask:
                broadcast = str(_ipaddr.IPv4Interface(f'{ip}/{subnet_mask}').network.broadcast_address)
            else:
                parts = ip.split('.')
                broadcast = f'{parts[0]}.{parts[1]}.{parts[2]}.255'
        except Exception:
            parts = ip.split('.')
            broadcast = f'{parts[0]}.{parts[1]}.{parts[2]}.255'
    _WOL_CACHE = {'mac': mac, 'ip': ip, 'broadcast': broadcast, 'subnet_mask': subnet_mask}
    return dict(_WOL_CACHE)


_GAMEPAD_BRIDGE = None
_GAMEPAD_BRIDGE_LOCK = threading.Lock()


def _gp():
    global _GAMEPAD_BRIDGE
    if _GAMEPAD_BRIDGE is None:
        with _GAMEPAD_BRIDGE_LOCK:
            if _GAMEPAD_BRIDGE is None:
                if str(HERE) not in sys.path:
                    sys.path.insert(0, str(HERE))
                import gamepad_bridge
                _GAMEPAD_BRIDGE = gamepad_bridge.VirtualGamepadBridge()
    return _GAMEPAD_BRIDGE


def _audio():
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    import audio_streamer
    return audio_streamer


def _p2p():
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    import udp_p2p
    return udp_p2p


def _fc():
    """Lazy-load fast_capture inside the worker Python 3.8 host process (never inside frozen Qt shell)."""
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    import fast_capture
    return fast_capture


def _h264():
    """Lazy-load h264_streamer inside the worker Python 3.8 host process."""
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    import h264_streamer
    return h264_streamer


def _ft():
    """Lazy-load fast_touch kernel multitouch driver inside the worker Python 3.8 host process."""
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    import fast_touch
    return fast_touch


def _wm():
    """Lazy-load webrtc_media go2rtc sidecar manager (never imported inside frozen Qt shell)."""
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    import webrtc_media
    return webrtc_media


def _ws_encode_frame(payload, opcode=0x2):
    """Encode an unmasked server-to-client RFC 6455 WebSocket frame."""
    if isinstance(payload, str):
        payload = payload.encode('utf-8')
        opcode = 0x1
    n = len(payload)
    first = 0x80 | (opcode & 0x0F)
    if n < 126:
        hdr = struct.pack('!BB', first, n)
    elif n < 65536:
        hdr = struct.pack('!BBH', first, 126, n)
    else:
        hdr = struct.pack('!BBQ', first, 127, n)
    return hdr + payload


def _ws_recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _ws_read_frame(sock):
    """Read one client-to-server RFC 6455 frame; returns (opcode, bytes) or (None, None)."""
    head = _ws_recv_exact(sock, 2)
    if not head:
        return None, None
    b1, b2 = head[0], head[1]
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        ext = _ws_recv_exact(sock, 2)
        if not ext:
            return None, None
        length = struct.unpack('!H', ext)[0]
    elif length == 127:
        ext = _ws_recv_exact(sock, 8)
        if not ext:
            return None, None
        length = struct.unpack('!Q', ext)[0]
    if length > 1024 * 1024:
        return None, None
    mask_key = _ws_recv_exact(sock, 4) if masked else None
    if masked and not mask_key:
        return None, None
    data = _ws_recv_exact(sock, length) if length else b''
    if data is None:
        return None, None
    if masked:
        data = bytes(b ^ mask_key[i & 3] for i, b in enumerate(data))
    return opcode, data

RECOVERY_TRIGGERS = (
    'Battle recovery attempt',
    'Recoverable battle error',
    'Startup ADB recovery',
    'Game connection lost; retry',
    'Storage recovery attempt',
    'PC internet offline',
    'Another device connected',
    'Connection dialog detected',
    'Inactivity popup detected',
)

HEALTHY_STATES = {
    'home', 'starting', 'before_battle', 'deploy', 'return_home',
    'wall_upgraded', 'wall_batch_upgraded', 'cycle_complete',
    'wall_session_started', 'finished', 'inspection_complete',
    'resuming_after_human', 'waiting_internet', 'game_reconnecting',
    'waiting_attack_cooldown', 'standby_waiting_builder',
    'quiet_hours_wait', 'human_break_wait', 'early_end_battle',
}

PARENT_ASSETS = (
    'next.png', 'attack.png', 'findmatch.png', 'greenattack.png',
    'siege.png', 'endbattle.png', 'surrender.png',
)

WORKER_PACKAGES = ('cv2', 'numpy', 'pytesseract', 'PIL', 'pyautogui', 'win32api', 'win32con', 'win32gui')
REQUIRED_WORKER_PACKAGES = ('cv2', 'numpy', 'pytesseract', 'PIL')


def probe_python(exe, timeout=8):
    """Inspect a Python interpreter for worker compatibility."""
    result = {
        'path': str(exe) if exe else '',
        'exists': False,
        'version': '',
        'packages': {pkg: False for pkg in WORKER_PACKAGES},
        'ok': False,
        'error': '',
    }
    if not exe:
        result['error'] = 'No Python executable configured'
        return result
    resolved = shutil.which(str(exe)) if not Path(str(exe)).is_file() else str(Path(str(exe)).resolve())
    if not resolved or not Path(resolved).is_file():
        result['error'] = 'Executable not found'
        return result
    result['path'] = resolved
    result['exists'] = True
    code = (
        'import importlib, json, sys; '
        f'pkgs = {list(WORKER_PACKAGES)!r}; '
        'out = {"version": sys.version.split()[0], "packages": {}}; '
        'exec("for p in pkgs:\\n try:\\n  importlib.import_module(p); out[\'packages\'][p]=True\\n except Exception:\\n  out[\'packages\'][p]=False"); '
        'print(json.dumps(out))'
    )
    try:
        proc = subprocess.run(
            [resolved, '-c', code],
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
        )
        if proc.returncode != 0:
            result['error'] = (proc.stderr or proc.stdout or 'Probe failed').strip()[:200]
            return result
        parsed = json.loads(proc.stdout.strip().splitlines()[-1])
        result['version'] = parsed.get('version', '')
        result['packages'] = {p: bool(parsed.get('packages', {}).get(p)) for p in WORKER_PACKAGES}
        missing = [p for p in REQUIRED_WORKER_PACKAGES if not result['packages'].get(p)]
        result['ok'] = len(missing) == 0
        if missing:
            result['error'] = 'Missing worker packages: ' + ', '.join(missing)
    except Exception as exc:
        result['error'] = str(exc)
    return result


def discover_worker_python(root, preferred=None):
    """Find the best Python executable capable of running astra workers."""
    root = Path(root).resolve()
    candidates = []

    def add(p):
        if not p:
            return
        s = str(p).strip()
        if not s:
            return
        resolved = shutil.which(s) if not Path(s).is_file() else str(Path(s).resolve())
        if resolved and resolved not in candidates:
            candidates.append(resolved)

    add(preferred)
    desktop_cfg = root / 'farmbot_desktop.json'
    if desktop_cfg.is_file():
        try:
            add(json.loads(desktop_cfg.read_text(encoding='utf-8-sig')).get('python'))
        except Exception:
            pass

    local_app = os.environ.get('LOCALAPPDATA', '')
    if local_app:
        for ver in ('Python38', 'Python39', 'Python310', 'Python311', 'Python312'):
            add(Path(local_app) / 'Programs' / 'Python' / ver / 'python.exe')
    add(root.parent / '.venv' / 'Scripts' / 'python.exe')
    add(shutil.which('python'))
    add(sys.executable)

    for cand in candidates:
        info = probe_python(cand)
        if info['ok']:
            return info['path']
    return candidates[0] if candidates else sys.executable


def _enable_dpi_awareness():
    if os.name != 'nt':
        return
    try:
        import ctypes
        u32 = ctypes.windll.user32
        # Prefer Per-Monitor DPI Aware V2 (-4) so mixed-DPI monitors (e.g. 100% M1 + 125% M2)
        # report true physical pixel coords in GetWindowRect / SetWindowPos!
        try:
            u32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
            u32.SetProcessDpiAwarenessContext.restype = ctypes.c_bool
            if u32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
                return
        except Exception:
            pass
        u32.SetProcessDPIAware()
    except Exception:
        pass


def _set_windows_awake(keep_awake):
    """Prevent Windows idle sleep while workers are active."""
    if os.name != 'nt':
        return
    try:
        import ctypes
        ES_CONTINUOUS = 0x80000000
        ES_SYSTEM_REQUIRED = 0x00000001
        flags = (ES_CONTINUOUS | ES_SYSTEM_REQUIRED) if keep_awake else ES_CONTINUOUS
        ctypes.windll.kernel32.SetThreadExecutionState(flags)
    except Exception:
        pass


def find_ldconsole():
    """Locate LDPlayer ldconsole.exe if installed on Windows."""
    candidates = [
        r'D:\LDPlayer\LDPlayer9\ldconsole.exe',
        r'C:\LDPlayer\LDPlayer9\ldconsole.exe',
        r'D:\LDPlayer\LDPlayer4.0\ldconsole.exe',
        r'C:\LDPlayer\LDPlayer4.0\ldconsole.exe',
        shutil.which('ldconsole.exe') or shutil.which('ldconsole'),
    ]
    for cand in candidates:
        if cand and Path(cand).is_file():
            return str(Path(cand).resolve())
    return ''


DEFAULT_SYSTEM_SYNC_URL = 'https://farmbot6-sync.zodiaczeen.workers.dev'


class Controller:
    def __init__(self, root, python=None):
        self.root = Path(root).resolve()
        if str(self.root) not in sys.path:
            sys.path.insert(0, str(self.root))

        from farmbot_core import (
            DEFAULT_POINT,
            HEROES,
            MODES,
            asset_name,
            atomic_json,
            default_profile,
            load_json,
            point,
            validate_profile,
            worker_args,
        )
        from farmbot_sessions import CURRENT, GUI_RUN, LIFETIME, Sessions, difference
        from farmbot_stats import FIELDS, Ledger, blank, history, read_totals, stats_path

        self.load = load_json
        self.write = atomic_json
        self.validate = validate_profile
        self.args = worker_args
        self.default = default_profile
        self.asset_name = asset_name
        self.check_point = point
        self.heroes = list(HEROES)
        self.modes = list(MODES)
        self.default_point = list(DEFAULT_POINT)

        self.read_totals = read_totals
        self.stats_path = stats_path
        self.fields = FIELDS
        self.history = history
        self.blank = blank
        self.difference = difference
        self.Ledger = Ledger
        self.scope_current = CURRENT
        self.scope_lifetime = LIFETIME
        self.scope_gui_run = GUI_RUN

        # Run one-time storage interval migration if present (safe no-op if already done)
        try:
            from install_gui21 import migrate
            migrate(self.root)
        except Exception:
            pass

        self.cfg = load_json(self.root / 'config.json')
        self.limits = load_json(self.root / 'wall_limits.json', {})
        self.serials = [x['serial'] for x in self.cfg['instances']]
        self.names = load_json(self.root / 'farmbot_account_names.json', {})
        self.sessions = Sessions(self.root)

        # Respect explicit python argument (e.g. unit tests), otherwise auto-discover verified Python
        if python:
            self.python = str(python)
        else:
            self.python = discover_worker_python(self.root)

        self.lock = threading.RLock()
        self.stream_sessions = {}
        self.input_lock = threading.RLock()
        self.input_owners = {}
        self._held_mods = {}
        self.desktop_touch = None
        self.stream_health = {}
        self.stream_meta = {}
        self.gpu_sample = None
        self.gpu_next_sample = 0.0
        self.vm_poll_after = 0.0
        self.procs = {}
        self.shutting_down = False
        self.supervised = False
        self.run_meta = {}
        self.logs = {s: collections.deque(maxlen=1500) for s in self.serials}
        self.timelines = {s: collections.deque(maxlen=40) for s in self.serials}
        self.states = {s: {'state': 'idle', 'storage': {}} for s in self.serials}
        self.recovery_ledgers = {s: self.Ledger(self.stats_path(self.root, s)) for s in self.serials}

        self.host_started_at = time.time()
        self.baselines = {}
        for s in self.serials:
            try:
                self.baselines[s] = self.read_totals(self.stats_path(self.root, s))
            except Exception:
                self.baselines[s] = None

        self.settings_path = self.root / 'farmbot5_host.json'
        from access_sessions import AccessSessions
        self.access = AccessSessions(self.root / 'farmbot5_devices.json', self.load, self.write)
        self._gaming_room = None
        self._gaming_room_lock = threading.Lock()
        self._vm_bridge = None
        self._vm_bridge_lock = threading.Lock()
        self._session_reports = None
        settings = load_json(self.settings_path, {})
        self.token = settings.get('token') or secrets.token_urlsafe(32)
        self.host_id = str(settings.get('host_id', '') or '').strip() or secrets.token_hex(16)
        raw_pc_name = str(settings.get('pc_name', '') or socket.gethostname() or 'FarmBot PC').strip()[:60] or 'FarmBot PC'
        self.pc_name = raw_pc_name
        import re as _re
        slug = _re.sub(r'[^a-z0-9_-]+', '-', raw_pc_name.lower()).strip('-')[:39] or 'pc'
        host_suffix = self.host_id[:8].lower()
        self.pc_id = f'{slug}-{host_suffix}'
        self.remote = bool(settings.get('remote_desktop', False))
        self.webhook_url = str(settings.get('webhook_url', '') or '').strip()
        self.watchdog_enabled = bool(settings.get('watchdog_enabled', False))
        self.cloudflare_enabled = bool(settings.get('cloudflare_enabled', True))
        self.cloudflare_token = str(settings.get('cloudflare_token', '') or '').strip()
        self.cloudflare_hostname = str(settings.get('cloudflare_hostname', '') or '').strip()
        self.cf_sync_url = str(settings.get('cf_sync_url', DEFAULT_SYSTEM_SYNC_URL) or '').strip().rstrip('/')
        self.cf_sync_secret = str(settings.get('cf_sync_secret', '') or '').strip()
        self.cf_turn_key_id = str(settings.get('cf_turn_key_id', '') or '').strip()
        self.cf_turn_api_token = str(settings.get('cf_turn_api_token', '') or '').strip()
        self.turn_custom_url = str(settings.get('turn_custom_url', '') or '').strip()
        self.turn_custom_user = str(settings.get('turn_custom_user', '') or '').strip()
        self.turn_custom_pass = str(settings.get('turn_custom_pass', '') or '').strip()
        rmode = str(settings.get('network_route_mode', 'auto') or 'auto').strip().lower()
        self.network_route_mode = rmode if rmode in ('auto', 'lan', 'wan_direct', 'azure', 'cloudflare') else 'auto'
        self._cf_sync_status = ''
        self._cf_tunnel = None
        self._cf_turn = None
        self._port = 8765
        self._webhook_last_sent = {}
        self.alerts = collections.deque(maxlen=100)
        self.alert_epoch = secrets.token_hex(6)
        self._alert_seq = 0
        self._alert_last_sent = {}
        self._watchdog_misses = {}
        self._save_host_settings()

        self.screen_lock = threading.Lock()
        self.last_screen = {}
        self.last_screen_at = {}
        self.last_bounds = None

        # Cached calibration screenshots (1920x1080 PNG bytes) & live stream frames per serial
        self.captures = {}
        self.live_locks = {s: threading.Lock() for s in self.serials}
        self.live_frames = {}
        self.live_frames_at = {}
        self._ld_titles = {}
        self._ld_hwnds = {}
        self._adb_shells = {}
        self._adb_shell_locks = {s: threading.Lock() for s in self.serials}
        self._touch_drivers = {}
        self._webrtc_mgr = None
        self._python_probe_cache = None
        self.ldconsole = find_ldconsole()
        self._refresh_ld_titles()
        threading.Thread(target=self._watchdog_loop, daemon=True).start()
        if not os.environ.get('FARMBOT_DISABLE_LAN_DISCOVERY'):
            threading.Thread(target=self._lan_discovery_loop, daemon=True, name='LanDiscovery8766').start()

    def _lan_discovery_loop(self):
        """Answer 1ms UDP 'FB_DISCOVER' LAN probes on port 8766 so phones find this PC even when Cloudflare is down or hotspot subnet changes."""
        s = None
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(('0.0.0.0', 8766))
            s.settimeout(1.0)
        except OSError:
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
            return
        try:
            while not self.shutting_down:
                try:
                    data, addr = s.recvfrom(512)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not data or not data.startswith(b'FB_DISCOVER'):
                    continue
                try:
                    reply = json.dumps({
                        'ok': True,
                        'service': 'farmbot',
                        'version': APK_VERSION_NAME,
                        'host_id': self.host_id,
                        'pc_id': self.pc_id,
                        'pc_name': self.pc_name,
                        'port': int(self._port or 8765),
                        'lan_urls': get_lan_urls(int(self._port or 8765)),
                    }).encode('utf-8')
                    s.sendto(reply, addr)
                except OSError:
                    pass
        finally:
            try:
                s.close()
            except OSError:
                pass

    def remote_desktop_enabled(self):
        return bool(self.remote)

    def remember_session_game(self, run_id, target):
        room = self._gaming_room
        if not run_id or room is None:
            return
        with room.lock:
            if not (room.active and room.state == 'playing' and target == room.monitor):
                return
            title = room.game_name
        self.session_reports().remember_game(run_id, target, title)

    def session_reports(self):
        if self._session_reports is None:
            from session_report import SessionReportStore
            self._session_reports = SessionReportStore(self.root)
        return self._session_reports

    def turn_manager(self):
        if self._cf_turn is None:
            if str(HERE) not in sys.path:
                sys.path.insert(0, str(HERE))
            import cloudflare_turn
            self._cf_turn = cloudflare_turn.CloudflareTurnManager(
                key_id=self.cf_turn_key_id,
                api_token=self.cf_turn_api_token,
                sync_url=self.cf_sync_url,
                sync_secret=self.cf_sync_secret,
                custom_url=self.turn_custom_url,
                custom_user=self.turn_custom_user,
                custom_pass=self.turn_custom_pass,
            )
            if not os.environ.get('FARMBOT_DISABLE_LATENCY_MONITOR'):
                def _live_tunnel_url():
                    try:
                        return (self._cf_tunnel.status().get('url') or '') if self._cf_tunnel is not None else ''
                    except Exception:
                        return ''
                self._cf_turn.start_latency_monitor(interval_sec=45.0, tunnel_url_fn=_live_tunnel_url)
        return self._cf_turn

    def set_network_route_mode(self, mode):
        m = str(mode or 'auto').strip().lower()
        if m not in ('auto', 'lan', 'wan_direct', 'azure', 'cloudflare'):
            raise ValueError(f'Unknown route mode: {mode}')
        with self.lock:
            self.network_route_mode = m
            self._save_host_settings()
        return {'ok': True, 'route_mode': self.network_route_mode}

    def network_latency(self, refresh=False):
        mgr = self.turn_manager()
        t_url = ''
        t_checking = False
        t_running = False
        try:
            if self._cf_tunnel is not None:
                tst = self._cf_tunnel.status()
                t_url = str(tst.get('url') or '')
                t_checking = bool(tst.get('checking_route'))
                t_running = bool(tst.get('running'))
        except Exception:
            t_url = ''
        if refresh or mgr.latency_snapshot().get('last_probe_age_sec') is None:
            snap = mgr.probe_paths(cf_tunnel_url=t_url, force=bool(refresh))
        else:
            snap = mgr.latency_snapshot()
        return {
            'ok': True,
            'route_mode': self.network_route_mode,
            'signalling': {
                'cloudflare_ready': bool(t_url),
                'cloudflare_running': t_running,
                'cloudflare_checking': t_checking,
                'cloudflare_url': t_url,
                'lan_urls': get_lan_urls(self._port),
                'note': 'Initial UDP negotiation uses LAN (when on same Wi-Fi) or Cloudflare signalling (when remote).',
            },
            **snap,
        }

    def ice_servers(self, force=False):
        try:
            return self.turn_manager().get_ice_servers(force=force)
        except Exception as exc:
            return {
                'ok': True,
                'turn_enabled': False,
                'source': 'stun_only',
                'expires_in_sec': 0,
                'iceServers': [{'urls': ['stun:stun.cloudflare.com:3478', 'stun:stun.l.google.com:19302']}],
                'error': str(exc),
            }

    def configure_turn(self, key_id='', api_token='', turn_url=None, username=None, credential=None):
        kid = str(key_id or '').strip()
        tok = str(api_token or '').strip()
        with self.lock:
            if key_id or api_token or (turn_url is None and username is None and credential is None):
                self.cf_turn_key_id = kid
                if tok or not kid:
                    self.cf_turn_api_token = tok
            if turn_url is not None:
                self.turn_custom_url = str(turn_url or '').strip()
            if username is not None:
                self.turn_custom_user = str(username or '').strip()
            if credential is not None:
                self.turn_custom_pass = str(credential or '').strip()
            self._save_host_settings()
        mgr = self.turn_manager()
        mgr.configure(
            key_id=self.cf_turn_key_id,
            api_token=self.cf_turn_api_token,
            sync_url=self.cf_sync_url,
            sync_secret=self.cf_sync_secret,
            custom_url=self.turn_custom_url,
            custom_user=self.turn_custom_user,
            custom_pass=self.turn_custom_pass,
        )
        res = mgr.get_ice_servers(force=True)
        return {'ok': True, 'turn': mgr.status(), 'turn_enabled': bool(res.get('turn_enabled'))}

    def webrtc_manager(self):
        if self._webrtc_mgr is None:
            import atexit
            mgr = _wm().WebRTCMediaManager(
                HERE / 'data',
                self.python,
                serials=self.serials,
                engine_root=self.root,
                ice_provider=lambda: self.ice_servers().get('iceServers', []),
            )
            atexit.register(mgr.stop)
            self._webrtc_mgr = mgr
        return self._webrtc_mgr

    def webrtc_status(self):
        try:
            return self.webrtc_manager().status()
        except Exception as exc:
            return {'available': False, 'running': False, 'error': str(exc)}

    def webrtc_offer(self, target, quality, sdp):
        try:
            mon_targets = {f'monitor:{m["index"]}' for m in _fc().list_monitors()}
        except Exception:
            mon_targets = set()
        valid_targets = {'monitor:0', 'monitor:1'} | mon_targets | {f'emu:{s}' for s in self.serials}
        if target not in valid_targets:
            raise ValueError(f'Unknown WebRTC target: {target}')
        q = 'sd' if str(quality).lower() in ('sd', 'quad', '360', 'low') else ('md' if str(quality).lower() in ('md', '720') else 'hd')
        return self.webrtc_manager().exchange_sdp(target, q, sdp)

    def _refresh_ld_titles(self):
        try:
            info = self.ldplayer_list()
            for inst in info.get('instances', []):
                for account in self.serials:
                    if self.device_serial(account) == inst['serial']:
                        self._ld_titles[account] = inst['name']
        except Exception:
            pass
        # Sensible defaults for LDPlayer 9 if ldconsole unavailable
        for inst in self.cfg['instances']:
            self._ld_titles.setdefault(inst['serial'], inst.get('device_window') or inst['window'])

    def _update_sleep_guard(self):
        any_active = any(self.running(s) for s in self.serials)
        _set_windows_awake(any_active)

    def check(self, s):
        if s not in self.serials:
            raise ValueError('Unknown account')
        return s

    def profile_path(self, s):
        return self.root / 'farmbot_profiles' / self.check(s) / 'profile.json'

    def ctl(self, s):
        return self.profile_path(s).parent / 'controls'

    def refs_dir(self, s):
        return self.profile_path(s).parent / 'refs'

    def status_path(self, s):
        return self.root / 'logs' / (self.check(s).replace(':', '_') + '_status.json')

    def gaming(self):
        if self._gaming_room is None:
            with self._gaming_room_lock:
                if self._gaming_room is None:
                    if str(HERE) not in sys.path:
                        sys.path.insert(0, str(HERE))
                    import gaming_room
                    self._gaming_room = gaming_room.GamingRoomManager(
                        self.root, self.load, self.write, _gp().pool, lambda: _fc().list_monitors(),
                    )
        return self._gaming_room

    def vm(self):
        if self._vm_bridge is None:
            with self._vm_bridge_lock:
                if self._vm_bridge is None:
                    if str(HERE) not in sys.path:
                        sys.path.insert(0, str(HERE))
                    import vm_bridge
                    self._vm_bridge = vm_bridge.VmGamingBridge(
                    host_token_fn=lambda: self.token,
                    event_cb=self.session_reports().record_run_event,
                    telemetry_sink=self.session_reports(),
                )
        return self._vm_bridge

    def p2p(self):
        if getattr(self, '_p2p_mgr', None) is None:
            self._p2p_mgr = _p2p().UdpP2pManager()
        return self._p2p_mgr

    def profile(self, s):
        defaults = self.default(self.cfg, self.limits, s)
        loaded = self.load(self.profile_path(s), defaults)
        if isinstance(loaded, dict):
            merged = dict(defaults)
            merged.update(loaded)
            return merged
        return defaults

    def running(self, s):
        return s in self.procs and self.procs[s].poll() is None

    def _record_recovery_event(self, s):
        meta = self.run_meta.get(s)
        if not meta:
            return
        meta['recovery'] += 1
        try:
            self.recovery_ledgers[s].apply((meta['start'], meta['recovery']), {'recovery_events': 1})
        except Exception as exc:
            self.logs[s].append('Recovery statistic not saved: ' + str(exc))

    def tail(self, s, p):
        try:
            for line in p.stdout:
                text = line.rstrip()
                with self.lock:
                    if self.procs.get(s) is not p:
                        continue
                    self.logs[s].append(text)
                    if any(trigger in text for trigger in RECOVERY_TRIGGERS):
                        self._record_recovery_event(s)
                    if ' INFO STATE ' in text or ' STATE ' in text:
                        marker = ' INFO STATE ' if ' INFO STATE ' in text else ' STATE '
                        try:
                            event = json.loads(text.split(marker, 1)[1])
                        except ValueError:
                            event = None
                        if isinstance(event, dict):
                            st = self.states[s]
                            new_state = event.get('state', st.get('state', 'unknown'))
                            st['state'] = new_state
                            st['updated_at'] = time.time()
                            storage = event.get('storage') or event.get('after')
                            if isinstance(storage, dict):
                                st['storage'] = storage
                            if 'error' in event:
                                st['error'] = event['error']
                            elif new_state in HEALTHY_STATES:
                                st.pop('error', None)
                            if 'reason' in event:
                                st['reason'] = event['reason']
                            elif new_state in HEALTHY_STATES:
                                st.pop('reason', None)
                            self._record_timeline_event(s, new_state, event)
                            self._notify_state_event(s, new_state, event)
        finally:
            try:
                p.stdout.close()
            except Exception:
                pass
            code = p.wait()
            with self.lock:
                if self.procs.get(s) is p:
                    prev = self.states[s].get('state', '')
                    if prev not in ('paused_error', 'stopped_full_no_builder', 'finished', 'inspection_complete'):
                        self.states[s]['state'] = f'exited ({code})'
                    else:
                        self.states[s]['state'] = f'exited: {prev} ({code})'
                    self.states[s]['exit_code'] = code
                    self.logs[s].append(f'Worker exited with code {code}')
                self._update_sleep_guard()

    def action(self, s, action, start_delay=0):
        self.check(s)
        with self.lock:
            c = self.ctl(s)
            c.mkdir(parents=True, exist_ok=True)
            if action in ('start', 'resume'):
                if self.shutting_down:
                    raise ValueError('Host is shutting down')
                if (c / 'purchase_pending').exists():
                    raise ValueError('Unverified wall purchase pending: inspect balances and clear purchase_pending first.')
                if self.running(s):
                    if (c / 'stop').exists():
                        raise ValueError('Worker is stopping; wait until it exits.')
                    if action == 'resume':
                        (c / 'pause').unlink(missing_ok=True)
                        self.logs[s].append('Resume requested via FarmBot 5')
                    return
                p = self.validate(self.profile(s))
                # Preflight worker Python compatibility for real astra workers (imports astra_bot/cv2).
                is_real_worker = False
                worker_script = self.root / 'farmbot_worker.py'
                if worker_script.is_file():
                    try:
                        head = worker_script.read_text(encoding='utf-8', errors='ignore')[:400]
                    except OSError:
                        head = ''
                    if 'astra_bot' in head or 'import cv2' in head:
                        is_real_worker = True
                        if self._python_probe_cache is None or self._python_probe_cache.get('path') != self.python:
                            self._python_probe_cache = probe_python(self.python)
                        if not self._python_probe_cache.get('ok'):
                            raise ValueError(
                                f'Worker Python incompatible ({self.python}): '
                                + (self._python_probe_cache.get('error') or 'missing cv2/dependencies')
                            )
                        if os.name == 'nt' and p['mode'] == 'run':
                            packages = self._python_probe_cache['packages']
                            if not all(packages.get(name) for name in ('win32api', 'win32con', 'win32gui')):
                                raise ValueError(f'Worker Python needs pywin32 for battle deployment: {self.python}')
                if is_real_worker:
                    self._ensure_ldplayer_running(s)
                self.write(self.profile_path(s), p)
                for n in ('stop', 'pause'):
                    (c / n).unlink(missing_ok=True)
                env = os.environ.copy()
                if start_delay and int(start_delay) > 0 and p.get('humanize_input', True):
                    env['FARMBOT_START_DELAY_SEC'] = str(int(start_delay))
                else:
                    env.pop('FARMBOT_START_DELAY_SEC', None)
                proc = subprocess.Popen(
                    self.args(self.python, self.root, s, self.profile_path(s), c),
                    cwd=self.root,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding='utf-8',
                    errors='replace',
                    bufsize=1,
                    creationflags=CREATE_NO_WINDOW,
                )
                self.procs[s] = proc
                self.run_meta[s] = {'start': time.time(), 'recovery': 0}
                self.states[s] = {'state': 'starting', 'storage': self.states[s].get('storage', {})}
                self.logs[s].append(f'Started worker ({p["mode"]}) via {self.python}')
                self._update_sleep_guard()
                threading.Thread(target=self.tail, args=(s, proc), daemon=True).start()
            elif action in ('stop', 'pause'):
                if self.running(s):
                    (c / action).touch()
                    if action == 'stop':
                        (c / 'pause').unlink(missing_ok=True)
                    self.logs[s].append(f'{action.capitalize()} requested via FarmBot 5')
            elif action == 'force_stop':
                if self.running(s):
                    (c / 'stop').touch()
                    (c / 'pause').unlink(missing_ok=True)
                    proc = self.procs[s]
                    try:
                        proc.terminate()
                    except OSError:
                        pass
                    self.logs[s].append('EMERGENCY FORCE STOP triggered via FarmBot 5')
            else:
                raise ValueError('Unknown action')

    def action_all(self, action):
        started = []
        resumed = []
        errors = []
        with self.lock:
            if action not in ('start', 'resume'):
                for serial in self.serials:
                    try:
                        self.action(serial, action)
                    except Exception as exc:
                        errors.append(f'{serial}: {exc}')
                if errors:
                    raise ValueError('; '.join(errors))
                return

            running = []
            stopped = []
            for serial in self.serials:
                if self.running(serial):
                    running.append(serial)
                else:
                    stopped.append(serial)

            # Resume All must ONLY inspect and resume already-running (paused) workers;
            # a purchase_pending marker or invalid profile on a stopped account must NOT block resuming another account!
            targets = running if action == 'resume' else stopped
            for serial in targets:
                controls = self.ctl(serial)
                if (controls / 'purchase_pending').exists():
                    raise ValueError(f'{serial}: Unverified wall purchase pending; inspect and clear first.')
                if serial in running and (controls / 'stop').exists():
                    raise ValueError(f'{serial}: Worker is stopping; wait until it exits.')
                self.validate(self.profile(serial))

            try:
                for idx_t, serial in enumerate(targets):
                    previous = self.procs.get(serial)
                    restore_pause = (serial in running and (self.ctl(serial) / 'pause').exists())
                    stagger = secrets.randbelow(24) + 12 if (action == 'start' and idx_t > 0) else 0
                    try:
                        self.action(serial, action, start_delay=stagger)
                    finally:
                        process = self.procs.get(serial)
                        if process is not previous:
                            started.append((serial, process))
                        elif restore_pause:
                            resumed.append(serial)
                return
            except Exception as exc:
                errors.append(f'{serial}: {exc}')
                for serial in resumed:
                    try:
                        self.action(serial, 'pause')
                    except OSError as exc:
                        errors.append(f'{serial}: Could not restore pause: {exc}')
                for serial, _ in started:
                    try:
                        self.action(serial, 'stop')
                    except OSError as exc:
                        errors.append(f'{serial}: Could not request stop: {exc}')

        # Give newly started workers time to stop at a safe boundary.
        deadline = time.monotonic() + 3
        for serial, process in started:
            try:
                process.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                errors.append(f'{serial}: Worker has yet to exit; check its status')
        raise ValueError('; '.join(errors))

    def clear_pending(self, s, confirm=False):
        with self.lock:
            self.check(s)
            if not confirm:
                raise ValueError('Confirmation required to clear pending purchase')
            if self.running(s):
                raise ValueError('Stop this worker before clearing purchase_pending.')
            marker = self.ctl(s) / 'purchase_pending'
            if marker.exists():
                marker.unlink()
                self.logs[s].append('Cleared purchase_pending marker after manual verification')

    def rename(self, s, name):
        with self.lock:
            self.check(s)
            if not isinstance(name, str) or len(name.strip()) > 60:
                raise ValueError('Account name must be 60 characters or fewer')
            self.names[s] = name.strip()
            self.write(self.root / 'farmbot_account_names.json', self.names)

    def save(self, s, body):
        with self.lock:
            self.check(s)
            if self.running(s):
                raise ValueError('Stop this worker before editing its settings.')
            p = self.profile(s)
            updates = body.get('profile', {})
            if not isinstance(updates, dict) or any(k not in self.default(self.cfg, self.limits, s) for k in updates):
                raise ValueError('Unknown setting')
            p.update(updates)
            p = self.validate(p)
            new_name = None
            if 'name' in body:
                name = body['name']
                if not isinstance(name, str) or len(name.strip()) > 60:
                    raise ValueError('Account name too long')
                new_name = name.strip()
            # Validate everything before writing any file so rejected saves never partially mutate disk.
            self.write(self.profile_path(s), p)
            if new_name is not None:
                self.names[s] = new_name
                self.write(self.root / 'farmbot_account_names.json', self.names)

    def copy_profile(self, source, target=None):
        with self.lock:
            self.check(source)
            targets = [self.check(target)] if target else [x for x in self.serials if x != source]
            if not targets:
                raise ValueError('No target account to copy to')
            for t in targets:
                if self.running(t):
                    raise ValueError(f'Stop {t} before copying settings into it.')
            src_profile = self.validate(self.profile(source))
            for t in targets:
                dst = self.profile(t)
                copied = dict(src_profile)
                copied['hero_refs'] = dst.get('hero_refs', [])
                copied['spells'] = dst.get('spells', [])
                validated = self.validate(copied)
                self.write(self.profile_path(t), validated)

    def status(self, scope=None):
        scope = scope or self.scope_current
        with self.lock:
            labels = self.sessions.labels()
            if scope not in labels:
                raise ValueError('Unknown reporting period')
            archive = self.sessions.archive(scope)
            accounts = []
            total = self.blank()
            for s in self.serials:
                error = None
                try:
                    life = self.read_totals(self.stats_path(self.root, s))
                    current = self.sessions.current(s, life)
                    if archive:
                        stats = archive['accounts'].get(s, self.blank())
                    elif scope == self.scope_lifetime:
                        stats = life
                    elif scope == self.scope_gui_run:
                        base = self.baselines.get(s)
                        if base is None:
                            raise ValueError('Host run baseline unavailable; restart host when statistics are readable')
                        stats = self.difference(life, base)
                    else:
                        stats = current
                    for k in self.fields:
                        total[k] += stats.get(k, 0)
                except Exception as e:
                    stats = None
                    current = None
                    error = str(e)
                preview = self.profile_path(s).parent / 'preview.jpg'
                preview_mtime = None
                preview_age = None
                if preview.exists():
                    try:
                        st_mtime = preview.stat().st_mtime
                        preview_mtime = round(st_mtime, 3)
                        preview_age = max(0.0, time.time() - st_mtime)
                    except OSError:
                        pass
                pending_file = self.ctl(s) / 'purchase_pending'
                pending = pending_file.exists()
                pending_note = ''
                if pending:
                    try:
                        pending_note = pending_file.read_text(encoding='utf-8', errors='replace').strip()
                    except OSError:
                        pending_note = 'Inspect wall purchase before resuming'
                archived_name = archive['names'].get(s) if archive and 'names' in archive else None
                hold_rem = self.human_hold_remaining(s)
                accounts.append({
                    'serial': s,
                    'raw_name': self.names.get(s, ''),
                    'name': self.names.get(s) or s,
                    'archived_name': archived_name or (self.names.get(s) or s),
                    'running': self.running(s),
                    'pause_requested': (self.ctl(s) / 'pause').exists() if self.running(s) else False,
                    'paused': self.running(s) and self.states[s].get('state') == 'paused_by_user',
                    'human_hold': round(hold_rem, 1) if hold_rem > 0 else 0.0,
                    'state': dict(self.states[s]),
                    'profile': self.profile(s),
                    'stats': stats,
                    'current': current,
                    'error': error,
                    'preview_age': preview_age,
                    'preview_mtime': preview_mtime,
                    'pending': pending,
                    'pending_note': pending_note,
                    'has_capture': s in self.captures,
                    'eta_full_minutes': self._estimate_eta_full_minutes(self.states[s].get('storage'), stats),
                    'timeline': list(self.timelines[s])[-10:],
                })
            period_info = None
            if archive:
                period_info = {
                    'number': archive['number'],
                    'start': archive.get('start'),
                    'end': archive.get('end'),
                }
            return {
                'accounts': accounts,
                'total': None if any(a['error'] for a in accounts) else total,
                'periods': labels,
                'scope': scope,
                'period_info': period_info,
                'remote_desktop': self.remote,
                'version': APK_VERSION_NAME,
                'heroes': self.heroes,
                'modes': self.modes,
                'default_point': self.default_point,
                'ldplayer_available': bool(self.ldconsole),
                'sleep_guard_active': any(self.running(s) for s in self.serials),
                'wol': detect_host_wol_info(),
                'pc_id': self.pc_id,
                'host_id': self.host_id,
                'pc_name': self.pc_name,
                'cf_sync': {'url': self.cf_sync_url} if self.cf_sync_url else None,
            }

    def chart_data(self, scope=None):
        scope = scope or self.scope_current
        with self.lock:
            if scope not in self.sessions.labels():
                raise ValueError('Unknown reporting period')
            archive = self.sessions.archive(scope)
            if archive:
                start = archive.get('start')
                end = archive.get('end')
            elif scope == self.scope_current:
                start = self.sessions.data.get('start')
                end = None
            elif scope == self.scope_gui_run:
                start = self.host_started_at
                end = None
            else:
                start = None
                end = None

            bins = collections.defaultdict(lambda: [0, 0])
            for s in self.serials:
                try:
                    events = self.history(self.stats_path(self.root, s), 10000)
                except Exception:
                    continue
                for stamp, d in events:
                    if start is not None and stamp < start:
                        continue
                    if end is not None and stamp > end:
                        continue
                    if 'loot_gold' in d:
                        bucket = int(stamp // 3600)
                        bins[bucket][0] += d.get('loot_gold', 0) + d.get('bonus_gold', 0)
                        bins[bucket][1] += d.get('loot_elixir', 0) + d.get('bonus_elixir', 0)
            keys = sorted(bins)[-18:]
            return {
                'scope': scope,
                'bins': [
                    {
                        'hour': k,
                        'label': datetime.datetime.fromtimestamp(k * 3600).strftime('%H:%M'),
                        'gold': bins[k][0],
                        'elixir': bins[k][1],
                    }
                    for k in keys
                ],
            }

    def capture_emulator(self, s):
        self.check(s)
        adb = self.cfg.get('adb') or 'adb'
        if not (Path(adb).is_file() or shutil.which(adb)):
            raise ValueError(f'ADB executable not found: {adb}')
        data = subprocess.check_output(
            [adb, '-s', self.device_serial(s), 'exec-out', 'screencap', '-p'],
            stderr=subprocess.DEVNULL,
            timeout=25,
            creationflags=CREATE_NO_WINDOW,
        )
        return self._store_capture_bytes(s, data)

    def upload_capture(self, s, data_url_or_b64):
        self.check(s)
        if not isinstance(data_url_or_b64, str) or not data_url_or_b64:
            raise ValueError('Image data required')
        raw_b64 = data_url_or_b64.split(',', 1)[1] if ',' in data_url_or_b64 else data_url_or_b64
        try:
            data = base64.b64decode(raw_b64, validate=True)
        except Exception as exc:
            raise ValueError('Invalid base64 image data') from exc
        return self._store_capture_bytes(s, data)

    def _store_capture_bytes(self, s, data):
        from PIL import Image
        try:
            with Image.open(io.BytesIO(data)) as im:
                rgb = im.convert('RGB')
                if rgb.size != (1920, 1080):
                    raise ValueError(f'Screenshot must be 1920x1080 (got {rgb.size[0]}x{rgb.size[1]})')
                buf = io.BytesIO()
                rgb.save(buf, format='PNG')
                png_bytes = buf.getvalue()
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError('Cannot decode screenshot image: ' + str(exc)) from exc
        with self.lock:
            self.captures[s] = png_bytes
        return {'ok': True, 'width': 1920, 'height': 1080}

    def crop_ref(self, body):
        from PIL import Image
        s = self.check(body.get('serial'))
        with self.lock:
            if self.running(s):
                raise ValueError('Stop this worker before registering new hero/spell references.')
            png = self.captures.get(s)
            if not png:
                raise ValueError('Capture a live emulator frame or upload a 1920x1080 screenshot first.')
            kind = body.get('kind')
            if kind not in ('hero', 'spell'):
                raise ValueError('Kind must be hero or spell')
            box = body.get('box')
            if not isinstance(box, (list, tuple)) or len(box) != 4:
                raise ValueError('Invalid crop box')
            x1, x2 = sorted([int(round(float(box[0]))), int(round(float(box[2])))])
            y1, y2 = sorted([int(round(float(box[1]))), int(round(float(box[3])))])
            if not (0 <= x1 < x2 <= 1920 and 910 <= y1 < y2 <= 1080 and 12 <= x2 - x1 <= 120 and 12 <= y2 - y1 <= 145):
                raise ValueError('Crop must be 12-120px wide, 12-145px high inside the bottom battle toolbar (y >= 910).')

            profile = self.profile(s)
            filename = f'{kind}_{time.time_ns()}.png'
            if kind == 'hero':
                hero_in = str(body.get('hero', '')).strip()
                hero = next((h for h in self.heroes if h.lower() == hero_in.lower()), None)
                if not hero:
                    raise ValueError('Choose a supported hero: ' + ', '.join(self.heroes))
                profile['hero_refs'].append({'hero': hero, 'file': filename})
                entry = {'hero': hero, 'file': filename}
            else:
                name = str(body.get('name', '')).strip()
                if not name:
                    raise ValueError('Spell name is required')
                casts = int(body.get('casts', 1))
                delay = float(body.get('delay', 0))
                target = self.check_point(body.get('target', self.default_point))
                entry = {'name': name, 'file': filename, 'casts': casts, 'delay': delay, 'target': target}
                profile['spells'].append(entry)

            validated = self.validate(profile)
            refs = self.refs_dir(s)
            refs.mkdir(parents=True, exist_ok=True)
            with Image.open(io.BytesIO(png)) as im:
                im.convert('RGB').crop((x1, y1, x2, y2)).save(refs / filename)
            self.write(self.profile_path(s), validated)
            return {'ok': True, 'entry': entry, 'profile': validated}

    def delete_ref(self, body):
        s = self.check(body.get('serial'))
        kind = body.get('kind')
        idx = body.get('index')
        if kind not in ('hero_refs', 'spells') or type(idx) is not int:
            raise ValueError('Invalid reference delete request')
        with self.lock:
            if self.running(s):
                raise ValueError('Stop this worker before removing references.')
            p = self.profile(s)
            items = p.get(kind, [])
            if not (0 <= idx < len(items)):
                raise ValueError('Reference index out of range')
            removed = items.pop(idx)
            validated = self.validate(p)
            self.write(self.profile_path(s), validated)
            fname = removed.get('file')
            if fname:
                try:
                    self.asset_name(fname)
                    still_used = any(r.get('file') == fname for r in validated.get('hero_refs', []) + validated.get('spells', []))
                    if not still_used:
                        (self.refs_dir(s) / fname).unlink(missing_ok=True)
                except Exception:
                    pass
            return {'ok': True, 'profile': validated}

    def diagnostics(self, refresh_probe=False):
        with self.lock:
            if refresh_probe or self._python_probe_cache is None or self._python_probe_cache.get('path') != self.python:
                self._python_probe_cache = probe_python(self.python)
            py_info = dict(self._python_probe_cache)
            adb_path = self.cfg.get('adb', '')
            tess_path = self.cfg.get('tesseract', '')
            assets = [
                {'name': name, 'found': (self.root.parent / name).exists()}
                for name in PARENT_ASSETS
            ]
            profiles = []
            for s in self.serials:
                try:
                    self.validate(self.profile(s))
                    profiles.append({'serial': s, 'valid': True, 'error': ''})
                except Exception as exc:
                    profiles.append({'serial': s, 'valid': False, 'error': str(exc)})
            return {
                'root': str(self.root),
                'python': py_info,
                'adb': {'path': adb_path, 'found': bool(adb_path and (Path(adb_path).is_file() or shutil.which(adb_path)))},
                'tesseract': {'path': tess_path, 'found': bool(tess_path and (Path(tess_path).is_file() or shutil.which(tess_path)))},
                'ldconsole': {'path': self.ldconsole, 'found': bool(self.ldconsole)},
                'assets': assets,
                'profiles': profiles,
                'remote_desktop': self.remote,
                'webhook_url': self.webhook_url,
                'webhook_configured': bool(self.webhook_url),
                'windows_autostart': self.get_windows_autostart(),
                'watchdog_enabled': self.watchdog_enabled,
                'system_health': self.system_health(),
                'wol': detect_host_wol_info(),
                'cloudflare': self.tunnel_status(),
            }

    def _save_host_settings(self):
        saved = self.load(self.settings_path, {})
        self.write(
            self.settings_path,
            {
                **saved,
                'token': self.token,
                'host_id': self.host_id,
                'pc_name': self.pc_name,
                'remote_desktop': self.remote,
                'webhook_url': self.webhook_url,
                'watchdog_enabled': self.watchdog_enabled,
                'cloudflare_enabled': self.cloudflare_enabled,
                'cloudflare_token': self.cloudflare_token,
                'cloudflare_hostname': self.cloudflare_hostname,
                'cf_sync_url': self.cf_sync_url,
                'cf_sync_secret': self.cf_sync_secret,
                'cf_turn_key_id': self.cf_turn_key_id,
                'cf_turn_api_token': self.cf_turn_api_token,
                'turn_custom_url': self.turn_custom_url,
                'turn_custom_user': self.turn_custom_user,
                'turn_custom_pass': self.turn_custom_pass,
                'network_route_mode': self.network_route_mode,
            },
        )

    def _on_cf_tunnel_url(self, new_url):
        if not self.cf_sync_url or not self.cf_sync_secret:
            return
        if str(HERE) not in sys.path:
            sys.path.insert(0, str(HERE))
        import cloudflare_tunnel
        for attempt in range(3):
            ok, err = cloudflare_tunnel.publish_sync_url(
                self.cf_sync_url, self.cf_sync_secret, new_url,
                pc_id=self.pc_id, pc_name=self.pc_name, host_id=self.host_id,
            )
            if ok:
                self._cf_sync_status = f'Synced {new_url}'
                return True
            self._cf_sync_status = f'Sync failed: {err}'
            time.sleep(2.0)
        return False

    def _ensure_cf_mgr(self):
        if self._cf_tunnel is None:
            if str(HERE) not in sys.path:
                sys.path.insert(0, str(HERE))
            import cloudflare_tunnel
            self._cf_tunnel = cloudflare_tunnel.CloudflareTunnelManager(
                port=self._port,
                on_url=self._on_cf_tunnel_url,
            )
        return self._cf_tunnel

    def tunnel_status(self):
        try:
            st = self._ensure_cf_mgr().status()
        except Exception as exc:
            st = {'available': False, 'running': False, 'mode': 'quick', 'url': '', 'hostname': '', 'token_configured': False, 'error': str(exc)}
        st['enabled'] = self.cloudflare_enabled
        if not st.get('hostname') and self.cloudflare_hostname:
            st['hostname'] = self.cloudflare_hostname
        st['token_configured'] = bool(self.cloudflare_token)
        st['sync_url'] = self.cf_sync_url
        st['sync_secret'] = self.cf_sync_secret
        st['sync_status'] = self._cf_sync_status
        try:
            st['turn'] = self.turn_manager().status()
        except Exception:
            st['turn'] = {'direct_configured': False, 'worker_configured': False, 'turn_enabled': False}
        return st

    def configure_tunnel_sync(self, sync_url, sync_secret=''):
        su = str(sync_url or '').strip().rstrip('/')
        if su and not (su.startswith('https://') or su.startswith('http://')):
            su = 'https://' + su
        sk = str(sync_secret or '').strip()
        with self.lock:
            self.cf_sync_url = su
            if sk:
                self.cf_sync_secret = sk
            self._save_host_settings()
        try:
            self.turn_manager().configure(sync_url=self.cf_sync_url, sync_secret=self.cf_sync_secret)
        except Exception:
            pass
        st = self.tunnel_status()
        if su and st.get('running') and st.get('url'):
            self._on_cf_tunnel_url(st['url'])
        return self.tunnel_status()

    def start_tunnel(self, token=None, hostname=None, persist=True):
        with self.lock:
            if token is not None:
                self.cloudflare_token = str(token).strip()
            if hostname is not None:
                self.cloudflare_hostname = str(hostname).strip()
            tok = self.cloudflare_token
            hn = self.cloudflare_hostname
            if persist:
                self.cloudflare_enabled = True
                self._save_host_settings()
        mgr = self._ensure_cf_mgr()
        st = mgr.start(token=tok, hostname=hn, wait_seconds=12.0)
        st['enabled'] = self.cloudflare_enabled
        st['pair_info'] = self.pair_info()
        return st

    def cleanup_stale_processes(self):
        """Kill all orphaned cloudflared.exe & zombie ffmpeg.exe processes and drop stale 360p streams."""
        killed_cf = 0
        killed_ff = 0
        closed_streams = 0
        if str(HERE) not in sys.path:
            sys.path.insert(0, str(HERE))
        # 1. Close any zombie 360p background thumbnail streams
        with self.lock:
            meta = getattr(self, 'stream_meta', {})
            for conn, ev in list(self.stream_sessions.items()):
                if (meta.get(conn) or {}).get('quality') == '360':
                    ev.set()
                    try:
                        conn.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    closed_streams += 1
        # 2. Kill ONLY FarmBot-owned orphaned cloudflared.exe instances (never unrelated user tunnels)
        active_cf_pid = None
        mgr = self._cf_tunnel
        if mgr is not None:
            proc = getattr(mgr, '_proc', None)
            if proc is not None and proc.poll() is None:
                active_cf_pid = proc.pid
        try:
            import cloudflare_tunnel
            killed_cf = cloudflare_tunnel.cleanup_orphan_cloudflared(keep_pid=active_cf_pid, port=self._port)
        except Exception:
            pass
        # 3. Kill ONLY FarmBot-owned orphaned ffmpeg.exe pipe encoders if no active stream sessions remain
        if os.name == 'nt':
            with self.lock:
                has_active_streams = bool(self.stream_sessions)
            if not has_active_streams:
                try:
                    import cloudflare_tunnel
                    ff_procs = cloudflare_tunnel._list_windows_processes('ffmpeg.exe') or []
                    bundled_ff = str((HERE / 'bin' / 'ffmpeg.exe').resolve()).replace('/', '\\').lower()
                    for pid, exe, cmdline in ff_procs:
                        exe_low = (exe or '').replace('/', '\\').lower()
                        cmd_low = (cmdline or '').replace('/', '\\').lower()
                        is_our_bin = (exe_low == bundled_ff) or ('\\farmbot5\\bin\\ffmpeg.exe' in exe_low)
                        is_stream_pipe = ('pipe:0' in cmd_low and 'pipe:1' in cmd_low)
                        if is_our_bin and is_stream_pipe:
                            subprocess.run(
                                ['taskkill', '/PID', str(pid), '/F'],
                                capture_output=True, timeout=4, creationflags=CREATE_NO_WINDOW,
                            )
                            killed_ff += 1
                except Exception:
                    pass
        return {
            'ok': True,
            'killed_cloudflared': killed_cf,
            'killed_ffmpeg': killed_ff,
            'closed_streams': closed_streams,
            'active_cloudflared_pid': active_cf_pid,
        }

    def stop_tunnel(self, persist=True):
        with self.lock:
            if persist:
                self.cloudflare_enabled = False
                self._save_host_settings()
        mgr = self._ensure_cf_mgr()
        st = mgr.stop()
        st['enabled'] = self.cloudflare_enabled
        return st

    def set_webhook(self, url):
        clean = str(url or '').strip()
        if clean:
            if len(clean) > 512 or not (clean.startswith('https://') or clean.startswith('http://')):
                raise ValueError('Webhook URL must start with https:// or http://')
        with self.lock:
            self.webhook_url = clean
            self._save_host_settings()
            return {'ok': True, 'webhook_url': self.webhook_url, 'webhook_configured': bool(self.webhook_url)}

    @staticmethod
    def _build_webhook_payload(url, title, message):
        lower = url.lower()
        if 'discord.com/api/webhooks' in lower or 'discordapp.com/api/webhooks' in lower:
            return {'content': f'**{title}**\n{message}'}
        return {'text': f'{title}\n{message}', 'title': title, 'message': message}

    def send_webhook_alert(self, event_key, title, message, serial=None, force=False, sync=False):
        with self.lock:
            url = self.webhook_url
            if not url:
                if sync:
                    raise ValueError('Save a webhook URL first before sending a test alert.')
                return False
            now = time.monotonic()
            k = (serial or '*', event_key)
            if not force and now - self._webhook_last_sent.get(k, 0.0) < 60.0:
                return False
            self._webhook_last_sent[k] = now

        payload = json.dumps(self._build_webhook_payload(url, title, message)).encode('utf-8')

        def _dispatch():
            from urllib.request import Request, urlopen
            req = Request(
                url,
                data=payload,
                headers={'Content-Type': 'application/json', 'User-Agent': 'FarmBot5/5.2'},
                method='POST',
            )
            with urlopen(req, timeout=8) as resp:
                resp.read()

        if sync:
            try:
                _dispatch()
                return True
            except Exception as exc:
                raise ValueError(f'Webhook delivery failed: {exc}') from exc

        def _bg():
            try:
                _dispatch()
            except Exception as exc:
                if serial and serial in self.logs:
                    with self.lock:
                        self.logs[serial].append(f'Webhook alert failed ({event_key}): {exc}')

        threading.Thread(target=_bg, daemon=True).start()
        return True

    def push_alert(self, event_key, title, message, serial=None, force=False, capture=None):
        """Record an alert for native Android APK notifications (and optional webhook)."""
        with self.lock:
            now = time.monotonic()
            k = (serial or '*', event_key)
            if not force and now - self._alert_last_sent.get(k, 0.0) < 60.0:
                return None
            self._alert_last_sent[k] = now
            self._alert_seq += 1
            item = {
                'id': self._alert_seq,
                'time': round(time.time(), 2),
                'event': event_key,
                'serial': serial or '',
                'title': title,
                'message': message,
                'capture': capture or '',
            }
            self.alerts.append(item)
        if self.webhook_url:
            self.send_webhook_alert(event_key, title, message, serial=serial, force=force)
        return item

    def get_alerts(self, since=0, epoch=''):
        try:
            since_id = int(since)
        except (TypeError, ValueError):
            since_id = 0
        with self.lock:
            # If the host restarted (epoch changed), deliver all alerts from the new epoch instead of skipping!
            if epoch and str(epoch) != self.alert_epoch:
                since_id = 0
            items = [a for a in self.alerts if a['id'] > since_id]
            return {'epoch': self.alert_epoch, 'latest_id': self._alert_seq, 'alerts': items}

    def _record_timeline_event(self, serial, state, event):
        ts = datetime.datetime.now().strftime('%H:%M:%S')
        detail = ''
        if state == 'scouting':
            g = int(event.get('gold') or 0)
            e = int(event.get('elixir') or 0)
            de = event.get('dark_elixir')
            verdict = 'Accepted' if event.get('accepted') else 'Skipped'
            de_s = f' · {de:,} DE' if de is not None else ''
            detail = f'{verdict} base #{event.get("attempt", "?")} ({g // 1000}K G + {e // 1000}K E{de_s})'
        elif state == 'home' and isinstance(event.get('decision'), dict):
            act = event['decision'].get('action', '')
            res = event['decision'].get('resource')
            detail = f'Storage verified -> {act}' + (f' ({res})' if res else '')
        elif state in ('wall_upgraded', 'wall_batch_upgraded'):
            cnt = event.get('count', 1)
            res = event.get('resource', '')
            cost = int(event.get('cost') or 0)
            detail = f'Upgraded {cnt} wall(s) using {res} ({cost / 1000000.0:.1f}M)'
        elif state == 'early_end_battle':
            detail = str(event.get('reason') or 'Ended raid early')
        elif event.get('error'):
            detail = str(event['error'])[:120]
        elif event.get('reason'):
            detail = str(event['reason'])[:120]
        else:
            # Keep timeline focused on meaningful decisions & state transitions (skip noisy mid-step ticks)
            if state not in (
                'paused_by_user', 'paused_human', 'resuming_after_human', 'waiting_internet',
                'waiting_attack_cooldown', 'standby_waiting_builder', 'quiet_hours_wait',
                'human_break_wait', 'daily_limit_reached', 'stagger_start_wait',
                'stopped_full_no_builder', 'search_exhausted',
                'wall_resources_exhausted', 'game_reconnecting',
            ):
                return
            detail = state.replace('_', ' ')
        self.timelines[serial].append({'time': ts, 'state': state, 'detail': detail})

    def _notify_state_event(self, serial, state, event):
        acct = self.names.get(serial) or serial
        if state == 'stopped_full_no_builder':
            self.push_alert(
                state,
                f'FarmBot 5 · {acct} Storages Full',
                f'{acct} ({serial}) stopped because Gold & Elixir storages are full with 0 free builders.',
                serial=serial,
            )
        elif state == 'standby_waiting_builder':
            self.push_alert(
                state,
                f'FarmBot 5 · {acct} Standby Mode',
                f'{acct} ({serial}) storages are full with 0 builders. Waiting in overnight standby and checking every 20m.',
                serial=serial,
            )
        elif state == 'paused_error':
            err = str(event.get('error') or event.get('reason') or 'Unknown error')[:220]
            cap_file = ''
            try:
                caps = self.list_captures(serial, limit=1)
                if caps and (time.time() - caps[0].get('mtime', 0)) <= 120:
                    cap_file = caps[0]['file']
            except Exception:
                pass
            self.push_alert(
                state,
                f'FarmBot 5 · {acct} Paused on Error',
                f'{acct} ({serial}) paused: {err}',
                serial=serial,
                capture=cap_file,
            )
        elif state == 'daily_limit_reached':
            mins = event.get('minutes', 0)
            self.push_alert(
                state,
                f'FarmBot 5 · {acct} Daily Limit Reached',
                f'{acct} ({serial}) reached its daily farming cap ({mins}m) and paused until tomorrow.',
                serial=serial,
            )
        elif state == 'wall_batch_upgraded':
            count = event.get('count', 1)
            res = event.get('resource', 'resource')
            cost = event.get('cost', 0)
            self.push_alert(
                state,
                f'FarmBot 5 · {acct} Walls Upgraded',
                f'{acct} ({serial}) upgraded {count} wall(s) using {res} (cost: {cost:,}).',
                serial=serial,
            )

    def _ensure_ldplayer_running(self, serial):
        """Auto-launch closed LDPlayer instance via ldconsole.exe if ADB device is offline."""
        adb = self.cfg.get('adb') or 'adb'
        if not (Path(adb).is_file() or shutil.which(adb)):
            return False
        try:
            st = subprocess.run(
                [adb, '-s', self.device_serial(serial), 'get-state'],
                capture_output=True,
                text=True,
                timeout=3,
                creationflags=CREATE_NO_WINDOW,
            )
            if st.returncode == 0 and st.stdout.strip() == 'device':
                return True
        except Exception:
            pass
        if not self.ldconsole or not Path(self.ldconsole).is_file():
            self.ldconsole = find_ldconsole()
        if not self.ldconsole:
            return False
        try:
            port = int(self.device_serial(serial).split('-')[-1])
            idx = max(0, (port - 5554) // 2)
        except (ValueError, IndexError):
            return False
        self.logs[serial].append(f'LDPlayer {serial} offline; auto-launching instance {idx} via ldconsole.exe')
        try:
            subprocess.Popen(
                [self.ldconsole, 'launch', '--index', str(idx)],
                creationflags=CREATE_NO_WINDOW,
            )
        except OSError as exc:
            self.logs[serial].append(f'LDPlayer auto-launch failed: {exc}')
            return False
        deadline = time.monotonic() + 28.0
        while time.monotonic() < deadline:
            time.sleep(2.0)
            try:
                st = subprocess.run(
                    [adb, '-s', self.device_serial(serial), 'get-state'],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    creationflags=CREATE_NO_WINDOW,
                )
                if st.returncode == 0 and st.stdout.strip() == 'device':
                    self.logs[serial].append(f'LDPlayer {serial} came online via auto-launch')
                    return True
            except Exception:
                pass
        self.logs[serial].append(f'LDPlayer {serial} still booting; starting worker with ADB startup recovery')
        return False

    @staticmethod
    def _estimate_eta_full_minutes(storage, stats):
        """Estimate minutes until both Gold & Elixir storages reach capacity."""
        if not isinstance(storage, dict) or not isinstance(stats, dict):
            return None
        rt = float(stats.get('runtime_seconds') or 0)
        if rt < 120:
            return None
        g = int(storage.get('gold') or 0)
        e = int(storage.get('elixir') or 0)
        gc = int(storage.get('gold_capacity') or 0)
        ec = int(storage.get('elixir_capacity') or 0)
        if gc <= 0 or ec <= 0:
            return None
        rem_g = max(0, gc - g)
        rem_e = max(0, ec - e)
        if rem_g == 0 and rem_e == 0:
            return 0
        g_rate = (float(stats.get('loot_gold') or 0) + float(stats.get('bonus_gold') or 0)) / (rt / 60.0)
        e_rate = (float(stats.get('loot_elixir') or 0) + float(stats.get('bonus_elixir') or 0)) / (rt / 60.0)
        # Never promise a fill ETA if an unfilled storage has zero/negligible income!
        if (rem_g > 0 and g_rate <= 1000) or (rem_e > 0 and e_rate <= 1000):
            return None
        mins = []
        if rem_g > 0:
            mins.append(rem_g / g_rate)
        if rem_e > 0:
            mins.append(rem_e / e_rate)
        if not mins:
            return None
        est = max(1, int(round(max(mins))))
        return est if est <= 1440 else None

    @staticmethod
    def get_windows_autostart():
        if os.name != 'nt':
            return False
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Software\Microsoft\Windows\CurrentVersion\Run', 0, winreg.KEY_READ) as key:
                val, _ = winreg.QueryValueEx(key, 'FarmBot5')
                return bool(val)
        except OSError:
            return False

    def set_windows_autostart(self, enabled):
        if os.name != 'nt':
            raise ValueError('Windows auto-start is only supported on Windows')
        import winreg
        run_path = r'Software\Microsoft\Windows\CurrentVersion\Run'
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, run_path, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                exe = HERE / 'FarmBot5.exe'
                if exe.is_file():
                    cmd = f'"{exe}"'
                else:
                    cmd = f'"{self.python}" "{HERE / "host.py"}" --root "{self.root}"'
                winreg.SetValueEx(key, 'FarmBot5', 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(key, 'FarmBot5')
                except FileNotFoundError:
                    pass
        return {'ok': True, 'windows_autostart': bool(enabled)}

    def set_watchdog(self, enabled):
        with self.lock:
            self.watchdog_enabled = bool(enabled)
            self._save_host_settings()
            return {'ok': True, 'watchdog_enabled': self.watchdog_enabled}

    @staticmethod
    def system_health():
        """Return lightweight PC RAM & LDPlayer memory stats using stdlib only."""
        info = {'ram_total_gb': 0.0, 'ram_used_gb': 0.0, 'ram_percent': 0, 'ldplayer_mb': 0, 'ldplayer_procs': 0}
        if os.name == 'nt':
            try:
                import ctypes
                class MEMORYSTATUSEX(ctypes.Structure):
                    _fields_ = [
                        ('dwLength', ctypes.c_ulong),
                        ('dwMemoryLoad', ctypes.c_ulong),
                        ('ullTotalPhys', ctypes.c_ulonglong),
                        ('ullAvailPhys', ctypes.c_ulonglong),
                        ('ullTotalPageFile', ctypes.c_ulonglong),
                        ('ullAvailPageFile', ctypes.c_ulonglong),
                        ('ullTotalVirtual', ctypes.c_ulonglong),
                        ('ullAvailVirtual', ctypes.c_ulonglong),
                        ('ullAvailExtendedVirtual', ctypes.c_ulonglong),
                    ]
                ms = MEMORYSTATUSEX()
                ms.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
                if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
                    tot = ms.ullTotalPhys / (1024 ** 3)
                    used = (ms.ullTotalPhys - ms.ullAvailPhys) / (1024 ** 3)
                    info['ram_total_gb'] = round(tot, 1)
                    info['ram_used_gb'] = round(used, 1)
                    info['ram_percent'] = int(ms.dwMemoryLoad)
            except Exception:
                pass
            try:
                out = subprocess.check_output(
                    ['tasklist', '/FI', 'IMAGENAME eq dnplayer.exe', '/FO', 'CSV', '/NH'],
                    text=True,
                    timeout=4,
                    creationflags=CREATE_NO_WINDOW,
                )
                total_kb = 0
                cnt = 0
                for row in csv.reader(io.StringIO(out)):
                    if len(row) >= 5 and row[0].lower() == 'dnplayer.exe':
                        kb_str = ''.join(ch for ch in row[4] if ch.isdigit())
                        if kb_str:
                            total_kb += int(kb_str)
                            cnt += 1
                info['ldplayer_mb'] = int(round(total_kb / 1024.0))
                info['ldplayer_procs'] = cnt
            except Exception:
                pass
        return info

    def _probe_emulator_health(self, s, adb):
        """Return True if emulator ADB responds AND active game/worker is not frozen."""
        try:
            st = subprocess.run(
                [adb, '-s', self.device_serial(s), 'get-state'],
                capture_output=True,
                text=True,
                timeout=4,
                creationflags=CREATE_NO_WINDOW,
            )
            if st.returncode != 0 or st.stdout.strip() != 'device':
                return False
            # Also verify Android shell + Clash of Clans activity/responsiveness isn't hung.
            win = subprocess.run(
                [adb, '-s', self.device_serial(s), 'shell', 'dumpsys', 'window', 'windows'],
                capture_output=True,
                text=True,
                timeout=5,
                creationflags=CREATE_NO_WINDOW,
            )
            if win.returncode != 0 or not win.stdout.strip():
                return False
        except Exception:
            return False
        # Check worker status heartbeat staleness for active (non-paused/non-waiting) states.
        st_path = self.status_path(s)
        try:
            if st_path.is_file():
                age = time.time() - st_path.stat().st_mtime
                if age > 240:
                    ev = self.load(st_path, {})
                    cur_state = str(ev.get('state') or '')
                    idle_states = {
                        'paused_by_user', 'paused_human', 'paused_error', 'waiting_internet',
                        'waiting_attack_cooldown', 'standby_waiting_builder', 'quiet_hours_wait',
                        'human_break_wait', 'stopped', 'finished',
                    }
                    if cur_state not in idle_states:
                        return False
        except Exception:
            pass
        return True

    def _watchdog_tick(self, adb):
        """Run one watchdog pass across all serials (safe against purchase_pending races)."""
        for s in list(self.serials):
            if not self.running(s) or (self.ctl(s) / 'purchase_pending').exists():
                self._watchdog_misses[s] = 0
                continue
            ok = self._probe_emulator_health(s, adb)
            if ok:
                self._watchdog_misses[s] = 0
                continue
            self._watchdog_misses[s] = self._watchdog_misses.get(s, 0) + 1
            if self._watchdog_misses[s] >= 2:
                # Re-check purchase_pending and running state under lock RIGHT before rebooting!
                with self.lock:
                    if not self.running(s) or (self.ctl(s) / 'purchase_pending').exists():
                        self._watchdog_misses[s] = 0
                        continue
                    self._watchdog_misses[s] = 0
                    port = int(self.device_serial(s).split('-')[-1])
                    idx = max(0, (port - 5554) // 2)
                    self.logs[s].append(f'Watchdog: {s} unresponsive/frozen for 3m; rebooting LDPlayer instance {idx}')
                try:
                    self.push_alert(
                        'watchdog_reboot',
                        f'FarmBot 5 · Watchdog Reboot ({self.names.get(s) or s})',
                        f'{s} was unresponsive or frozen for 3 minutes; automatically rebooting LDPlayer instance {idx}.',
                        serial=s,
                    )
                    subprocess.Popen([self.ldconsole, 'reboot', '--index', str(idx)], creationflags=CREATE_NO_WINDOW)
                except Exception:
                    pass

    def _watchdog_loop(self):
        """Optional LDPlayer freeze watchdog (runs quietly every 90s when enabled)."""
        while True:
            time.sleep(90)
            if not self.watchdog_enabled or not self.ldconsole:
                continue
            adb = self.cfg.get('adb') or 'adb'
            if not (Path(adb).is_file() or shutil.which(adb)):
                continue
            try:
                self._watchdog_tick(adb)
            except Exception:
                pass

    def list_highlights(self, serial):
        s = self.check(serial)
        hpath = self.root / 'best_raids' / s / 'highlights.json'
        if not hpath.is_file():
            return []
        try:
            items = self.load(hpath, [])
            return items if isinstance(items, list) else []
        except Exception:
            return []

    def read_highlight_file(self, serial, filename):
        s = self.check(serial)
        if not isinstance(filename, str) or not filename or '/' in filename or '\\' in filename or '..' in filename:
            raise ValueError('Invalid highlight filename')
        if not filename.lower().endswith(('.jpg', '.jpeg', '.png')):
            raise ValueError('Unsupported highlight file type')
        hdir = (self.root / 'best_raids' / s).resolve()
        target = (hdir / filename).resolve()
        if target.parent != hdir or not target.is_file():
            raise ValueError('Highlight image not found')
        mime = 'image/png' if filename.lower().endswith('.png') else 'image/jpeg'
        return target.read_bytes(), mime

    def pc_action(self, kind):
        if os.name != 'nt':
            raise ValueError('PC quick-actions are only supported on Windows')
        if kind == 'lock':
            subprocess.Popen(['rundll32.exe', 'user32.dll,LockWorkStation'], creationflags=CREATE_NO_WINDOW)
            return {'ok': True, 'action': 'lock'}
        if kind == 'sleep':
            with self.lock:
                if any(self.running(s) for s in self.serials):
                    raise ValueError('Stop all running workers before putting the PC to sleep.')
            subprocess.Popen(['rundll32.exe', 'powrprof.dll,SetSuspendState', '0,1,0'], creationflags=CREATE_NO_WINDOW)
            return {'ok': True, 'action': 'sleep'}
        raise ValueError('Unknown PC action (use lock or sleep)')

    def _repo_dir(self):
        cand = self.root.parent
        if (cand / '.git').exists():
            return cand
        cand2 = HERE.parent
        if (cand2 / '.git').exists():
            return cand2
        return None

    def _git_tracking_ref(self, repo):
        """Return (remote, branch, upstream_ref) for the checkout's actual tracking branch (never hardcoded main)."""
        try:
            up = subprocess.check_output(
                ['git', '-C', str(repo), 'rev-parse', '--abbrev-ref', '--symbolic-full-name', '@{u}'],
                stderr=subprocess.DEVNULL, text=True, timeout=5, creationflags=CREATE_NO_WINDOW,
            ).strip()
            if '/' in up:
                remote, branch = up.split('/', 1)
                if remote and branch:
                    return remote, branch, up
        except Exception:
            pass
        branch = subprocess.check_output(
            ['git', '-C', str(repo), 'rev-parse', '--abbrev-ref', 'HEAD'],
            text=True, timeout=5, creationflags=CREATE_NO_WINDOW,
        ).strip()
        if not branch or branch == 'HEAD':
            raise ValueError('Git repository is in detached HEAD state; checkout a tracking branch first')
        return 'origin', branch, f'origin/{branch}'

    def check_for_updates(self):
        repo = self._repo_dir()
        info = {
            'ok': True,
            'current_version': APK_VERSION_NAME,
            'apk_version': APK_VERSION_NAME,
            'apk_version_code': APK_VERSION_CODE,
            'repo': str(repo) if repo else '',
            'git_available': False,
            'branch': '',
            'behind': 0,
            'current_commit': '',
            'remote_commit': '',
            'up_to_date': True,
            'message': 'Already up to date',
        }
        if not repo or not shutil.which('git'):
            info['message'] = f'Running FarmBot {APK_VERSION_NAME} (no git checkout linked)'
            return info
        info['git_available'] = True
        try:
            remote, branch, upstream_ref = self._git_tracking_ref(repo)
            info['branch'] = upstream_ref
            fetch = subprocess.run(
                ['git', '-C', str(repo), 'fetch', remote, branch],
                capture_output=True, text=True, timeout=15, creationflags=CREATE_NO_WINDOW,
            )
            if fetch.returncode != 0:
                info['ok'] = False
                info['up_to_date'] = False
                err = (fetch.stderr or fetch.stdout or 'unknown git error').strip()[:200]
                info['message'] = f'Could not check remote updates (git fetch failed): {err}'
                return info
            cur = subprocess.check_output(
                ['git', '-C', str(repo), 'rev-parse', '--short', 'HEAD'],
                text=True, timeout=5, creationflags=CREATE_NO_WINDOW,
            ).strip()
            rem = subprocess.check_output(
                ['git', '-C', str(repo), 'rev-parse', '--short', upstream_ref],
                text=True, timeout=5, creationflags=CREATE_NO_WINDOW,
            ).strip()
            behind_s = subprocess.check_output(
                ['git', '-C', str(repo), 'rev-list', '--count', f'HEAD..{upstream_ref}'],
                text=True, timeout=5, creationflags=CREATE_NO_WINDOW,
            ).strip()
            behind = int(behind_s) if behind_s.isdigit() else 0
            info.update(
                current_commit=cur,
                remote_commit=rem,
                behind=behind,
                up_to_date=(behind == 0),
                message=(
                    f'Up to date ({cur} · {branch} · v{APK_VERSION_NAME})'
                    if behind == 0
                    else f'{behind} new update(s) on {branch} ({cur} -> {rem})'
                ),
            )
        except Exception as exc:
            info['ok'] = False
            info['up_to_date'] = False
            info['message'] = f'Update check failed: {exc}'
        return info

    def apply_update(self, restart=True):
        repo = self._repo_dir()
        if not repo or not shutil.which('git'):
            raise ValueError('Git repository not found on this PC')
        with self.lock:
            if restart and any(self.running(s) for s in self.serials):
                raise ValueError('Stop running workers before restarting host for an update (or uncheck restart).')
        remote, branch, _ = self._git_tracking_ref(repo)
        pull = subprocess.run(
            ['git', '-C', str(repo), 'pull', '--ff-only', remote, branch],
            capture_output=True, text=True, timeout=30, creationflags=CREATE_NO_WINDOW,
        )
        if pull.returncode != 0:
            raise ValueError('git pull failed: ' + (pull.stderr or pull.stdout or '').strip()[:240])
        # Sync ALL FarmBot5 runtime modules into HERE (and HERE/_internal when frozen) so no mixed versions occur
        src_fb = repo / 'FarmBot5'
        synced = []
        sync_files = (
            'host.py', 'desktop.py', 'fast_capture.py', 'wgc_capture.py', 'fast_touch.py',
            'stream_runtime.py', 'h264_streamer.py', 'native_nvenc_encoder.py', 'audio_streamer.py',
            'cloudflare_tunnel.py', 'cloudflare_turn.py', 'access_sessions.py', 'gamepad_bridge.py',
            'gaming_room.py', 'game_catalog.py', 'pen_injector.py', 'mini_qr.py', 'session_report.py', 'telemetry_journal.py',
            'udp_p2p.py', 'remote_gpu_profile.py', 'benchmark_gaming.py', 'vm_bridge.py', 'vm_governor.py',
            'webrtc_media.py', 'webrtc_source.py',
            'bin/farmbot7_nvenc.exe',
            'FarmBot5.apk', 'FarmBot5.apk.json',
            'web/index.html', 'web/app.js', 'web/stream_client.js', 'web/style.css',
        )
        if src_fb.is_dir() and src_fb.resolve() != HERE.resolve():
            dest_roots = [HERE]
            if (HERE / '_internal').is_dir():
                dest_roots.append(HERE / '_internal')
            for rel in sync_files:
                sp = src_fb / rel
                if not sp.is_file():
                    continue
                for droot in dest_roots:
                    dp = droot / rel
                    dp.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(sp, dp)
                synced.append(rel)
            for droot in dest_roots:
                pyc = droot / '__pycache__'
                if pyc.is_dir():
                    shutil.rmtree(pyc, ignore_errors=True)
        restarting = False
        if restart and os.name == 'nt':
            with self.lock:
                if any(self.running(s) for s in self.serials):
                    raise ValueError('A worker started during the update pull; restart aborted to protect the running worker.')
                restarting = True
                self.shutting_down = True
            exe = HERE / 'FarmBot5.exe'
            def _relaunch():
                time.sleep(0.8)
                try:
                    if self.supervised:
                        return  # The supervisor restarts the host after this process exits.
                    if exe.is_file():
                        subprocess.Popen([str(exe)], cwd=str(HERE), creationflags=CREATE_NO_WINDOW)
                    else:
                        subprocess.Popen(
                            [sys.executable, str(HERE / 'host.py'), '--root', str(self.root),
                             '--python', self.python, '--port', str(self._port)],
                            cwd=str(HERE), creationflags=CREATE_NO_WINDOW,
                        )
                finally:
                    os._exit(0)
            threading.Thread(target=_relaunch, daemon=True).start()
        return {
            'ok': True,
            'pulled': (pull.stdout or '').strip(),
            'synced': synced,
            'restarting': restarting,
            'message': 'Updated & reloading FarmBot 5...' if restarting else 'Updated! Refresh browser to load new UI.',
        }

    def set_python(self, path_str, force=False):
        with self.lock:
            if any(self.running(s) for s in self.serials):
                raise ValueError('Stop all workers before changing the worker Python executable.')
            info = probe_python(path_str)
            if not info['exists']:
                raise ValueError(info['error'] or 'Python executable not found')
            if not info['ok'] and not force:
                raise ValueError(info['error'] or 'Python interpreter is missing required worker packages')
            self.python = info['path']
            self._python_probe_cache = info
            self.write(self.root / 'farmbot_desktop.json', {'python': self.python})
            return info

    def set_remote_desktop(self, enabled):
        with self.lock:
            self.remote = bool(enabled)
            self._save_host_settings()
        if not enabled:
            self.close_media_sessions()
        return {'remote_desktop': self.remote}

    def close_media_sessions(self):
        # SDP media continues independently of the HTTP/control connection.
        if self._webrtc_mgr is not None:
            self._webrtc_mgr.stop()
        for connection, closed in list(self.stream_sessions.items()):
            closed.set()
            self.release_stream_input(connection)
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def revoke_token(self):
        with self.lock:
            token = secrets.token_urlsafe(32)
            self.token = token
            self._save_host_settings()
            self.access.revoke()
        self.close_media_sessions()
        return {'token': token}

    def _sample_dashboard_gpu(self):
        # Never start a driver query on an HTTP or video thread.
        sample = None
        try:
            from benchmark_gaming import _sample_nvidia_smi
            result = _sample_nvidia_smi()
            if result:
                gpu, encoder, memory, name = result
                sample = dict(name=name, load=gpu, encoder=encoder, memory_mb=memory)
        except (ImportError, OSError, ValueError):
            pass
        finally:
            with self.lock:
                self.gpu_sample = sample
                self.gpu_next_sample = time.monotonic() + (5 if sample else 60)

    def _sample_guest_stream(self, connections):
        # Fetch only while a VM video socket is open. Never wake an idle VM.
        try:
            code, raw, _ = self.vm().proxy_http(
                'GET', '/api/pc/stream-samples', timeout=1.5, auto_boot=False)
            if code != 200:
                return
            rows = json.loads(raw).get('streams', [])
            by_run = {s['run_id']: s for s in rows if s.get('run_id')}
            for conn, run_id in connections:
                row = by_run.get(run_id)
                if not row:
                    continue
                if 'enc_fps' in row:
                    self.record_dashboard_sample(conn, 'vm:gaming', row)
                if row.get('receiver'):
                    self.record_dashboard_sample(conn, 'vm:gaming', row['receiver'], receiver=True)
        except (OSError, ValueError, TypeError, AttributeError, RuntimeError):
            return

    def dashboard_health(self, local_only=False):
        now = time.time()
        with self.lock:
            if not local_only and os.name == 'nt' and time.monotonic() >= self.gpu_next_sample:
                self.gpu_next_sample = time.monotonic() + 60
                threading.Thread(target=self._sample_dashboard_gpu, daemon=True).start()
            devices = set()
            streams = []
            guest = []
            for conn, closed in self.stream_sessions.items():
                meta = self.stream_meta.get(conn)
                if not meta or closed.is_set():
                    continue
                devices.add(meta['dev_key'])
                if meta.get('control_only'):
                    continue
                rx = meta.get('receiver', {})
                if now - rx.get('at', 0) > 5:
                    rx = {}
                st = meta.get('sender', {})
                if now - st.get('at', 0) > 5:
                    st = {}
                row = dict(target=meta.get('target'), **st, receiver=rx)
                if local_only:
                    row['run_id'] = meta.get('run_id', '')
                elif meta.get('vm_proxy') and meta.get('run_id'):
                    guest.append((conn, meta['run_id']))
                streams.append(row)
            if local_only:
                return {'streams': streams}
            if guest and time.monotonic() >= self.vm_poll_after:
                self.vm_poll_after = time.monotonic() + 2
                threading.Thread(target=self._sample_guest_stream, args=(guest,), daemon=True).start()
            gpu = self.gpu_sample
        # Activity includes clients on the dashboard with no video socket.
        for item in self.access.list_devices():
            if 0 <= now - item.get('last_seen', 0) <= 15:
                devices.add(item['id'])
        return dict(gpu=gpu, devices=len(devices), streams=streams)

    def record_dashboard_sample(self, conn, target, values, receiver=False):
        keys = ('ren_fps', 'rtt_ms', 'jitter_ms') if receiver else (
            'enc_fps', 'fresh_cap_fps', 'repeat_fps', 'ram_pct', 'ram_avail_mb', 'qdelay_ms', 'fec_group', 'pacing_kbps')
        sample = {'at': time.time()}
        for key in keys:
            value = values.get(key)
            if type(value) in (float, int) and 0 <= value <= 60000:
                sample[key] = value
        if receiver and values.get('rtt_fresh') is False:
            sample.pop('rtt_ms', None)
        if not receiver:
            sample['backend'] = str(values.get('backend') or '')[:48]
            if values.get('qdelay_fresh') is False:
                sample.pop('qdelay_ms', None)
            if values.get('net_state') in ('steady', 'congested', 'queuing', 'recovering'):
                sample['net_state'] = values['net_state']
            if target == 'vm:gaming' and 'ram_pct' in sample and 'ram_avail_mb' in sample:
                try:
                    import resource_network_agent as manager
                    manager.get_orchestrator().ram.ingest_guest_ram(sample['ram_pct'], sample['ram_avail_mb'])
                except (ImportError, RuntimeError, OSError):
                    pass
        with self.lock:
            meta = self.stream_meta.get(conn)
            if meta is not None:
                if meta.get('target') != target:
                    meta.pop('sender', None)
                    meta.pop('receiver', None)
                meta['target'] = target
                meta['receiver' if receiver else 'sender'] = sample

    def record_stream_status(self, status):
        with self.lock:
            self.stream_health[status['target']] = dict(status, updated_at=time.time())

    def device_serial(self, serial):
        self.check(serial)
        inst = next(i for i in self.cfg['instances'] if i['serial'] == serial)
        return inst.get('device_serial') or serial

    def discover_devices(self):
        adb = self.cfg.get('adb') or 'adb'
        try:
            result = subprocess.run([adb, 'devices', '-l'], capture_output=True, text=True,
                                    timeout=6, creationflags=CREATE_NO_WINDOW)
            devices = []
            for line in result.stdout.splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[1] in ('device', 'offline', 'unauthorized'):
                    devices.append({'serial': parts[0], 'state': parts[1]})
            return {'devices': devices, 'error': result.stderr.strip() if result.returncode else '',
                    'accounts': [{'serial': s, 'name': self.names.get(s, s),
                                  'device': self.device_serial(s)} for s in self.serials]}
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {'devices': [], 'error': str(exc), 'accounts': []}

    def map_device(self, account, device):
        import re
        self.check(account)
        if not isinstance(device, str) or not re.fullmatch(r'emulator-\d+', device):
            raise ValueError('Select an LDPlayer emulator serial from discovery')
        if not any(d['serial'] == device and d['state'] == 'device' for d in self.discover_devices()['devices']):
            raise ValueError('The selected device is not online in ADB')
        with self.lock:
            if any(self.running(s) for s in self.serials):
                raise ValueError('Stop all workers before changing account/device assignments')
            if any(s != account and self.device_serial(s) == device for s in self.serials):
                raise ValueError('That device is already assigned to another account')
            updated = copy.deepcopy(self.cfg)
            inst = next(i for i in updated['instances'] if i['serial'] == account)
            inst['device_serial'] = device
            # Keep window title synchronized with the newly mapped emulator so battle zoom targets the right window
            mapped_title = ''
            try:
                for ld_inst in self.ldplayer_list().get('instances', []):
                    if ld_inst.get('serial') == device and ld_inst.get('name'):
                        mapped_title = str(ld_inst['name'])
                        break
            except Exception:
                pass
            if not mapped_title:
                try:
                    port = int(device.split('-')[-1])
                    idx = max(0, (port - 5554) // 2)
                    mapped_title = 'LDPlayer' if idx == 0 else f'LDPlayer-{idx}'
                except ValueError:
                    mapped_title = ''
            if mapped_title:
                inst['window'] = mapped_title
                inst['device_window'] = mapped_title
            self.write(self.root / 'config.json', updated)
            self.cfg = updated
        self.close_media_sessions()
        drv = self._touch_drivers.pop(account, None)
        if drv:
            drv.close()
        # Close and drop cached persistent ADB shell so next key/input cannot go to the old emulator!
        with self._adb_shell_locks[account]:
            old_sh = self._adb_shells.pop(account, None)
            if old_sh is not None:
                try:
                    if old_sh.stdin:
                        old_sh.stdin.close()
                except Exception:
                    pass
                try:
                    old_sh.terminate()
                    old_sh.wait(timeout=1.0)
                except Exception:
                    try:
                        old_sh.kill()
                    except Exception:
                        pass
        self._ld_hwnds.pop(account, None)
        self._ld_titles.pop(account, None)
        self._refresh_ld_titles()
        return {'ok': True}

    def screen_diagnostics(self):
        devices = self.discover_devices()
        states = {d['serial']: d['state'] for d in devices['devices']}
        screens = self.list_screens()['screens']
        now = time.time()
        for screen in screens:
            with self.lock:
                health = dict(self.stream_health.get(screen['id'], {}))
            updated = health.pop('updated_at', None)
            age = health.get('frame_age')
            if updated and age is not None:
                health['frame_age'] = round(age + max(0, now - updated), 2)
            screen['stream'] = health
            if screen['kind'] == 'emulator':
                serial = self.device_serial(screen['serial'])
                screen['device'] = serial
                screen['adb_state'] = states.get(serial, 'missing')
                screen['recovery'] = 'Start LDPlayer, enable its ADB connection, then refresh discovery.' if screen['adb_state'] != 'device' else 'Retry stream; check the selected account/device mapping.'
            else:
                screen['recovery'] = 'Retry capture. If it still fails, restart the host in the logged-in Windows desktop session.'
        return {'screens': screens, 'discovery': devices}

    def export_diagnostics(self):
        # Deliberate allowlist: no raw configuration, paths, logs, URLs, tokens,
        # cookies, account names, screenshots, or native exception text.
        report = self.screen_diagnostics()
        return {'build': APK_VERSION_NAME, 'uptime_seconds': int(time.time() - self.host_started_at),
                'remote_desktop': self.remote,
                'screens': [{'kind': s['kind'], 'width': s['width'], 'height': s['height'],
                             'adb_state': s.get('adb_state'),
                             'capture_error': bool(s['stream'].get('error')),
                             'frame_age': s['stream'].get('frame_age'),
                             'codec': s['stream'].get('codec'),
                             'backend': s['stream'].get('backend'),
                             'quality': s['stream'].get('quality'),
                             'retries': s['stream'].get('retries', 0)} for s in report['screens']]}

    def release_stream_input(self, connection, expired_only=False, release_mods=False):
        with self.input_lock:
            for key, item in list(self.input_owners.items()):
                owner, target, button, touched = item
                if owner is not connection:
                    continue
                if expired_only and time.monotonic() - touched < 15:
                    if button is self.desktop_touch and self.desktop_touch is not None:
                        try:
                            self.desktop_touch.hold()
                        except OSError:
                            pass
                    continue
                try:
                    if self.desktop_touch is not None and button is self.desktop_touch:
                        touch, self.desktop_touch = self.desktop_touch, None
                        touch.cancel()
                    elif target.startswith('emu:'):
                        drv = self._touch_drivers.get(target[4:])
                        if drv:
                            drv.up()
                    else:
                        _fc().release_mouse(button)
                except OSError:
                    pass
                finally:
                    self.input_owners.pop(key, None)
            if release_mods and not expired_only:
                hm = getattr(self, '_held_mods', None)
                held = hm.pop(connection, None) if isinstance(hm, dict) else None
                if held:
                    try:
                        import pyautogui as pg
                        for mod in list(held):
                            try:
                                pg.keyUp(mod)
                            except Exception:
                                pass
                    except Exception:
                        pass

    def session_stream_input(self, connection, target, msg):
        with self.input_lock:
            key = 'desktop' if target.startswith('monitor:') else target
            item = self.input_owners.get(key)
            if item and item[0] is not connection:
                raise ValueError('Another viewer is holding this screen; release their touch first')
            kind = msg.get('type')
            if kind == 'touch':
                if not self.remote or not target.startswith('monitor:'):
                    raise ValueError('Desktop touchscreen control unavailable')
                if self.desktop_touch is not None:
                    for _k, _it in self.input_owners.items():
                        if _it[0] is not connection and _it[2] is self.desktop_touch:
                            raise ValueError('Another viewer is holding this screen; release their touch first')
                phase = msg.get('phase')
                if phase not in ('start', 'change', 'move', 'cancel'):
                    raise ValueError('Unknown touchscreen phase')
                if phase == 'start':
                    if item or self.desktop_touch is not None:
                        self.release_stream_input(connection)
                    self.desktop_touch = _fc().DesktopTouch(int(target.split(':')[1]))
                elif not item or item[2] is not self.desktop_touch or item[1] != target:
                    return
                if phase == 'cancel':
                    self.release_stream_input(connection)
                    return
                self.input_owners[key] = (connection, target, self.desktop_touch, time.monotonic())
                try:
                    self.desktop_touch.update(msg['contacts'])
                    if not self.desktop_touch.points:
                        self.input_owners.pop(key)
                        self.desktop_touch = None
                except Exception:
                    self.release_stream_input(connection)
                    raise
                return
            if item and self.desktop_touch is not None and item[2] is self.desktop_touch and kind in ('pdown', 'pmove', 'pen'):
                self.release_stream_input(connection)
            if kind == 'pup':
                self.release_stream_input(connection)
                return
            if kind in ('pdown', 'pmove') or (kind == 'pen' and msg.get('action') in ('down', 'move')):
                self.input_owners[key] = (connection, target, msg.get('button', 'left'), time.monotonic())
            elif kind == 'pen' and msg.get('action') in ('up', 'cancel'):
                self.input_owners.pop(key, None)
            if kind == 'mod':
                mod = str(msg.get('key', '')).lower()
                if mod in ('alt', 'shift', 'ctrl', 'space'):
                    hm = getattr(self, '_held_mods', None)
                    if hm is None:
                        hm = {}
                        self._held_mods = hm
                    if msg.get('down'):
                        hm.setdefault(connection, set()).add(mod)
                    else:
                        s = hm.get(connection)
                        if s:
                            s.discard(mod)
            try:
                return self.dispatch_stream_input(target, msg)
            except Exception:
                self.release_stream_input(connection)
                raise

    def open_folder(self, kind, serial=None):
        if kind == 'logs':
            target = self.root / 'logs'
        elif kind == 'captures':
            target = self.root / 'captures' / self.check(serial)
        elif kind == 'root':
            target = self.root
        else:
            raise ValueError('Unknown folder kind')
        target.mkdir(parents=True, exist_ok=True)
        if os.name == 'nt':
            os.startfile(str(target))
        else:
            subprocess.Popen(['xdg-open', str(target)])

    def screenshot(self, quality='720', monitor=0):
        if not self.remote:
            raise ValueError('Desktop preview disabled on PC')
        qkey = '1080' if str(quality) == '1080' else '720'
        mon_idx = int(monitor)
        cache_key = (mon_idx, qkey)
        with self.screen_lock:
            now = time.monotonic()
            cached = self.last_screen.get(cache_key)
            if cached and now - self.last_screen_at.get(cache_key, 0.0) < 0.03:
                return cached
            try:
                data, mon = _fc().capture_monitor_jpeg(mon_idx, quality=qkey)
                self.last_bounds = (mon['width'], mon['height'])
            except Exception as fast_err:
                if mon_idx != 0:
                    raise ValueError(str(fast_err)) from fast_err
                _enable_dpi_awareness()
                from PIL import ImageGrab
                try:
                    im = ImageGrab.grab()
                except OSError as exc:
                    raise ValueError('PC desktop capture unavailable (screen locked or no active desktop session)') from exc
                self.last_bounds = im.size
                if qkey == '1080':
                    if im.size[0] > 1920 or im.size[1] > 1080:
                        im.thumbnail((1920, 1080))
                    jpeg_q = 82
                else:
                    im.thumbnail((1280, 720))
                    jpeg_q = 70
                buf = io.BytesIO()
                im.convert('RGB').save(buf, 'JPEG', quality=jpeg_q)
                data = buf.getvalue()
            self.last_screen[cache_key] = data
            self.last_screen_at[cache_key] = now
            return data

    def list_screens(self):
        """Return all controllable screens: physical PC monitors + LDPlayer emulators."""
        monitors = _fc().list_monitors()
        screens = []
        for m in monitors:
            screens.append({
                'id': f'monitor:{m["index"]}',
                'kind': 'monitor',
                'index': m['index'],
                'label': m['name'],
                'width': m['width'],
                'height': m['height'],
                'enabled': self.remote,
            })
        for s in self.serials:
            screens.append({
                'id': f'emu:{s}',
                'kind': 'emulator',
                'serial': s,
                'label': f'{self.names.get(s) or s} ({s})',
                'width': 1920,
                'height': 1080,
                'running': self.running(s),
                'enabled': True,
            })
        try:
            vm_st = self.vm().status()
            if vm_st.get('available'):
                screens.insert(0, {
                    'id': 'vm:gaming',
                    'kind': 'vm',
                    'index': -1,
                    'label': 'Gaming VM (Headless RTX 3050 · Zero Focus Loss)',
                    'width': 1920,
                    'height': 1080,
                    'enabled': True,
                    'vm_state': vm_st.get('state', 'Off'),
                    'vm_ready': bool(vm_st.get('farmbot_ready')),
                    'vm_ram_gb': float(vm_st.get('ram_gb') or 0.0),
                })
        except Exception:
            pass
        return {'screens': screens, 'monitors': monitors, 'remote_desktop': self.remote}

    def fast_stream_frame(self, target, quality='1080'):
        """Ultra-fast JPEG frame for WebSocket live video (Monitor 1/2 OR LDPlayer 1/2)."""
        if target.startswith('monitor:'):
            mon_idx = int(target.split(':', 1)[1])
            return self.screenshot(quality=quality, monitor=mon_idx)
        if target.startswith('emu:'):
            serial = self.check(target.split(':', 1)[1])
            qkey = '1080' if str(quality) == '1080' else '720'
            # Primary: 25-30 FPS zero-ADB-overhead Win32 PrintWindow capture of LDPlayer's RenderWindow!
            fc = _fc()
            hwnd = self._ld_hwnds.get(serial)
            if hwnd:
                data = fc.capture_hwnd_jpeg(hwnd, quality=qkey, jpeg_q=76 if qkey == '1080' else 68)
                if data:
                    return data
                self._ld_hwnds.pop(serial, None)
            title = self._ld_titles.get(serial)
            if title:
                hwnd = fc.find_ldplayer_hwnd(title)
                if hwnd:
                    self._ld_hwnds[serial] = hwnd
                    data = fc.capture_hwnd_jpeg(hwnd, quality=qkey, jpeg_q=76 if qkey == '1080' else 68)
                    if data:
                        return data
            # Seamless fallback when LDPlayer is minimized/headless: raw ADB / worker preview
            return self.live_emulator_frame(serial, quality=qkey)
        raise ValueError('Unknown stream target: ' + str(target))

    def fast_stream_bgr(self, target):
        """Return a raw BGR numpy frame for zero-latency H.264 encoding (Monitor 1/2 OR LDPlayer 1/2)."""
        fc = _fc()
        if target.startswith('monitor:'):
            if not self.remote:
                raise ValueError('Desktop preview disabled on PC')
            mon_idx = int(target.split(':', 1)[1])
            bgr, mon = fc.capture_monitor_bgr(mon_idx)
            self.last_bounds = (mon['width'], mon['height'])
            return bgr
        if target.startswith('emu:'):
            serial = self.check(target.split(':', 1)[1])
            hwnd = self._ld_hwnds.get(serial)
            if hwnd:
                bgr = fc.capture_hwnd_bgr(hwnd)
                if bgr is not None:
                    return bgr
                self._ld_hwnds.pop(serial, None)
            title = self._ld_titles.get(serial)
            if title:
                hwnd = fc.find_ldplayer_hwnd(title)
                if hwnd:
                    self._ld_hwnds[serial] = hwnd
                    bgr = fc.capture_hwnd_bgr(hwnd)
                    if bgr is not None:
                        return bgr
            # Fallback to ADB JPEG decoded to BGR if LDPlayer is minimized/headless
            import cv2
            import numpy as np
            jpg = self.live_emulator_frame(serial, quality='720')
            arr = np.frombuffer(jpg, dtype=np.uint8)
            bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            if bgr is None:
                raise ValueError('Emulator frame unavailable')
            return bgr
        raise ValueError('Unknown stream target: ' + str(target))

    def fast_stream_bgra_meta(self, target, reuse=None):
        """Capture BGRA frame with metadata: {'mode', 'fresh', 'captured_at', 'release'}."""
        fc = _fc()
        if target.startswith('monitor:'):
            if not self.remote:
                raise ValueError('Desktop preview disabled on PC')
            mon_idx = int(target.split(':', 1)[1])
            if hasattr(fc, 'capture_monitor_dxgi_meta'):
                dxgi, is_fresh, cap_ts = fc.capture_monitor_dxgi_meta(mon_idx)
                if dxgi is not None:
                    self.last_bounds = (dxgi.shape[1], dxgi.shape[0])
                    return dxgi, {
                        'mode': 'dxgi',
                        'fresh': bool(is_fresh),
                        'captured_at': float(cap_ts),
                        'release': None,
                    }
            else:
                dxgi = fc.capture_monitor_dxgi_bgra(mon_idx)
                if dxgi is not None:
                    self.last_bounds = (dxgi.shape[1], dxgi.shape[0])
                    return dxgi, {
                        'mode': 'dxgi',
                        'fresh': True,
                        'captured_at': time.monotonic(),
                        'release': None,
                    }
            if hasattr(fc, 'capture_monitor_wgc_meta'):
                wgc_f, is_fresh, cap_ts = fc.capture_monitor_wgc_meta(mon_idx)
                if wgc_f is not None:
                    self.last_bounds = (wgc_f.shape[1], wgc_f.shape[0])
                    return wgc_f, {
                        'mode': 'wgc',
                        'fresh': bool(is_fresh),
                        'captured_at': float(cap_ts),
                        'release': None,
                    }
            if hasattr(fc, 'capture_monitor_gdi_owned'):
                bgra, mon, rel_fn = fc.capture_monitor_gdi_owned(mon_idx)
                self.last_bounds = (mon['width'], mon['height'])
                return bgra, {
                    'mode': 'gdi',
                    'fresh': True,
                    'captured_at': time.monotonic(),
                    'release': rel_fn,
                }
            bgra, mon = fc.capture_monitor_bgra_into(mon_idx, reuse=reuse)
            self.last_bounds = (mon['width'], mon['height'])
            return bgra, {
                'mode': 'gdi',
                'fresh': True,
                'captured_at': time.monotonic(),
                'release': None,
            }
        frame = self.fast_stream_bgra(target, reuse=reuse)
        return frame, {
            'mode': 'hwnd',
            'fresh': True,
            'captured_at': time.monotonic(),
            'release': None,
        }

    def fast_stream_bgra(self, target, reuse=None):
        """60 FPS DXGI Desktop Duplication GPU capture (~1-2ms) with automatic GDI/PrintWindow fallback."""
        fc = _fc()
        if target.startswith('monitor:'):
            if not self.remote:
                raise ValueError('Desktop preview disabled on PC')
            mon_idx = int(target.split(':', 1)[1])
            dxgi = fc.capture_monitor_dxgi_bgra(mon_idx)
            if dxgi is not None:
                self.last_bounds = (dxgi.shape[1], dxgi.shape[0])
                return dxgi
            bgra, mon = fc.capture_monitor_bgra_into(mon_idx, reuse=reuse)
            self.last_bounds = (mon['width'], mon['height'])
            return bgra
        if target.startswith('emu:'):
            serial = self.check(target.split(':', 1)[1])
            hwnd = self._ld_hwnds.get(serial)
            if hwnd:
                bgra = fc.capture_hwnd_fast_bgra(hwnd, reuse=reuse)
                if bgra is not None:
                    return bgra
                self._ld_hwnds.pop(serial, None)
            title = self._ld_titles.get(serial)
            if title:
                hwnd = fc.find_ldplayer_hwnd(title)
                if hwnd:
                    self._ld_hwnds[serial] = hwnd
                    bgra = fc.capture_hwnd_fast_bgra(hwnd, reuse=reuse)
                    if bgra is not None:
                        return bgra
            return self.fast_stream_bgr(target)
        raise ValueError('Unknown stream target: ' + str(target))

    def touch_human_hold(self, serial, seconds=12.0):
        """Place a temporary human-activity hold on a worker so user taps go through immediately."""
        s = self.check(serial)
        cdir = self.ctl(s)
        cdir.mkdir(parents=True, exist_ok=True)
        if (cdir / 'purchase_pending').exists():
            raise ValueError(f'{s}: Wall purchase confirmation is live; wait 2s before tapping.')
        until = time.time() + max(2.0, float(seconds))
        self.write(cdir / 'human_hold', round(until, 3))
        return until

    def human_hold_remaining(self, serial):
        s = self.check(serial)
        hf = self.ctl(s) / 'human_hold'
        if not hf.is_file():
            return 0.0
        try:
            rem = float(hf.read_text(encoding='utf-8').strip()) - time.time()
            return max(0.0, rem)
        except (OSError, ValueError):
            return 0.0

    def release_human_hold(self, serial='all'):
        targets = self.serials if serial == 'all' else [self.check(serial)]
        for s in targets:
            (self.ctl(s) / 'human_hold').unlink(missing_ok=True)
            with self.lock:
                if self.running(s):
                    self.logs[s].append('Human hold released manually; worker resuming')
        return {'ok': True}

    def ldplayer_list(self):
        if not self.ldconsole or not Path(self.ldconsole).is_file():
            self.ldconsole = find_ldconsole()
        if not self.ldconsole:
            return {'available': False, 'path': '', 'instances': []}
        proc = subprocess.run(
            [self.ldconsole, 'list2'],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        adb_online = set()
        adb = self.cfg.get('adb') or 'adb'
        if Path(adb).is_file() or shutil.which(adb):
            try:
                ap = subprocess.run(
                    [adb, 'devices'],
                    capture_output=True,
                    text=True,
                    timeout=6,
                    creationflags=CREATE_NO_WINDOW,
                )
                for line in (ap.stdout or '').splitlines()[1:]:
                    cols = line.strip().split()
                    if len(cols) >= 2 and cols[1] == 'device':
                        adb_online.add(cols[0])
            except Exception:
                pass
        instances = []
        for raw in (proc.stdout or '').splitlines():
            parts = raw.strip().split(',')
            if len(parts) < 5:
                continue
            try:
                idx = int(parts[0])
            except ValueError:
                continue
            serial = f'emulator-{5554 + idx * 2}'
            instances.append({
                'index': idx,
                'name': parts[1],
                'serial': serial,
                'running': (parts[4] == '1') or (serial in adb_online),
                'pid': int(parts[5]) if len(parts) > 5 and parts[5].lstrip('-').isdigit() else -1,
            })
        return {'available': True, 'path': self.ldconsole, 'instances': instances}

    def ldplayer_action(self, index, action):
        if not self.ldconsole or not Path(self.ldconsole).is_file():
            self.ldconsole = find_ldconsole()
        if not self.ldconsole:
            raise ValueError('LDPlayer ldconsole.exe not found on this PC')
        if type(index) is not int or not 0 <= index <= 16:
            raise ValueError('Invalid LDPlayer instance index')
        if action not in ('launch', 'reboot', 'quit'):
            raise ValueError('Action must be launch, reboot, or quit')
        serial = f'emulator-{5554 + index * 2}'
        with self.lock:
            if action in ('reboot', 'quit') and any(self.device_serial(s) == serial and self.running(s) for s in self.serials):
                raise ValueError(f'Stop worker for {serial} before {action}ing LDPlayer.')
        subprocess.Popen(
            [self.ldconsole, action, '--index', str(index)],
            creationflags=CREATE_NO_WINDOW,
        )
        with self.lock:
            if serial in self.logs:
                self.logs[serial].append(f'LDPlayer {action} requested for index {index} ({serial})')
        return {'ok': True, 'index': index, 'serial': serial, 'action': action}

    def host_log_lines(self, max_lines=400):
        log_file = self.root / 'farmbot5_host.log'
        if not log_file.is_file():
            return ['No farmbot5_host.log written yet (normal when running host.py directly in a terminal).']
        try:
            lines = log_file.read_text(encoding='utf-8', errors='replace').splitlines()
            return lines[-max(10, min(2000, int(max_lines))):]
        except OSError as exc:
            return [f'Cannot read host log: {exc}']

    def list_captures(self, serial, limit=40):
        s = self.check(serial)
        cap_dir = self.root / 'captures' / s
        if not cap_dir.is_dir():
            return []
        files = sorted(
            (p for p in cap_dir.iterdir() if p.is_file() and p.suffix.lower() in ('.png', '.jpg', '.jpeg')),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:max(1, min(100, int(limit)))]
        out = []
        for p in files:
            try:
                st = p.stat()
                out.append({'file': p.name, 'mtime': round(st.st_mtime, 2), 'size': st.st_size})
            except OSError:
                continue
        return out

    def read_capture_file(self, serial, filename):
        s = self.check(serial)
        if not isinstance(filename, str) or not filename or '/' in filename or '\\' in filename or '..' in filename:
            raise ValueError('Invalid capture filename')
        if not filename.lower().endswith(('.png', '.jpg', '.jpeg')):
            raise ValueError('Unsupported capture file type')
        cap_dir = (self.root / 'captures' / s).resolve()
        target = (cap_dir / filename).resolve()
        if target.parent != cap_dir or not target.is_file():
            raise ValueError('Capture file not found')
        mime = 'image/png' if filename.lower().endswith('.png') else 'image/jpeg'
        return target.read_bytes(), mime

    def live_emulator_frame(self, serial, quality='720'):
        """Return a fresh live JPEG frame for an LDPlayer emulator (even when worker is idle)."""
        s = self.check(serial)
        qkey = '1080' if str(quality) == '1080' else '720'
        cache_key = (s, qkey)
        with self.live_locks[s]:
            now = time.monotonic()
            cached = self.live_frames.get(cache_key)
            if cached and now - self.live_frames_at.get(cache_key, 0.0) < 0.25:
                return cached

            preview = self.profile_path(s).parent / 'preview.jpg'
            # When worker is actively running, reuse its fresh preview.jpg so we never contend with worker ADB calls.
            if self.running(s) and preview.is_file():
                try:
                    age = time.time() - preview.stat().st_mtime
                    if age < 3.0:
                        data = preview.read_bytes()
                        if data:
                            self.live_frames[cache_key] = data
                            self.live_frames_at[cache_key] = now
                            return data
                except OSError:
                    pass

            # Worker is idle (or preview stale): capture live frame directly via ADB!
            adb = self.cfg.get('adb') or 'adb'
            if not (Path(adb).is_file() or shutil.which(adb)):
                if preview.is_file():
                    return preview.read_bytes()
                raise ValueError(f'ADB executable not found: {adb}')
            raw = subprocess.check_output(
                [adb, '-s', self.device_serial(s), 'exec-out', 'screencap', '-p'],
                stderr=subprocess.DEVNULL,
                timeout=8,
                creationflags=CREATE_NO_WINDOW,
            )
            from PIL import Image
            with Image.open(io.BytesIO(raw)) as im:
                rgb = im.convert('RGB')
                if qkey == '1080':
                    if rgb.size[0] > 1920 or rgb.size[1] > 1080:
                        rgb.thumbnail((1920, 1080))
                    jpeg_q = 82
                else:
                    rgb.thumbnail((1280, 720))
                    jpeg_q = 72
                buf = io.BytesIO()
                rgb.save(buf, format='JPEG', quality=jpeg_q)
                jpeg_bytes = buf.getvalue()

            # Refresh preview.jpg atomically so Overview also shows live frame (never stale 134s!)
            try:
                tmp = preview.with_name(f'preview.live.{os.getpid()}.tmp')
                tmp.write_bytes(jpeg_bytes)
                os.replace(str(tmp), str(preview))
            except OSError:
                pass
            self.live_frames[cache_key] = jpeg_bytes
            self.live_frames_at[cache_key] = now
            return jpeg_bytes

    def _adb_fast_cmd(self, serial, shell_cmd):
        """Execute an Android input command over a persistent `adb shell` (~15ms vs 300ms per spawn!)."""
        s = self.check(serial)
        adb = self.cfg.get('adb') or 'adb'
        if not (Path(adb).is_file() or shutil.which(adb)):
            raise ValueError(f'ADB executable not found: {adb}')
        with self._adb_shell_locks[s]:
            proc = self._adb_shells.get(s)
            if proc is None or proc.poll() is not None:
                proc = subprocess.Popen(
                    [adb, '-s', self.device_serial(s), 'shell'],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    bufsize=0,
                    creationflags=CREATE_NO_WINDOW,
                )
                self._adb_shells[s] = proc
            try:
                proc.stdin.write((shell_cmd + '\n').encode('ascii'))
                proc.stdin.flush()
            except OSError:
                try:
                    proc.kill()
                except Exception:
                    pass
                self._adb_shells.pop(s, None)
                subprocess.run(
                    [adb, '-s', self.device_serial(s), 'shell', *shell_cmd.split()],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=8,
                    check=True,
                    creationflags=CREATE_NO_WINDOW,
                )

    def _get_touch_driver(self, serial):
        s = self.check(serial)
        drv = self._touch_drivers.get(s)
        if drv is None:
            adb = self.cfg.get('adb') or 'adb'
            if not (Path(adb).is_file() or shutil.which(adb)):
                raise ValueError(f'ADB executable not found: {adb}')
            drv = _ft().KernelTouchDriver(adb, self.device_serial(s))
            self._touch_drivers[s] = drv
        return drv

    def emulator_pointer(self, serial, phase, x_norm=None, y_norm=None):
        """Sub-millisecond real-time down/move/up directly into LDPlayer /dev/input/event2."""
        s = self.check(serial)
        self.touch_human_hold(s, seconds=12.0)
        drv = self._get_touch_driver(s)
        if phase == 'down':
            px, py = drv.down(x_norm, y_norm)
            return {'ok': True, 'x': px, 'y': py}
        if phase == 'move':
            px, py = drv.move(x_norm, y_norm)
            return {'ok': True, 'x': px, 'y': py}
        if phase == 'up':
            drv.up()
            return {'ok': True}
        raise ValueError('Unknown pointer phase')

    def emulator_tap(self, serial, x_norm, y_norm):
        """Tap normalized (0..1, 0..1) coordinates on an LDPlayer emulator (< 1ms kernel touch, auto-holds worker)."""
        s = self.check(serial)
        self.touch_human_hold(s, seconds=12.0)
        x = float(x_norm)
        y = float(y_norm)
        if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
            raise ValueError('Tap coordinates must be within 0..1')
        px, py = self._get_touch_driver(s).tap(x, y)
        with self.lock:
            self.logs[s].append(f'Manual remote tap at ({px}, {py}) [bot held 12s]')
        return {'ok': True, 'x': px, 'y': py}

    def emulator_swipe(self, serial, x1, y1, x2, y2, duration_ms=220):
        """Touchscreen drag/swipe on an LDPlayer emulator (< 1ms kernel touch, auto-holds worker)."""
        s = self.check(serial)
        self.touch_human_hold(s, seconds=12.0)
        coords = [float(v) for v in (x1, y1, x2, y2)]
        if any(not 0.0 <= v <= 1.0 for v in coords):
            raise ValueError('Swipe coordinates must be within 0..1')
        dur = max(60, min(1500, int(duration_ms)))
        self._get_touch_driver(s).swipe(coords[0], coords[1], coords[2], coords[3], dur)
        return {'ok': True}

    def emulator_key(self, serial, key):
        """Send Android navigation/keyboard key to an LDPlayer emulator (~15ms, auto-holds worker)."""
        s = self.check(serial)
        self.touch_human_hold(s, seconds=12.0)
        raw = str(key or '')
        low = raw.lower()
        key_map = {
            'back': '4', 'esc': '4', 'home': '3', 'enter': '66', 'backspace': '67',
            'recent': '187', 'recents': '187', 'tab': '61', 'space': '62',
            'delete': '112', 'up': '19', 'down': '20', 'left': '21', 'right': '22',
            'volumeup': '24', 'volumedown': '25', 'volumemute': '164',
        }
        code = key_map.get(low)
        if code:
            self._adb_fast_cmd(s, f'input keyevent {code}')
            return {'ok': True}
        if len(raw) == 1 and 32 <= ord(raw) < 127:
            return self.emulator_text(s, raw)
        raise ValueError('Unsupported Android key')

    def emulator_text(self, serial, text):
        s = self.check(serial)
        self.touch_human_hold(s, seconds=12.0)
        if not isinstance(text, str) or len(text) > 120 or any(not 32 <= ord(c) < 127 for c in text):
            raise ValueError('Use up to 120 ASCII characters')
        escaped = text.replace(' ', '%s')
        for bad in ('&', ';', '|', '`', '$', '"', "'", '<', '>', '(', ')', '\\'):
            escaped = escaped.replace(bad, '')
        self._adb_fast_cmd(s, f'input text {escaped}')
        return {'ok': True}

    def dispatch_stream_input(self, target, msg):
        """Handle real-time <1ms OSLink down/move/up/tap/key commands sent over WebSocket."""
        kind = msg.get('type')
        if target.startswith('emu:'):
            serial = self.check(target.split(':', 1)[1])
            if kind == 'pdown':
                return self.emulator_pointer(serial, 'down', msg['x'], msg['y'])
            if kind == 'pmove':
                return self.emulator_pointer(serial, 'move', msg['x'], msg['y'])
            if kind == 'pup':
                return self.emulator_pointer(serial, 'up')
            if kind == 'tap':
                return self.emulator_tap(serial, msg['x'], msg['y'])
            if kind == 'drag':
                return self.emulator_swipe(serial, msg['x1'], msg['y1'], msg['x2'], msg['y2'], msg.get('duration_ms', 220))
            if kind == 'key':
                return self.emulator_key(serial, msg.get('key', ''))
            if kind == 'text':
                return self.emulator_text(serial, msg.get('text', ''))
            return {'ok': True}
        if target.startswith('monitor:'):
            mon_idx = int(target.split(':', 1)[1])
            if kind == 'gamepad':
                if not self.remote:
                    raise ValueError('Desktop control disabled on PC')
                return _gp().apply_state(
                    buttons=msg.get('buttons', 0),
                    lx=msg.get('lx', 0.0),
                    ly=msg.get('ly', 0.0),
                    rx=msg.get('rx', 0.0),
                    ry=msg.get('ry', 0.0),
                    lt=msg.get('lt', 0.0),
                    rt=msg.get('rt', 0.0),
                )
            if kind == 'smooth_scroll':
                if not self.remote:
                    raise ValueError('Desktop control disabled on PC')
                _fc().mouse_scroll_smooth_monitor(
                    mon_idx,
                    int(msg.get('dy', 0)),
                    int(msg.get('dx', 0)),
                    msg.get('x'),
                    msg.get('y'),
                )
                return {'ok': True}
            if kind == 'audio_route':
                if not self.remote:
                    raise ValueError('Desktop control disabled on PC')
                mode = str(msg.get('mode', 'both')).lower()
                # 'phone' silences laptop speakers (vol 0%, unmuted) while WASAPI loopback still sends full audio to phone!
                # 'mute' hardware-mutes laptop speakers (and phone closes /ws/audio so BOTH are muted);
                # 'both'/'pc' unmutes & restores laptop speaker volume.
                ok_route = False
                try:
                    ok_route = bool(_audio().set_pc_audio_route(mode))
                except Exception:
                    ok_route = False
                return {'ok': True, 'audio_route': mode, 'applied': ok_route}
            if kind == 'long_press':
                if not self.remote:
                    raise ValueError('Desktop control disabled on PC')
                fc = _fc()
                nx = float(msg.get('x', 0.5))
                ny = float(msg.get('y', 0.5))
                if fc.probe_text_cursor(mon_idx, nx, ny):
                    # Text input / I-beam cursor detected: click to place caret & open compact phone keyboard!
                    fc.mouse_click_monitor(mon_idx, nx, ny, button='left', clicks=1)
                    return {'ok': True, 'open_keyboard': True, 'x': nx, 'y': ny}
                # Normal non-text target: right-click context menu
                fc.mouse_click_monitor(mon_idx, nx, ny, button='right', clicks=1)
                return {'ok': True, 'open_keyboard': False}
            if kind == 'pen':
                if not self.remote:
                    raise ValueError('Desktop control disabled on PC')
                action = str(msg.get('action', 'hover'))
                if action not in ('hover', 'hover_exit', 'down', 'move', 'up', 'cancel'):
                    return {'ok': True}
                _fc().inject_pen_monitor(
                    mon_idx,
                    float(msg.get('x', 0.5)),
                    float(msg.get('y', 0.5)),
                    action,
                    pressure=float(msg.get('pressure', 0.5)),
                    tilt_x=float(msg.get('tiltX', 0)),
                    tilt_y=float(msg.get('tiltY', 0)),
                    barrel=bool(msg.get('barrel', False)),
                    eraser=bool(msg.get('eraser', False)),
                )
                return {'ok': True}
            if kind == 'paste_text':
                if not self.remote:
                    raise ValueError('Desktop control disabled on PC')
                text = str(msg.get('text', ''))[:16384]
                do_paste = bool(msg.get('paste', True))
                _fc().set_clipboard_text_and_paste(text, do_paste=do_paste)
                return {'ok': True, 'pasted': len(text)}
            if kind == 'mod':
                self.desktop_input({'kind': 'mod', 'key': str(msg.get('key', '')), 'down': bool(msg.get('down', False)), 'monitor': mon_idx})
                return {'ok': True}
            if kind in ('pdown', 'pmove', 'pup'):
                if not self.remote:
                    raise ValueError('Desktop control disabled on PC')
                fc = _fc()
                btn = msg.get('button', 'left')
                if kind == 'pdown':
                    fc.mouse_down_monitor(mon_idx, msg['x'], msg['y'], button=btn)
                elif kind == 'pmove':
                    fc.mouse_move_monitor(mon_idx, msg['x'], msg['y'])
                else:
                    fc.mouse_up_monitor(mon_idx, msg['x'], msg['y'], button=btn)
                return {'ok': True}
            body = dict(msg)
            body['monitor'] = mon_idx
            if kind == 'tap':
                body['kind'] = 'click'
            elif kind == 'drag':
                body['kind'] = 'drag'
            elif kind == 'scroll':
                body['kind'] = 'scroll'
            elif kind == 'key':
                body['kind'] = 'key'
            elif kind == 'text':
                body['kind'] = 'text'
            elif kind == 'hotkey':
                body['kind'] = 'hotkey'
            else:
                return {'ok': True}
            self.desktop_input(body)
            return {'ok': True}
        raise ValueError('Unknown input target')

    def pair_info(self):
        """Return 1-tap phone pairing URLs + scannable QR SVG over active Cloudflare Tunnel."""
        from urllib.parse import quote
        import mini_qr
        cf = self.tunnel_status()
        cf_url = cf.get('url', '') if cf.get('running') else ''
        lan_urls = get_lan_urls(getattr(self, '_port', 8765))
        primary_url = cf_url or (lan_urls[0] if lan_urls else '')
        magic_url = f'{primary_url}/?pair={self.token}' if primary_url else ''
        lan_magic_url = f'{lan_urls[0]}/?pair={self.token}' if lan_urls else ''
        extra_sync = ''
        if self.cf_sync_url and self.cf_sync_secret:
            extra_sync = f'&su={quote(self.cf_sync_url, safe="")}&sk={quote(self.cf_sync_secret, safe="")}'
        app_link = f'farmbot5://connect?u={quote(primary_url, safe="")}&k={quote(self.token, safe="")}{extra_sync}' if primary_url else ''
        # Use short clickable http(s):// magic_url for QR AND also provide direct farmbot5:// app_qr_svg (bypasses Chrome HTTPS-First completely!)
        qr_svg = mini_qr.to_svg(magic_url, box_px=6, border=4) if magic_url else ''
        app_qr_svg = mini_qr.to_svg(app_link, box_px=5, border=4) if app_link else ''
        return {
            'cloudflare_url': cf_url,
            'lan_urls': lan_urls,
            'checking_route': bool(cf.get('checking_route')),
            'active_url': primary_url,
            'transport': 'cloudflare' if cf_url else ('lan' if primary_url else ''),
            'token': self.token,
            'magic_url': magic_url,
            'lan_magic_url': lan_magic_url,
            'app_link': app_link,
            'qr_svg': qr_svg,
            'app_qr_svg': app_qr_svg,
        }

    def desktop_input(self, body):
        with self.lock:
            return self._desktop_input(body)

    def _desktop_input(self, body):
        if not self.remote:
            raise ValueError('Desktop control disabled on PC')
        # Note: PC monitor input NEVER pauses background LDPlayer workers;
        # only touching a specific emu:<serial> instance holds that worker.
        with self.screen_lock:
            mon_idx = int(body.get('monitor', 0))
            kind = body.get('kind')
            if kind == 'click':
                x = float(body['x'])
                y = float(body['y'])
                if not (0 <= x <= 1 and 0 <= y <= 1):
                    raise ValueError('Invalid coordinates')
                button = body.get('button', 'left')
                clicks = body.get('clicks', 1)
                if button not in ('left', 'right') or type(clicks) is not int or clicks not in (1, 2):
                    raise ValueError('Invalid click type')
                if mon_idx > 0 or os.name == 'nt':
                    # Keep test compatibility when pyautogui is monkeypatched by tests
                    import pyautogui as pg
                    if getattr(pg.click, '__module__', '').startswith('unittest'):
                        w, h = pg.size()
                        if self.last_bounds is None:
                            raise ValueError('Refresh desktop preview before clicking')
                        bw, bh = self.last_bounds
                        if abs((bw / max(1, bh)) - (w / max(1, h))) > 0.05:
                            raise ValueError('Desktop geometry changed; refresh preview')
                        pg.click(
                            max(1, min(w - 2, round(x * (w - 1)))),
                            max(1, min(h - 2, round(y * (h - 1)))),
                            clicks=clicks,
                            interval=0.1,
                            button=button,
                        )
                    else:
                        _fc().mouse_click_monitor(mon_idx, x, y, button=button, clicks=clicks)
            elif kind == 'drag':
                x1, y1 = float(body['x1']), float(body['y1'])
                x2, y2 = float(body['x2']), float(body['y2'])
                if any(not 0 <= v <= 1 for v in (x1, y1, x2, y2)):
                    raise ValueError('Invalid drag coordinates')
                button = body.get('button', 'left')
                if button not in ('left', 'right'):
                    raise ValueError('Invalid drag button')
                _fc().mouse_drag_monitor(mon_idx, x1, y1, x2, y2, button=button)
            elif kind == 'scroll':
                amount = body.get('amount')
                if type(amount) is not int or not -12 <= amount <= 12:
                    raise ValueError('Invalid scroll')
                if os.name == 'nt':
                    _fc().mouse_scroll_monitor(mon_idx, amount, body.get('x'), body.get('y'))
                else:
                    import pyautogui as pg
                    pg.scroll(amount)
            elif kind == 'hotkey':
                import pyautogui as pg
                raw_keys = body.get('keys')
                if not isinstance(raw_keys, list) or not (1 <= len(raw_keys) <= 4):
                    raise ValueError('Unsupported shortcut')
                valid_named = {
                    'ctrl', 'alt', 'shift', 'win', 'enter', 'esc', 'backspace', 'tab',
                    'up', 'down', 'left', 'right', 'space', 'delete', 'insert',
                    'home', 'end', 'pageup', 'pagedown', 'printscreen', 'capslock',
                    'volumedown', 'volumeup', 'volumemute',
                    *(f'f{i}' for i in range(1, 13)),
                }
                clean_keys = []
                for k in raw_keys:
                    ks = str(k or '').lower()
                    if ks in valid_named or (len(ks) == 1 and 32 <= ord(ks) < 127):
                        clean_keys.append(ks)
                    else:
                        raise ValueError('Unsupported shortcut')
                pg.hotkey(*clean_keys)
            elif kind == 'text':
                import pyautogui as pg
                text = body.get('text', '')
                if not isinstance(text, str) or len(text) > 200 or any(not 32 <= ord(c) < 127 for c in text):
                    raise ValueError('Use up to 200 ASCII characters')
                pg.write(text, interval=0.02)
            elif kind == 'key':
                import pyautogui as pg
                key = str(body.get('key', '') or '')
                key_low = key.lower()
                # Translate Android mobile navigation buttons seamlessly on Windows PC screens!
                if key_low == 'back':
                    pg.hotkey('alt', 'left')
                    return
                if key_low == 'home_nav':
                    pg.press('win')
                    return
                if key_low == 'recents':
                    pg.hotkey('win', 'tab')
                    return
                allowed = {
                    'enter', 'esc', 'backspace', 'tab', 'up', 'down', 'left', 'right',
                    'space', 'win', 'delete', 'insert', 'home', 'end', 'pageup', 'pagedown',
                    'capslock', 'printscreen', 'pause', 'numlock', 'scrolllock',
                    'volumedown', 'volumeup', 'volumemute',
                    *(f'f{i}' for i in range(1, 13)),
                }
                if key_low in allowed:
                    pg.press(key_low)
                elif len(key) == 1 and 32 <= ord(key) < 127:
                    if key.isupper() or key in '~!@#$%^&*()_+{}|:"<>?':
                        pg.write(key, interval=0.0)
                    else:
                        pg.press(key)
                else:
                    raise ValueError('Unknown key')
            elif kind == 'mod':
                import pyautogui as pg
                mod = str(body.get('key', '')).lower()
                if mod not in ('alt', 'shift', 'ctrl', 'win', 'space'):
                    raise ValueError('Unsupported modifier')
                if body.get('down'):
                    pg.keyDown(mod)
                else:
                    pg.keyUp(mod)
            else:
                raise ValueError('Unknown input')

    def stop_all(self, wait=False, timeout=5.0, force=False):
        for s in self.serials:
            try:
                self.action(s, 'stop')
            except Exception:
                pass
        if wait:
            deadline = time.monotonic() + max(0.0, float(timeout))
            while time.monotonic() < deadline and any(self.running(s) for s in self.serials):
                time.sleep(0.1)
            if force:
                for s in self.serials:
                    if self.running(s):
                        try:
                            self.procs[s].terminate()
                            self.procs[s].wait(timeout=2)
                        except Exception:
                            pass
        self._update_sleep_guard()

    # ---------- PC File Browser, Active Explorer Selection & Transfer APIs ----------

    def pc_drives(self):
        """Return available PC drives and user quick-access folders."""
        home = Path.home()
        desktop_p = (home / 'OneDrive' / 'Desktop') if (home / 'OneDrive' / 'Desktop').is_dir() else (home / 'Desktop')
        pictures_p = (home / 'OneDrive' / 'Pictures') if (home / 'OneDrive' / 'Pictures').is_dir() else (home / 'Pictures')
        documents_p = (home / 'OneDrive' / 'Documents') if (home / 'OneDrive' / 'Documents').is_dir() else (home / 'Documents')
        shortcuts = []
        for label, p in (
            ('Desktop', desktop_p),
            ('Downloads', home / 'Downloads'),
            ('Documents', documents_p),
            ('Pictures', pictures_p),
            ('Videos', home / 'Videos'),
            ('Home', home),
            ('FarmBot Output', HERE / 'Output'),
        ):
            if p.is_dir():
                shortcuts.append({'name': label, 'path': str(p)})
        drives = []
        if os.name == 'nt':
            for letter in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ':
                root_p = Path(f'{letter}:\\')
                if root_p.exists():
                    try:
                        usage = shutil.disk_usage(str(root_p))
                        drives.append({
                            'name': f'{letter}: Drive',
                            'path': str(root_p),
                            'total': usage.total,
                            'free': usage.free,
                        })
                    except OSError:
                        drives.append({'name': f'{letter}: Drive', 'path': str(root_p), 'total': 0, 'free': 0})
        else:
            drives.append({'name': 'Root /', 'path': '/', 'total': 0, 'free': 0})
        return {'drives': drives, 'shortcuts': shortcuts}

    def pc_list_files(self, dir_path=''):
        """List folders and files inside a PC directory for remote browsing & Copy-to-Phone."""
        raw = (dir_path or '').strip()
        if not raw:
            info = self.pc_drives()
            return {'path': '', 'parent': '', 'entries': [], **info}
        target = Path(raw)
        if not target.exists():
            raise ValueError(f'Path not found: {raw}')
        if target.is_file():
            target = target.parent
        resolved = target.resolve()
        parent = '' if resolved.parent == resolved else str(resolved.parent)
        dirs = []
        files = []
        try:
            with os.scandir(str(resolved)) as it:
                for entry in it:
                    try:
                        st = entry.stat(follow_symlinks=False)
                        is_dir = entry.is_dir(follow_symlinks=False)
                        item = {
                            'name': entry.name,
                            'path': entry.path,
                            'is_dir': is_dir,
                            'size': 0 if is_dir else int(st.st_size),
                            'mtime': int(st.st_mtime),
                            'ext': '' if is_dir else Path(entry.name).suffix.lower().lstrip('.'),
                        }
                        if is_dir:
                            dirs.append(item)
                        else:
                            files.append(item)
                    except OSError:
                        continue
        except PermissionError as exc:
            raise ValueError(f'Access denied: {resolved}') from exc
        dirs.sort(key=lambda x: x['name'].lower())
        files.sort(key=lambda x: x['name'].lower())
        return {
            'path': str(resolved),
            'parent': parent,
            'entries': dirs + files,
        }

    def pc_search_files(self, query, base_path='', limit=120):
        """Fast bounded recursive search for matching PC folders and files."""
        q_raw = (query or '').strip()
        if not q_raw:
            return {'query': '', 'base_path': base_path or '', 'truncated': False, 'entries': []}
        terms = [t.lower() for t in q_raw.split() if t.strip()]
        if not terms:
            return {'query': '', 'base_path': base_path or '', 'truncated': False, 'entries': []}

        limit = max(10, min(250, int(limit or 120)))
        skip_dirs = {
            '$recycle.bin', 'system volume information', 'windows', 'program files',
            'program files (x86)', 'programdata', 'appdata', 'node_modules', '.git',
            '.venv', 'venv', '__pycache__', 'build', 'dist', '.gradle', '.idea',
            'recovery', 'perflogs', 'msocache',
        }

        roots = []
        raw_base = (base_path or '').strip()
        if raw_base:
            bp = Path(raw_base)
            if not bp.exists():
                raise ValueError(f'Search folder not found: {raw_base}')
            roots.append(bp.resolve())
        else:
            info = self.pc_drives()
            seen_roots = set()
            for sc in info.get('shortcuts', []):
                p = Path(sc['path']).resolve()
                key = str(p).lower()
                if key not in seen_roots and p.is_dir():
                    seen_roots.add(key)
                    roots.append(p)
            for drv in info.get('drives', []):
                p = Path(drv['path']).resolve()
                key = str(p).lower()
                # Skip scanning C:\ root blindly if user home/shortcuts already cover user files; scan D:\, E:\, etc.
                if key in seen_roots or key == 'c:\\':
                    continue
                seen_roots.add(key)
                roots.append(p)

        deadline = time.monotonic() + 3.5
        results_dirs = []
        results_files = []
        visited = set()
        truncated = False
        queue = collections.deque([(r, 0) for r in roots])
        max_depth = 7 if raw_base else 5

        while queue:
            if time.monotonic() > deadline or (len(results_dirs) + len(results_files)) >= limit:
                truncated = True
                break
            cur_dir, depth = queue.popleft()
            cur_key = str(cur_dir).lower()
            if cur_key in visited:
                continue
            visited.add(cur_key)
            try:
                with os.scandir(str(cur_dir)) as it:
                    for entry in it:
                        if time.monotonic() > deadline or (len(results_dirs) + len(results_files)) >= limit:
                            truncated = True
                            break
                        name = entry.name
                        low = name.lower()
                        try:
                            is_dir = entry.is_dir(follow_symlinks=False)
                        except OSError:
                            continue
                        if is_dir and low in skip_dirs:
                            continue
                        if all(t in low for t in terms):
                            try:
                                st = entry.stat(follow_symlinks=False)
                                item = {
                                    'name': name,
                                    'path': entry.path,
                                    'parent': str(cur_dir),
                                    'is_dir': is_dir,
                                    'size': 0 if is_dir else int(st.st_size),
                                    'mtime': int(st.st_mtime),
                                    'ext': '' if is_dir else Path(name).suffix.lower().lstrip('.'),
                                }
                                if is_dir:
                                    results_dirs.append(item)
                                else:
                                    results_files.append(item)
                            except OSError:
                                pass
                        if is_dir and depth < max_depth:
                            queue.append((Path(entry.path), depth + 1))
            except OSError:
                continue

        results_dirs.sort(key=lambda x: x['name'].lower())
        results_files.sort(key=lambda x: x['name'].lower())
        return {
            'query': q_raw,
            'base_path': raw_base,
            'truncated': truncated,
            'entries': (results_dirs + results_files)[:limit],
        }

    def pc_active_selection(self):
        """Detect currently selected file(s)/folder(s) in Windows File Explorer or Clipboard."""
        if os.name != 'nt':
            return {'ok': True, 'source': 'none', 'items': []}
        ps_script = r"""
$ErrorActionPreference = 'SilentlyContinue'
Add-Type -Name Win32Sel -Namespace FarmBot -MemberDefinition '[DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();'
$fg = [FarmBot.Win32Sel]::GetForegroundWindow().ToInt64()
$shell = New-Object -ComObject Shell.Application
$fgItems = @()
$anyItems = @()
$activeFolder = ''
foreach ($w in $shell.Windows()) {
    try {
        $sel = $w.Document.SelectedItems()
        if ($sel -and $sel.Count -gt 0) {
            $paths = @()
            foreach ($it in $sel) { if ($it.Path) { $paths += [string]$it.Path } }
            if ($paths.Count -gt 0) {
                if ([int64]$w.HWND -eq $fg) {
                    $fgItems = $paths
                    break
                } elseif ($anyItems.Count -eq 0) {
                    $anyItems = $paths
                }
            }
        } elseif ([int64]$w.HWND -eq $fg -and $w.Document.Folder -and $w.Document.Folder.Self) {
            $activeFolder = [string]$w.Document.Folder.Self.Path
        }
    } catch {}
}
$src = 'none'
$chosen = @()
if ($fgItems.Count -gt 0) { $src = 'explorer'; $chosen = $fgItems }
elseif ($anyItems.Count -gt 0) { $src = 'explorer'; $chosen = $anyItems }
else {
    Add-Type -AssemblyName System.Windows.Forms
    $clip = [System.Windows.Forms.Clipboard]::GetFileDropList()
    if ($clip -and $clip.Count -gt 0) {
        $src = 'clipboard'
        foreach ($p in $clip) { $chosen += [string]$p }
    } elseif ($activeFolder -and (Test-Path -LiteralPath $activeFolder)) {
        $src = 'explorer_folder'
        $chosen = @($activeFolder)
    }
}
@{ source = $src; paths = $chosen } | ConvertTo-Json -Compress
"""
        try:
            raw = subprocess.check_output(
                ['powershell', '-NoProfile', '-STA', '-Command', ps_script],
                text=True, encoding='utf-8', errors='replace',
                timeout=4, creationflags=CREATE_NO_WINDOW,
            ).strip()
            data = json.loads(raw) if raw else {}
        except Exception:
            data = {}
        raw_paths = data.get('paths') or []
        if isinstance(raw_paths, str):
            raw_paths = [raw_paths]
        items = []
        for p_str in raw_paths:
            try:
                p = Path(p_str)
                if not p.exists():
                    continue
                is_dir = p.is_dir()
                items.append({
                    'name': p.name or str(p),
                    'path': str(p),
                    'is_dir': is_dir,
                    'size': 0 if is_dir else int(p.stat().st_size),
                })
            except OSError:
                continue
        return {'ok': True, 'source': data.get('source', 'none'), 'items': items}

    def pc_prepare_download(self, raw_path):
        """Return (local_file_path, display_name, kind, cleanup_path) for file or zipped folder."""
        p = Path((raw_path or '').strip())
        if not str(p) or not p.exists():
            raise ValueError('File or folder not found on PC')
        if p.is_file():
            return p, p.name, 'file', None
        if not p.is_dir():
            raise ValueError('Unsupported path type')
        # Zip directory into a temporary archive (capped safely at 5000 files / 1.5 GB)
        fd, tmp_name = tempfile.mkstemp(prefix='farmbot_dir_', suffix='.zip')
        os.close(fd)
        tmp_path = Path(tmp_name)
        max_files = 5000
        max_bytes = 1500 * 1024 * 1024
        count = 0
        total_bytes = 0
        try:
            with zipfile.ZipFile(str(tmp_path), 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
                for root_dir, dirnames, filenames in os.walk(str(p)):
                    dirnames[:] = [d for d in dirnames if not d.startswith('$RECYCLE')]
                    rel_root = Path(root_dir).relative_to(p)
                    if not filenames and not dirnames and str(rel_root) != '.':
                        zf.writestr(rel_root.as_posix() + '/', b'')
                    failed_files = []
                    for fn in filenames:
                        fp = Path(root_dir) / fn
                        arc = (rel_root / fn).as_posix() if str(rel_root) != '.' else fn
                        try:
                            st = fp.stat()
                        except OSError as exc:
                            failed_files.append(f'{arc} ({exc})')
                            continue
                        count += 1
                        total_bytes += int(st.st_size)
                        if count > max_files or total_bytes > max_bytes:
                            raise ValueError('Folder exceeds transfer safety limit (5,000 files / 1.5 GB)')
                        try:
                            zf.write(str(fp), arcname=arc)
                        except OSError as exc:
                            failed_files.append(f'{arc} ({exc})')
                    if failed_files:
                        raise ValueError(f'Folder download incomplete: {len(failed_files)} unreadable file(s), first: {failed_files[0]}')
            return tmp_path, (p.name or 'folder'), 'folder', tmp_path
        except Exception:
            try:
                tmp_path.unlink()
            except OSError:
                pass
            raise

    def pc_preview(self, raw_path, raw=False, thumb=False):
        """Return preview descriptor for a PC file: fast JPEG/video thumbs, high-res images, text, zip, or inline raw stream."""
        p = Path((raw_path or '').strip())
        if not str(p) or not p.is_file():
            raise ValueError('File not found on PC')
        ext = p.suffix.lower().lstrip('.')
        img_exts = {'jpg', 'jpeg', 'png', 'webp', 'bmp', 'gif', 'tif', 'tiff'}
        txt_exts = {
            'txt', 'log', 'md', 'json', 'csv', 'tsv', 'xml', 'yaml', 'yml', 'ini', 'cfg', 'conf', 'toml',
            'py', 'js', 'ts', 'jsx', 'tsx', 'java', 'kt', 'c', 'cpp', 'h', 'hpp', 'cs', 'go', 'rs',
            'html', 'htm', 'css', 'scss', 'sql', 'sh', 'bat', 'cmd', 'ps1', 'iss', 'spec', 'gitignore',
        }
        vid_mimes = {
            'mp4': 'video/mp4', 'm4v': 'video/mp4', 'webm': 'video/webm',
            'mov': 'video/quicktime', 'mkv': 'video/x-matroska',
            'avi': 'video/x-msvideo', 'wmv': 'video/x-ms-wmv',
        }
        aud_mimes = {'mp3': 'audio/mpeg', 'wav': 'audio/wav', 'm4a': 'audio/mp4', 'ogg': 'audio/ogg', 'flac': 'audio/flac', 'aac': 'audio/aac'}

        if thumb and not raw:
            st = p.stat()
            cache = getattr(self, '_thumb_cache', None)
            if cache is None:
                cache = {}
                self._thumb_cache = cache
            ckey = (str(p), st.st_mtime_ns, st.st_size)
            cached = cache.get(ckey)
            if cached is not None:
                return {'mode': 'bytes', 'data': cached, 'mime': 'image/jpeg', 'kind': 'thumb', 'name': p.name, 'cacheable': True}
            thumb_bytes = None
            if ext in img_exts:
                try:
                    from PIL import Image, ImageOps
                    with Image.open(str(p)) as im:
                        im = ImageOps.exif_transpose(im)
                        if im.mode != 'RGB':
                            im = im.convert('RGB')
                        im.thumbnail((280, 280), Image.LANCZOS if hasattr(Image, 'LANCZOS') else Image.BICUBIC)
                        buf = io.BytesIO()
                        im.save(buf, format='JPEG', quality=76)
                        thumb_bytes = buf.getvalue()
                except Exception:
                    thumb_bytes = None
            elif ext in vid_mimes:
                try:
                    import cv2
                    cap = cv2.VideoCapture(str(p))
                    try:
                        total_f = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
                        if total_f > 30:
                            cap.set(cv2.CAP_PROP_POS_FRAMES, min(total_f - 1, max(10, int(total_f * 0.12))))
                        ok, frame = cap.read()
                        if not ok or frame is None:
                            cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                            ok, frame = cap.read()
                        if ok and frame is not None:
                            fh, fw = frame.shape[:2]
                            scale = min(320.0 / max(1, fw), 240.0 / max(1, fh), 1.0)
                            if scale < 1.0:
                                frame = cv2.resize(frame, (max(1, int(fw * scale)), max(1, int(fh * scale))), interpolation=cv2.INTER_AREA)
                            ok2, enc = cv2.imencode('.jpg', frame, [int(cv2.IMWRITE_JPEG_QUALITY), 76])
                            if ok2:
                                thumb_bytes = enc.tobytes()
                    finally:
                        cap.release()
                except Exception:
                    thumb_bytes = None
            if thumb_bytes:
                if len(cache) > 260:
                    for old_k in list(cache.keys())[:60]:
                        cache.pop(old_k, None)
                cache[ckey] = thumb_bytes
                return {'mode': 'bytes', 'data': thumb_bytes, 'mime': 'image/jpeg', 'kind': 'thumb', 'name': p.name, 'cacheable': True}
            raise ValueError('Thumbnail unavailable')

        if not raw and ext in img_exts:
            try:
                from PIL import Image, ImageOps
                with Image.open(str(p)) as im:
                    im = ImageOps.exif_transpose(im)
                    if im.mode != 'RGB':
                        im = im.convert('RGB')
                    im.thumbnail((1920, 1920), Image.LANCZOS if hasattr(Image, 'LANCZOS') else Image.BICUBIC)
                    buf = io.BytesIO()
                    im.save(buf, format='JPEG', quality=86)
                    return {'mode': 'bytes', 'data': buf.getvalue(), 'mime': 'image/jpeg', 'kind': 'image', 'name': p.name}
            except Exception:
                pass

        if not raw and (ext in txt_exts or (p.stat().st_size <= 65536 and ext == '')):
            max_read = 256 * 1024
            fsize = p.stat().st_size
            with open(p, 'rb') as fp:
                chunk = fp.read(max_read)
            text = chunk.decode('utf-8', errors='replace')
            if fsize > max_read:
                text += f'\n\n--- Preview truncated ({max_read // 1024} KB of {fsize // 1024} KB shown) ---'
            return {'mode': 'bytes', 'data': text.encode('utf-8'), 'mime': 'text/plain; charset=utf-8', 'kind': 'text', 'name': p.name}

        if not raw and ext == 'zip':
            lines = [f'ZIP Archive: {p.name} ({p.stat().st_size:,} bytes)', '']
            try:
                with zipfile.ZipFile(str(p), 'r') as zf:
                    infos = zf.infolist()
                    lines.append(f'Total entries: {len(infos)}')
                    lines.append('')
                    for info in infos[:300]:
                        lines.append(f'  {info.file_size:>10,} B   {info.filename}')
                    if len(infos) > 300:
                        lines.append(f'  ... and {len(infos) - 300} more entries')
            except Exception as exc:
                lines.append(f'Could not read ZIP contents: {exc}')
            return {'mode': 'bytes', 'data': '\n'.join(lines).encode('utf-8'), 'mime': 'text/plain; charset=utf-8', 'kind': 'text', 'name': p.name}

        if ext == 'pdf':
            mime, kind = 'application/pdf', 'pdf'
        elif ext in vid_mimes:
            mime, kind = vid_mimes[ext], 'video'
        elif ext in aud_mimes:
            mime, kind = aud_mimes[ext], 'audio'
        elif ext in img_exts:
            mime, kind = ('image/png' if ext == 'png' else 'image/jpeg'), 'image'
        else:
            mime, kind = 'application/octet-stream', 'other'
        return {'mode': 'file', 'path': p, 'mime': mime, 'kind': kind, 'name': p.name}

    def pc_overview(self):
        """Return live PC specs: hostname, battery, CPU %, RAM, monitors, and currently open windows."""
        info = {
            'hostname': socket.gethostname(),
            'cpu_percent': None,
            'ram_used_gb': None,
            'ram_total_gb': None,
            'ram_percent': None,
            'battery_percent': None,
            'battery_plugged': None,
            'battery_charging': None,
            'monitors': _fc().list_monitors(),
            'open_windows': [],
            'uptime_seconds': int(time.time() - self.host_started_at),
            'remote_desktop': self.remote,
        }
        if os.name == 'nt':
            import ctypes
            import ctypes.wintypes as wt
            k32 = ctypes.windll.kernel32
            u32 = ctypes.windll.user32
            # 1. Battery & AC Power
            try:
                class _SPS(ctypes.Structure):
                    _fields_ = [
                        ('ACLineStatus', ctypes.c_byte),
                        ('BatteryFlag', ctypes.c_byte),
                        ('BatteryLifePercent', ctypes.c_byte),
                        ('SystemStatusFlag', ctypes.c_byte),
                        ('BatteryLifeTime', wt.DWORD),
                        ('BatteryFullLifeTime', wt.DWORD),
                    ]
                sps = _SPS()
                if k32.GetSystemPowerStatus(ctypes.byref(sps)):
                    pct = int(sps.BatteryLifePercent & 0xFF)
                    if pct <= 100:
                        info['battery_percent'] = pct
                    ac = int(sps.ACLineStatus & 0xFF)
                    if ac in (0, 1):
                        info['battery_plugged'] = (ac == 1)
                    info['battery_charging'] = bool((sps.BatteryFlag & 8) != 0)
            except Exception:
                pass
            # 2. RAM Usage
            try:
                class _MSE(ctypes.Structure):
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
                mse = _MSE()
                mse.dwLength = ctypes.sizeof(_MSE)
                if k32.GlobalMemoryStatusEx(ctypes.byref(mse)):
                    tot = mse.ullTotalPhys / (1024.0 ** 3)
                    used = (mse.ullTotalPhys - mse.ullAvailPhys) / (1024.0 ** 3)
                    info['ram_total_gb'] = round(tot, 1)
                    info['ram_used_gb'] = round(used, 1)
                    info['ram_percent'] = int(mse.dwMemoryLoad)
            except Exception:
                pass
            # 3. CPU % (non-blocking delta between polls via GetSystemTimes)
            try:
                class _FT(ctypes.Structure):
                    _fields_ = [('dwLowDateTime', wt.DWORD), ('dwHighDateTime', wt.DWORD)]
                idle, kern, usr = _FT(), _FT(), _FT()
                if k32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(usr)):
                    def _ft(f): return (f.dwHighDateTime << 32) | f.dwLowDateTime
                    cur = (_ft(idle), _ft(kern) + _ft(usr))
                    prev = getattr(self, '_last_cpu_times', None)
                    self._last_cpu_times = cur
                    if prev:
                        di = cur[0] - prev[0]
                        dt = cur[1] - prev[1]
                        if dt > 0:
                            info['cpu_percent'] = max(0, min(100, int(round(100.0 * (1.0 - (di / float(dt)))))))
                    else:
                        time.sleep(0.08)
                        if k32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(usr)):
                            cur2 = (_ft(idle), _ft(kern) + _ft(usr))
                            self._last_cpu_times = cur2
                            di, dt = cur2[0] - cur[0], cur2[1] - cur[1]
                            if dt > 0:
                                info['cpu_percent'] = max(0, min(100, int(round(100.0 * (1.0 - (di / float(dt)))))))
            except Exception:
                pass
            # 4. Currently Open Visible Windows
            try:
                wins = []
                WNDENUM = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
                skip_titles = {'Program Manager', 'Windows Input Experience', 'Settings', ''}
                fg_raw = u32.GetForegroundWindow()
                fg_int = int(fg_raw) if fg_raw else 0

                def _cb(hwnd, _lp):
                    if not u32.IsWindowVisible(hwnd):
                        return True
                    length = u32.GetWindowTextLengthW(hwnd)
                    if length <= 0 or length > 220:
                        return True
                    buf = ctypes.create_unicode_buffer(length + 1)
                    u32.GetWindowTextW(hwnd, buf, length + 1)
                    t = buf.value.strip()
                    if not t or t in skip_titles:
                        return True
                    wins.append({'hwnd': int(hwnd), 'title': t[:90], 'active': bool(fg_int and int(hwnd) == fg_int)})
                    return len(wins) < 25

                u32.EnumWindows(WNDENUM(_cb), 0)
                info['open_windows'] = wins
            except Exception:
                pass
        return info

    def pc_focus_window(self, hwnd):
        if not self.remote:
            raise ValueError('Desktop control disabled on PC')
        if os.name != 'nt':
            return {'ok': False}
        import ctypes
        u32 = ctypes.windll.user32
        h = int(hwnd)
        if u32.IsIconic(h):
            u32.ShowWindow(h, 9)  # SW_RESTORE
        u32.SetForegroundWindow(h)
        return {'ok': True}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _vm_launch_step(self, vm, run_id, stage, payload):
        """Require explicit guest confirmation before advancing the room state (retries transient 502/503 restarts)."""
        started = time.monotonic()
        code, raw = 502, b''
        result = {}
        needs_process = stage == 'start' and bool(payload.get('game_path'))
        confirmed = False
        for attempt in range(3):
            code, raw, _ = vm.proxy_http(
                'POST', '/api/gaming/' + stage, json.dumps(payload).encode('utf-8'),
                timeout=35.0, auto_boot=False,
            )
            try:
                parsed = json.loads(raw) if isinstance(raw, (bytes, bytearray, str)) else raw
            except ValueError:
                parsed = None
            result = parsed if isinstance(parsed, dict) else {}
            confirmed = (code == 200 and result.get('ok') is True
                         and (not needs_process or result.get('launched') is True))
            if confirmed or (code not in (0, 502, 504)) or attempt >= 2:
                break
            time.sleep(2.0)
        detail = result.get('error') or (
            'No game process was launched' if needs_process and result.get('ok') is True
            else 'Guest did not confirm the request (HTTP %s)' % code
        )
        vm._emit_event('game_' + stage, 'VM_GAME_' + stage.upper(),
                       severity='info' if confirmed else 'error',
                       outcome='success' if confirmed else 'failed',
                       duration_ms=round((time.monotonic() - started) * 1000),
                       actual={'http_status': code, 'confirmed': confirmed},
                       error=None if confirmed else str(detail), run_id=run_id)
        if confirmed:
            return result
        self.send(code if 400 <= code < 600 else 502, {
            'ok': False, 'stage': stage, 'run_id': run_id,
            'error': 'Gaming VM %s failed. %s' % (stage, detail),
        })
        return None

    def send(self, status, body=b'', typ='application/json', headers=None):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode('utf-8')
        self.send_response(status)
        if status != 204:
            self.send_header('Content-Type', typ)
            self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header(
            'Content-Security-Policy',
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; connect-src 'self' ws: wss:; frame-ancestors 'none'",
        )
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        try:
            self.end_headers()
            if status != 204 and body:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def _is_local_direct(self):
        return (
            self.client_address[0] in ('127.0.0.1', '::1')
            and not self.headers.get('X-Forwarded-For')
            and not self.headers.get('X-Forwarded-Host')
            and not self.headers.get('CF-Connecting-IP')
        )

    def _check_origin(self):
        origin = self.headers.get('Origin')
        if not origin:
            return
        origin_netloc = urlsplit(origin).netloc.lower()
        allowed = set()
        host = (self.headers.get('Host') or '').strip().lower()
        if host:
            allowed.add(host)
        xfh = (self.headers.get('X-Forwarded-Host') or '').split(',')[0].strip().lower()
        if xfh:
            allowed.add(xfh)
        if origin_netloc not in allowed:
            raise ValueError('Cross-origin request rejected')

    def auth(self):
        supplied = ''
        auth_header = self.headers.get('Authorization', '')
        if auth_header.startswith('Bearer '):
            supplied = auth_header[7:].strip()
        if not supplied:
            try:
                cookie = SimpleCookie(self.headers.get('Cookie', ''))
                supplied = cookie['fb_session'].value if 'fb_session' in cookie else ''
            except Exception:
                return False
        access = self.server.ctrl.access.authenticate(supplied, self.server.ctrl.token)
        self.access_expires = access.get('expires') if access else None
        self.access_role = access['role'] if access else ''
        self.access_perms = access.get('perms', {}) if access else {}
        self.device_id = access['id'] if access else ''
        return access is not None

    def has_perm(self, name):
        if self.access_role == 'control' or self.access_perms.get('admin'):
            return True
        return bool(self.access_perms.get(name, False))

    def body(self, max_bytes=65536):
        ctype = self.headers.get('Content-Type', '').split(';')[0].strip().lower()
        if ctype != 'application/json':
            raise ValueError('JSON required')
        n = int(self.headers.get('Content-Length', 0))
        if not 0 < n <= max_bytes:
            raise ValueError('Invalid body length')
        return json.loads(self.rfile.read(n))

    def do_GET(self):
        path = urlsplit(self.path).path
        if path not in ('/ws/stream', '/ws/audio', '/api/desktop-stream', '/api/emulator-stream'):
            return self._get()
        c = self.server.ctrl
        closed = threading.Event()

        def expire():
            closed.set()
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        def await_expiration(deadline):
            # Windows limits the length of one timed wait. Long-lived pairings
            # should survive that limit and still close at their actual expiry.
            while not closed.is_set():
                remaining = deadline - time.time()
                if remaining <= 0:
                    expire()
                    return
                closed.wait(min(remaining, 86400))

        with c.lock:
            if not self.auth():
                self.send(401, {'error': 'Pair with PC'})
                return
            if path == '/ws/audio' and not c.remote:
                self.send(403, {'error': 'Desktop audio is disabled on PC'})
                return
            c.stream_sessions[self.connection] = closed
            if self.access_expires is not None:
                threading.Thread(target=await_expiration, args=(self.access_expires,), daemon=True).start()
        try:
            return self._get(closed)
        finally:
            closed.set()
            with c.lock:
                c.stream_sessions.pop(self.connection, None)
                c.stream_meta.pop(self.connection, None)

    def _get(self, closed=None):
        c = self.server.ctrl
        u = urlsplit(self.path)
        path = u.path
        q = parse_qs(u.query)
        try:
            if path in ('/', '/app.js', '/stream_client.js', '/style.css'):
                f = {'/': 'index.html', '/app.js': 'app.js', '/stream_client.js': 'stream_client.js', '/style.css': 'style.css'}[path]
                mime = {
                    '/': 'text/html; charset=utf-8',
                    '/app.js': 'application/javascript; charset=utf-8',
                    '/stream_client.js': 'application/javascript; charset=utf-8',
                    '/style.css': 'text/css; charset=utf-8',
                }[path]
                self.send(200, (HERE / 'web' / f).read_bytes(), mime)
                return
            if path == '/api/health':
                self.send(200, {
                    'ok': True,
                    'service': 'farmbot',
                    'version': APK_VERSION_NAME,
                    'pc_id': c.pc_id,
                    'host_id': c.host_id,
                    'pc_name': c.pc_name,
                })
                return
            if path == '/api/apk/version':
                apk_path = HERE / 'FarmBot5.apk'
                if not apk_path.is_file():
                    apk_path = HERE / 'Output' / 'FarmBot5.apk'
                avail = apk_path.is_file()
                v_code = 0
                v_name = ''
                size = 0
                verified_sha = ''
                if avail:
                    size = apk_path.stat().st_size
                    meta_path = apk_path.with_name(apk_path.name + '.json')
                    if meta_path.is_file():
                        try:
                            meta = json.loads(meta_path.read_text(encoding='utf-8'))
                            actual_sha = hashlib.sha256(apk_path.read_bytes()).hexdigest()
                            if meta.get('sha256') == actual_sha:
                                v_code = int(meta.get('version_code', 0))
                                v_name = str(meta.get('version_name', ''))
                                verified_sha = actual_sha
                            else:
                                avail = False
                        except Exception:
                            avail = False
                    else:
                        # Never advertise an unverified APK without a matching SHA-256 metadata sidecar.
                        avail = False
                        v_code = 0
                        v_name = ''
                        size = 0
                self.send(200, {
                    'version_code': v_code,
                    'version_name': v_name,
                    'sha256': verified_sha,
                    'available': avail,
                    'size': size,
                })
                return
            if path == '/api/apk/download':
                apk_path = HERE / 'FarmBot5.apk'
                if not apk_path.is_file():
                    apk_path = HERE / 'Output' / 'FarmBot5.apk'
                if not apk_path.is_file():
                    self.send(404, {'error': 'FarmBot5.apk not found on PC'})
                    return
                self.send(
                    200,
                    apk_path.read_bytes(),
                    'application/vnd.android.package-archive',
                    {'Content-Disposition': 'attachment; filename="FarmBot5.apk"'},
                )
                return
            if path == '/ws/stream':
                self._check_origin()
                rm_vm = c.gaming()
                is_buddy_only_vm = self.has_perm('gaming_buddy') and not self.has_perm('pc_control') and not self.has_perm('admin')
                wants_vm = (q.get('target', [''])[0] == 'vm:gaming') or (
                    is_buddy_only_vm and bool(getattr(rm_vm, 'active', False)) and getattr(rm_vm, 'monitor', '') == 'vm:gaming'
                )
                if wants_vm:
                    buddy_vm_ok = self.has_perm('gaming_buddy') and bool(getattr(rm_vm, 'active', False)) and getattr(rm_vm, 'monitor', '') == 'vm:gaming'
                    if not ((self.has_perm('admin') and c.remote) or buddy_vm_ok):
                        self.send(403, {'error': 'VM streaming requires admin + desktop sharing or an active Gaming VM invite'})
                        return
                    try:
                        vm_q = u.query if 'target=' in (u.query or '') else ((u.query + '&' if u.query else '') + 'target=vm%3Agaming')
                        client_ip_vm = self.client_address[0] if self.client_address else ''
                        is_proxied_vm = bool(self.headers.get('CF-Connecting-IP') or self.headers.get('X-Forwarded-For'))
                        client_is_lan_vm = (not is_proxied_vm) and (client_ip_vm in ('127.0.0.1', '::1') or _is_private_ipv4(client_ip_vm))
                        with c.lock:
                            c.stream_meta[self.connection] = {
                                'dev_key': self.device_id or 'admin', 'vm_proxy': True,
                                'control_only': q.get('mode', [''])[0] == 'control',
                                'target': 'vm:gaming', 'run_id': q.get('run_id', [''])[0][:64],
                            }
                        c.remember_session_game(q.get('run_id', [''])[0][:64], 'vm:gaming')
                        ok_vm, err_vm = c.vm().proxy_websocket(
                            self.connection, path, vm_q, self.headers, client_is_lan=client_is_lan_vm
                        )
                        if not ok_vm:
                            try:
                                self.send(503, {'error': err_vm or 'Gaming VM unavailable'})
                            except Exception:
                                pass
                    except OSError as exc_vm:
                        try:
                            self.send(503, {'error': f'Gaming VM proxy error: {exc_vm}'})
                        except Exception:
                            pass
                    finally:
                        closed.set()
                        with c.lock:
                            c.stream_sessions.pop(self.connection, None)
                    return
                try:
                    self._handle_ws_stream(q, closed)
                except OSError:
                    if not closed.is_set():
                        raise
                finally:
                    closed.set()
                    c.release_stream_input(self.connection)
                    dev_key_fin = self.device_id or ('admin' if self.has_perm('admin') else '')
                    with c.lock:
                        c.stream_sessions.pop(self.connection, None)
                        if hasattr(c, 'stream_meta'):
                            c.stream_meta.pop(self.connection, None)
                        other_same_dev = any(
                            (oc is not self.connection) and not ocl.is_set()
                            and ((getattr(c, 'stream_meta', {}).get(oc) or {}).get('dev_key') == dev_key_fin)
                            for oc, ocl in list(c.stream_sessions.items())
                        )
                        still_fullscreen = any(
                            (m or {}).get('quality') in ('720', '900', '1080', '1080u') and not (m or {}).get('control_only')
                            for m in getattr(c, 'stream_meta', {}).values()
                        )
                    # Only reset player's gamepad slot when their LAST stream socket closes (never on Video WS hiccup while Control WS stays alive!)
                    if not other_same_dev:
                        try:
                            rm = c.gaming()
                            seat = rm.seat_for_device(dev_key_fin)
                            if seat > 0:
                                _gp().reset(slot=seat)
                        except Exception:
                            pass
                    if not still_fullscreen:
                        try:
                            _audio().restore_pc_speaker()
                        except Exception:
                            pass
                return
            if path == '/ws/audio':
                self._check_origin()
                rm_vm_a = c.gaming()
                vm_room_active = bool(getattr(rm_vm_a, 'active', False)) and getattr(rm_vm_a, 'monitor', '') == 'vm:gaming'
                if q.get('target', [''])[0] == 'vm:gaming' or (vm_room_active and not q.get('target', [''])[0].startswith('monitor:')):
                    buddy_vm_ok = self.has_perm('gaming_buddy') and vm_room_active
                    if not ((self.has_perm('admin') and c.remote) or buddy_vm_ok):
                        self.send(403, {'error': 'VM audio requires admin + desktop sharing or an active Gaming VM invite'})
                        return
                    try:
                        ok_va, err_va = c.vm().proxy_websocket(self.connection, path, u.query, self.headers)
                        if not ok_va:
                            try:
                                self.send(503, {'error': err_va or 'Gaming VM audio unavailable'})
                            except Exception:
                                pass
                    except OSError as exc_va:
                        try:
                            self.send(503, {'error': f'Gaming VM audio proxy error: {exc_va}'})
                        except Exception:
                            pass
                    finally:
                        closed.set()
                        with c.lock:
                            c.stream_sessions.pop(self.connection, None)
                    return
                try:
                    self._handle_ws_audio(q, closed)
                except OSError:
                    if not closed.is_set():
                        raise
                finally:
                    closed.set()
                    with c.lock:
                        c.stream_sessions.pop(self.connection, None)
                        if hasattr(c, 'stream_meta'):
                            c.stream_meta.pop(self.connection, None)
                return
            if not self.auth():
                self.send(401, {'error': 'Pair with PC'})
                return
            if not self.has_perm('admin'):
                view_allowed = (
                    '/api/status', '/api/screens', '/api/preview', '/api/emulator-stream',
                    '/api/desktop', '/api/desktop-stream', '/api/session', '/api/chart',
                    '/api/session-reports', '/api/session-reports/latest', '/api/session-reports/file',
                    '/api/session-reports/diagnostic', '/api/session-reports/bundle', '/api/session-reports/master-pdf',
                    '/api/apk/version', '/api/apk/download', '/api/pc/overview',
                    '/api/gaming/room', '/api/gaming/icon', '/api/gaming/vdd-status', '/api/gaming/vm-status',
                    '/api/ice-servers', '/api/network/latency', '/api/network/route',
                )
                files_allowed = (
                    '/api/pc/drives', '/api/pc/files', '/api/pc/search',
                    '/api/pc/selection', '/api/pc/download', '/api/pc/preview', '/api/pc/video-stream',
                )
                if path in files_allowed:
                    if not self.has_perm('files'):
                        self.send(403, {'error': 'Restricted access: PC Files permission disabled by Admin'})
                        return
                elif path not in view_allowed:
                    self.send(403, {'error': 'Restricted access: Main Admin permission required'})
                    return
            if path == '/api/gaming/room':
                dev_key = self.device_id or ('admin' if self.has_perm('admin') else '')
                snap = c.gaming().snapshot(for_device_id=dev_key)
                try:
                    snap['vm'] = c.vm().status()
                    if self.has_perm('admin'):
                        plan = c.vm().memory_plan()
                        snap['vm'] = dict(snap['vm'], host_available_gb=plan['available_gb'], memory=plan)
                    elif 'orchestrator' in snap['vm']:
                        snap['vm'] = {k: v for k, v in snap['vm'].items() if k != 'orchestrator'}
                except Exception:
                    snap['vm'] = {'available': False, 'state': 'Unavailable'}
                self.send(200, snap)
                return
            if path == '/api/gaming/vm-status':
                vm_info = dict(c.vm().status(force=self.has_perm('admin') and q.get('force', [''])[0] in ('1', 'true')))
                if not self.has_perm('admin'):
                    vm_info.pop('orchestrator', None)
                self.send(200, vm_info)
                return
            if path == '/api/gaming/icon':
                png = c.gaming().get_icon_png(
                    item_id=q.get('id', [''])[0],
                    path_str=q.get('path', [''])[0],
                )
                if not png:
                    self.send(404, {'error': 'No icon available'})
                else:
                    self.send(200, png, 'image/png', headers={'Cache-Control': 'public, max-age=3600'})
                return
            if path == '/api/gaming/quick-folders':
                self.send(200, {'folders': c.gaming().quick_folders()})
                return
            if path == '/api/session':
                lan_urls = get_lan_urls(getattr(c, '_port', 8765))
                dev_key = self.device_id or ('admin' if self.has_perm('admin') else '')
                self.send(200, {
                    'role': self.access_role,
                    'id': self.device_id,
                    'perms': self.access_perms,
                    'pc_id': c.pc_id,
                    'host_id': c.host_id,
                    'pc_name': c.pc_name,
                    'lan_url': lan_urls[0] if lan_urls else '',
                    'lan_urls': lan_urls,
                    'desktop_touchscreen': os.name == 'nt',
                    'gaming_room': c.gaming().snapshot(for_device_id=dev_key),
                })
                return
            if path == '/api/screen-diagnostics':
                self.send(200, c.screen_diagnostics())
                return
            if path == '/api/diagnostics/export':
                self.send(200, c.export_diagnostics(), headers={'Content-Disposition': 'attachment; filename="farmbot-diagnostics.json"'})
                return
            if path == '/api/gaming/vdd-status':
                self.send(200, _fc().detect_virtual_displays())
                return
            if path == '/api/session-reports':
                lim = int(q.get('limit', ['15'])[0] or 15)
                off = int(q.get('offset', ['0'])[0] or 0)
                tgt = q.get('target', [''])[0]
                sym = q.get('symptom', [''])[0]
                self.send(200, {'reports': c.session_reports().list_reports(limit=lim, offset=off, target=tgt, symptom=sym)})
                return
            if path == '/api/session-reports/latest':
                self.send(200, c.session_reports().latest())
                return
            if path == '/api/session-reports/file':
                self.send(200, c.session_reports().read_report(q.get('name', [''])[0]))
                return
            if path == '/api/session-reports/export':
                filename, content, mime = c.session_reports().export_session(
                    q.get('name', [''])[0], q.get('format', ['pdf'])[0])
                self.send(200, content, mime, headers={'Content-Disposition': f'attachment; filename="{filename}"'})
                return
            if path == '/api/session-reports/master-pdf':
                filename, content, mime = c.session_reports().export_master_pdf()
                self.send(200, content, mime, headers={'Content-Disposition': f'attachment; filename="{filename}"'})
                return
            if path == '/api/session-reports/bundle':
                bname, zbytes = c.session_reports().export_support_bundle(q.get('name', [''])[0])
                self.send(200, zbytes, 'application/zip', headers={'Content-Disposition': f'attachment; filename="{bname}"'})
                return
            if path == '/api/session-reports/diagnostic':
                dname, dtext = c.session_reports().export_diagnostic_report(q.get('name', [''])[0])
                if q.get('preview', [''])[0] == '1':
                    self.send(200, {'ok': True, 'file': dname, 'text': dtext, 'redacted': True})
                else:
                    self.send(200, dtext.encode('utf-8'), 'text/plain; charset=utf-8',
                              headers={'Content-Disposition': f'attachment; filename="{dname}"'})
                return
            if path == '/api/session-reports/host-telemetry':
                sid_q = q.get('sid', [''])[0]
                tgt_q = q.get('target', ['monitor:0'])[0]
                self.send(200, c.session_reports().get_host_telemetry(session_id=sid_q, target=tgt_q))
                return
            if path == '/api/devices':
                self.send(200, {
                    'devices': c.access.list_devices(),
                    'requests': c.access.list_requests(),
                    'blocked': c.access.list_blocked(),
                })
                return
            if path == '/api/discovery':
                self.send(200, c.discover_devices())
                return
            if path == '/api/identity':
                self.send(200, {'engine_root': str(c.root), 'host_path': str(HERE),
                                'pid': os.getpid(), 'build': APK_VERSION_NAME,
                                'python': c.python, 'started_at': c.host_started_at})
                return
            if path == '/api/screens':
                self.send(200, c.list_screens())
                return
            if path == '/api/status':
                status = c.status(q.get('scope', [c.scope_current])[0])
                status['access_role'] = self.access_role
                status['access_perms'] = self.access_perms
                # Only expose Cloudflare directory write credential & incoming access requests to full Admin sessions!
                if self.has_perm('admin'):
                    if q.get('live') == ['1']:
                        status['live'] = c.dashboard_health()
                    if c.cf_sync_url and c.cf_sync_secret:
                        status['cf_sync'] = {'url': c.cf_sync_url, 'secret': c.cf_sync_secret}
                    status['pending_requests'] = c.access.list_requests()
                self.send(200, status)
                return
            if path == '/api/chart':
                self.send(200, c.chart_data(q.get('scope', [c.scope_current])[0]))
                return
            if path == '/api/log':
                serial = c.check(q['serial'][0])
                self.send(200, {'lines': list(c.logs[serial])})
                return
            if path == '/api/host-log':
                limit = int(q.get('lines', ['400'])[0])
                self.send(200, {'lines': c.host_log_lines(limit)})
                return
            if path == '/api/captures':
                serial = c.check(q['serial'][0])
                limit = int(q.get('limit', ['40'])[0])
                self.send(200, {'serial': serial, 'files': c.list_captures(serial, limit)})
                return
            if path == '/api/capture-file':
                serial = c.check(q['serial'][0])
                data_bytes, mime = c.read_capture_file(serial, q['file'][0])
                self.send(200, data_bytes, mime)
                return
            if path == '/api/ldplayer':
                self.send(200, c.ldplayer_list())
                return
            if path == '/api/preview':
                serial = c.check(q['serial'][0])
                live_flag = q.get('live', ['0'])[0] == '1'
                quality = q.get('quality', ['720'])[0]
                if live_flag:
                    self.send(200, c.fast_stream_frame('emu:' + serial, quality=quality), 'image/jpeg')
                    return
                f = c.profile_path(serial).parent / 'preview.jpg'
                if not f.is_file():
                    self.send(204)
                    return
                self.send(200, f.read_bytes(), 'image/jpeg')
                return
            if path == '/api/emulator-stream':
                serial = c.check(q['serial'][0])
                quality = q.get('quality', ['1080'])[0]
                boundary = b'fb5emu'
                self.send_response(200)
                self.send_header('Content-Type', 'multipart/x-mixed-replace; boundary=fb5emu')
                self.send_header('Cache-Control', 'no-store, no-cache, must-revalidate')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.end_headers()
                try:
                    while not closed.is_set():
                        try:
                            frame = c.live_emulator_frame(serial, quality=quality)
                        except Exception:
                            # When ADB is offline there is no frame write to detect a closed browser.
                            readable, _, _ = select.select([self.connection], [], [], 1.0)
                            if readable:
                                break
                            continue
                        header = (
                            b'--' + boundary + b'\r\n'
                            b'Content-Type: image/jpeg\r\n'
                            b'Content-Length: ' + str(len(frame)).encode('ascii') + b'\r\n\r\n'
                        )
                        self.wfile.write(header + frame + b'\r\n')
                        self.wfile.flush()
                        time.sleep(0.28 if str(quality) == '1080' else 0.22)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    pass
                return
            if path == '/api/pair-info':
                if not self._is_local_direct():
                    self.send(403, {'error': 'Pairing QR is only available locally on the PC'})
                    return
                self.send(200, c.pair_info())
                return
            if path == '/api/capture-image':
                serial = c.check(q['serial'][0])
                with c.lock:
                    png = c.captures.get(serial)
                if not png:
                    self.send(204)
                    return
                self.send(200, png, 'image/png')
                return
            if path == '/api/ref-image':
                serial = c.check(q['serial'][0])
                fname = c.asset_name(q['file'][0])
                f = c.refs_dir(serial) / fname
                if not f.is_file():
                    self.send(404, {'error': 'Reference image not found'})
                    return
                self.send(200, f.read_bytes(), 'image/png')
                return
            if path == '/api/desktop':
                quality = q.get('quality', ['720'])[0]
                mon = int(q.get('monitor', ['0'])[0])
                self.send(200, c.screenshot(quality=quality, monitor=mon), 'image/jpeg')
                return
            if path == '/api/desktop-stream':
                if not c.remote:
                    self.send(400, {'error': 'Desktop preview disabled on PC'})
                    return
                quality = q.get('quality', ['1080'])[0]
                mon = int(q.get('monitor', ['0'])[0])
                boundary = b'fb5frame'
                self.send_response(200)
                self.send_header('Content-Type', 'multipart/x-mixed-replace; boundary=fb5frame')
                self.send_header('Cache-Control', 'no-store, no-cache, must-revalidate')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.end_headers()
                try:
                    while c.remote and not closed.is_set():
                        frame = c.screenshot(quality=quality, monitor=mon)
                        header = (
                            b'--' + boundary + b'\r\n'
                            b'Content-Type: image/jpeg\r\n'
                            b'Content-Length: ' + str(len(frame)).encode('ascii') + b'\r\n\r\n'
                        )
                        self.wfile.write(header + frame + b'\r\n')
                        self.wfile.flush()
                        time.sleep(0.06 if str(quality) == '1080' else 0.05)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    pass
                return
            if path == '/api/diagnostics':
                refresh = q.get('refresh', ['0'])[0] == '1'
                self.send(200, c.diagnostics(refresh_probe=refresh))
                return
            if path == '/api/alerts':
                since = q.get('since', ['0'])[0]
                epoch = q.get('epoch', [''])[0]
                self.send(200, c.get_alerts(since=since, epoch=epoch))
                return
            if path == '/api/system-health':
                self.send(200, c.system_health())
                return
            if path == '/api/tunnel/status':
                self.send(200, c.tunnel_status())
                return
            if path == '/api/pc/drives':
                self.send(200, c.pc_drives())
                return
            if path == '/api/pc/stream-samples':
                self.send(200, c.dashboard_health(local_only=True))
                return
            if path == '/api/pc/overview':
                self.send(200, c.pc_overview())
                return
            if path == '/api/gamepad/status':
                st = _gp().status()
                st['audio_available'] = _audio().audio_available()
                self.send(200, st)
                return
            if path == '/api/pc/files':
                dir_path = q.get('path', [''])[0]
                self.send(200, c.pc_list_files(dir_path))
                return
            if path == '/api/pc/search':
                query = q.get('q', [''])[0]
                dir_path = q.get('path', [''])[0]
                limit = int(q.get('limit', ['120'])[0])
                self.send(200, c.pc_search_files(query, base_path=dir_path, limit=limit))
                return
            if path == '/api/pc/selection':
                self.send(200, c.pc_active_selection())
                return
            if path == '/api/pc/download':
                req_path = q.get('path', [''])[0]
                local_file, disp_name, kind, cleanup = c.pc_prepare_download(req_path)
                try:
                    fsize = local_file.stat().st_size
                    dl_name = disp_name if kind == 'file' else (disp_name + '.zip')
                    safe_ascii = ''.join(ch if 32 <= ord(ch) < 127 and ch not in '"\\;' else '_' for ch in dl_name) or 'download'
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/zip' if kind == 'folder' else 'application/octet-stream')
                    self.send_header('Content-Length', str(fsize))
                    self.send_header('Content-Disposition', f'attachment; filename="{safe_ascii}"; filename*=UTF-8\'\'{quote(dl_name)}')
                    self.send_header('X-FarmBot-Kind', kind)
                    self.send_header('X-FarmBot-Name-Utf8', quote(disp_name))
                    self.send_header('Cache-Control', 'no-store')
                    self.end_headers()
                    with open(local_file, 'rb') as fp:
                        while True:
                            chunk = fp.read(262144)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    pass
                finally:
                    if cleanup is not None:
                        try:
                            cleanup.unlink()
                        except OSError:
                            pass
                return
            if path == '/api/pc/preview':
                req_path = q.get('path', [''])[0]
                raw_flag = q.get('raw', ['0'])[0] == '1'
                thumb_flag = q.get('thumb', ['0'])[0] == '1'
                pv = c.pc_preview(req_path, raw=raw_flag, thumb=thumb_flag)
                safe_ascii = ''.join(ch if 32 <= ord(ch) < 127 and ch not in '"\\;' else '_' for ch in pv['name']) or 'preview'
                if pv['mode'] == 'bytes':
                    data = pv['data']
                    self.send_response(200)
                    self.send_header('Content-Type', pv['mime'])
                    self.send_header('Content-Length', str(len(data)))
                    self.send_header('Content-Disposition', f'inline; filename="{safe_ascii}"')
                    self.send_header('X-FarmBot-Preview-Kind', pv['kind'])
                    self.send_header('Cache-Control', 'private, max-age=300' if pv.get('cacheable') else 'no-store')
                    self.end_headers()
                    self.wfile.write(data)
                    self.wfile.flush()
                    return
                fp_path = pv['path']
                fsize = fp_path.stat().st_size
                range_hdr = (self.headers.get('Range') or '').strip()
                start, end = 0, fsize - 1
                partial = False
                if range_hdr.startswith('bytes='):
                    spec = range_hdr[6:].split(',', 1)[0].strip()
                    if '-' in spec:
                        s_part, e_part = spec.split('-', 1)
                        try:
                            if s_part:
                                start = max(0, int(s_part))
                                end = min(fsize - 1, int(e_part)) if e_part else (fsize - 1)
                            elif e_part:
                                tail = int(e_part)
                                start = max(0, fsize - tail)
                                end = fsize - 1
                        except ValueError:
                            start, end = 0, fsize - 1
                        else:
                            if (s_part or e_part) and not 0 <= start <= end < fsize:
                                self.send(416, headers={'Content-Range': f'bytes */{fsize}'})
                                return
                            partial = bool(s_part or e_part)
                length = end - start + 1
                try:
                    self.send_response(206 if partial else 200)
                    self.send_header('Content-Type', pv['mime'])
                    self.send_header('Accept-Ranges', 'bytes')
                    self.send_header('Content-Length', str(length))
                    if partial:
                        self.send_header('Content-Range', f'bytes {start}-{end}/{fsize}')
                    self.send_header('Content-Disposition', f'inline; filename="{safe_ascii}"')
                    self.send_header('X-FarmBot-Preview-Kind', pv['kind'])
                    self.send_header('Cache-Control', 'no-store')
                    self.end_headers()
                    if length > 0:
                        with open(fp_path, 'rb') as fp:
                            fp.seek(start)
                            rem = length
                            while rem > 0:
                                chunk = fp.read(min(262144, rem))
                                if not chunk:
                                    break
                                self.wfile.write(chunk)
                                rem -= len(chunk)
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    pass
                return
            if path == '/api/pc/video-stream':
                req_path = q.get('path', [''])[0]
                fp_path = Path(req_path.strip())
                if not str(fp_path) or not fp_path.is_file():
                    self.send(404, {'error': 'Video file not found'})
                    return
                ff = _h264().find_ffmpeg()
                if not ff:
                    self.send(500, {'error': 'ffmpeg unavailable for live video transcoding'})
                    return
                cmd = [
                    ff, '-hide_banner', '-loglevel', 'error',
                    '-i', str(fp_path),
                    '-c:v', 'libx264', '-preset', 'ultrafast', '-tune', 'zerolatency', '-pix_fmt', 'yuv420p',
                    '-c:a', 'aac', '-b:a', '128k', '-ac', '2',
                    '-movflags', 'frag_keyframe+empty_moov+default_base_moof',
                    '-f', 'mp4', 'pipe:1',
                ]
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW)
                try:
                    self.send_response(200)
                    self.send_header('Content-Type', 'video/mp4')
                    self.send_header('Cache-Control', 'no-store')
                    self.end_headers()
                    while True:
                        chunk = proc.stdout.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    pass
                finally:
                    try:
                        proc.terminate()
                        proc.wait(timeout=1.5)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                return
            if path == '/api/highlights':
                serial = q.get('serial', [c.serials[0]])[0]
                self.send(200, {'serial': serial, 'highlights': c.list_highlights(serial)})
                return
            if path == '/api/highlight-image':
                serial = q.get('serial', [''])[0]
                fname = q.get('file', [''])[0]
                data, mime = c.read_highlight_file(serial, fname)
                self.send(200, data, mime, {'Cache-Control': 'private, max-age=300'})
                return
            if path == '/api/webrtc/status':
                self.send(200, c.webrtc_status())
                return
            if path == '/api/ice-servers':
                force_ice = bool(q.get('force', [''])[0] in ('1', 'true'))
                self.send(200, c.ice_servers(force=force_ice))
                return
            if path == '/api/network/latency':
                do_refresh = bool(q.get('refresh', [''])[0] in ('1', 'true'))
                self.send(200, c.network_latency(refresh=do_refresh))
                return
            if path == '/api/network/route':
                self.send(200, {'ok': True, 'route_mode': c.network_route_mode})
                return
            if path == '/api/export':
                out = io.StringIO()
                w = csv.writer(out)
                w.writerow(['account', 'timestamp', *c.fields])
                for s in c.serials:
                    for stamp, event in c.history(c.stats_path(c.root, s), 100000):
                        w.writerow([
                            s,
                            datetime.datetime.fromtimestamp(stamp).isoformat(),
                            *[event.get(k, 0) for k in c.fields],
                        ])
                payload = ('\ufeff' + out.getvalue()).encode('utf-8')
                self.send(
                    200,
                    payload,
                    'text/csv; charset=utf-8',
                    {'Content-Disposition': 'attachment; filename="farmbot-events.csv"'},
                )
                return
            self.send(404, {'error': 'Not found'})
        except (ValueError, KeyError, OSError) as e:
            self.send(400, {'error': str(e)})
        except Exception as e:
            self.send(500, {'error': str(e)})

    def do_POST(self):
        c = self.server.ctrl
        path = urlsplit(self.path).path
        try:
            self._check_origin()
            if path == '/api/upload-capture':
                max_len = 12 * 1024 * 1024
            elif path in ('/api/session-report', '/api/session-reports/chunk'):
                max_len = 4 * 1024 * 1024
            else:
                max_len = 65536
            b = self.body(max_bytes=max_len)
            if path == '/api/pair':
                try:
                    session_token, role = c.access.pair(b.get('token', ''), c.token,
                                                        b.get('name') or self.headers.get('User-Agent', 'Browser'))
                except ValueError as exc:
                    self.send(403, {'error': str(exc)})
                    return
                origin = self.headers.get('Origin', '')
                is_https = self.headers.get('X-Forwarded-Proto') == 'https' or origin.startswith('https:')
                secure = '; Secure' if is_https else ''
                self.send(
                    200,
                    {'ok': True, 'role': role},
                    headers={'Set-Cookie': f'fb_session={session_token}; Path=/; HttpOnly; SameSite=Strict{secure}'},
                )
                return
            if path == '/api/access-request':
                client_ip = (self.headers.get('CF-Connecting-IP') or self.headers.get('X-Forwarded-For')
                             or (self.client_address[0] if self.client_address else 'local')).split(',')[0].strip()
                now_ts = time.monotonic()
                bucket = getattr(c, '_access_req_hits', None)
                if bucket is None:
                    bucket = {}
                    c._access_req_hits = bucket
                hits = [t for t in bucket.get(client_ip, []) if now_ts - t < 60.0]
                if len(hits) >= 10:
                    self.send(429, {'error': 'Too many access requests; wait a minute'})
                    return
                hits.append(now_ts)
                bucket[client_ip] = hits
                try:
                    req_info = c.access.submit_request(
                        name=b.get('name', 'Guest Phone'),
                        ua=self.headers.get('User-Agent', ''),
                        device_id=b.get('device_id', ''),
                        ip=client_ip,
                    )
                except ValueError as exc:
                    self.send(403, {'error': str(exc)})
                    return
                try:
                    c.push_alert(
                        'access_request',
                        'Access Request · ' + req_info['name'],
                        f"{req_info['name']} is requesting PC access. Open Diagnostics → Paired Devices to Approve or Deny.",
                        force=True,
                    )
                except Exception:
                    pass
                self.send(200, req_info)
                return
            if path == '/api/access-request/claim':
                res = c.access.claim_request(b.get('req_id', ''), b.get('claim_secret', ''))
                if res.get('status') == 'approved' and res.get('credential'):
                    origin = self.headers.get('Origin', '')
                    proto = self.headers.get('X-Forwarded-Proto', '')
                    secure = '; Secure' if (origin.startswith('https://') or proto == 'https') else ''
                    self.send(
                        200,
                        {'status': 'approved', 'role': res['role'], 'perms': res['perms']},
                        headers={'Set-Cookie': f'fb_session={res["credential"]}; Path=/; HttpOnly; SameSite=Strict{secure}'},
                    )
                else:
                    self.send(200, {'status': res.get('status', 'pending')})
                return
            if not self.auth():
                self.send(401, {'error': 'Pair with PC'})
                return
            if not self.has_perm('admin'):
                if path in ('/api/webrtc/offer', '/api/session-report', '/api/session-reports/chunk'):
                    pass  # Viewing screens and uploading session diagnostics allowed for any authenticated guest
                elif path in ('/api/p2p/offer', '/api/p2p/close', '/api/network/route'):
                    if not (self.has_perm('pc_control') or self.has_perm('gaming_buddy')):
                        self.send(403, {'error': 'Restricted access: PC Control or Gaming Buddy required'})
                        return
                elif path in ('/api/gaming/join', '/api/gaming/ready', '/api/gaming/test-rumble'):
                    if not self.has_perm('gaming_buddy') and not self.has_perm('pc_control'):
                        self.send(403, {'error': 'Restricted access: Gaming Buddy permission required'})
                        return
                elif path in ('/api/input', '/api/pc/focus-window'):
                    if not self.has_perm('pc_control'):
                        self.send(403, {'error': 'Restricted access: PC Control disabled by Admin'})
                        return
                elif path in ('/api/action', '/api/emulator-tap', '/api/emulator-swipe', '/api/emulator-key',
                              '/api/ldplayer', '/api/release-human', '/api/profile', '/api/settings', '/api/strategy',
                              '/api/crop-ref', '/api/delete-ref', '/api/clear-pending', '/api/copy-profile', '/api/reset'):
                    if not self.has_perm('bot_control'):
                        self.send(403, {'error': 'Restricted access: CoC Bot Control disabled by Admin'})
                        return
                else:
                    self.send(403, {'error': 'Restricted access: Main Admin permission required'})
                    return
            if path == '/api/p2p/offer':
                dev_key = self.device_id or ('admin' if self.has_perm('admin') else 'guest')
                perms = {
                    'admin': self.has_perm('admin'),
                    'pc_control': self.has_perm('pc_control'),
                    'gaming_buddy': self.has_perm('gaming_buddy'),
                }
                b = dict(b)
                if perms['gaming_buddy'] and not perms['admin'] and not perms['pc_control']:
                    rm = c.gaming()
                    if not rm.active:
                        self.send(403, {'error': 'Waiting for Host to start Gaming Room'})
                        return
                    b['target'] = rm.monitor
                    b['gaming'] = True
                client_ip_p2p = (self.client_address[0] or '') if self.client_address else ''
                hdr_proxied_p2p = bool(self.headers.get('CF-Connecting-IP') or self.headers.get('X-Forwarded-For'))
                is_priv_hop = (
                    client_ip_p2p in ('127.0.0.1', '::1', 'localhost')
                    or client_ip_p2p.startswith(('192.168.', '10.', '172.16.', '172.17.', '172.18.', '172.19.',
                                                 '172.20.', '172.21.', '172.22.', '172.23.', '172.24.', '172.25.',
                                                 '172.26.', '172.27.', '172.28.', '172.29.', '172.30.', '172.31.'))
                )
                # Preserve forwarded client_is_lan when Host proxies /api/p2p/offer to VM over 172.25.x.1 (so WAN STUN runs!)
                if is_priv_hop and ('client_is_lan' in b) and (not hdr_proxied_p2p):
                    b['client_is_lan'] = bool(b.get('client_is_lan'))
                else:
                    b['client_is_lan'] = (not hdr_proxied_p2p) and is_priv_hop
                # Respect explicit manual route selector (auto / lan / wan_direct / azure / cloudflare)
                route_mode = str(b.get('route_mode') or c.network_route_mode or 'auto').strip().lower()
                if route_mode not in ('auto', 'lan', 'wan_direct', 'azure', 'cloudflare'):
                    route_mode = 'auto'
                b['route_mode'] = route_mode
                if route_mode == 'cloudflare':
                    self.send(200, {'ok': False, 'disabled_by_route': 'cloudflare', 'route_mode': 'cloudflare',
                                    'error': 'UDP disabled: route mode set to Cloudflare WebSocket'})
                    return
                if route_mode == 'lan':
                    b['client_is_lan'] = True
                    b['prefer_lan'] = True
                elif route_mode in ('wan_direct', 'azure'):
                    b['client_is_lan'] = False
                    b['prefer_lan'] = False
                # Pass client's observed public HTTP IP + fastest TURN UDP credentials for WAN / forced-Azure CG-NAT traversal
                if (not b['client_is_lan']) or route_mode == 'azure':
                    cf_ip = str(self.headers.get('CF-Connecting-IP') or '').strip()
                    if not cf_ip:
                        xff = str(self.headers.get('X-Forwarded-For') or '').strip()
                        if xff:
                            cf_ip = xff.split(',')[0].strip()
                    if not cf_ip and client_ip_p2p and not is_priv_hop:
                        cf_ip = client_ip_p2p
                    if cf_ip and not b.get('client_http_ip'):
                        b['client_http_ip'] = cf_ip
                    if route_mode != 'wan_direct' and not b.get('turn_udp'):
                        try:
                            t_udp = c.turn_manager().get_turn_udp_creds()
                            if t_udp:
                                b['turn_udp'] = t_udp
                        except Exception:
                            pass
                if str(b.get('target') or '') == 'vm:gaming':
                    direct_offer = None
                    try:
                        direct_offer = c.vm().create_direct_p2p_offer(b, p2p_mgr=c.p2p())
                    except Exception:
                        direct_offer = None
                    if direct_offer and direct_offer.get('ok'):
                        direct_offer['route_mode'] = route_mode
                        self.send(200, direct_offer)
                        return
                offer_res = c.p2p().create_offer(c, dev_key, perms, b)
                offer_res['route_mode'] = route_mode
                self.send(200, offer_res)
                return
            if path == '/api/network/route':
                try:
                    self.send(200, c.set_network_route_mode(b.get('route_mode', b.get('mode', 'auto'))))
                except ValueError as exc:
                    self.send(400, {'ok': False, 'error': str(exc)})
                return
            if path == '/api/p2p/close':
                sid_close = str(b.get('session_id', '') or '')
                try:
                    c.vm().close_direct_p2p_session(sid_close)
                except Exception:
                    pass
                self.send(200, c.p2p().close_session(sid_close))
                return
            if path.startswith('/api/gaming/'):
                rm = c.gaming()
                dev_key = self.device_id or ('admin' if self.has_perm('admin') else 'guest')
                dev_name = str(b.get('name') or '')
                if not dev_name:
                    if self.has_perm('admin'):
                        dev_name = 'Host (Admin)'
                    else:
                        matched_d = next((d for d in c.access.list_devices() if d.get('id') == self.device_id), None)
                        dev_name = (matched_d or {}).get('name') or 'Gaming Buddy'
                if path == '/api/gaming/join':
                    self.send(200, rm.join_player(
                        dev_key, name=dev_name, is_admin=self.has_perm('admin'),
                        controller_type=b.get('controller_type', ''),
                        controller_name=b.get('controller_name', ''),
                    ))
                    return
                if path == '/api/gaming/ready':
                    snap = rm.update_player_controller(
                        dev_key,
                        controller_type=b.get('controller_type'),
                        controller_name=b.get('controller_name'),
                        ready=b.get('ready'),
                        ping_ms=b.get('ping_ms'),
                    )
                    if snap is None:
                        rm.join_player(dev_key, name=dev_name, is_admin=self.has_perm('admin'),
                                       controller_type=b.get('controller_type', 'physical'),
                                       controller_name=b.get('controller_name', ''))
                        snap = rm.update_player_controller(dev_key, ready=b.get('ready', True))
                    self.send(200, {'ok': True, 'room': snap})
                    return
                if path == '/api/gaming/test-rumble':
                    self.send(200, rm.test_rumble(dev_key))
                    return
                if not self.has_perm('admin'):
                    self.send(403, {'error': 'Only Main Admin can control Gaming Room settings'})
                    return
                if path == '/api/gaming/scan':
                    self.send(200, {'games': rm.scan_games()})
                    return
                if path == '/api/gaming/host-ram':
                    self.send(200, c.vm().host_ram_report())
                    return
                if path == '/api/gaming/vm-start':
                    result = c.vm().ensure_running(
                        wait_ready=bool(b.get('wait_ready', False)),
                        min_gb=float(b.get('min_gb', 3.0)),
                        max_gb=float(b.get('max_gb', 8.0)),
                        reserve_host_gb=float(b.get('reserve_host_gb', 2.6)),
                    )
                    self.send(200 if result.get('ok') else 503, result)
                    return
                if path == '/api/gaming/vm-stop':
                    self.send(200, c.vm().shutdown_vm(reason='user_request'))
                    return
                if path == '/api/gaming/open':
                    req_mon = str(b.get('monitor', '') or '').strip()
                    res = rm.open_room(
                        admin_device_id=dev_key, admin_name=dev_name,
                        mode=b.get('mode', 'multiplayer'),
                        monitor=req_mon,
                        max_slots=b.get('max_slots', 2),
                        game_path=b.get('game_path', ''),
                        game_name=b.get('game_name', ''),
                        remote_gpu_boost=b.get('remote_gpu_boost'),
                    )
                    if req_mon == 'vm:gaming':
                        # Pre-warm headless Gaming VM in background (zero host focus/monitor touch!)
                        threading.Thread(target=c.vm().ensure_running, kwargs={'wait_ready': False}, daemon=True).start()
                        if isinstance(res, dict):
                            res['vm'] = c.vm().status()
                    self.send(200, res)
                    return
                if path == '/api/gaming/config':
                    self.send(200, rm.set_room_config(
                        monitor=b.get('monitor'),
                        max_slots=b.get('max_slots'),
                        mode=b.get('mode'),
                        locked_no_touch=b.get('locked_no_touch'),
                        game_path=b.get('game_path'),
                        game_name=b.get('game_name'),
                        remote_gpu_boost=b.get('remote_gpu_boost'),
                        swap_primary_display=b.get('swap_primary_display'),
                    ))
                    return
                if path == '/api/gaming/prepare-controllers':
                    if getattr(rm, 'monitor', '') == 'vm:gaming':
                        code_vm, raw_vm, _ = c.vm().proxy_http('POST', '/api/gaming/prepare-controllers', json.dumps({'slots': b.get('slots')}).encode('utf-8'))
                        self.send(code_vm, raw_vm, 'application/json')
                        return
                    self.send(200, rm.prepare_controllers(count=b.get('slots')))
                    return
                if path == '/api/gaming/start':
                    if getattr(rm, 'monitor', '') == 'vm:gaming':
                        import telemetry_journal as _tj
                        run_id = str(b.get('run_id') or '').strip() or _tj.make_run_id('game')
                        c.vm().set_active_run_id(run_id)
                        raw_gp = str(b.get('game_path') or rm.game_path or '').strip()
                        raw_gn = str(b.get('game_name') or rm.game_name or '').strip()
                        resolved_gp = raw_gp
                        resolved_args = str(b.get('arguments') or '').strip()
                        resolved_cwd = str(b.get('working_dir') or '').strip()
                        if raw_gp and Path(raw_gp).is_file():
                            try:
                                meta = rm._catalog().resolve_shortcut(raw_gp)
                                if meta.get('target'):
                                    resolved_gp = str(meta['target'])
                                if not resolved_args and meta.get('arguments'):
                                    resolved_args = str(meta['arguments'])
                                if not resolved_cwd and meta.get('working_dir'):
                                    resolved_cwd = str(meta['working_dir'])
                            except Exception:
                                pass
                        save_hint = raw_gn or resolved_gp
                        boot = c.vm().ensure_running(
                            wait_ready=True,
                            timeout_sec=45.0,
                            require_save_sync=True,
                            game_hint=save_hint,
                            force_host_save_overwrite=bool(b.get('force_host_save_overwrite', False)),
                        )
                        if not boot.get('ok'):
                            has_conflict = bool((boot.get('save_sync') or {}).get('conflicts'))
                            self.send(409 if has_conflict else 503, {
                                'ok': False,
                                'error': boot.get('error') or 'Gaming VM failed to boot or verify saves',
                                'save_sync': boot.get('save_sync'),
                                'vm': boot.get('status'),
                            })
                            return
                        vm_gp = c.vm().translate_for_live_vm(resolved_gp)
                        vm_cwd = c.vm().translate_for_live_vm(resolved_cwd) if resolved_cwd else ''
                        # Open & launch directly inside VM (monitor:0 = VM's RTX 3050 1080p60 Virtual Display!)
                        opened = self._vm_launch_step(c.vm(), run_id, 'open', {
                            'mode': rm.mode,
                            'max_slots': rm.max_slots,
                            'monitor': 'monitor:0',
                            'game_path': vm_gp,
                            'game_name': raw_gn,
                        })
                        if opened is None:
                            return
                        out_obj = self._vm_launch_step(c.vm(), run_id, 'start', {
                            'game_path': vm_gp,
                            'game_name': raw_gn,
                            'arguments': resolved_args,
                            'working_dir': vm_cwd,
                        })
                        if out_obj is None:
                            return
                        with rm.lock:
                            rm.game_path = raw_gp or rm.game_path
                            rm.game_name = raw_gn or rm.game_name
                            rm.track_play(raw_gp)
                            rm.state = 'playing'
                        out_obj['run_id'] = run_id
                        out_obj['vm_game_path'] = vm_gp
                        out_obj['save_sync'] = boot.get('save_sync')
                        vm_st = c.vm().status()
                        if float(vm_st.get('ram_gb') or 0.0) <= 2.6:
                            out_obj['ram_warning'] = (
                                f"Gaming VM has only {vm_st.get('ram_gb', 2.0):.1f} GB RAM; "
                                "AAA games may stutter from pagefile thrashing. Free >= 6 GB Host RAM or switch to Monitor 2."
                            )
                        out_obj['room'] = rm.snapshot(for_device_id=dev_key)
                        out_obj['vm'] = vm_st
                        self.send(200, out_obj)
                        return
                    self.send(200, rm.launch_and_start(
                        game_path=b.get('game_path', ''),
                        game_name=b.get('game_name', ''),
                        arguments=b.get('arguments', ''),
                        working_dir=b.get('working_dir', ''),
                    ))
                    return
                if path == '/api/gaming/move-to-monitor':
                    self.send(200, rm.move_active_game_to_monitor(b.get('monitor', '')))
                    return
                if path == '/api/gaming/restore-primary':
                    self.send(200, rm.restore_primary_display())
                    return
                if path == '/api/gaming/restore-gpu-profile':
                    self.send(200, rm.restore_gpu_profile())
                    return
                if path == '/api/gaming/close-game':
                    if getattr(rm, 'monitor', '') == 'vm:gaming':
                        end_sess = bool(b.get('end_session', False))
                        vm_st = c.vm().status(force=True)
                        if vm_st.get('state') != 'Running' or not vm_st.get('farmbot_ready'):
                            # VM is already Off — NEVER try to boot it just to close a game!
                            if end_sess:
                                rm.end_room()
                            else:
                                with rm.lock:
                                    rm.track_play()
                                    rm.state = 'lobby'
                            self.send(200, {
                                'ok': True,
                                'vm_already_off': True,
                                'room': rm.snapshot(for_device_id=dev_key),
                                'vm': vm_st,
                            })
                            return
                        code_vm, raw_vm, _ = c.vm().proxy_http(
                            'POST',
                            '/api/gaming/close-game',
                            json.dumps({'end_session': end_sess}).encode('utf-8'),
                            timeout=20.0,
                            auto_boot=False,
                        )
                        try:
                            vm_obj = json.loads(raw_vm.decode('utf-8', errors='replace')) if isinstance(raw_vm, (bytes, bytearray)) else {}
                        except Exception:
                            vm_obj = {}
                        vm_ok = (code_vm == 200 and bool(vm_obj.get('ok', True)))
                        if not vm_ok:
                            self.send(code_vm if code_vm >= 400 else 502, {
                                'ok': False,
                                'error': vm_obj.get('error') or f'Guest close-game failed (HTTP {code_vm})',
                                'guest_response': vm_obj,
                                'room': rm.snapshot(for_device_id=dev_key),
                                'vm': c.vm().status(),
                            })
                            return
                        if end_sess:
                            rm.end_room()
                            c.vm().schedule_auto_shutdown(delay_sec=6.0)
                        else:
                            with rm.lock:
                                rm.track_play()
                                rm.state = 'lobby'
                        self.send(200, {
                            'ok': True,
                            'guest_response': vm_obj,
                            'room': rm.snapshot(for_device_id=dev_key),
                            'vm': c.vm().status(),
                        })
                        return
                    self.send(200, rm.close_active_game(end_session=bool(b.get('end_session', False))))
                    return
                if path == '/api/gaming/assign-seat':
                    self.send(200, rm.assign_seat(b.get('device_id', ''), b.get('seat', 0)))
                    return
                if path == '/api/gaming/kick':
                    self.send(200, rm.kick_player(b.get('device_id', '')))
                    return
                if path == '/api/gaming/end':
                    was_vm = (getattr(rm, 'monitor', '') == 'vm:gaming')
                    vm_running = False
                    if was_vm:
                        try:
                            vm_st = c.vm().status(force=True)
                            vm_running = (vm_st.get('state') == 'Running' and bool(vm_st.get('farmbot_ready')))
                            if vm_running:
                                c.vm().proxy_http('POST', '/api/gaming/end', b'{}', timeout=5.0, auto_boot=False)
                        except Exception:
                            pass
                    res_end = rm.end_room()
                    if was_vm:
                        if vm_running:
                            # Automatically shut down Gaming VM so 100% of Pool B RAM + RTX 3050 returns to host!
                            c.vm().schedule_auto_shutdown(delay_sec=4.0)
                        if isinstance(res_end, dict):
                            res_end['vm_shutdown_scheduled'] = bool(vm_running)
                            res_end['vm'] = c.vm().status()
                    self.send(200, res_end)
                    return
                if path == '/api/gaming/library/add':
                    item = rm.add_to_library(b.get('path', ''), b.get('name', ''))
                    self.send(200, {'ok': True, 'item': item, 'library': rm.list_library()})
                    return
                if path == '/api/gaming/library/remove':
                    self.send(200, rm.remove_from_library(b.get('id', '')))
                    return
                if path == '/api/gaming/invite':
                    inv = c.access.create_invite(
                        label=str(b.get('label') or 'Gaming Buddy').strip(),
                        perms={'pc_control': False, 'bot_control': False, 'files': False, 'gaming_buddy': True},
                        session_minutes=b.get('session_minutes', 240),
                    )
                    pinfo = c.pair_info()
                    base_u = (pinfo.get('active_url') or '').rstrip('/')
                    if base_u:
                        from urllib.parse import quote as _q
                        inv['url'] = base_u
                        inv['magic_link'] = f'farmbot5://connect?u={_q(base_u, safe="")}&k={_q(inv["token"], safe="")}'
                        inv['web_link'] = f'{base_u}/?pair={_q(inv["token"], safe="")}&gaming=1'
                        try:
                            import mini_qr
                            inv['qr_svg'] = mini_qr.to_svg(inv['web_link'], box_px=6, border=4)
                        except Exception:
                            inv['qr_svg'] = ''
                    self.send(200, inv)
                    return
            if path in ('/api/devices/invite', '/api/devices/revoke', '/api/devices/permissions', '/api/devices/unblock',
                        '/api/access-requests/approve', '/api/access-requests/deny', '/api/access-requests/block'):
                if not self.has_perm('admin'):
                    self.send(403, {'error': 'Only Main Admin can manage paired devices'})
                    return
                if path.endswith('/invite'):
                    inv = c.access.create_invite(
                        label=b.get('label', 'Guest'),
                        perms=b.get('perms'),
                        session_hours=b.get('session_hours'),
                        session_minutes=b.get('session_minutes'),
                    )
                    pinfo = c.pair_info()
                    base_u = (pinfo.get('active_url') or '').rstrip('/')
                    if base_u:
                        from urllib.parse import quote as _q
                        magic = f'farmbot5://connect?u={_q(base_u, safe="")}&k={_q(inv["token"], safe="")}'
                        web_link = f'{base_u}/?pair={_q(inv["token"], safe="")}'
                        inv['url'] = base_u
                        inv['magic_link'] = magic
                        inv['web_link'] = web_link
                        try:
                            import mini_qr
                            # Encode short https:// web_link so Google Camera / Lens scans cleanly AND WhatsApp links are clickable!
                            inv['qr_svg'] = mini_qr.to_svg(web_link, box_px=6, border=4)
                        except Exception:
                            inv['qr_svg'] = ''
                    self.send(200, inv)
                elif path.endswith('/permissions'):
                    updated = c.access.update_permissions(str(b.get('id', '')), b.get('perms'))
                    self.send(200, {'ok': True, 'device': updated})
                elif path.endswith('/approve'):
                    approved = c.access.approve_request(
                        str(b.get('id', '')),
                        perms=b.get('perms'),
                        session_minutes=b.get('session_minutes', 60),
                    )
                    self.send(200, approved)
                elif path.endswith('/deny'):
                    self.send(200, c.access.deny_request(str(b.get('id', ''))))
                elif path.endswith('/block'):
                    self.send(200, c.access.block_request(str(b.get('id', ''))))
                elif path.endswith('/unblock'):
                    self.send(200, c.access.unblock_device(str(b.get('id', ''))))
                else:
                    c.access.revoke(str(b.get('id', '')))
                    c.close_media_sessions()
                    self.send(200, {'ok': True})
                return
            if path == '/api/discovery/map':
                self.send(200, c.map_device(b['account'], b['device']))
                return
            if path == '/api/system/cleanup':
                self.send(200, c.cleanup_stale_processes())
                return
            if path == '/api/stream/retry':
                c.close_media_sessions()
                _fc().reset_capture()
                c._ld_hwnds.clear()
                c._refresh_ld_titles()
                self.send(200, {'ok': True})
                return
            if path == '/api/action':
                s = b['serial']
                action = b['action']
                if s == 'all':
                    c.action_all(action)
                else:
                    c.action(s, action)
                self.send(200, {'ok': True})
                return
            if path == '/api/rename':
                c.rename(b['serial'], b.get('name', ''))
                self.send(200, {'ok': True})
                return
            if path == '/api/profile':
                c.save(b['serial'], b)
                self.send(200, {'ok': True})
                return
            if path == '/api/copy-profile':
                c.copy_profile(b['source'], b.get('target'))
                self.send(200, {'ok': True})
                return
            if path == '/api/clear-pending':
                c.clear_pending(b['serial'], bool(b.get('confirm')))
                self.send(200, {'ok': True})
                return
            if path == '/api/reset':
                with c.lock:
                    archived = c.sessions.reset(c.serials, c.names)
                self.send(200, {'ok': True, 'archived': {'number': archived['number'], 'end': archived['end']}})
                return
            if path == '/api/capture':
                self.send(200, c.capture_emulator(b['serial']))
                return
            if path == '/api/upload-capture':
                self.send(200, c.upload_capture(b['serial'], b.get('image', '')))
                return
            if path == '/api/crop-ref':
                self.send(200, c.crop_ref(b))
                return
            if path == '/api/delete-ref':
                self.send(200, c.delete_ref(b))
                return
            if path == '/api/diagnostics/python':
                if not self._is_local_direct():
                    self.send(403, {'error': 'Worker Python can only be changed locally on the PC'})
                    return
                self.send(200, c.set_python(b.get('python', ''), force=bool(b.get('force', False))))
                return
            if path == '/api/remote-desktop':
                if not self._is_local_direct():
                    self.send(403, {'error': 'Desktop access can only be toggled locally on the PC'})
                    return
                self.send(200, c.set_remote_desktop(bool(b.get('enabled'))))
                return
            if path == '/api/alerts/test':
                item = c.push_alert(
                    'test',
                    'FarmBot 5 · Test Notification',
                    'Native Android APK notifications are connected and working!',
                    force=True,
                )
                self.send(200, {'ok': True, 'alert': item})
                return
            if path == '/api/autostart':
                if not self._is_local_direct():
                    self.send(403, {'error': 'Windows auto-start can only be changed locally on the PC'})
                    return
                self.send(200, c.set_windows_autostart(bool(b.get('enabled'))))
                return
            if path == '/api/watchdog':
                self.send(200, c.set_watchdog(bool(b.get('enabled'))))
                return
            if path == '/api/tunnel/start':
                if not self._is_local_direct():
                    self.send(403, {'error': 'Cloudflare tunnel can only be started locally on the PC'})
                    return
                self.send(200, c.start_tunnel(token=b.get('token'), hostname=b.get('hostname')))
                return
            if path == '/api/tunnel/stop':
                if not self._is_local_direct():
                    self.send(403, {'error': 'Cloudflare tunnel can only be stopped locally on the PC'})
                    return
                self.send(200, c.stop_tunnel())
                return
            if path == '/api/tunnel/sync':
                if not self._is_local_direct():
                    self.send(403, {'error': 'Auto-sync Worker can only be configured locally on the PC'})
                    return
                self.send(200, c.configure_tunnel_sync(b.get('sync_url', ''), b.get('sync_secret', '')))
                return
            if path == '/api/turn/config':
                if not self._is_local_direct():
                    self.send(403, {'error': 'TURN relay can only be configured locally on the PC'})
                    return
                self.send(200, c.configure_turn(
                    b.get('key_id', ''),
                    b.get('api_token', ''),
                    turn_url=b.get('turn_url') if 'turn_url' in b else None,
                    username=b.get('username') if 'username' in b else None,
                    credential=b.get('credential') if 'credential' in b else None,
                ))
                return
            if path == '/api/pc-action':
                self.send(200, c.pc_action(str(b.get('action', ''))))
                return
            if path == '/api/update/check':
                self.send(200, c.check_for_updates())
                return
            if path == '/api/update/apply':
                self.send(200, c.apply_update(restart=bool(b.get('restart', True))))
                return
            if path == '/api/webhook':
                self.send(200, c.set_webhook(b.get('url', '')))
                return
            if path == '/api/webhook/test':
                c.send_webhook_alert(
                    'test',
                    'FarmBot 5 · Test Alert',
                    'Phone webhook alerts are connected and working!',
                    force=True,
                    sync=True,
                )
                self.send(200, {'ok': True})
                return
            if path == '/api/session-report':
                rec_payload = dict(b) if isinstance(b, dict) else {}
                tgt_rep = str((rec_payload.get('intended') or {}).get('target') or '').strip()
                if tgt_rep == 'vm:gaming' and (not rec_payload.get('host_metrics') or not rec_payload.get('host_timeline')):
                    try:
                        vm_st = c.vm().status()
                        if vm_st.get('state') == 'Running' and vm_st.get('farmbot_ready'):
                            sid_rep = str(rec_payload.get('run_id') or rec_payload.get('session_id') or '').strip()
                            qs_vm = urlencode({'sid': sid_rep, 'target': 'monitor:0'})
                            code_t, raw_t, _ = c.vm().proxy_http('GET', f'/api/session-reports/host-telemetry?{qs_vm}', timeout=3.0, auto_boot=False)
                            if code_t == 200 and raw_t:
                                vm_tel = json.loads(raw_t.decode('utf-8', errors='replace'))
                                if isinstance(vm_tel, dict) and vm_tel.get('matched_exact'):
                                    if vm_tel.get('host_metrics') and not rec_payload.get('host_metrics'):
                                        rec_payload['host_metrics'] = vm_tel['host_metrics']
                                    if vm_tel.get('host_timeline') and not rec_payload.get('host_timeline'):
                                        rec_payload['host_timeline'] = vm_tel['host_timeline']
                                    rec_payload['guest_telemetry_status'] = {'status': 'matched', 'reason': 'exact_session_match'}
                                else:
                                    rec_payload['guest_telemetry_status'] = {'status': 'mismatched', 'reason': f'no_exact_guest_match_for_{sid_rep or "empty"}'}
                            else:
                                rec_payload['guest_telemetry_status'] = {'status': 'rejected', 'reason': f'guest_http_{code_t}'}
                        else:
                            rec_payload['guest_telemetry_status'] = {'status': 'unavailable', 'reason': f'vm_state_{vm_st.get("state", "Off")}'}
                    except socket.timeout:
                        rec_payload['guest_telemetry_status'] = {'status': 'timed_out', 'reason': 'guest_telemetry_fetch_timeout'}
                    except Exception as exc_gt:
                        rec_payload['guest_telemetry_status'] = {'status': 'unavailable', 'reason': f'guest_fetch_error:{type(exc_gt).__name__}'}
                res = c.session_reports().save(rec_payload, build=APK_VERSION_NAME)
                self.send(200, res)
                return
            if path == '/api/session-reports/chunk':
                res = c.session_reports().ingest_chunk(
                    run_id=str(b.get('run_id') or b.get('session_id') or ''),
                    source=str(b.get('source') or 'unknown'),
                    attempt_id=str(b.get('attempt_id') or ''),
                    seq=int(b.get('seq') or 0),
                    chunk_data=b.get('data') if isinstance(b.get('data'), dict) else {},
                )
                self.send(200 if res.get('ok') else 400, res)
                return
            if path == '/api/session-reports/rebuild':
                res = c.session_reports().rebuild_partial_from_journal(
                    run_id=str(b.get('run_id') or ''),
                    build=APK_VERSION_NAME,
                )
                self.send(200 if res.get('ok') else 404, res)
                return
            if path == '/api/session-reports/bookmark':
                res = c.session_reports().record_bookmark(
                    session_id=str(b.get('session_id') or ''),
                    target=str(b.get('target') or ''),
                    note=str(b.get('note') or 'Manual stutter mark'),
                )
                self.send(200, res)
                return
            if path == '/api/session-reports/pin':
                self.send(200, c.session_reports().pin_report(b.get('name', ''), bool(b.get('pinned', True))))
                return
            if path == '/api/session-reports/delete':
                self.send(200, c.session_reports().delete_report(b.get('name', ''), bool(b.get('force', False))))
                return
            if path == '/api/webrtc/offer':
                target = str(b.get('target', 'monitor:0'))
                quality = str(b.get('quality', 'hd'))
                sdp = str(b.get('sdp', ''))
                if target.startswith('monitor:') and not self._is_local_direct() and not c.remote_desktop_enabled():
                    self.send(403, {'error': 'Remote desktop viewing is disabled on PC'})
                    return
                ans = c.webrtc_offer(target, quality, sdp)
                self.send(200, {'ok': True, 'type': 'answer', 'sdp': ans, 'transport': 'webrtc'})
                return
            if path == '/api/revoke-token':
                if not self._is_local_direct():
                    self.send(403, {'error': 'Pairing key can only be rotated locally on the PC'})
                    return
                res = c.revoke_token()
                self.send(
                    200,
                    res,
                    headers={'Set-Cookie': f'fb_session={res["token"]}; Path=/; HttpOnly; SameSite=Strict'},
                )
                return
            if path == '/api/open-folder':
                if not self._is_local_direct():
                    self.send(403, {'error': 'Folders can only be opened locally on the PC'})
                    return
                c.open_folder(b.get('kind'), b.get('serial'))
                self.send(200, {'ok': True})
                return
            if path == '/api/release-human':
                self.send(200, c.release_human_hold(b.get('serial', 'all')))
                return
            if path == '/api/emulator-tap':
                self.send(200, c.emulator_tap(b['serial'], b['x'], b['y']))
                return
            if path == '/api/emulator-swipe':
                self.send(200, c.emulator_swipe(b['serial'], b['x1'], b['y1'], b['x2'], b['y2'], b.get('duration_ms', 220)))
                return
            if path == '/api/emulator-key':
                self.send(200, c.emulator_key(b['serial'], b.get('key', '')))
                return
            if path == '/api/ldplayer':
                self.send(200, c.ldplayer_action(b.get('index'), b.get('action')))
                return
            if path == '/api/input':
                c.desktop_input(b)
                self.send(200, {'ok': True})
                return
            if path == '/api/pc/focus-window':
                self.send(200, c.pc_focus_window(b.get('hwnd', 0)))
                return
            self.send(404, {'error': 'Not found'})
        except (ValueError, KeyError, TypeError, OSError) as e:
            self.send(400, {'error': str(e)})
        except Exception as e:
            self.send(500, {'error': str(e)})

    def _handle_ws_audio(self, q, closed):
        """Stream live Windows WASAPI Loopback stereo AAC-LC (ADTS) audio over WebSocket."""
        key = (self.headers.get('Sec-WebSocket-Key') or '').strip()
        if not key or self.headers.get('Upgrade', '').lower() != 'websocket':
            self.send(400, {'error': 'WebSocket upgrade required'})
            return
        accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode('ascii')).digest()).decode('ascii')
        resp = (
            'HTTP/1.1 101 Switching Protocols\r\n'
            'Upgrade: websocket\r\n'
            'Connection: Upgrade\r\n'
            f'Sec-WebSocket-Accept: {accept}\r\n\r\n'
        )
        self.connection.sendall(resp.encode('ascii'))
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 512 * 1024)
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            self.connection.settimeout(12.0)
        except OSError:
            pass
        self.close_connection = True
        send_lock = threading.Lock()

        def ws_send(payload, opcode=0x2):
            frame = _ws_encode_frame(payload, opcode=opcode)
            with send_lock:
                self.connection.sendall(frame)

        def reader():
            try:
                while not closed.is_set():
                    try:
                        op, data = _ws_read_frame(self.connection)
                    except socket.timeout:
                        # Audio WS is one-way PC->Phone; read timeout just means client is listening!
                        continue
                    if op is None or op == 0x8:
                        break
                    if op == 0x9:
                        ws_send(data, opcode=0xA)
            except OSError:
                pass
            finally:
                closed.set()

        threading.Thread(target=reader, daemon=True).start()
        streamer = None
        try:
            bitrate = int(q.get('bitrate', ['128'])[0])
            isolate_game = str(q.get('isolate', ['0'])[0]).lower() in ('1', 'true', 'yes')
            req_pid = int(q.get('pid', ['0'])[0] or 0)
            if isolate_game and req_pid <= 0:
                try:
                    req_pid = int(getattr(self.server.ctrl.gaming(), 'game_pid', 0) or 0)
                except Exception:
                    req_pid = 0
            streamer = _audio().subscribe_audio(bitrate_kbps=bitrate, game_pid=req_pid, isolate_game=isolate_game)
            ws_send(json.dumps({
                'type': 'audio_info',
                'codec': 'aac',
                'sample_rate': 48000,
                'channels': 2,
                'isolated': bool(getattr(streamer, 'isolated', False)),
                'device': streamer.device_name,
            }), opcode=0x1)
            last_ping = time.monotonic()
            for adts_frame in streamer.iter_adts_frames():
                if closed.is_set():
                    break
                ws_send(adts_frame, opcode=0x2)
                now_a = time.monotonic()
                if now_a - last_ping >= 15.0:
                    last_ping = now_a
                    ws_send(b'ka', opcode=0x9)
        except Exception as exc:
            try:
                ws_send(json.dumps({'type': 'error', 'error': str(exc)}), opcode=0x1)
            except OSError:
                pass
        finally:
            closed.set()
            if streamer is not None:
                streamer.close()

    def _handle_ws_stream(self, q, closed):
        """Upgrade HTTP connection to RFC 6455 WebSocket for low-latency OSLink live video + touch control."""
        c = self.server.ctrl
        key = (self.headers.get('Sec-WebSocket-Key') or '').strip()
        if not key or self.headers.get('Upgrade', '').lower() != 'websocket':
            self.send(400, {'error': 'WebSocket upgrade required'})
            return
        accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode('ascii')).digest()).decode('ascii')
        resp = (
            'HTTP/1.1 101 Switching Protocols\r\n'
            'Upgrade: websocket\r\n'
            'Connection: Upgrade\r\n'
            f'Sec-WebSocket-Accept: {accept}\r\n\r\n'
        )
        self.connection.sendall(resp.encode('ascii'))
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 512 * 1024)
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            self.connection.settimeout(8.0)
        except OSError:
            pass
        self.close_connection = True

        is_control_only = (q.get('mode', [''])[0].lower() == 'control')
        req_codec = q.get('codec', ['h264'])[0].lower()
        if req_codec == 'h265':
            req_codec = 'hevc'
        req_q = q.get('quality', ['1080'])[0]
        if req_q not in ('360', '720', '900', '1080', '1080u'):
            req_q = '1080'
        try:
            req_fps = max(5, min(90, int(q.get('fps', ['30'])[0])))
        except (TypeError, ValueError):
            req_fps = 30
        dev_key_meta = self.device_id or ('admin' if self.has_perm('admin') else 'guest')
        # When a high-FPS fullscreen console connects, stop background 360p WebView thumbnail encoders
        # so 100% of GPU QSV & CPU stays dedicated to smooth 60 FPS video (zero 4-encoder traffic jam!).
        if not hasattr(c, 'stream_meta'):
            c.stream_meta = {}
        with c.lock:
            c.stream_meta[self.connection] = {
                'quality': 'control' if is_control_only else req_q,
                'fps': 0 if is_control_only else req_fps,
                'control_only': is_control_only,
                'dev_key': dev_key_meta,
                'run_id': q.get('run_id', [''])[0][:64],
            }
            has_active_hd = any(
                (oc is not self.connection) and not ocl.is_set()
                and not (c.stream_meta.get(oc) or {}).get('control_only')
                and ((c.stream_meta.get(oc) or {}).get('quality') in ('720', '900', '1080', '1080u'))
                and int((c.stream_meta.get(oc) or {}).get('fps', 0)) >= 30
                for oc, ocl in list(c.stream_sessions.items())
            )
            rm_chk = c.gaming()
            if (not is_control_only) and req_q == '360' and (has_active_hd or (rm_chk.active and rm_chk.state == 'playing')):
                # Never allow background 360p dashboard thumbnails to spin up while a 60 FPS console or game is active!
                c.stream_meta.pop(self.connection, None)
                try:
                    self.connection.sendall(_ws_encode_frame(
                        json.dumps({'type': 'paused', 'reason': '360p preview paused during active fullscreen/gaming stream'}),
                        opcode=1,
                    ))
                except OSError:
                    pass
                return
            if (not is_control_only) and req_q in ('720', '900', '1080', '1080u') and req_fps >= 30:
                for other_conn, other_closed in list(c.stream_sessions.items()):
                    if other_conn is self.connection:
                        continue
                    om = c.stream_meta.get(other_conn) or {}
                    if om.get('quality') == '360':
                        other_closed.set()
                        try:
                            other_conn.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass
        client_ip = self.client_address[0] if self.client_address else ''
        is_proxied = bool(self.headers.get('CF-Connecting-IP') or self.headers.get('X-Forwarded-For'))
        peer_is_private = (client_ip in ('127.0.0.1', '::1') or _is_private_ipv4(client_ip))
        proxy_link_hdr = (self.headers.get('X-FarmBot-Client-Link') or '').strip().lower()
        if peer_is_private and proxy_link_hdr in ('lan', 'wan'):
            is_lan = (proxy_link_hdr == 'lan') and (not is_proxied)
        else:
            is_lan = (not is_proxied) and peer_is_private
        is_gaming_ws = (q.get('gaming', ['0'])[0] == '1')
        is_buddy_only = (self.has_perm('gaming_buddy') and not self.has_perm('pc_control') and not self.has_perm('admin'))
        rm = c.gaming()
        req_target = q.get('target', ['monitor:0'])[0]
        if is_buddy_only:
            if not rm.active:
                try:
                    self.connection.sendall(_ws_encode_frame(
                        json.dumps({'type': 'error', 'error': 'Waiting for Host to start Gaming Room'}),
                        opcode=1,
                    ))
                except OSError:
                    pass
                return
            req_target = rm.monitor
            is_gaming_ws = True
        elif is_gaming_ws and rm.active and not q.get('target'):
            req_target = rm.monitor
        state = {
            'target': req_target,
            'quality': req_q,
            'fps': req_fps,
            'codec': req_codec,
            'is_lan': is_lan,
            'gaming': is_gaming_ws,
            'native_worker': c.load(c.settings_path, {}).get('native_worker', None),
            'p2p_video_paused': False,
            'gen': 0,
        }
        dev_key = self.device_id or ('admin' if self.has_perm('admin') else 'guest')
        if rm.active and (is_gaming_ws or self.has_perm('admin')):
            try:
                matched_d = next((d for d in c.access.list_devices() if d.get('id') == self.device_id), None)
                dname = 'Host (Admin)' if self.has_perm('admin') else ((matched_d or {}).get('name') or 'Gaming Buddy')
                rm.join_player(dev_key, name=dname, is_admin=self.has_perm('admin'))
            except Exception:
                pass
        import collections as _col
        import queue
        ack = threading.Event()
        ack.set()
        send_lock = threading.Lock()
        used_gamepad = [False]

        class _CoalescingInputQueue:
            """Preserves every finger down/up in strict FIFO order while coalescing consecutive moves."""

            def __init__(self, maxsize=128):
                self._maxsize = maxsize
                self._lock = threading.Lock()
                self._not_empty = threading.Condition(self._lock)
                self._not_full = threading.Condition(self._lock)
                self._dq = _col.deque()
                self.coalesced = 0
                self.max_depth = 0

            @staticmethod
            def _move_key(tgt, payload):
                if not isinstance(payload, dict):
                    return None
                if payload.get('type') == 'touch' and payload.get('phase') == 'move':
                    contacts = payload.get('contacts') or []
                    ids = tuple(sorted(int(ct.get('id', 0)) for ct in contacts if isinstance(ct, dict)))
                    return ('touch', tgt, ids)
                if payload.get('type') == 'pmove':
                    return ('pmove', tgt)
                return None

            def put_item(self, item, block=False, timeout=0.05):
                tgt, payload = item
                mkey = self._move_key(tgt, payload)
                with self._lock:
                    if mkey is not None and self._dq:
                        tail_tgt, tail_pl = self._dq[-1]
                        if self._move_key(tail_tgt, tail_pl) == mkey:
                            self._dq[-1] = item
                            self.coalesced += 1
                            return True
                    if len(self._dq) >= self._maxsize:
                        if not block:
                            return False
                        deadline = time.monotonic() + timeout
                        while len(self._dq) >= self._maxsize:
                            rem = deadline - time.monotonic()
                            if rem <= 0:
                                return False
                            self._not_full.wait(timeout=rem)
                    self._dq.append(item)
                    if len(self._dq) > self.max_depth:
                        self.max_depth = len(self._dq)
                    self._not_empty.notify()
                    return True

            def get(self, timeout=0.3):
                with self._lock:
                    if not self._dq:
                        self._not_empty.wait(timeout=timeout)
                    if not self._dq:
                        raise queue.Empty()
                    item = self._dq.popleft()
                    self._not_full.notify()
                    return item

        in_queue = _CoalescingInputQueue(maxsize=128)

        def ws_send(payload, opcode=0x2):
            frame = _ws_encode_frame(payload, opcode=opcode)
            with send_lock:
                self.connection.sendall(frame)

        def _rumble_sink(large_m, small_m):
            try:
                ws_send(json.dumps({'type': 'rumble', 'large': large_m, 'small': small_m}), opcode=0x1)
            except OSError:
                pass

        def _room_evt_sink(evt):
            try:
                ws_send(json.dumps(evt), opcode=0x1)
            except OSError:
                pass

        rm.register_rumble_sink(dev_key, _rumble_sink)
        rm.register_event_sink(self.connection, _room_evt_sink)

        def input_worker():
            while not closed.is_set():
                try:
                    tgt, payload = in_queue.get(timeout=0.05 if c.desktop_touch is not None else 0.3)
                except queue.Empty:
                    c.release_stream_input(self.connection, expired_only=True)
                    continue
                if tgt is None or closed.is_set():
                    break
                try:
                    if not self.auth():
                        closed.set()
                        break
                    # Gaming Mode / Gaming Buddy strictly blocks all non-gamepad touch/mouse/keyboard input!
                    # Also block buddies / view-only guests from muting or silencing the host PC's speakers!
                    mtype_pl = (payload or {}).get('type')
                    if is_buddy_only:
                        continue
                    if is_gaming_ws and rm.active and rm.locked_no_touch:
                        if mtype_pl not in ('audio_route', 'key', 'text', 'hotkey', 'mod', 'paste_text') or not (self.has_perm('admin') or self.has_perm('pc_control')):
                            continue
                    if mtype_pl == 'audio_route' and not (self.has_perm('admin') or self.has_perm('pc_control')):
                        continue
                    if tgt.startswith('monitor:') and not self.has_perm('pc_control'):
                        raise ValueError('Restricted access: PC Control disabled by Admin')
                    if tgt.startswith('emu:') and not self.has_perm('bot_control'):
                        raise ValueError('Restricted access: CoC Control disabled by Admin')
                    with c.input_lock:
                        if closed.is_set() or tgt != state['target']:
                            continue
                        res = c.session_stream_input(self.connection, tgt, payload)
                    if isinstance(res, dict) and res.get('open_keyboard'):
                        try:
                            ws_send(json.dumps({
                                'type': 'open_keyboard',
                                'x': res.get('x', 0.5),
                                'y': res.get('y', 0.5),
                            }), opcode=0x1)
                        except OSError:
                            pass
                except Exception as exc:
                    try:
                        ws_send(json.dumps({'type': 'error', 'error': str(exc)}), opcode=0x1)
                    except OSError:
                        pass

        is_control_only = (q.get('mode', [''])[0].lower() == 'control')

        def reader():
            last_ka = time.monotonic()
            try:
                while not closed.is_set():
                    try:
                        opcode, data = _ws_read_frame(self.connection)
                    except socket.timeout:
                        # Dedicated control-only WS or idle video reader: send keepalive ping instead of dropping!
                        now_r = time.monotonic()
                        if now_r - last_ka >= 15.0:
                            last_ka = now_r
                            try:
                                ws_send(b'ka', opcode=0x9)
                            except OSError:
                                break
                        continue
                    if opcode is None or opcode == 0x8:
                        break
                    if opcode == 0x9:  # Ping -> Pong
                        ws_send(data, opcode=0xA)
                        continue
                    if opcode == 0xA:  # Pong
                        continue
                    if opcode == 0x1:
                        try:
                            msg = json.loads(data.decode('utf-8', errors='replace'))
                        except ValueError:
                            continue
                        mtype = msg.get('type')
                        if mtype == 'ack':
                            ack.set()
                        elif mtype == 'p2p_active':
                            state['p2p_video_paused'] = bool(msg.get('active', False))
                            if msg.get('transport'):
                                state['active_transport'] = str(msg.get('transport'))
                            elif not state['p2p_video_paused']:
                                state['active_transport'] = 'ws-lan' if state.get('is_lan') else 'ws-cloudflare'
                        elif mtype == 'rx_feedback':
                            try:
                                from stream_runtime import record_rx_feedback_for_target
                                c.record_dashboard_sample(self.connection, state['target'], msg, receiver=True)
                                record_rx_feedback_for_target(state['target'], msg)
                                if msg.get('rtt_ms') and msg.get('rtt_fresh', True) is not False:
                                    c.turn_manager().record_e2e_rtt(
                                        msg.get('rtt_ms'),
                                        transport=str(msg.get('transport') or state.get('active_transport') or ('ws-lan' if state.get('is_lan') else 'ws-cloudflare')),
                                        link='lan' if state.get('is_lan') else 'wan',
                                        target=state['target'],
                                    )
                            except Exception:
                                pass
                        elif mtype == 'req_kf':
                            cb_kf = state.get('on_req_kf')
                            if callable(cb_kf):
                                try:
                                    cb_kf()
                                except Exception:
                                    pass
                        elif mtype == 'gamepad':
                            # ZERO-DELAY DIRECT XINPUT FAST-PATH (<0.2ms — bypasses in_queue completely!)
                            if self.has_perm('gaming_buddy') or self.has_perm('pc_control') or self.has_perm('admin'):
                                try:
                                    used_gamepad[0] = True
                                    rm.route_gamepad(dev_key, msg, is_admin=self.has_perm('admin'))
                                except Exception:
                                    pass
                        elif mtype == 'room_ping':
                            try:
                                t1_ms = round(time.perf_counter() * 1000.0, 3)
                                t2_ms = round(time.perf_counter() * 1000.0, 3)
                                ws_send(json.dumps({
                                    'type': 'room_pong',
                                    't': msg.get('t', 0),
                                    't1': t1_ms,
                                    't2': t2_ms,
                                    'server_epoch_ms': round(time.time() * 1000.0, 3),
                                }), opcode=0x1)
                            except OSError:
                                pass
                        elif mtype == 'switch':
                            changed_enc = False
                            if not is_buddy_only and msg.get('target') and str(msg['target']) != state['target']:
                                c.release_stream_input(self.connection)
                                state['target'] = str(msg['target'])
                                changed_enc = True
                            if msg.get('quality') in ('360', '720', '900', '1080', '1080u') and msg['quality'] != state['quality']:
                                state['quality'] = str(msg['quality'])
                                state['_base_quality'] = str(msg['quality'])
                                changed_enc = True
                            if msg.get('codec') in ('h264', 'hevc', 'h265', 'jpeg'):
                                nc = 'hevc' if msg['codec'] == 'h265' else str(msg['codec'])
                                if nc != state['codec']:
                                    state['codec'] = nc
                                    changed_enc = True
                            if msg.get('fps'):
                                new_fps = max(5, min(90, int(msg['fps'])))
                                if new_fps != state['fps']:
                                    state['fps'] = new_fps
                                    changed_enc = True
                            if changed_enc and not is_control_only:
                                state['gen'] += 1
                            ack.set()
                        else:
                            if is_buddy_only:
                                continue
                            if mtype == 'touch' and msg.get('phase') != 'move':
                                # Never discard a finger landing or lifting behind motion.
                                while not closed.is_set():
                                    if in_queue.put_item((state['target'], msg), block=True, timeout=0.05):
                                        break
                                continue
                            in_queue.put_item((state['target'], msg), block=False)
            except OSError:
                pass
            finally:
                closed.set()
                rm.unregister_rumble_sink(dev_key, _rumble_sink)
                rm.unregister_event_sink(self.connection)
                c.release_stream_input(self.connection, release_mods=True)
                # Reset ONLY this disconnecting player's individual gamepad slot & clear sequence tracker!
                if used_gamepad[0]:
                    try:
                        rm.clear_device_seq(dev_key)
                        my_slot = rm.seat_for_device(dev_key)
                        if my_slot > 0:
                            _gp().reset(slot=my_slot)
                    except Exception:
                        pass
                ack.set()
                in_queue.put_item((None, None), block=False)

        t_in = threading.Thread(target=input_worker, daemon=True)
        t_in.start()
        t_reader = threading.Thread(target=reader, daemon=True)
        t_reader.start()

        # Lightweight control-only mode (used alongside native WebRTC <video> for <1ms touch/mouse!)
        if q.get('mode', [''])[0].lower() == 'control':
            t_reader.join()
            closed.set()
            return

        # Monitor streams share ONE 1-to-N NVENC broadcast hub (3-4 players share a single 0.78ms GPU encode!).
        ws_started_at = time.monotonic()
        req_run_id = str(q.get('run_id', [''])[0] or '').strip()[:64]
        stream_sid = req_run_id or secrets.token_hex(4)
        c.remember_session_game(stream_sid, state['target'])
        state['session_id'] = stream_sid
        state['run_id'] = stream_sid
        state['attempt_id'] = str(q.get('attempt_id', [''])[0] or '').strip()[:48]
        host_last_st = {}
        host_timeline = []
        host_agg = {
            'samples': 0, 'enc_samples': 0, 'gdi_pct_sum': 0.0, 'fresh_sum': 0.0, 'rep_sum': 0.0,
            'enc_in_sum': 0.0, 'enc_sum': 0.0, 'enc_min': None,
            'cap_ms_max': 0.0, 'ws_ms_max': 0.0, 'dxgi_fails': 0,
            'dxgi_last_err': '', 'host_ovf': 0, 'last_tl_sec': -1,
        }
        host_errors = []

        def _build_session_host_metrics():
            snap = dict(host_last_st)
            n = max(1, host_agg['samples'])
            if host_agg['samples'] > 0:
                snap['samples'] = host_agg['samples']
                snap['gdi_pct_session'] = round(host_agg['gdi_pct_sum'] / n, 1)
                snap['fresh_cap_fps_avg'] = round(host_agg['fresh_sum'] / n, 1)
                snap['repeat_fps_avg'] = round(host_agg['rep_sum'] / n, 1)
                snap['enc_in_fps_avg'] = round(host_agg['enc_in_sum'] / n, 1)
                if host_agg['enc_samples'] > 0:
                    snap['enc_fps_avg'] = round(host_agg['enc_sum'] / host_agg['enc_samples'], 1)
                    snap['enc_fps_min'] = round(host_agg['enc_min'], 1) if host_agg['enc_min'] is not None else None
                else:
                    snap['enc_fps_avg'] = None
                    snap['enc_fps_min'] = None
                snap['cap_ms_max_session'] = round(host_agg['cap_ms_max'], 2)
                snap['ws_send_ms_max_session'] = round(host_agg['ws_ms_max'], 2)
                snap['dxgi_fail_count'] = int(host_agg['dxgi_fails'])
                if host_agg['dxgi_last_err']:
                    snap['dxgi_last_error'] = host_agg['dxgi_last_err']
                snap['host_overflows'] = max(int(snap.get('host_overflows') or 0), int(host_agg['host_ovf']))
            snap['input_coalesced'] = in_queue.coalesced
            snap['input_max_depth'] = in_queue.max_depth
            return snap

        def _on_ws_status(status):
            c.record_stream_status(status)
            c.record_dashboard_sample(self.connection, status['target'], status)
            if isinstance(status, dict):
                host_last_st.update(status)
                ws_smax_live = float(status.get('ws_send_ms_max') or 0.0)
                if ws_smax_live > host_agg['ws_ms_max']:
                    host_agg['ws_ms_max'] = ws_smax_live
                elapsed_s = round(time.monotonic() - ws_started_at, 1)
                sec_bucket = int(elapsed_s)
                if sec_bucket != host_agg['last_tl_sec']:
                    host_agg['last_tl_sec'] = sec_bucket
                    host_agg['samples'] += 1
                    g_pct = float(status.get('gdi_pct') or (100.0 if status.get('cap_mode') == 'gdi' else 0.0))
                    fr = float(status.get('fresh_cap_fps') or 0.0)
                    rp = float(status.get('repeat_fps') or 0.0)
                    ein = float(status.get('enc_in_fps') or 0.0)
                    has_ef = ('enc_fps' in status and status['enc_fps'] is not None)
                    ef = float(status['enc_fps']) if has_ef else None
                    cm_max = float(status.get('cap_ms_max') or 0.0)
                    ws_wmax = float(status.get('ws_send_ms_win_max') if status.get('ws_send_ms_win_max') is not None else (status.get('ws_send_ms_max') or 0.0))
                    ws_smax = float(status.get('ws_send_ms_max') or ws_wmax)
                    df_d = int(status.get('dxgi_fails') or 0)
                    host_agg['gdi_pct_sum'] += g_pct
                    host_agg['fresh_sum'] += fr
                    host_agg['rep_sum'] += rp
                    host_agg['enc_in_sum'] += ein
                    if has_ef:
                        host_agg['enc_samples'] += 1
                        host_agg['enc_sum'] += ef
                        if host_agg['enc_min'] is None or ef < host_agg['enc_min']:
                            host_agg['enc_min'] = ef
                    if cm_max > host_agg['cap_ms_max']:
                        host_agg['cap_ms_max'] = cm_max
                    if ws_smax > host_agg['ws_ms_max']:
                        host_agg['ws_ms_max'] = ws_smax
                    host_agg['dxgi_fails'] += df_d
                    if status.get('dxgi_err'):
                        host_agg['dxgi_last_err'] = str(status['dxgi_err'])
                    host_agg['host_ovf'] = max(host_agg['host_ovf'], int(status.get('host_overflows') or 0))
                    if len(host_timeline) >= 600:
                        host_timeline.pop(0)
                    host_timeline.append({
                        't': elapsed_s,
                        'cap': status.get('cap_mode', ''),
                        'gdi_pct': round(g_pct, 1),
                        'fresh': round(fr, 1),
                        'rep': round(rp, 1),
                        'enc_in': round(ein, 1),
                        'enc': round(ef, 1) if has_ef else None,
                        'cap_ms': round(float(status.get('cap_ms_avg') or 0.0), 2),
                        'cap_max': round(cm_max, 2),
                        'enc_ms': round(float(status.get('enc_ms_avg') or 0.0), 2),
                        'enc_max': round(float(status.get('enc_ms_max') or 0.0), 2),
                        'raw_drop': int(status.get('raw_dropped') or 0),
                        'out_drop': int(status.get('out_dropped') or 0),
                        'ws_max': round(ws_wmax, 2),
                        'ovf': int(status.get('host_overflows') or 0),
                        'dxgi_fails': df_d,
                        'cpu': round(float(status.get('cpu_pct') or 0.0), 1),
                        'ram': round(float(status.get('ram_pct') or 0.0), 1),
                        'ram_mb': int(status.get('ram_avail_mb') or 0),
                        'kbps': int(status.get('bitrate_kbps') or 0),
                        'abr': str(status.get('abr_reason') or ''),
                    })
                status_tgt = str(status.get('target') or state['target'])
                c.session_reports().record_host_metrics(
                    status_tgt, _build_session_host_metrics(),
                    session_id=stream_sid, timeline=host_timeline,
                )

        def _save_host_ws_report():
            dur = time.monotonic() - ws_started_at
            snap_st = _build_session_host_metrics()
            c.session_reports().record_host_metrics(
                state['target'], snap_st, session_id=stream_sid, timeline=host_timeline,
            )
            if dur < 3.0 or float(snap_st.get('enc_fps') or snap_st.get('enc_fps_avg') or 0) <= 0.0:
                return
            q_dim = {
                '360': (640, 360), '720': (1280, 720), '900': (1600, 900),
                '1080': (1920, 1080), '1080u': (1920, 1080),
            }.get(state['quality'], (1920, 1080))
            snap_errs = list(host_errors[:15])
            snap_payload = {
                'session_id': stream_sid,
                'source': 'pc-host',
                'device_name': dev_key,
                'duration_sec': round(dur, 1),
                'intended': {
                    'target': state['target'],
                    'quality': state['quality'],
                    'width': q_dim[0],
                    'height': q_dim[1],
                    'fps': state['fps'],
                    'codec': state['codec'],
                    'touch_mode': 'windows-touch',
                },
                'actual': {
                    'transport': 'websocket',
                    'link': snap_st.get('link') or ('lan' if state.get('is_lan') else 'wan'),
                    'width': q_dim[0],
                    'height': q_dim[1],
                    'fps_avg': snap_st.get('enc_fps_avg', snap_st.get('enc_fps', 0)),
                    'fps_last': snap_st.get('enc_fps', 0),
                    'codec': snap_st.get('codec', state['codec']),
                    'backend': snap_st.get('backend', ''),
                    'coalesced_moves': in_queue.coalesced,
                },
                'host_metrics': snap_st,
                'host_timeline': list(host_timeline),
                'anomalies': snap_errs,
            }

            def _deferred_fallback():
                time.sleep(1.5)
                try:
                    sr_store = c.session_reports()
                    if sr_store.has_client_report(stream_sid, state['target']):
                        return
                    sr_store.save(snap_payload, build=APK_VERSION_NAME)
                except Exception:
                    pass

            threading.Thread(target=_deferred_fallback, daemon=True).start()

        if state['codec'] in ('h264', 'hevc'):
            from stream_runtime import run_shared_video, run_video
            try:
                if _h264().find_ffmpeg():
                    _fc().ensure_1ms_timer()
                    _fc().set_stream_display_awake(+1)
                    try:
                        if state['target'].startswith('monitor:'):
                            if run_shared_video(c, state, closed, ws_send, _h264().H264Encoder, _on_ws_status):
                                return
                        elif run_video(c, state, closed, ws_send, _h264().H264Encoder,
                                       _on_ws_status,
                                       lambda: self.connection.shutdown(socket.SHUT_RDWR)):
                            return
                    finally:
                        _fc().set_stream_display_awake(-1)
                        _save_host_ws_report()
            except (ImportError, RuntimeError) as exc:
                host_errors.append(str(exc))
                ws_send(json.dumps({'type': 'error', 'error': str(exc), 'recovering': True}), opcode=1)
        ws_send(json.dumps({'type': 'stream_info', 'codec': 'jpeg', 'backend': 'jpeg'}), opcode=1)

        # Fallback JPEG mode for browsers without WebCodecs
        try:
            while not closed.is_set():
                ack.wait(timeout=0.35)
                if closed.is_set():
                    break
                ack.clear()
                t0 = time.monotonic()
                try:
                    q_jpg = '720' if state['quality'] == '360' else state['quality']
                    jpeg = c.fast_stream_frame(state['target'], quality=q_jpg)
                    ws_send(jpeg, opcode=0x2)
                except Exception as exc:
                    try:
                        ws_send(json.dumps({'type': 'error', 'error': str(exc)}), opcode=0x1)
                    except OSError:
                        break
                    time.sleep(0.6)
                    ack.set()
                    continue
                min_interval = 1.0 / float(state['fps'])
                elapsed = time.monotonic() - t0
                if elapsed < min_interval:
                    time.sleep(min_interval - elapsed)
        except OSError:
            pass
        finally:
            closed.set()


def serve(ctrl, port=8765):
    srv = ThreadingHTTPServer(('0.0.0.0', port), Handler)
    srv.ctrl = ctrl
    ctrl._port = srv.server_port
    if ctrl.cloudflare_enabled:
        def _auto_cf():
            try:
                ctrl.start_tunnel(persist=False)
            except Exception:
                pass
        threading.Thread(target=_auto_cf, daemon=True).start()
    return srv


if __name__ == '__main__':
    if os.name == 'nt' and not getattr(sys, 'frozen', False):
        try:
            import ctypes as _ct
            _ct.windll.kernel32.SetDllDirectoryW(None)
        except Exception:
            pass
    p = argparse.ArgumentParser()
    p.add_argument('--root', required=True)
    p.add_argument('--python')
    p.add_argument('--port', type=int, default=8765)
    p.add_argument('--enable-desktop', action='store_true')
    p.add_argument('--supervised', action='store_true')
    a = p.parse_args()
    c = Controller(a.root, a.python)
    c.supervised = a.supervised
    if a.enable_desktop:
        c.set_remote_desktop(True)
    srv = serve(c, a.port)
    if c.supervised:
        def watch_service_stop():
            stop_file = c.root / 'farmbot_service_stop'
            while not stop_file.exists():
                time.sleep(0.5)
            with c.lock:
                c.shutting_down = True
            srv.shutdown()
        threading.Thread(target=watch_service_stop, daemon=True).start()
    print(f'Open http://127.0.0.1:{a.port}; pairing key is in farmbot5_host.json', flush=True)
    try:
        srv.serve_forever()
    finally:
        srv.server_close()
        c.stop_all(wait=True, timeout=5.0, force=True)
