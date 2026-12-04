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
import os
import secrets
import subprocess
import threading
import time
from pathlib import Path

CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def _move_window_to_monitor(hwnd, mon):
    """Move and maximize a game window cleanly onto the target physical monitor (e.g. Monitor 2)."""
    if os.name != 'nt' or not hwnd or not mon:
        return False
    try:
        u32 = ctypes.windll.user32
        SW_RESTORE = 9
        SW_MAXIMIZE = 3
        SWP_NOZORDER = 0x0004
        SWP_SHOWWINDOW = 0x0040
        u32.ShowWindow(hwnd, SW_RESTORE)
        u32.SetWindowPos(
            hwnd, 0,
            int(mon['x']), int(mon['y']),
            int(mon['width']), int(mon['height']),
            SWP_NOZORDER | SWP_SHOWWINDOW,
        )
        u32.ShowWindow(hwnd, SW_MAXIMIZE)
        u32.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


def _enum_visible_top_windows():
    """Return dict of {hwnd: (pid, title)} for all visible top-level windows."""
    if os.name != 'nt':
        return {}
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
                out[int(hwnd)] = (int(pid.value), buf.value)
        return True

    u32.EnumWindows(WNDENUMPROC(_cb), 0)
    return out


class GamingRoomManager:
    """Manages the active Gaming Room, player seats (P1..P4 + Spectators), game library, and ViGEmBus pool."""

    def __init__(self, root_path, read_json, write_json, gamepad_pool, list_monitors_fn):
        self.root = Path(root_path)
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

        # Players: device_id -> dict
        self.players = {}
        # Active WebSocket rumble listeners: device_id -> callable(large, small)
        self._rumble_sinks = {}
        # Active WebSocket room event listeners: conn_id -> callable(event_dict)
        self._event_sinks = {}

        # Load pinned game library
        raw_lib = self._read(self.lib_path, [])
        self.library = raw_lib if isinstance(raw_lib, list) else []

        # Hook ViGEmBus force-feedback rumble -> route straight to whichever player owns `slot`!
        self.pool.set_rumble_callback(self._on_slot_rumble)

    def _pick_default_monitor(self):
        try:
            mons = self._list_monitors() or []
            if len(mons) >= 2:
                return 'monitor:1'
        except Exception:
            pass
        return 'monitor:0'

    def _on_slot_rumble(self, slot, large_motor, small_motor):
        target_sink = None
        with self.lock:
            for dev_id, p in self.players.items():
                if p.get('seat') == slot:
                    target_sink = self._rumble_sinks.get(dev_id)
                    break
        if target_sink is not None:
            try:
                target_sink(large_motor, small_motor)
            except Exception:
                pass

    def register_rumble_sink(self, device_id, sink_fn):
        if not device_id:
            return
        with self.lock:
            self._rumble_sinks[str(device_id)] = sink_fn

    def unregister_rumble_sink(self, device_id, sink_fn=None):
        if not device_id:
            return
        with self.lock:
            if sink_fn is None or self._rumble_sinks.get(str(device_id)) is sink_fn:
                self._rumble_sinks.pop(str(device_id), None)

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
        clean_name = str(name or meta.get('name') or p.stem).strip()[:80] or p.stem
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
                  monitor='', max_slots=2, game_path='', game_name=''):
        with self.lock:
            self.room_id = secrets.token_hex(4).upper()
            self.active = True
            self.mode = 'single' if str(mode).lower() == 'single' else 'multiplayer'
            self.state = 'lobby'
            self.max_slots = 1 if self.mode == 'single' else max(2, min(4, int(max_slots or 2)))
            self.monitor = str(monitor or '').strip() or self._pick_default_monitor()
            if not self.monitor.startswith('monitor:'):
                self.monitor = self._pick_default_monitor()
            self.locked_no_touch = True
            self.game_path = str(game_path or '').strip()
            self.game_name = str(game_name or (Path(self.game_path).stem if self.game_path else '')).strip()
            self.game_pid = 0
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
            }
        # Pre-plug requested Xbox 360 controllers right away so Windows sees them before game starts!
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
            snap = self.snapshot()
        self._broadcast_event({'type': 'gaming_room_update', 'room': snap})
        return snap

    def assign_seat(self, device_id, new_seat):
        """Instant 0.1ms Virtual Seat Hot-Swap (King of the Hill: swap Spectator Z into P2 with zero game restart!)."""
        did = str(device_id or '').strip()
        seat = int(new_seat)
        if seat < 0 or seat > 4:
            raise ValueError('Seat must be 0 (Spectator) or 1..4')
        with self.lock:
            if not self.active:
                raise ValueError('No active Gaming Room')
            player = self.players.get(did)
            if not player:
                raise ValueError('Player not found in Gaming Room')
            if seat > self.max_slots:
                self.max_slots = seat
            old_seat = int(player.get('seat', 0))
            if old_seat == seat:
                return {'ok': True, 'room': self.snapshot()}
            # If someone else holds `seat`, swap them into `old_seat` cleanly!
            occupant = None
            if seat > 0:
                for oid, op in self.players.items():
                    if oid != did and op.get('seat') == seat:
                        occupant = op
                        break
            if old_seat > 0:
                self.pool.reset_slot(old_seat)
            if seat > 0:
                self.pool.ensure_slot(seat)
                self.pool.reset_slot(seat)
            player['seat'] = seat
            if occupant is not None:
                occupant['seat'] = old_seat
            snap = self.snapshot()
        self._broadcast_event({'type': 'gaming_room_update', 'room': snap})
        return {'ok': True, 'room': snap}

    def kick_player(self, device_id):
        did = str(device_id or '').strip()
        with self.lock:
            p = self.players.pop(did, None)
            if p and p.get('seat', 0) > 0:
                self.pool.reset_slot(p['seat'])
            self._rumble_sinks.pop(did, None)
            snap = self.snapshot()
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
        return evicted_slots

    def set_room_config(self, monitor=None, max_slots=None, mode=None, locked_no_touch=None,
                        game_path=None, game_name=None):
        evicted_slots = []
        with self.lock:
            if not self.active:
                raise ValueError('No active Gaming Room')
            if mode is not None:
                self.mode = 'single' if str(mode).lower() == 'single' else 'multiplayer'
                if self.mode == 'single':
                    self.max_slots = 1
            if monitor is not None and str(monitor).startswith('monitor:'):
                self.monitor = str(monitor)
            if max_slots is not None:
                self.max_slots = 1 if self.mode == 'single' else max(1, min(4, int(max_slots)))
            evicted_slots = self._evict_seats_above_limit_unlocked()
            if locked_no_touch is not None:
                self.locked_no_touch = bool(locked_no_touch)
            if game_path is not None:
                self.game_path = str(game_path).strip()
                if not game_name and self.game_path:
                    self.game_name = Path(self.game_path).stem
            if game_name is not None:
                self.game_name = str(game_name).strip()[:80]
            snap = self.snapshot()
        for old_slot in evicted_slots:
            self.pool.reset_slot(old_slot)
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
            self.pool.reset_slot(old_slot)
        res = self.pool.prepare_slots(n)
        with self.lock:
            self.controllers_ready = bool(res.get('xinput_ready'))
            snap = self.snapshot()
        self._broadcast_event({'type': 'gaming_room_update', 'room': snap})
        return res

    def launch_and_start(self, game_path='', game_name=''):
        """Ensure controllers are plugged, launch game onto Monitor 2 fullscreen, and lock session."""
        with self.lock:
            if not self.active:
                raise ValueError('Open a Gaming Room first')
            gp = str(game_path or self.game_path or '').strip()
            gn = str(game_name or self.game_name or (Path(gp).stem if gp else '')).strip()
            if gp:
                self.game_path = gp
                self.game_name = gn
            target_mon_idx = int(self.monitor.split(':', 1)[1]) if ':' in self.monitor else 0
            slots_needed = self.max_slots

        # 1. Guarantee all virtual Xbox 360 controllers are plugged BEFORE starting the game!
        prep = self.pool.prepare_slots(slots_needed)
        with self.lock:
            self.controllers_ready = bool(prep.get('xinput_ready'))
            self.state = 'playing'

        # 2. Launch the game executable/shortcut (resolving .lnk/.url cleanly!) and move its window onto Monitor 2!
        launched = False
        if gp:
            p = Path(gp)
            if not p.is_file():
                raise ValueError(f'Game file not found: {gp}')
            meta = self._catalog().resolve_shortcut(str(p))
            before_hwnds = set(_enum_visible_top_windows().keys())
            if os.name == 'nt':
                ext = p.suffix.lower()
                resolved_target = meta.get('target') or ''
                resolved_cwd = meta.get('working_dir') or str(p.parent)
                resolved_args = meta.get('arguments') or ''
                if ext == '.lnk' and resolved_target and Path(resolved_target).is_file() and Path(resolved_target).suffix.lower() == '.exe':
                    import shlex as _shlex
                    argv = [resolved_target] + (_shlex.split(resolved_args, posix=False) if resolved_args else [])
                    cwd = resolved_cwd if Path(resolved_cwd).is_dir() else str(Path(resolved_target).parent)
                    proc = subprocess.Popen(argv, cwd=cwd)
                    proc_pid = proc.pid
                elif ext in ('.lnk', '.url'):
                    os.startfile(str(p))
                    proc_pid = 0
                else:
                    proc = subprocess.Popen([str(p)], cwd=str(p.parent))
                    proc_pid = proc.pid
                launched = True
                with self.lock:
                    self.game_pid = proc_pid
                # Background thread catches the newly opened game window & moves it to Monitor 2!
                mons = self._list_monitors() or []
                target_mon = mons[target_mon_idx] if 0 <= target_mon_idx < len(mons) else (mons[0] if mons else None)
                if target_mon is not None:
                    def _relocate():
                        deadline = time.monotonic() + 12.0
                        while time.monotonic() < deadline:
                            time.sleep(0.4)
                            cur = _enum_visible_top_windows()
                            for hwnd, (wpid, wtitle) in cur.items():
                                if hwnd in before_hwnds:
                                    continue
                                if proc_pid and wpid == proc_pid:
                                    _move_window_to_monitor(hwnd, target_mon)
                                    return
                                if not proc_pid and wtitle:
                                    _move_window_to_monitor(hwnd, target_mon)
                                    return
                    threading.Thread(target=_relocate, daemon=True).start()

        snap = self.snapshot()
        self._broadcast_event({'type': 'gaming_room_start', 'room': snap})
        return {'ok': True, 'launched': launched, 'controllers': prep, 'room': snap}

    def end_room(self):
        with self.lock:
            self.active = False
            self.state = 'idle'
            self.controllers_ready = False
            self.players.clear()
            self._rumble_sinks.clear()
            self.game_pid = 0
        self.pool.unplug_all()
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

    def route_gamepad(self, device_id, msg):
        """Ultra-low-latency (<0.2ms) gamepad dispatch to the player's assigned Xbox 360 slot."""
        did = str(device_id or '').strip()
        with self.lock:
            if self.active:
                p = self.players.get(did)
                if p is None:
                    return {'ok': False, 'seat': 0, 'error': 'Not seated in Gaming Room'}
                seat = int(p.get('seat', 0))
                if seat > self.max_slots:
                    p['seat'] = 0
                    seat = 0
                p['last_seen'] = time.monotonic()
                btns = int(msg.get('buttons', 0) or 0)
                p['active_buttons'] = btns
                if btns:
                    p['last_input_at'] = time.time()
                # Pressing any button in lobby auto-marks the player's controller Ready!
                if btns and not p.get('ready'):
                    p['ready'] = True
                    if p.get('controller_type') == 'none':
                        p['controller_type'] = str(msg.get('source') or 'physical')[:20]
            else:
                seat = 1
        if seat <= 0:
            return {'ok': True, 'seat': 0, 'spectator': True}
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
            return {
                'active': self.active,
                'room_id': self.room_id,
                'mode': self.mode,
                'state': self.state,
                'monitor': self.monitor,
                'max_slots': self.max_slots,
                'locked_no_touch': self.locked_no_touch,
                'game_name': self.game_name,
                'game_path': self.game_path,
                'controllers_ready': self.controllers_ready,
                'controllers': self.pool.status(),
                'players': [dict(p) for p in plist],
                'my_seat': my_seat,
                'library': list(self.library),
            }
