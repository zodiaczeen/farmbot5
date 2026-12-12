"""Independent LDPlayer farming workers, based on twobot's deployment flow.

Default mode observes only. --mode run explicitly enables input and purchases
of verified walls. Either full storage triggers spending both gold and elixir.
No project scripts are imported/run.
"""
import argparse
import hashlib
import json
import logging
import multiprocessing
import os
import random
import re
import subprocess
import sys
import time
from dataclasses import asdict
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

from policy import GuardFailure, Storage, accept_loot, check_wall_purchase, choose_wall_currency, decide
from input_regions import match_region, sample_region
from wall_budget import exhausted, load_wall_limits

ROOT = Path(__file__).resolve().parent


def device_file_id(serial):
    return serial.replace(':', '_')


class Device:
    def __init__(self, adb, serial, allow_input, logger):
        self.adb = adb
        self.serial = serial
        self.allow_input = allow_input
        self.log = logger
        self.humanize = False

    def command(self, *args, timeout=20):
        result = subprocess.run(
            [self.adb, '-s', self.serial] + list(args),
            capture_output=True,
            timeout=timeout,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        if result.returncode:
            raise GuardFailure('ADB {}: {}'.format(args[0], result.stderr.decode('utf-8', 'replace').strip()))
        return result.stdout

    def connected(self):
        if self.command('get-state').strip() != b'device':
            raise GuardFailure('Target device is not online')

    def png(self):
        data = self.command('exec-out', 'screencap', '-p', timeout=30)
        if not data.startswith(b'\x89PNG\r\n\x1a\n'):
            raise GuardFailure('Invalid ADB PNG')
        return data

    def tap(self, x, y, reason, delay=1.2):
        if not self.allow_input or not (0 <= x < 1920 and 0 <= y < 1080):
            raise GuardFailure('Touch input disabled or outside screen')
        tx, ty = int(round(x)), int(round(y))
        sleep_d = float(delay)
        if getattr(self, 'humanize', False):
            rl = str(reason or '').lower()
            if any(k in rl for k in ('deploy', 'cast ', 'ground', 'dismiss tooltip')):
                sigma, cap = 6.5, 16
            else:
                sigma, cap = 2.0, 5
            dx = max(-cap, min(cap, int(round(random.gauss(0, sigma)))))
            dy = max(-cap, min(cap, int(round(random.gauss(0, sigma)))))
            tx = max(0, min(1919, tx + dx))
            ty = max(0, min(1079, ty + dy))
            if sleep_d > 0:
                sleep_d = max(0.05, sleep_d * random.uniform(0.84, 1.28))
        self.log.info('TAP %s at (%s,%s)', reason, tx, ty)
        self.command('shell', 'input', 'tap', str(tx), str(ty))
        if sleep_d > 0:
            time.sleep(sleep_d)

    def hold(self, x, y, milliseconds=1500):
        if not self.allow_input or not (0 <= x < 1920 and 0 <= y < 1080):
            raise GuardFailure('Touch input disabled or outside screen')
        sx, sy = int(round(x)), int(round(y))
        ex, ey = sx, sy
        ms = int(milliseconds)
        if getattr(self, 'humanize', False):
            sx = max(0, min(1919, sx + max(-14, min(14, int(round(random.gauss(0, 5.5)))))))
            sy = max(0, min(1079, sy + max(-14, min(14, int(round(random.gauss(0, 5.5)))))))
            drift_x = random.choice((-1, 1)) * random.randint(2, 6)
            drift_y = random.choice((-1, 1)) * random.randint(2, 6)
            ex = max(0, min(1919, sx + drift_x))
            ey = max(0, min(1079, sy + drift_y))
            ms = max(250, int(round(ms * random.uniform(0.86, 1.16))))
        self.log.info('DEPLOY hold at (%s,%s)->(%s,%s) for %sms', sx, sy, ex, ey, ms)
        self.command('shell', 'input', 'swipe', str(sx), str(sy), str(ex), str(ey),
                     str(ms), timeout=max(10, ms / 1000 + 5))

    def swipe_list(self, upwards=True, short=False):
        if not self.allow_input:
            raise GuardFailure('Touch input disabled')
        start, end = ((780, 460) if upwards else (460, 780)) if short else ((880, 220) if upwards else (220, 880))
        x1 = x2 = 1700
        dur = 650
        wait = 1.0
        if getattr(self, 'humanize', False):
            x1 = random.randint(1672, 1728)
            x2 = max(1660, min(1740, x1 + random.randint(-18, 18)))
            start = max(140, min(940, start + random.randint(-20, 20)))
            end = max(140, min(940, end + random.randint(-20, 20)))
            dur = random.randint(540, 780)
            wait = random.uniform(0.85, 1.25)
        self.log.info('SCROLL building list %s', 'down' if upwards else 'up')
        self.command('shell', 'input', 'swipe', str(x1), str(start), str(x2), str(end), str(dur))
        time.sleep(wait)


def daily_quiet_drift_minutes(serial: str, now_dt=None) -> int:
    """Deterministic per-account, per-day +/-18m offset so quiet hours vary organically and never sync across accounts."""
    now = now_dt or datetime.now()
    seed = f'{serial}:{now.strftime("%Y-%m-%d")}:quiet-drift'.encode('utf-8')
    h = int(hashlib.sha256(seed).hexdigest()[:8], 16)
    return (h % 37) - 18


def in_quiet_window(start_hhmm: str, end_hhmm: str, now_dt=None, drift_minutes: int = 0) -> bool:
    """Return True if now_dt (local time) falls within [start_hhmm, end_hhmm)."""
    s = str(start_hhmm or '').strip()
    e = str(end_hhmm or '').strip()
    if not s or not e or s == e:
        return False
    try:
        sh, sm = (int(x) for x in s.split(':'))
        eh, em = (int(x) for x in e.split(':'))
    except ValueError:
        return False
    now_dt = now_dt or datetime.now()
    cur = now_dt.hour * 60 + now_dt.minute
    start_m = (sh * 60 + sm + int(drift_minutes)) % 1440
    end_m = (eh * 60 + em + int(drift_minutes)) % 1440
    if start_m == end_m:
        return False
    if start_m < end_m:
        return start_m <= cur < end_m
    return cur >= start_m or cur < end_m


class Bot:
    def __init__(self, config, instance, mode, logger):
        from vision import Vision
        self.config = config
        self.instance = instance
        self.mode = mode
        self.log = logger
        self.device = Device(config['adb'], instance.get('device_serial') or instance['serial'], mode in ('run', 'calibrate', 'inspect-wall', 'test-wall'), logger)
        self.vision = Vision(config['tesseract'])
        self.capture_dir = ROOT / 'captures' / device_file_id(instance['serial'])
        self.capture_dir.mkdir(parents=True, exist_ok=True)
        self.state = 'starting'
        self.lock = None
        self.wall_session = False

    def exclusive(self):
        # Acquire both an OS-wide per-device lock (preventing two different
        # folders from controlling the same emulator) and the local folder lock.
        import msvcrt
        import tempfile

        def acquire(lock_path):
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            handle = lock_path.open('a+b')
            handle.seek(0, 2)
            if handle.tell() == 0:
                handle.write(b'0')
                handle.flush()
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                return handle
            except OSError:
                handle.close()
                return None

        # Lock on the mapped physical device OS-wide (so two remapped accounts cannot race on one emulator)
        # AND lock on the logical account ID locally so one account cannot run twice.
        physical_serial = self.instance.get('device_serial') or self.instance['serial']
        global_lock_name = device_file_id(physical_serial) + '.lock'
        local_lock_name = device_file_id(self.instance['serial']) + '.lock'
        global_dir = Path(tempfile.gettempdir()) / 'farmbot_device_locks'
        global_handle = acquire(global_dir / global_lock_name)
        if global_handle is None:
            raise GuardFailure('Another FarmBot/Astra worker already owns this device')
        local_handle = acquire(ROOT / 'logs' / local_lock_name)
        if local_handle is None:
            global_handle.close()
            raise GuardFailure('Another Astra worker already owns this device')
        self.global_lock = global_handle
        self.lock = local_handle

    def _sleep(self, seconds):
        time.sleep(seconds)

    def snapshot(self, label=None):
        data = self.device.png()
        image = self.vision.frame(data)
        # GUI247 error-only captures
        from capture_policy import keep_capture, prune_capture_dir
        if keep_capture(label):
            filename = '{}_{}.png'.format(datetime.now().strftime('%Y%m%d_%H%M%S_%f'), label)
            path = self.capture_dir / filename
            try:
                path.write_bytes(data)
                self.log.info('CAPTURE %s', path)
                prune_capture_dir(self.capture_dir)
            except OSError as exc:
                self.log.warning('Error capture not saved: %s', exc)
        return image

    def status(self, state, **details):
        self.state = state
        payload = dict(time=datetime.now().isoformat(), serial=self.instance['serial'], state=state, **details)
        self.log.info('STATE %s', json.dumps(payload))
        # Record structured farming lifecycle/guard events to v3 telemetry journal (non-blocking, zero crash impact)
        try:
            fb5_dir = str(ROOT.parent / 'FarmBot5')
            if fb5_dir not in sys.path:
                sys.path.insert(0, fb5_dir)
            import telemetry_journal as _tj
            j = getattr(self, '_diag_journal', None)
            if j is None:
                j = _tj.TelemetryJournal(ROOT / 'session_reports' / 'journals', component='farm_worker')
                self._diag_journal = j
                self._farm_run_id = _tj.make_run_id('farm')
            sev = 'error' if any(tok in str(state).lower() for tok in ('error', 'fail', 'stopped_full', 'stuck')) else 'info'
            j.record_event(
                run_id=getattr(self, '_farm_run_id', 'farm_run'),
                operation='farming',
                event_code=str(state),
                severity=sev,
                outcome=str(state),
                target=f'emu:{self.instance.get("serial", "")}',
                details={k: v for k, v in details.items() if isinstance(v, (str, int, float, bool))},
            )
        except Exception:
            pass
        path = ROOT / 'logs' / (device_file_id(self.instance['serial']) + '_status.json')
        temporary = path.with_name(f'{path.stem}.{os.getpid()}.tmp')
        try:
            temporary.write_text(json.dumps(payload, indent=2), encoding='utf-8')
            for attempt in range(3):
                try:
                    os.replace(str(temporary), str(path))
                    break
                except PermissionError:
                    if attempt == 2:
                        try:
                            temporary.unlink()
                        except OSError:
                            pass
                    else:
                        time.sleep(0.02)
        except OSError as exc:
            self.log.warning('Status file update skipped: %s', exc)

    def match_any(self, image, names, box, threshold=0.90):
        for name in names:
            found = self.vision.match(image, name, box, threshold)
            if found:
                return found
        return None

    def tap_match(self, found, reason, delay=1.2):
        if not found:
            raise GuardFailure('Required control not found: ' + reason)
        self.tap_region(match_region(found), reason, delay)

    def tap_region(self, box, reason, delay=1.2):
        self.device.tap(*sample_region(box), reason=reason, delay=delay)

    def select_named_wall(self):
        """Find a wall through the builder list, independent of its appearance."""
        self.deselect()
        self.device.tap(1740, 830, 'open buildings and heroes')
        self.wait_for(self.vision.builder_list, 'Buildings & Heroes list')
        self.tap_region((1420, 15, 1500, 55), 'open building filters')
        # GUI2412: verify fixed modal geometry and selected state without OCR.
        from filter_navigation import prepare_wall_filters
        prepare_wall_filters(self)
        # Rewind to the top using rendered labels rather than unstable OCR strings.
        # Short search swipes overlap the visible rows so a wall cannot be skipped
        # merely because it was between two screenshots.
        limit = max(40, self.config['max_wall_candidates'] * 3)
        for _ in range(limit):
            before = self.snapshot()
            self.device.swipe_list(upwards=False)
            after = self.snapshot()
            if not self.vision.builder_list(after):
                raise GuardFailure('Lost building list while scrolling')
            if self.vision.same_list_position(before, after):
                break
        else:
            raise GuardFailure('Could not reach top of building list')
        frame = self.snapshot('wall_search_top')
        for page in range(limit):
            if not self.vision.builder_list(frame):
                raise GuardFailure('Lost building list during wall search')
            wall = self.vision.wall_entry(frame)
            self.log.info('WALL SEARCH page=%s match=%s', page + 1, wall)
            if wall:
                self.tap_region(wall, 'select Wall entry by name')
                # GUI249 verify selection before leaving list
                from selected_wall_digits import read_selected
                from batch_wall import BatchTitleFailure
                selected = self.snapshot('named_wall_selected')
                try:
                    selected, level = read_selected(self, selected)
                except BatchTitleFailure:
                    # A verified list close is non-spending; allow the existing
                    # pre-confirm recovery wrapper to clear and reselect.
                    current = self.snapshot('selected_wall_error')
                    if self.vision.builder_list(current):
                        self.tap_region((1875, 20, 1900, 50), 'close verified list before wall retry')
                    raise
                if not self.vision.builder_list(selected):
                    raise BatchTitleFailure('Building list disappeared after wall selection')
                self.tap_region((1875, 20, 1900, 50), 'close building list')
                selected = self.snapshot('wall_selected')
                self.vision.require_home(selected)
                selected, closed_level = read_selected(self, selected)
                self.vision.require_home(selected)
                if closed_level != level:
                    raise BatchTitleFailure('Selected wall changed when closing list')
                return selected
            self.device.swipe_list(short=True)
            after = self.snapshot()
            if not self.vision.builder_list(after):
                raise GuardFailure('Lost building list while searching')
            if self.vision.same_list_position(frame, after):
                self.snapshot('wall_search_bottom')
                raise GuardFailure('Reached bottom of list without recognizing a Wall entry')
            frame = after
        self.snapshot('wall_search_limit')
        raise GuardFailure('No named Wall entry found within scroll limit')

    def wait_for(self, predicate, description, timeout=25):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            image = self.snapshot()
            if predicate(image):
                return image
            time.sleep(1)
        self.snapshot('timeout')
        raise GuardFailure('Timed out waiting for ' + description)

    def capacity(self, resource):
        # Read actual Max tooltips every cycle; construction can change capacity.
        self.ensure_storage_home()
        y = 59 if resource == 'gold' else 134
        self.device.tap(1865, y, 'inspect ' + resource + ' capacity')
        box = (1585, 91, 1809, 132) if resource == 'gold' else (1585, 165, 1809, 207)
        marker_box = (1350, 85, 1450, 140) if resource == 'gold' else (1350, 160, 1450, 215)
        image = self.wait_for(lambda f: self.vision.match(f, 'capacity_max', marker_box, 0.92), resource + ' Max tooltip', timeout=8)
        self.snapshot(resource + '_capacity')
        capacity = self.vision.ui_number(image, box)
        second = self.vision.ui_number(self.snapshot(), box)
        if capacity != second or capacity <= 0:
            raise GuardFailure('Unstable storage capacity')
        self.ensure_storage_home()
        self.log.info('CAPACITY %s=%s', resource, capacity)
        return capacity

    def home_storage(self, live_capacities=True):
        recovery_enabled = getattr(self, 'profile', {}).get('recovery', True)
        if self.mode != 'run' or not recovery_enabled or getattr(self, 'transaction_pending', False):
            return self._home_storage_once(live_capacities)
        if self.wall_session:
            # Allow bounded retries for non-transactional reads right after a verified wall upgrade.
            for attempt in range(3):
                try:
                    return self._home_storage_once(live_capacities)
                except Exception as exc:
                    if attempt == 2 or getattr(self, 'transaction_pending', False):
                        raise
                    self.log.warning('Wall-session storage retry %s/3: %s', attempt + 1, exc)
                    self._sleep(2)
        attempt = 0
        while True:
            try:
                return self._home_storage_once(live_capacities)
            except Exception as exc:
                if self.mode != 'run' and not isinstance(exc, (GuardFailure, subprocess.SubprocessError, OSError, RuntimeError)):
                    raise
                attempt += 1
                self.log.warning('Storage recovery attempt %s: %s', attempt, exc, exc_info=True)
                self._sleep(15 if attempt % 3 == 0 else 3)

    def _home_storage_once(self, live_capacities=True):
        self.ensure_storage_home(self.snapshot('home'))
        if live_capacities:
            gold_capacity = self.capacity('gold')
            elixir_capacity = self.capacity('elixir')
            self.live_capacities = (gold_capacity, elixir_capacity)
        else:
            gold_capacity, elixir_capacity = getattr(self, 'live_capacities', (self.instance['observed_gold_capacity'], self.instance['observed_elixir_capacity']))
        previous = None
        for attempt in range(6):
            image = self.snapshot()
            self.ensure_storage_home(image)
            image = self.snapshot()
            try:
                if not self.vision.clean_storage_home(image):
                    raise GuardFailure('Home changed during storage observation')
                values = self.vision.resources(image)
                builders = self.vision.builders(image)
            except GuardFailure as exc:
                self.log.warning('HOME READ %s/6 rejected: %s', attempt + 1, exc)
                previous = None
            else:
                self.log.info('HOME READ %s/6 values=%s free_builders=%s', attempt + 1, values, builders)
                if previous == (values, builders):
                    break
                previous = (values, builders)
            time.sleep(0.5)
        else:
            raise GuardFailure('Could not establish two consecutive consistent home readings')
        storage = Storage(gold_capacity=gold_capacity, elixir_capacity=elixir_capacity,
                          free_builders=builders, **values)
        self.status('home', storage=asdict(storage), decision=asdict(decide(storage)),
                    capacity_source='live_tooltips' if live_capacities else ('cached_live_tooltips' if hasattr(self,'live_capacities') else 'inspection_config'))
        return storage

    def close_wall_dialog(self):
        image = self.snapshot()
        close = self.vision.match(image, 'wall_close', (1640, 25, 1750, 135), 0.93)
        if close:
            self.tap_match(close, 'cancel wall preview')

    def ensure_storage_home(self, image=None):
        if image is None:
            image = self.snapshot()
        wb = self.vision.welcome_back(image)
        if wb and self.device.allow_input:
            self.tap_match(wb, 'dismiss welcome back defense summary', 2.0)
            image = self.snapshot('after_welcome_back')
        self.vision.require_home(image)
        if self.vision.clean_storage_home(image):
            return image
        if not self.device.allow_input:
            raise GuardFailure('Observe is read-only: manually close the resource tooltip and deselect any wall')
        # GUI2417: try the normal dismissal, then a verified HUD toggle or
        # a different visually detected ground patch. Never tap purchase UI.
        used = []
        toggled = set()
        zoomed_out = False
        for attempt in range(4):
            self.vision.require_home(image)
            if self.vision.clean_storage_home(image):
                return image
            if attempt == 2 and not zoomed_out:
                zoomed_out = True
                self.log.info('Selection persisted after 2 taps; zooming out to expose open ground')
                try:
                    self.zoom_out()
                    used.clear()
                    image = self.snapshot('dismiss_zoom_out')
                    if self.vision.clean_storage_home(image):
                        return image
                except Exception as zoom_exc:
                    self.log.warning('Home zoom-out recovery unavailable: %s', zoom_exc)
            point = None
            try:
                candidate = self.vision.ground_point(image)
                if not any((candidate[0]-x)**2+(candidate[1]-y)**2 < 60**2 for x,y in used):
                    point = candidate
            except GuardFailure as exc:
                self.log.warning('Normal ground dismissal unavailable: %s', exc)
            if point is None:
                tooltip = self.vision.resource_tooltip(image)
                if tooltip in ('gold', 'elixir', 'dark_elixir') and tooltip not in toggled:
                    # Only tap the same known resource bar, not its plus button.
                    # Some clients toggle the tooltip; verify rather than assume.
                    y = {'gold': 59, 'elixir': 134, 'dark_elixir': 209}[tooltip]
                    toggled.add(tooltip)
                    self.device.tap(1865, y, 'dismiss verified resource tooltip via its HUD bar')
                else:
                    try:
                        point = self.vision.recovery_ground_point(image, used)
                    except GuardFailure:
                        if not zoomed_out:
                            zoomed_out = True
                            self.log.info('Zoomed-in village has no ground patch; zooming out to normalize home view')
                            try:
                                self.zoom_out()
                                image = self.snapshot('dismiss_zoom_out')
                                continue
                            except Exception as zoom_exc:
                                self.log.warning('Home zoom-out recovery unavailable: %s', zoom_exc)
                        now = time.monotonic()
                        previous = getattr(self, '_ground_error_capture_at', None)
                        if previous is None or now - previous >= 600:
                            from capture_policy import save_error_frame
                            save_error_frame(self, image, 'ground_recovery_error')
                            self._ground_error_capture_at = now
                        raise
            if point is not None:
                used.append(point)
                self.device.tap(*point, 'dismiss tooltip/selection by tapping village ground')
            image = self.snapshot('dismiss_attempt')
        if not self.vision.clean_storage_home(image):
            raise GuardFailure('Could not clear resource tooltip/selection; no blind input')
        return image

    def deselect(self):
        self.ensure_storage_home()

    def upgrade_wall(self, storage):
        # GUI244 verified batch title retries: only pre-confirm title errors.
        from batch_wall import BatchTitleFailure
        for attempt in range(3):
            try:
                return self._upgrade_wall_once(storage)
            except BatchTitleFailure as exc:
                if (attempt == 2 or getattr(self, 'transaction_pending', False)
                        or not getattr(self, 'profile', {}).get('recovery', True)):
                    raise
                self.log.warning('Recovering pre-confirm wall selection %s/3: %s', attempt+1, exc)
                self.deselect()
                fresh = self.home_storage(live_capacities=False)
                if fresh != storage:
                    raise GuardFailure('Wall recovery balances/builders changed; inspect before retry')
        raise GuardFailure('Wall selection recovery exhausted')

    def _upgrade_wall_once(self, storage):
        if not self.wall_session or self.mode not in ('run', 'test-wall'):
            raise GuardFailure('No active wall-spending session')
        self.status('select_wall', spend_resources=['gold', 'elixir'])
        selected = self.select_named_wall()
        recognized_walls = 0
        for selected in [selected]:
            try:
                level = self.vision.wall_level(selected)
            except GuardFailure:
                self.deselect()
                continue
            # Read both prices before choosing a resource. Once either storage
            # has triggered this session, both balances may fund further walls.
            offers = self.vision.wall_offers(selected)
            gold_cost = offers['gold'][0]
            elixir_cost = offers.get('elixir', (None, None))[0]
            recognized_walls += 1
            resource = choose_wall_currency(storage, gold_cost, elixir_cost, self.config['gold_reserve'])
            if resource is None:
                self.deselect()
                continue
            # Spend gold first, then elixir. Budget math precedes UI taps.
            from batch_wall import affordable, find_upgrade_more
            limit = getattr(self, 'wall_batch_limit', self.config['max_wall_upgrades_per_cycle'])
            reserve = self.config['gold_reserve']
            resource = 'gold' if affordable(storage.gold, gold_cost, reserve, limit) else 'elixir'
            unit = gold_cost if resource == 'gold' else elixir_cost
            target_count = affordable(getattr(storage, resource), unit, reserve if resource == 'gold' else 0, limit)
            # GUI246 verified single-wall fallback
            if target_count > 1:
                more = find_upgrade_more(selected)
                if more:
                    return self.upgrade_wall_batch(storage, selected, level, resource, unit, target_count)
                # The cheapest group may have only one remaining wall, or the
                # batch control may be unavailable. Never tap an unverified button.
                # Refresh the single-wall selection and offers before falling back.
                selected = self.snapshot('single_wall_fallback')
                self.vision.require_home(selected)
                if self.vision.wall_level(selected) != level:
                    raise GuardFailure('Wall selection changed before single-wall fallback')
                fresh_offers = self.vision.wall_offers(selected)
                if resource not in fresh_offers or fresh_offers[resource][0] != unit:
                    raise GuardFailure('Single-wall offer changed before fallback')
                offers = fresh_offers
                self.log.info('Upgrade More unavailable; verifying one %s wall at %s', resource, unit)
            upgrade = offers[resource][1]
            if self.vision.builders(selected) < 1:
                raise GuardFailure('No free regular builder before wall preview')
            if self.vision.resources(selected) != {'gold': storage.gold, 'elixir': storage.elixir, 'gems': storage.gems}:
                raise GuardFailure('Resource balances changed before wall preview')
            self.tap_region(upgrade, 'preview single wall upgrade')
            try:
                preview = self.snapshot('wall_preview_' + resource)
                target, cost = self.vision.wall_dialog(preview, resource)
                expected_cost = gold_cost if resource == 'gold' else elixir_cost
                if cost != expected_cost:
                    raise GuardFailure('Wall price changed from selection to confirmation')
                check_wall_purchase(storage, resource, cost, level, target, resource, True, False,
                                    session_started_full=self.wall_session and self.mode == 'run',
                                    manual_test_authorized=self.mode == 'test-wall', gold_reserve=self.config['gold_reserve'])
                # Read the same title, price and currency again immediately before
                # spending. No generic OK handler is ever used for an upgrade.
                current = self.snapshot()
                if self.vision.wall_dialog(current, resource) != (target, cost):
                    raise GuardFailure('Wall confirmation changed before purchase')
                self.status('confirm_wall', resource=resource, cost=cost, from_level=level, to_level=target)
                self.device.tap(1335, 915, 'confirm verified single wall with ' + resource, delay=2)
                after = self.snapshot('wall_after')
                self.vision.require_home(after)
                values = self.vision.resources(after)
                other = 'elixir' if resource == 'gold' else 'gold'
                if values['gems'] != storage.gems:
                    raise GuardFailure('Gem balance changed: stopping instance immediately')
                if values[resource] != getattr(storage, resource) - cost or values[other] != getattr(storage, other):
                    raise GuardFailure('Unexpected resource change after wall upgrade')
                # Upgrade success must also leave the selected wall at its new level.
                if self.vision.wall_level(after) != target:
                    raise GuardFailure('Wall level change not confirmed')
                self.status('wall_upgraded', resource=resource, cost=cost, level=target)
                # The purchase is verified; cleanup must not leave it pending.
                self.deselect()
                return True
            except Exception:
                # GUI248 retain failed single-wall confirmation
                from capture_policy import save_error_frame
                if 'preview' in locals():
                    save_error_frame(self, current if 'current' in locals() else preview, 'wall_confirmation_error')
                if not getattr(self, 'transaction_pending', False):
                    try:
                        self.close_wall_dialog()
                    except Exception:
                        pass
                raise
        if recognized_walls:
            self.status('wall_candidate_unaffordable', reason='Selected candidate unaffordable; other walls not verified', storage=asdict(storage), gold_cost=gold_cost, elixir_cost=elixir_cost)
            return False
        raise GuardFailure('No verified upgradeable wall found; stopping instance')

    def upgrade_wall_batch(self, storage, selected, level, resource, unit, target_count):
        # GUI245 isolated glyph and price count fallback
        from batch_wall import selection, control, dialog, offer, read_selection, find_upgrade_more
        expected = {'gold': storage.gold, 'elixir': storage.elixir, 'gems': storage.gems}
        try:
            b_ok = self.vision.builders(selected) >= 1 and self.vision.resources(selected) == expected
        except GuardFailure:
            self._sleep(0.8)
            selected = self.snapshot()
            b_ok = self.vision.builders(selected) >= 1 and self.vision.resources(selected) == expected
        if not b_ok:
            raise GuardFailure('Batch initial builder or balance changed')
        more = find_upgrade_more(selected)
        if not more:
            raise GuardFailure('Verified Upgrade More button not found')
        self.tap_match(more, 'open verified Upgrade More', .6)
        frame = self.snapshot('batch_start')
        count = 0
        for _ in range(105):
            frame, observed_level, count = read_selection(self, frame, resource=resource, unit=unit)
            if observed_level != level:
                raise GuardFailure('Batch selection changed wall level')
            if count == target_count:
                break
            direction = 'minus' if count > target_count else ('plus10' if target_count-count >= 10 else 'plus1')
            try:
                point = control(frame, direction)
            except GuardFailure:
                if direction != 'plus10': raise
                direction = 'plus1'
                point = control(frame, direction)
            self.device.tap(*point, reason='batch '+direction, delay=.45)
            frame = self.snapshot()
            frame, new_level, new_count = read_selection(self, frame, resource=resource, unit=unit)
            if new_level != level:
                raise GuardFailure('Batch selection changed wall level')
            if direction == 'minus':
                if new_count != count-1: raise GuardFailure('Remove Wall did not decrement count')
            elif new_count == count:
                if direction == 'plus10':
                    # The game may have fewer than ten eligible segments.
                    self.device.tap(*control(frame,'plus1'), reason='batch plus1 fallback', delay=.45)
                    frame=self.snapshot()
                    frame,new_level,new_count=read_selection(self,frame, resource=resource, unit=unit)
                    if new_level != level or new_count not in (count,count+1):
                        raise GuardFailure('Unexpected fallback count')
                if new_count == count: break
            elif new_count < count or new_count > count + (10 if direction=='plus10' else 1):
                raise GuardFailure('Unexpected Add Wall count')
        else:
            raise GuardFailure('Batch selection retry limit')
        frame, observed_level, count = read_selection(self, frame, resource=resource, unit=unit)
        if observed_level != level or not 1 <= count <= target_count:
            raise GuardFailure('Final wall count outside verified budget')
        shown_cost, upgrade_box = offer(self.vision, frame, resource)
        cost = count * unit
        if shown_cost != cost:
            raise GuardFailure('Batch displayed price != count times unit price')
        if self.vision.resources(frame) != expected or self.vision.builders(frame) < 1:
            raise GuardFailure('Balances/builders changed before batch confirmation')
        check_wall_purchase(storage, resource, cost, level, level+1, resource, True, False,
                            session_started_full=self.wall_session and self.mode=='run',
                            manual_test_authorized=self.mode=='test-wall',gold_reserve=self.config['gold_reserve'])
        self.tap_region(upgrade_box, 'preview verified wall batch')
        preview = self.snapshot('batch_preview_'+resource)
        try:
            if count == 1:
                # A one-segment selection may open the existing single-wall dialog.
                try:
                    if self.vision.wall_dialog(preview, resource)!=(level+1,cost):
                        raise GuardFailure('Single-wall fallback price/level mismatch')
                    if self.vision.wall_dialog(self.snapshot(), resource)!=(level+1,cost):
                        raise GuardFailure('Single-wall fallback changed')
                    point=(1335,915)
                except GuardFailure:
                    r,c,point=dialog(preview)
                    if (r,c)!=(resource,cost) or dialog(self.snapshot())[:2]!=(resource,cost):
                        raise GuardFailure('Batch dialog price/currency mismatch')
            else:
                r,c,point=dialog(preview)
                fresh=dialog(self.snapshot())
                if (r,c)!=(resource,cost) or fresh[:2]!=(resource,cost):
                    raise GuardFailure('Batch dialog price/currency mismatch')
                point=fresh[2]
        except Exception:
            from capture_policy import save_error_frame
            save_error_frame(self, preview, 'batch_confirmation_error')
            try:
                self.close_wall_dialog()
            except Exception:
                pass
            raise
        # Once a spending tap is attempted, never retry it automatically.
        self.status('confirm_wall_batch',resource=resource,cost=cost,count=count,from_level=level)
        self.device.tap(*point,reason='confirm verified wall batch',delay=2)
        after = self.wait_for(self.vision.home,'home after batch purchase',15)
        values=self.vision.resources(after)
        expected[resource]-=cost
        if values!=expected:
            raise GuardFailure('Batch purchase outcome uncertain; do not retry automatically')
        # The game may clear the selection after a batch. Exact deduction and
        # unchanged gems/other currency are mandatory; level checked if visible.
        try:
            new_level,_=selection(self.vision,after)
        except GuardFailure:
            try: new_level=self.vision.wall_level(after)
            except GuardFailure: new_level=None
        if new_level is not None and new_level!=level+1:
            raise GuardFailure('Batch level change not confirmed; do not retry')
        self.status('wall_batch_upgraded',resource=resource,cost=cost,count=count,level=level+1,level_visible=new_level is not None)
        # Clear any multi-wall selection before the next budget read.
        self.deselect()
        return count

    def scout(self, image):
        # F4: Use strict_match (NCC + pixel error) so dimmed Next buttons behind overlays/popups never pass scouting.
        strict = getattr(self.vision, 'strict_match', None)
        if callable(strict):
            return strict(image, 'next.png', (1450, 500, 1920, 1030), 0.90)
        return self.vision.match(image, 'next.png', (1450, 500, 1920, 1030), 0.90)

    def start_search(self):
        self.status('search')
        image = self.snapshot()
        self.vision.require_home(image)
        self.tap_match(self.match_any(image, ['home_battle', 'attack.png'], (0, 850, 250, 1080)), 'open battle menu')
        box = (0, 650, 600, 950)
        sleep_fn = getattr(self, '_interruptible_sleep', self._sleep)
        menu = None
        cooldown_waits = 0
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            frame = self.snapshot()
            if self.match_any(frame, ['find_match_current', 'findmatch.png'], box):
                menu = frame
                break
            cooldown_text = self.vision.attack_cooldown(frame)
            if cooldown_text and cooldown_waits < 6:
                cooldown_waits += 1
                self.status(
                    'waiting_attack_cooldown',
                    wait_step=cooldown_waits,
                    reason='Battle cooldown timer active; waiting 20s',
                    label=cooldown_text,
                )
                sleep_fn(20)
                deadline = time.monotonic() + 25
                continue
            sleep_fn(1)
        if menu is None:
            self.snapshot('timeout')
            raise GuardFailure('Timed out waiting for Find a Match')
        self.tap_match(self.match_any(menu, ['find_match_current', 'findmatch.png'], box), 'find multiplayer match', 2)
        # Some versions show the army/shield confirmation before scouting.
        deadline = time.monotonic() + 40
        confirmed = False
        while time.monotonic() < deadline:
            image = self.snapshot()
            if self.scout(image):
                return
            mm_err = self.vision.matchmaking_unavailable(image)
            if mm_err:
                self.tap_match(mm_err, 'return home from matchmaking unavailable', 2.5)
                raise GuardFailure('Matchmaking unavailable; returned home')
            attack = self.vision.match(image, 'greenattack.png', (300, 450, 1900, 1080), 0.93)
            if attack and not confirmed:
                self.tap_match(attack, 'confirm matchmaking', 2)
                confirmed = True
            else:
                self._sleep(1)
        raise GuardFailure('Unrecognized matchmaking screen; no blind taps')

    def read_loot(self, image):
        if not self.scout(image):
            raise GuardFailure('Loot read requested outside opponent scouting')
        # GUI2 golden loot: the displayed total already includes the event multiplier.
        from loot_color import anchor, read_golden
        location = anchor(image)
        if location is not None:
            try:
                gold, elixir, _ = read_golden(image, self.vision.digits, location)
            except GuardFailure as error:
                raise GuardFailure("Boosted loot HUD recognized: {}".format(error)) from error
            return gold, elixir
        # The two lines immediately below Available Loot; DE is never included.
        try:
            gold = self.vision.ui_number(image, (95, 135, 280, 185), 100000000)
            elixir = self.vision.ui_number(image, (95, 196, 280, 248), 100000000)
        except GuardFailure as error:
            raise GuardFailure("Normal loot reader (boosted title not detected): {}".format(error)) from error
        return gold, elixir

    def read_dark_elixir(self, image):
        """Best-effort Dark Elixir reader during scouting; never blocks normal loot checks."""
        try:
            from loot_color import anchor, read_golden
            location = anchor(image)
            if location is not None:
                _, _, dark = read_golden(image, self.vision.digits, location)
                if dark is not None and 0 <= dark <= 1000000:
                    return int(dark)
        except Exception:
            pass
        try:
            return int(self.vision.ui_number(image, (95, 255, 280, 308), 1000000))
        except Exception:
            return None

    def read_battle_remaining_loot(self, image):
        """Best-effort reader for remaining opponent Gold & Elixir during active battle."""
        try:
            from loot_color import anchor, read_golden
            location = anchor(image)
            if location is not None:
                gold, elixir, _ = read_golden(image, self.vision.digits, location)
                return int(gold), int(elixir)
        except Exception:
            pass
        try:
            gold = self.vision.ui_number(image, (95, 135, 280, 185), 100000000)
            elixir = self.vision.ui_number(image, (95, 196, 280, 248), 100000000)
            return int(gold), int(elixir)
        except Exception:
            return None

    def find_opponent(self, resource, resume=False):
        if not resume:
            self.start_search()
        prof = getattr(self, 'profile', None) or self.config.get('farmbot_profile', {})
        min_de = prof.get('minimum_dark_elixir')
        for attempt in range(self.config['max_searches']):
            self.wait_for(lambda f: self.scout(f), 'opponent', timeout=30)
            image = self.snapshot('scout')
            try:
                gold, elixir = self.read_loot(image)
                time.sleep(0.5)
                image = self.snapshot()
                if (gold, elixir) != self.read_loot(image):
                    raise GuardFailure('Loot changed between frames')
                base_accepted = accept_loot(gold, elixir, resource, self.config['minimum_combined_loot'])
                accepted = base_accepted
                dark = None
                if not accepted and min_de:
                    dark = self.read_dark_elixir(image)
                    if dark is not None and dark >= int(min_de):
                        accepted = True
                self.status('scouting', gold=gold, elixir=elixir, dark_elixir=dark, accepted=accepted, attempt=attempt + 1)
            except GuardFailure as error:
                self.log.warning('Skipping unreadable base: %s', error)
                # Preserve one diagnostic native frame per 10 minutes per worker.
                now = time.monotonic()
                if now - getattr(self, '_last_scout_error_capture', -float('inf')) >= 600:
                    self._last_scout_error_capture = now
                    from capture_policy import save_error_frame
                    save_error_frame(self, image, 'scout_loot_unverified')
                accepted = False
            if accepted:
                self.last_loot = (gold, elixir)
                self.last_raid_dark_target = bool(not base_accepted)
                if self.mode == 'run' and prof.get('humanize_input', True):
                    self._sleep(random.uniform(0.55, 1.65))
                return True
            if attempt + 1 < self.config['max_searches']:
                if self.mode == 'run' and prof.get('humanize_input', True):
                    self._sleep(random.uniform(0.45, 1.45))
                self.tap_match(self.scout(self.snapshot()), 'skip opponent', 4)
        self.return_home(from_scout=True)
        self.status('search_exhausted')
        return False

    def zoom_out(self):
        # Preserve the original background Ctrl+wheel approach, targeting the exact
        # window assigned to the mapped physical emulator (even after remapping).
        import win32api
        import win32con
        import win32gui
        candidates = []
        mapped_dev = self.instance.get('device_serial') or self.instance['serial']
        mapped_title = self.instance.get('device_window') or ''
        if mapped_title:
            candidates.append(str(mapped_title))
        if mapped_dev != self.instance['serial'] and str(mapped_dev).startswith('emulator-'):
            try:
                port = int(str(mapped_dev).split('-')[-1])
                idx = max(0, (port - 5554) // 2)
                derived = 'LDPlayer' if idx == 0 else f'LDPlayer-{idx}'
                if derived not in candidates:
                    candidates.append(derived)
            except ValueError:
                pass
        cfg_win = str(self.instance.get('window') or '')
        if cfg_win and cfg_win not in candidates:
            candidates.append(cfg_win)
        hwnd = 0
        matched_title = cfg_win
        for title in candidates:
            hwnd = win32gui.FindWindow(None, title)
            if hwnd:
                matched_title = title
                break
        if not hwnd:
            raise GuardFailure('Configured emulator window not found: ' + str(matched_title))
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_SHOWNOACTIVATE)
            time.sleep(0.35)
        child = win32gui.FindWindowEx(hwnd, 0, None, None) or hwnd
        left, top, right, bottom = win32gui.GetClientRect(child)
        if right <= left or bottom <= top:
            raise GuardFailure('Emulator window has empty client area; unminimize ' + str(matched_title))
        x, y = win32gui.ClientToScreen(child, ((right-left)//2, (bottom-top)//2))
        position = win32api.MAKELONG(x & 0xffff, y & 0xffff)
        parameter = ((-120 & 0xffff) << 16) | win32con.MK_CONTROL
        for _ in range(30):
            win32gui.PostMessage(child, win32con.WM_MOUSEWHEEL, parameter, position)
            time.sleep(0.05)
        time.sleep(1)

    def deploy(self):
        self.status('deploy')
        if not self.scout(self.snapshot()):
            raise GuardFailure('Cannot deploy outside a verified scouting screen')
        self.zoom_out()
        image = self.snapshot('deployment_start')
        troop_box = (0, 820, 1920, 1080)
        from army_reader import troop_badges, hero_slots, has_health_bar
        slots = troop_badges(image)
        if not slots:
            raise GuardFailure('No visible counted troop cards recognized')
        battle_deadline = time.monotonic() + self.config['battle_seconds']
        target = self.config['deployment_point']
        x, y = int(1920 * target[0]), int(1080 * target[1])
        # Re-evaluate the live bar after every hold: cards can move or disappear.
        # Require two empty observations, not a single transient missing badge.
        holds = 0
        empty = 0
        while holds < self.config['max_troop_holds'] * max(2, len(slots)):
            image = self.snapshot()
            if self.result(image):
                return
            remaining = troop_badges(image)
            if not remaining:
                empty += 1
                if empty >= 2:
                    break
                time.sleep(.25)
                continue
            empty = 0
            slot = remaining[0]
            self.device.tap(*slot, reason='select counted troop card', delay=0.15)
            self.device.hold(x, y, milliseconds=2000)
            holds += 1
            self.log.info('TROOP hold %s; observed slots=%s', holds, remaining)
        else:
            raise GuardFailure('Troop deployment limit reached')
        image = self.snapshot('after_troops')
        if self.scout(image):
            raise GuardFailure('Attack did not start after deployment')
        if troop_badges(image):
            raise GuardFailure('Counted troop cards still visible')
        siege = self.vision.match(image, self.config['siege'], troop_box, 0.75)
        if siege:
            self.tap_match(siege, 'select siege', 0.15)
            self.device.tap(x, y, 'deploy siege', .4)
        image = self.snapshot('before_heroes')
        known = hero_slots(self.vision,image)
        self.log.info('Visible reference heroes: %s', [n for n,_ in known])
        # Supplement the four observed portraits with the original optional assets.
        heroes = list(known)
        for name in self.config['heroes']:
            icon = self.vision.match(image, name, troop_box, .72)
            if icon and not any(abs(icon.x-other.x)<65 for _,other in heroes):
                heroes.append((name,icon))
        for name, old_icon in heroes:
            image = self.snapshot()
            if self.result(image):
                return
            icon = self.vision.match(image,name,troop_box,.84 if not name.endswith('.png') else .72)
            if not icon:
                self.log.warning('Hero portrait no longer visible: %s',name)
                continue
            self.device.tap(icon.x,icon.y,'select '+name,.15)
            self.device.tap(x,y,'deploy '+name,.65)
            after = self.snapshot()
            if self.result(after):
                return
            if has_health_bar(after,icon.x):
                self.device.tap(icon.x,icon.y,'activate '+name,.25)
            else:
                self.log.warning('No verified active health bar for %s; ability not confirmed',name)
        self.snapshot('after_heroes')
        self.status('battle_wait', seconds=self.config['battle_seconds'])
        deadline = battle_deadline
        while time.monotonic() < deadline:
            if self.result(self.snapshot()):
                return
            time.sleep(min(3, max(0, deadline-time.monotonic())))

    def result(self, image):
        from result_reader import result_control
        return result_control(image)

    def return_home(self, from_scout=False):
        from battle_dialog import confirmation_point
        self.status('return_home')
        image = self.snapshot()
        if self.vision.home(image):
            return
        result = self.result(image)
        if not result:
            # A previous attempt may already have opened the dialog.
            point = confirmation_point(image)
            if point is None:
                if from_scout and not self.scout(image):
                    raise GuardFailure('Cannot leave unrecognized scouting screen')
                end = self.match_any(image, ['endbattle.png', 'surrender.png'], (0, 500, 450, 1030), 0.92)
                self.tap_match(end, 'end battle', 1.5)
                # Wait for the dialog to settle, or for a natural battle end.
                observed = {}
                def ending_ready(frame):
                    observed.clear()
                    if self.vision.home(frame):
                        observed['home'] = True
                    else:
                        result_control = self.result(frame)
                        if result_control:
                            observed['result'] = result_control
                        else:
                            control = confirmation_point(frame)
                            if control is not None:
                                observed['confirm'] = control
                    return bool(observed)
                self.wait_for(ending_ready, 'verified end-battle confirmation or results', 12)
                if observed.get('home'):
                    self.snapshot('returned_home')
                    return
                result = observed.get('result')
                point = observed.get('confirm')
            if point is not None:
                self.snapshot('end_battle_dialog')
                # Revalidate a fresh frame before sending input.
                fresh = self.snapshot()
                if self.vision.home(fresh):
                    self.snapshot('returned_home')
                    return
                result = self.result(fresh)
                if not result:
                    point = confirmation_point(fresh)
                    if point is None:
                        raise GuardFailure('Battle-ending confirmation changed before tap')
                    self.device.tap(*point, reason='confirm verified battle ending', delay=2)
                    image = self.wait_for(lambda f: self.result(f) or self.vision.home(f), 'results or village', 35)
                    result = self.result(image)
        if result:
            self.tap_match(result, 'return home', 3)
        self.wait_for(self.vision.home, 'home village', 40)
        self.snapshot('returned_home')

    def recover_battle(self, resource, phase):
        """Retry based on observed screen, not on stale program counters."""
        from battle_dialog import confirmation_point
        attempt=0
        while True:
            attempt+=1
            self.log.warning('Battle recovery %s, interrupted phase=%s',attempt,phase)
            try:
                self.device.connected()
                frame=self.snapshot('battle_recovery' if attempt==1 or attempt%6==0 else None)
                if self.vision.home(frame):
                    self.ensure_storage_home(frame)
                    return 'completed' if phase=='return' else 'retry'
                if self.result(frame) or confirmation_point(frame):
                    self.return_home()
                    return 'retry' if phase=='search' else 'completed'
                if self.scout(frame):
                    if self.find_opponent(resource,resume=True):
                        phase='deploy'
                        self.deploy()
                        phase='return'
                        self.return_home()
                        return 'completed'
                    return 'retry'
                end=self.match_any(frame,['endbattle.png','surrender.png'],(0,500,450,1030),.92)
                if end:
                    # An interrupted attack may already have spent troops/abilities.
                    # Finish this battle rather than replaying unverified hero inputs.
                    self.return_home()
                    return 'retry' if phase=='search' else 'completed'
                menu=self.match_any(frame,['find_match_current','findmatch.png'],(0,650,600,950))
                if menu:
                    self.tap_match(menu,'recover matchmaking menu',2)
                elif phase=='search':
                    attack=self.vision.match(frame,'greenattack.png',(300,450,1900,1080),.93)
                    if attack:self.tap_match(attack,'recover matchmaking confirmation',2)
            except Exception as exc:
                self.log.warning('Battle recovery attempt rejected: %s',exc,exc_info=True)
            if attempt % 6 == 0:
                self.status('battle_recovery_wait', attempts=attempt, reason='Unknown screen or transient error; waiting without blind input')
                time.sleep(15)
            else:
                time.sleep(3)

    def run(self, cycles):
        self.exclusive()
        # v2.2: independent recoverable farming errors
        if self.mode == 'run' and getattr(self, 'profile', {}).get('recovery', True):
            while True:
                try:
                    self.device.connected()
                    break
                except Exception as exc:
                    self.log.warning('Startup ADB recovery: %s', exc, exc_info=True)
                    self._sleep(5)
        else:
            self.device.connected()
        if self.mode == 'inspect-wall':
            selected = self.select_named_wall()
            offers = self.vision.wall_offers(selected)
            self.status('wall_inspection_complete', level=self.vision.wall_level(selected),
                        prices={resource: offer[0] for resource, offer in offers.items()})
            self.deselect()
            return
        if self.mode == 'test-wall':
            storage = self.home_storage()
            if storage.free_builders < 1:
                raise GuardFailure('Wall test requires a free regular builder; paid builders excluded')
            before = storage
            requested = self.config.get('wall_test_count', 1)
            safety_limit = self.config['max_wall_upgrades_per_cycle']
            limit = min(requested, safety_limit) if requested else safety_limit
            completed = 0
            reason = 'requested_count' if requested and requested <= safety_limit else 'safety_limit'
            self.wall_session = True
            try:
                for _ in range(limit):
                    if storage.free_builders < 1:
                        reason = 'no_regular_builder'
                        break
                    if exhausted(storage, self.instance, self.config):
                        reason = 'below_configured_wall_minimums'
                        break
                    self.wall_batch_limit = limit - completed
                    upgraded = self.upgrade_wall(storage)
                    if not upgraded:
                        reason = 'selected_candidate_unaffordable_other_walls_unverified'
                        break
                    completed += int(upgraded)
                    storage = self.home_storage(live_capacities=False)
                    self.status('wall_test_progress', upgraded_walls=completed,
                                storage=asdict(storage))
                    if completed >= limit:
                        break
            finally:
                self.wall_session = False
            self.status('wall_test_complete', before=asdict(before), after=asdict(storage),
                        upgraded_walls=completed, requested_walls=requested, reason=reason)
            return
        if self.mode in ('observe', 'calibrate'):
            storage = self.home_storage(live_capacities=self.mode == 'calibrate')
            self.status('inspection_complete', mode=self.mode, storage=asdict(storage), decision=asdict(decide(storage)))
            return
        completed = 0
        failed_searches = 0
        storage = None
        interval = self.config.get('storage_check_interval', 10)
        since_check = 0
        potential_gold = potential_elixir = 0
        last_break_at = time.monotonic()
        next_break_secs = None
        active_day = datetime.now().strftime('%Y-%m-%d')
        daily_active_secs = 0.0
        last_active_mark = time.monotonic()
        last_daily_save = 0.0

        def _daily_usage_path():
            serial_key = device_file_id(self.instance.get('serial', 'default')) if isinstance(self.instance, dict) else 'default'
            base_dir = getattr(self, 'capture_dir', None)
            if base_dir is not None:
                return Path(base_dir) / 'daily_usage.json'
            return ROOT / 'runtime' / f'daily_usage_{serial_key}.json'

        def _load_daily_usage(day_str):
            try:
                p = _daily_usage_path()
                if p.is_file():
                    d = json.loads(p.read_text(encoding='utf-8'))
                    if isinstance(d, dict) and d.get('day') == day_str:
                        return max(0.0, float(d.get('active_secs') or 0.0))
            except Exception:
                pass
            return 0.0

        def _save_daily_usage(day_str, secs_val):
            try:
                p = _daily_usage_path()
                p.parent.mkdir(parents=True, exist_ok=True)
                tmp = p.with_suffix('.tmp')
                tmp.write_text(json.dumps({'day': day_str, 'active_secs': round(float(secs_val), 2)}), encoding='utf-8')
                os.replace(str(tmp), str(p))
            except Exception:
                pass

        if self.mode == 'run':
            daily_active_secs = _load_daily_usage(active_day)

        def _scheduled_sleep(seconds):
            intr = getattr(self, '_interruptible_sleep', None)
            if intr is not None:
                try:
                    intr(seconds, check_pause=True)
                    return
                except TypeError:
                    intr(seconds)
                    return
            self._sleep(seconds)

        def _pause_pending():
            ctl = getattr(self, 'controls', None)
            return ctl is not None and (ctl / 'pause').exists()

        def _bg_game():
            if self.mode != 'run':
                return
            prof = getattr(self, 'profile', None) or self.config.get('farmbot_profile', {})
            if not prof.get('background_on_break', True):
                return
            dev = getattr(self, 'device', None)
            if dev is None or not getattr(dev, 'allow_input', False):
                return
            try:
                dev.command('shell', 'input', 'keyevent', '3', timeout=8)
                self.log.info('Backgrounded game for scheduled offline break')
            except Exception:
                pass

        def _fg_game():
            if self.mode != 'run':
                return
            prof = getattr(self, 'profile', None) or self.config.get('farmbot_profile', {})
            if not prof.get('background_on_break', True):
                return
            dev = getattr(self, 'device', None)
            if dev is None or not getattr(dev, 'allow_input', False):
                return
            pkg = self.config.get('game_package', 'com.supercell.clashofclans')
            try:
                dev.command('shell', 'monkey', '-p', pkg, '-c', 'android.intent.category.LAUNCHER', '1', timeout=10)
                _scheduled_sleep(3.5)
            except Exception:
                pass

        # Optional dual-account startup stagger passed by FarmBot5 host on "Start Both"
        if self.mode == 'run':
            try:
                stagger = int(os.environ.get('FARMBOT_START_DELAY_SEC', '0') or '0')
            except ValueError:
                stagger = 0
            if stagger > 0:
                self.status('stagger_start_wait', seconds=stagger,
                            reason=f'Staggered multi-account start ({stagger}s)')
                _scheduled_sleep(stagger)
                last_active_mark = time.monotonic()

        while True:
            if cycles and completed >= cycles:
                self.status('finished', completed_cycles=completed)
                return
            # GUI22 pause boundary: discard stale cached balances after manual control.
            hook = getattr(type(self), 'pause_boundary', None)
            if hook is not None:
                resumed = hook(self, storage)
                if resumed is not None:
                    storage = resumed
                    since_check = 0
                    potential_gold = potential_elixir = 0
                    last_active_mark = time.monotonic()
            # Scheduled Quiet Hours, Daily Runtime Cap & Human-Like Breaks (run mode only, before touching game!).
            if self.mode == 'run':
                now_mono = time.monotonic()
                today = datetime.now().strftime('%Y-%m-%d')
                if today != active_day:
                    active_day = today
                    daily_active_secs = 0.0
                    _save_daily_usage(active_day, daily_active_secs)
                    last_daily_save = now_mono
                else:
                    # F5: Account full active elapsed seconds (never clamp long raids to 300s).
                    daily_active_secs += max(0.0, now_mono - last_active_mark)
                    if (now_mono - last_daily_save) >= 15.0:
                        _save_daily_usage(active_day, daily_active_secs)
                        last_daily_save = now_mono
                last_active_mark = now_mono

                prof = getattr(self, 'profile', None) or self.config.get('farmbot_profile', {})
                humanize = bool(prof.get('humanize_input', True))
                inst = getattr(self, 'instance', None)
                serial_id = inst.get('serial', '') if isinstance(inst, dict) else ''
                q_drift = daily_quiet_drift_minutes(serial_id) if humanize else 0
                q_start = prof.get('quiet_start', '')
                q_end = prof.get('quiet_end', '')
                if in_quiet_window(q_start, q_end, drift_minutes=q_drift):
                    self.status('quiet_hours_wait', quiet_start=q_start, quiet_end=q_end, drift_minutes=q_drift,
                                reason=f'Scheduled quiet hours ({q_start}-{q_end}); waiting to resume')
                    _bg_game()
                    while in_quiet_window(q_start, q_end, drift_minutes=q_drift):
                        _scheduled_sleep(60)
                        if _pause_pending():
                            break
                    if not _pause_pending():
                        _fg_game()
                    storage = None
                    since_check = 0
                    potential_gold = potential_elixir = 0
                    last_break_at = time.monotonic()
                    next_break_secs = None
                    last_active_mark = time.monotonic()
                    continue

                daily_cap = int(prof.get('daily_max_minutes', 0) or 0)
                if daily_cap > 0 and daily_active_secs >= daily_cap * 60:
                    _save_daily_usage(active_day, daily_active_secs)
                    self.status('daily_limit_reached', minutes=daily_cap,
                                reason=f'Daily farming cap ({daily_cap}m) reached; waiting for next day')
                    _bg_game()
                    while datetime.now().strftime('%Y-%m-%d') == active_day:
                        _scheduled_sleep(60)
                        if _pause_pending():
                            break
                    if not _pause_pending():
                        active_day = datetime.now().strftime('%Y-%m-%d')
                        daily_active_secs = 0.0
                        _save_daily_usage(active_day, daily_active_secs)
                        _fg_game()
                    storage = None
                    since_check = 0
                    potential_gold = potential_elixir = 0
                    last_break_at = time.monotonic()
                    next_break_secs = None
                    last_active_mark = time.monotonic()
                    continue

                brk_every = int(prof.get('break_every_minutes', 0) or 0)
                brk_dur = int(prof.get('break_duration_minutes', 15) or 15)
                if brk_every > 0:
                    if next_break_secs is None:
                        next_break_secs = brk_every * 60 * (random.uniform(0.80, 1.25) if humanize else 1.0)
                    if (time.monotonic() - last_break_at) >= next_break_secs:
                        actual_dur_secs = max(60, int(round(brk_dur * 60 * (random.uniform(0.80, 1.25) if humanize else 1.0))))
                        actual_dur_min = max(1, round(actual_dur_secs / 60))
                        self.status('human_break_wait', minutes=actual_dur_min,
                                    reason=f'Scheduled {actual_dur_min}m human-like break')
                        _bg_game()
                        _scheduled_sleep(actual_dur_secs)
                        if not _pause_pending():
                            _fg_game()
                        last_break_at = time.monotonic()
                        next_break_secs = None
                        last_active_mark = time.monotonic()
                        storage = None
                        since_check = 0
                        potential_gold = potential_elixir = 0
                        continue
            if storage is None:
                storage = self.home_storage()
            decision = decide(storage)
            if decision.action == 'stop':
                standby = bool(
                    self.config.get('farmbot_profile', {}).get('standby_full', False)
                    or getattr(self, 'profile', {}).get('standby_full', False)
                )
                if self.mode == 'run' and standby:
                    self.status(
                        'standby_waiting_builder',
                        completed_cycles=completed,
                        storage=asdict(storage),
                        reason='Storages full with 0 builders; checking again in 20m',
                    )
                    _scheduled_sleep(int(self.config.get('standby_poll_seconds', 1200)))
                    storage = None
                    since_check = 0
                    potential_gold = potential_elixir = 0
                    continue
                self.status('stopped_full_no_builder', completed_cycles=completed)
                return
            if decision.action == 'upgrade_wall':
                self.wall_session = True
                self.status('wall_session_started', storage=asdict(storage))
                wall_interrupted = False
                try:
                    remaining = self.config['max_wall_upgrades_per_cycle']
                    while remaining > 0:
                        self.wall_batch_limit = remaining
                        if storage.free_builders < 1:
                            break
                        if exhausted(storage, self.instance, self.config):
                            self.status('wall_resources_exhausted', storage=asdict(storage))
                            break
                        try:
                            upgraded = self.upgrade_wall(storage)
                        except (GuardFailure, subprocess.TimeoutExpired, OSError) as exc:
                            # Pre-confirmation connection/ADB recovery must not kill the run;
                            # post-confirmation (transaction_pending=True) always stops safely.
                            msg = str(exc)
                            recoverable_preconfirm = (
                                isinstance(exc, (subprocess.TimeoutExpired, OSError))
                                or 'Game connection dialog cleared' in msg
                                or 'Human interaction cleared' in msg
                                or 'Could not clear resource tooltip' in msg
                                or 'ADB ' in msg
                                or 'Target device is not online' in msg
                            )
                            if (not getattr(self, 'transaction_pending', False)
                                    and getattr(self, 'profile', {}).get('recovery', True)
                                    and recoverable_preconfirm):
                                self.log.warning('Pre-confirm wall connection/ADB recovery: %s', exc)
                                wall_interrupted = True
                                break
                            raise
                        if not upgraded:
                            self.status('wall_candidate_blocked', reason='Selected wall unaffordable but exhaustion not verified', storage=asdict(storage))
                            # A stale configured minimum must not make an ordinary
                            # unaffordable offer fatal. No purchase was attempted.
                            # If neither storage is full, let the normal farming
                            # decision run; do not claim global wall exhaustion.
                            if not storage.full:
                                self.status('wall_session_deferred', reason='Live candidate unaffordable; farming until storage refills', storage=asdict(storage))
                            break
                        remaining -= int(upgraded)
                        try:
                            storage = self.home_storage(live_capacities=False)
                        except (RuntimeError, subprocess.SubprocessError, OSError) as exc:
                            if (getattr(self, 'transaction_pending', False)
                                    or not getattr(self, 'profile', {}).get('recovery', True)):
                                raise
                            self.log.warning('Storage refresh after verified wall upgrade: %s', exc)
                            # Use regular storage recovery while retaining this session's budget.
                            self.wall_session = False
                            try:
                                storage = self.home_storage(live_capacities=False)
                            finally:
                                self.wall_session = True
                        since_check = 0
                        potential_gold = potential_elixir = 0
                    else:
                        self.status('wall_session_limit_reached', storage=asdict(storage))
                finally:
                    self.wall_session = False
                if wall_interrupted:
                    self.recover_battle(None, 'search')
                    storage = self.home_storage()
                    since_check = 0
                    potential_gold = potential_elixir = 0
                    continue
                if decide(storage).action == 'upgrade_wall':
                    if remaining <= 0:
                        raise GuardFailure('Wall-session safety limit reached while storage remains full')
                    raise GuardFailure('Storage remains full; no further verified affordable wall')
                continue
            self.status('before_battle', storage=asdict(storage))
            phase = 'search'
            try:
                found = self.find_opponent(decision.resource)
                if found:
                    phase = 'deploy'
                    self.deploy()
                    phase = 'return'
                    self.return_home()
            except Exception as exc:
                self.log.warning('Recoverable battle error in %s: %s',phase,exc,exc_info=True)
                outcome = self.recover_battle(decision.resource,phase)
                found = outcome == 'completed'
                self.last_loot = None  # force fresh storage after uncertain attack
            if not found:
                failed_searches += 1
                if failed_searches >= 3:
                    self.log.warning('Three unsuccessful searches; backing off and retrying')
                    self._sleep(15)
                    failed_searches=0
                self._sleep(3)
                storage = self.home_storage()
                since_check = 0
                potential_gold = potential_elixir = 0
                continue
            failed_searches = 0
            completed += 1
            since_check += 1
            loot = getattr(self, 'last_loot', None)
            if isinstance(loot, tuple) and len(loot) == 2:
                potential_gold += loot[0]
                potential_elixir += loot[1]
            else:
                # No reliable loot estimate: refresh rather than assuming headroom.
                since_check = interval
            near_full = ((storage.gold < storage.gold_capacity and
                          storage.gold + potential_gold + 1000000 >= storage.gold_capacity) or
                         (storage.elixir < storage.elixir_capacity and
                          storage.elixir + potential_elixir + 1000000 >= storage.elixir_capacity))
            # Refresh early if the visible loot could fill storage; never use stale
            # balances to authorize a wall transaction. Always read on final cycle.
            # GUI243 adaptive storage checks: keep the existing early-refresh guards.
            from storage_schedule import storage_interval_for
            adaptive_interval = storage_interval_for(storage, interval)
            refreshed = since_check >= adaptive_interval or near_full or bool(cycles and completed >= cycles)
            if refreshed:
                storage = self.home_storage()
                since_check = 0
                potential_gold = potential_elixir = 0
            self.status('cycle_complete', completed_cycles=completed, storage=asdict(storage),
                        storage_refreshed=refreshed, cycles_since_storage_check=since_check)


def worker(config, instance, mode, cycles, bot_class=Bot):
    (ROOT / 'logs').mkdir(exist_ok=True)
    logger = logging.getLogger(instance['serial'])
    logger.setLevel(logging.INFO)
    formatter = logging.Formatter('%(asctime)s [%(name)s] %(levelname)s %(message)s')
    file_handler = RotatingFileHandler(str(ROOT / 'logs' / (instance['serial'] + '.log')),
                                      maxBytes=5000000, backupCount=3, encoding='utf-8')
    for handler in (file_handler, logging.StreamHandler()):
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    bot = None
    try:
        bot = bot_class(config, instance, mode, logger)
        bot.run(cycles)
    except KeyboardInterrupt:
        if bot and bot.lock:
            bot.status('interrupted')
    except Exception as error:
        logger.exception('Stopped this instance: %s', error)
        if bot and bot.lock:
            try:
                bot.snapshot('failure')
            except Exception as capture_error:
                logger.error('Failure capture unavailable: %s', capture_error)
            bot.status('paused_error', error=str(error))
        raise SystemExit(1)
    finally:
        if bot:
            if getattr(bot, 'lock', None):
                bot.lock.close()
            if getattr(bot, 'global_lock', None):
                bot.global_lock.close()


def load_config(path):
    config = json.loads(path.read_text(encoding='utf-8'))
    serials = [item['serial'] for item in config['instances']]
    windows = [item['window'] for item in config['instances']]
    if len(serials) != len(set(serials)) or len(windows) != len(set(windows)):
        raise GuardFailure('Each instance must have a unique serial and window')
    if not all(re.fullmatch(r'emulator-\d+', serial) for serial in serials):
        raise GuardFailure('Only explicitly configured emulator serials are supported')
    for key in ('max_searches', 'max_wall_candidates', 'max_wall_upgrades_per_cycle', 'max_troop_holds'):
        if type(config[key]) is not int or not 1 <= config[key] <= 100:
            raise GuardFailure('Invalid bounded loop setting: ' + key)
    if type(config['minimum_combined_loot']) is not int or config['minimum_combined_loot'] < 0 or type(config['battle_seconds']) is not int or not 10 <= config['battle_seconds'] <= 180:
        raise GuardFailure('Invalid loot minimum or battle duration')
    if type(config['gold_reserve']) is not int or config['gold_reserve'] < 1800:
        raise GuardFailure('Keep at least one observed matchmaking fee in gold')
    if len(config['deployment_point']) != 2 or not all(0 < v < 1 for v in config['deployment_point']):
        raise GuardFailure('Invalid deployment point')
    interval = config.get('storage_check_interval', 10)
    if type(interval) is not int or not 1 <= interval <= 10:
        raise GuardFailure('storage_check_interval must be 1 through 10')
    config['wall_minimums'] = load_wall_limits(ROOT / 'wall_limits.json', serials)
    return config


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=ROOT / 'config.json')
    parser.add_argument('--mode', choices=['observe', 'calibrate', 'inspect-wall', 'test-wall', 'run'], default='observe')
    parser.add_argument('--serial', help='Run one configured instance; default runs both independently')
    parser.add_argument('--cycles', type=int, default=1, help='Completed attacks per instance; 0 repeats until stopped')
    parser.add_argument('--battle-seconds', type=int, choices=range(10,181), metavar='10-180', help='Override configured battle deadline')
    parser.add_argument('--wall-count', type=int, choices=range(0,101), metavar='0-100',
                        help='Wall-only test: 1 by default, 0 until selected wall unaffordable or safety limit')
    args = parser.parse_args()
    if args.mode == 'test-wall' and not args.serial:
        parser.error('test-wall requires an explicit --serial; it spends real resources')
    if args.wall_count is not None and args.mode != 'test-wall':
        parser.error('--wall-count is only valid with --mode test-wall')
    if args.cycles < 0:
        parser.error('--cycles must be nonnegative')
    config = load_config(args.config)
    config['wall_test_count'] = 1 if args.wall_count is None else args.wall_count
    if args.battle_seconds is not None:
        config['battle_seconds'] = args.battle_seconds
    instances = [i for i in config['instances'] if not args.serial or i['serial'] == args.serial]
    if not instances:
        parser.error('Serial is not present in config')
    if len(instances) == 1:
        worker(config, instances[0], args.mode, args.cycles)
        return
    children = []
    try:
        for instance in instances:
            process = multiprocessing.Process(target=worker, args=(config, instance, args.mode, args.cycles))
            process.start()
            children.append(process)
            time.sleep(2)
        for process in children:
            process.join()
    except KeyboardInterrupt:
        for process in children:
            if process.is_alive():
                process.terminate()
        for process in children:
            process.join()
        raise SystemExit(130)
    if any(process.exitcode for process in children):
        raise SystemExit(1)


if __name__ == '__main__':
    multiprocessing.freeze_support()
    main()
