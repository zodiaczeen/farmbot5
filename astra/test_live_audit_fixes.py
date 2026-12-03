"""Regression tests proving EVERY live-audit and core-mechanics bug is now FIXED."""
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'astra'))
sys.path.insert(0, str(ROOT / 'FarmBot5'))

import cv2
import astra_bot
from astra_bot import Bot
from batch_wall import offer, find_upgrade_more, dialog as batch_dialog
from farmbot_stats import Ledger, read_totals
from farmbot_worker import ProfileBot, StopRequested
from game_connection import connection_action, connection_dialog
from host import Controller
from policy import GuardFailure, Storage
from test_host_unit import dispatch
from vision import Vision



def fixture_path(relative):
    if str(relative).startswith(('audit/', 'qa_audit_5_5/', 'astra/captures/')):
        return ROOT / 'astra/regression_fixtures/live_audit' / Path(relative).name
    return ROOT / relative


class LiveAuditFixedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.vision = Vision(r'C:\Program Files\Tesseract-OCR\tesseract.exe')

    def test_1_matchmaking_unavailable_detected_and_not_false_positive(self):
        frame = cv2.imread(str(fixture_path('audit/matchmaking-unavailable.png')))
        self.assertIsNotNone(frame)
        bot = ProfileBot.__new__(ProfileBot)
        bot.vision = self.vision
        bot.log = MagicMock()
        state, ctrl = bot.observe_game(frame)
        self.assertEqual(state, 'matchmaking_error')
        self.assertIsNotNone(ctrl)
        self.assertTrue(20 <= ctrl.x <= 240 and 850 <= ctrl.y <= 1070)

        # Negative check: normal home screen must NOT match matchmaking_unavailable
        home_frame = cv2.imread(str(fixture_path('audit/emulator-5554-live.png')))
        if home_frame is not None:
            self.assertIsNone(self.vision.matchmaking_unavailable(home_frame))

    def test_2_other_device_dialog_detected_and_auto_reloaded(self):
        frame = cv2.imread(str(fixture_path('audit/connection-other-device.png')))
        self.assertIsNotNone(frame)
        dlg = connection_dialog(frame)
        self.assertIsNotNone(dlg)
        self.assertEqual(dlg[0], 'other_device')
        # connection_action returns the verified RELOAD point now that auto-reload is requested
        self.assertEqual(connection_action(frame), dlg[1])

        # Worker snapshot auto-reloads when recovery=True and transaction_pending=False
        home = cv2.imread(str(fixture_path('audit/emulator-5554-live.png')))
        with tempfile.TemporaryDirectory() as tmp:
            bot = ProfileBot.__new__(ProfileBot)
            bot.controls = Path(tmp)
            bot.mode = 'run'
            bot.profile = {'recovery': True}
            bot.preview_mark = time.monotonic()
            bot.transaction_pending = False
            bot.connection_seq = 0
            bot.device = MagicMock()
            bot.log = MagicMock()
            bot.checkpoint_runtime = MagicMock()
            states = []
            with patch.object(Bot, 'snapshot', side_effect=[frame, frame, home]), \
                 patch.object(Bot, 'status', side_effect=lambda s, **kw: states.append(s)), \
                 patch.object(ProfileBot, '_pc_is_online', return_value=True), \
                 patch.object(ProfileBot, '_interruptible_sleep'):
                with self.assertRaisesRegex(GuardFailure, 'Game connection dialog cleared'):
                    bot.snapshot()
            bot.device.tap.assert_called_once()
            self.assertIn('reload', bot.device.tap.call_args.kwargs['reason'])
            self.assertIn('game_reconnecting', states)

        # Safety: if transaction_pending=True, MUST NOT tap Reload
        with tempfile.TemporaryDirectory() as tmp:
            bot = ProfileBot.__new__(ProfileBot)
            bot.controls = Path(tmp)
            bot.mode = 'run'
            bot.profile = {'recovery': True}
            bot.preview_mark = time.monotonic()
            bot.transaction_pending = True
            bot.connection_seq = 0
            bot.device = MagicMock()
            bot.log = MagicMock()
            bot.checkpoint_runtime = MagicMock()
            with patch.object(Bot, 'snapshot', return_value=frame):
                with self.assertRaisesRegex(GuardFailure, 'wall purchase'):
                    bot.snapshot()
            bot.device.tap.assert_not_called()

    def test_3_zoomed_and_dark_scenery_tooltips_and_welcome_back_dismiss(self):
        # 3a: Zoomed-in village AND Deepurock dark stone scenery both find valid dismissal points
        for rel in ('audit/zoomed-home-tooltip.png', 'qa_audit_5_5/live_dark_scenery_tooltip.png'):
            frame = cv2.imread(str(fixture_path(rel)))
            self.assertIsNotNone(frame, rel)
            pt = self.vision.recovery_ground_point(frame)
            self.assertIsNotNone(pt, rel)

        # 3b: 'Welcome Back Chief!' defense summary dialog detected and dismissed
        wb = cv2.imread(str(fixture_path('qa_audit_5_5/live_welcome_back.png')))
        self.assertIsNotNone(wb)
        hit = self.vision.welcome_back(wb)
        self.assertIsNotNone(hit)
        self.assertTrue(850 <= hit.x <= 1120 and 840 <= hit.y <= 960)
        # Negative check: normal home screen must NOT match welcome_back
        home = cv2.imread(str(fixture_path('audit/emulator-5554-live.png')))
        if home is not None:
            self.assertIsNone(self.vision.welcome_back(home))

        # 3c: Pre-confirm ADB TimeoutExpired during wall session recovers instead of dying (QA-01)
        import subprocess
        bot = MagicMock()
        bot.mode = 'run'
        bot.transaction_pending = False
        bot.profile = {'recovery': True}
        bot.config = {'max_wall_upgrades_per_cycle': 10}
        bot.instance = {'serial': 'emulator-5554'}
        full = Storage(30_000_000, 1_000_000, 30_000_000, 30_000_000, 1, 100)
        not_full = Storage(5_000_000, 1_000_000, 30_000_000, 30_000_000, 1, 100)
        bot.home_storage.side_effect = [full, not_full, not_full]
        bot.upgrade_wall.side_effect = subprocess.TimeoutExpired(cmd=['adb'], timeout=20)
        bot.find_opponent.return_value = True
        bot.last_loot = (100000, 100000)
        with patch('astra_bot.exhausted', return_value=False):
            Bot.run(bot, 1)
        bot.recover_battle.assert_called_once_with(None, 'search')

    def test_4_batch_wall_offer_reads_all_4_real_failure_captures(self):
        expected = [
            ('astra/captures/emulator-5556/20261127_063202_590225_failure.png', 8000000),
            ('astra/captures/emulator-5556/20261127_063101_441498_batch_title_retry.png', 4000000),
            ('astra/captures/emulator-5556/20261127_055648_930504_failure.png', 3000000),
            ('astra/captures/emulator-5556/20261127_053850_570590_failure.png', 15000000),
        ]
        checked = 0
        for rel, price in expected:
            p = fixture_path(rel)
            if not p.is_file():
                continue
            im = cv2.imread(str(p))
            self.assertIsNotNone(im, rel)
            for res in ('gold', 'elixir'):
                cost, _ = offer(self.vision, im, res)
                self.assertEqual(cost, price, f'{rel} {res}')
            checked += 1
        if checked == 0:
            self.skipTest('Historical Nov-27 captures pruned by 30-capture retention policy')

    def test_5_recovery_disabled_blocks_connection_retry_taps(self):
        with tempfile.TemporaryDirectory() as tmp:
            bot = ProfileBot.__new__(ProfileBot)
            bot.controls = Path(tmp)
            bot.mode = 'run'
            bot.profile = {'recovery': False}
            bot.preview_mark = time.monotonic()
            bot.transaction_pending = False
            bot.connection_seq = 0
            bot.device = MagicMock()
            bot.log = MagicMock()
            bot.checkpoint_runtime = MagicMock()
            with patch.object(Bot, 'snapshot', return_value='frame'), \
                 patch('game_connection.connection_dialog', return_value=('connection_lost', (500, 500))):
                with self.assertRaisesRegex(GuardFailure, 'disabled'):
                    bot.snapshot()
            bot.device.tap.assert_not_called()

    def test_6_wall_preconfirm_connection_error_recovers_instead_of_dying(self):
        bot = MagicMock()
        bot.mode = 'run'
        bot.transaction_pending = False
        bot.profile = {'recovery': True}
        bot.config = {'max_wall_upgrades_per_cycle': 10}
        bot.instance = {'serial': 'emulator-5554'}
        full = Storage(30_000_000, 1_000_000, 30_000_000, 30_000_000, 1, 100)
        not_full = Storage(5_000_000, 1_000_000, 30_000_000, 30_000_000, 1, 100)
        bot.home_storage.side_effect = [full, not_full, not_full]
        bot.upgrade_wall.side_effect = GuardFailure('Game connection dialog cleared; re-evaluate current screen')
        bot.find_opponent.return_value = True
        bot.last_loot = (100000, 100000)
        with patch('astra_bot.exhausted', return_value=False):
            Bot.run(bot, 1)
        bot.recover_battle.assert_called_once_with(None, 'search')
        bot.deploy.assert_called_once()

    def test_7_result_dedup_survives_worker_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ctl = root / 'controls'
            ctl.mkdir()
            stats_file = root / 'statistics.json'

            def make_bot():
                b = ProfileBot.__new__(ProfileBot)
                b.controls = ctl
                b.ledger = Ledger(stats_file)
                b.stats_battle = 0
                b.stats_result_seen = False
                b.combat_start = None
                b.combat_end = None
                b.log = MagicMock()
                return b

            b1 = make_bot()
            with patch('result_settle.settled_result', return_value=((500, 600, 10), (100, 100, 5), 'f', '')):
                b1.account_result('f', 'btn')
            self.assertEqual(read_totals(stats_file)['loot_gold'], 500)

            # Worker restarts on the same result screen -> must NOT double-count!
            b2 = make_bot()
            with patch('result_settle.settled_result', return_value=((500, 600, 10), (100, 100, 5), 'f', '')):
                b2.account_result('f', 'btn')
            self.assertEqual(read_totals(stats_file)['loot_gold'], 500)
            self.assertTrue(b2.stats_result_seen)

            # Once home is observed, receipt clears so a future identical loot CAN be counted
            b2._clear_result_receipt()
            b3 = make_bot()
            with patch('result_settle.settled_result', return_value=((500, 600, 10), (100, 100, 5), 'f', '')):
                b3.account_result('f', 'btn')
            self.assertEqual(read_totals(stats_file)['loot_gold'], 1000)

    def test_8_exclusive_lock_blocks_two_different_folders_same_device(self):
        with tempfile.TemporaryDirectory() as tmp:
            b1 = SimpleNamespace(instance={'serial': 'emulator-9998'}, lock=None, global_lock=None)
            b2 = SimpleNamespace(instance={'serial': 'emulator-9998'}, lock=None, global_lock=None)
            r1, r2 = Path(tmp) / 'copy_a', Path(tmp) / 'copy_b'
            (r1 / 'logs').mkdir(parents=True)
            (r2 / 'logs').mkdir(parents=True)
            try:
                with patch.object(astra_bot, 'ROOT', r1):
                    Bot.exclusive(b1)
                with patch.object(astra_bot, 'ROOT', r2):
                    with self.assertRaises(GuardFailure):
                        Bot.exclusive(b2)
            finally:
                for b in (b1, b2):
                    if b.lock: b.lock.close()
                    if b.global_lock: b.global_lock.close()

    def test_9_pause_honored_inside_recover_battle(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctl = Path(tmp)
            (ctl / 'pause').touch()
            bot = ProfileBot.__new__(ProfileBot)
            bot.controls = ctl
            bot.profile = {'recovery': True}
            bot.transaction_pending = False
            bot.device = MagicMock()
            bot.log = MagicMock()
            bot.snapshot = MagicMock()
            with patch.object(Bot, 'status') as st:
                def touch_stop(_):
                    (ctl / 'stop').touch()
                with patch('farmbot_worker.time.sleep', side_effect=touch_stop):
                    with self.assertRaises(StopRequested):
                        bot.recover_battle(None, 'return')
            st.assert_called_with('paused_by_user')
            bot.snapshot.assert_not_called()

    def test_10_controller_atomic_save_preflight_start_both_pause_and_python_reject(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('farmbot_core.py', 'farmbot_stats.py', 'farmbot_sessions.py', 'config.json', 'wall_limits.json'):
                shutil.copy2(ROOT / 'astra' / name, root / name)
            (root / 'farmbot_worker.py').write_text('import time\ntime.sleep(30)\n', encoding='utf-8')
            ctrl = Controller(root, sys.executable)
            s0, s1 = ctrl.serials
            auth = {'Cookie': 'fb_session=' + ctrl.token}
            try:
                # 10a: Invalid name must NOT mutate profile.json
                before = ctrl.profile(s0)['minimum_loot']
                code, _, _ = dispatch(ctrl, 'POST', '/api/profile', {'serial': s0, 'name': 'x' * 61, 'profile': {'minimum_loot': before + 123}}, headers=auth)
                self.assertEqual(code, 400)
                self.assertEqual(ctrl.profile(s0)['minimum_loot'], before)

                # 10b: Start both preflights all accounts so pending on s1 does NOT start s0
                ctrl.ctl(s1).mkdir(parents=True)
                (ctrl.ctl(s1) / 'purchase_pending').touch()
                code, _, _ = dispatch(ctrl, 'POST', '/api/action', {'serial': 'all', 'action': 'start'}, headers=auth)
                self.assertEqual(code, 400)
                self.assertFalse(ctrl.running(s0))
                self.assertFalse(ctrl.running(s1))

                # 10c: Pause distinguishes pause_requested vs acknowledged paused
                ctrl.action(s0, 'start')
                ctrl.states[s0]['state'] = 'deploy'
                ctrl.action(s0, 'pause')
                acc0 = ctrl.status()['accounts'][0]
                self.assertTrue(acc0['pause_requested'])
                self.assertFalse(acc0['paused'])
                ctrl.states[s0]['state'] = 'paused_by_user'
                self.assertTrue(ctrl.status()['accounts'][0]['paused'])
                ctrl.stop_all(wait=True, timeout=1.0, force=True)

                # 10d: set_python rejects incompatible Python unless force=True
                bad_info = {'exists': True, 'ok': False, 'path': sys.executable, 'error': 'Missing worker packages: cv2'}
                with patch('host.probe_python', return_value=bad_info):
                    with self.assertRaisesRegex(ValueError, 'cv2'):
                        ctrl.set_python(sys.executable)
            finally:
                ctrl.stop_all(wait=True, timeout=1.0, force=True)
                for p in ctrl.procs.values():
                    p.wait(timeout=3)

    def test_11_find_upgrade_more_level16_6button_and_dark_scenery_neutral_first(self):
        # Level 16 6-button Deepurock wall selection MUST detect Upgrade More via white-text mask
        l16_p = fixture_path('astra/captures/emulator-5556/20261127_210904_309091_failure.png')
        if l16_p.is_file():
            l16 = cv2.imread(str(l16_p))
            self.assertIsNotNone(l16)
            hit = find_upgrade_more(l16)
            self.assertIsNotNone(hit)
            self.assertGreaterEqual(hit.score, 0.95)
            self.assertTrue(760 <= hit.x <= 950 and 840 <= hit.y <= 945)

        # Negative frames must NOT trigger find_upgrade_more
        for rel in (
            'audit/emulator-5554-live.png',
            'qa_audit_5_5/live_5556_wallbar2.png',
            'astra/captures/emulator-5556/20261127_063202_590225_failure.png',
        ):
            p = fixture_path(rel)
            if p.is_file():
                neg = cv2.imread(str(p))
                if neg is not None:
                    self.assertIsNone(find_upgrade_more(neg), rel)

        # Dark scenery recovery_ground_point tries neutral margin (960, 36) before interior patches
        dark = cv2.imread(str(fixture_path('qa_audit_5_5/live_dark_scenery_tooltip.png')))
        self.assertIsNotNone(dark)
        self.assertEqual(self.vision.recovery_ground_point(dark), (960, 36))

        # Plural wall confirmation dialog with 10000000 Elixir must read cleanly without 0/O confusion
        dlg_p = fixture_path('astra/captures/emulator-5556/20261127_211639_146416_batch_confirmation_error.png')
        if dlg_p.is_file():
            dlg_img = cv2.imread(str(dlg_p))
            self.assertIsNotNone(dlg_img)
            res, total, pt = batch_dialog(dlg_img)
            self.assertEqual((res, total), ('elixir', 10000000))
            self.assertTrue(1000 <= pt[0] <= 1350 and 600 <= pt[1] <= 800)

    def test_12_human_override_allows_live_taps_holds_worker_and_resumes_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('farmbot_core.py', 'farmbot_stats.py', 'farmbot_sessions.py', 'config.json', 'wall_limits.json'):
                shutil.copy2(ROOT / 'astra' / name, root / name)
            (root / 'farmbot_worker.py').write_text('import time\ntime.sleep(30)\n', encoding='utf-8')
            ctrl = Controller(root, sys.executable)
            s0 = ctrl.serials[0]
            auth = {'Cookie': 'fb_session=' + ctrl.token}
            try:
                ctrl.action(s0, 'start')
                self.assertTrue(ctrl.running(s0))

                # Tapping emulator while worker is running MUST succeed (no 'Stop worker' error!) and set human_hold
                with patch.object(ctrl, '_get_touch_driver') as driver:
                    driver.return_value.tap.return_value = (959, 539)
                    code, _, _ = dispatch(ctrl, 'POST', '/api/emulator-tap', {'serial': s0, 'x': 0.5, 'y': 0.5}, headers=auth)
                self.assertEqual(code, 200)
                self.assertGreater(ctrl.human_hold_remaining(s0), 5.0)
                self.assertGreater(ctrl.status()['accounts'][0]['human_hold'], 5.0)

                # Manual release clears human_hold immediately
                code, _, _ = dispatch(ctrl, 'POST', '/api/release-human', {'serial': s0}, headers=auth)
                self.assertEqual(code, 200)
                self.assertEqual(ctrl.human_hold_remaining(s0), 0.0)

                # Safety guard: if purchase_pending is live, taps MUST still be blocked
                (ctrl.ctl(s0) / 'purchase_pending').write_text('pending', encoding='utf-8')
                code, _, _ = dispatch(ctrl, 'POST', '/api/emulator-tap', {'serial': s0, 'x': 0.5, 'y': 0.5}, headers=auth)
                self.assertEqual(code, 400)
                (ctrl.ctl(s0) / 'purchase_pending').unlink()
            finally:
                ctrl.stop_all(wait=True, timeout=1.0, force=True)

        # Verify ProfileBot._wait_for_human pauses, emits paused_human + resuming_after_human, and aborts stale frame
        with tempfile.TemporaryDirectory() as tmp:
            ctl = Path(tmp)
            (ctl / 'human_hold').write_text(f'{time.time() + 0.35:.3f}', encoding='utf-8')
            bot = ProfileBot.__new__(ProfileBot)
            bot.controls = ctl
            bot.transaction_pending = False
            bot._ld_window_titles = set()
            bot.log = MagicMock()
            states = []
            with patch.object(Bot, 'status', side_effect=lambda st, **kw: states.append(st)):
                with self.assertRaisesRegex(GuardFailure, 'Human interaction cleared'):
                    bot._wait_for_human(abort_stale_frame=True)
            self.assertIn('paused_human', states)
            self.assertIn('resuming_after_human', states)

    def test_13_connection_error_offline_wait_and_inactivity_variants(self):
        # 13a: Real 1920x1080 capture of "Connection error / Unable to connect with the server... / TRY AGAIN"
        conn_err = None
        ce_p = fixture_path('astra/captures/emulator-5554/20261128_154219_436604_battle_recovery.png')
        if ce_p.is_file():
            conn_err = cv2.imread(str(ce_p))
            self.assertIsNotNone(conn_err)
            dlg = connection_dialog(conn_err)
            self.assertIsNotNone(dlg)
            self.assertEqual(dlg[0], 'connection_error')
            self.assertTrue(500 <= dlg[1][0] <= 630 and 600 <= dlg[1][1] <= 660, f'Unexpected TRY AGAIN point: {dlg}')

        # 13b: Negative checks — normal home, welcome back, loading screen, matchmaking error must NEVER trigger
        for rel in (
            'audit/emulator-5554-live.png',
            'audit/matchmaking-unavailable.png',
            'qa_audit_5_5/live_welcome_back.png',
            'astra/captures/emulator-5554/20261128_154027_701166_battle_recovery.png',
            'astra/captures/emulator-5556/20261128_001851_099772_failure.png',
        ):
            neg = cv2.imread(str(fixture_path(rel)))
            if neg is not None:
                self.assertIsNone(connection_dialog(neg), f'False positive on {rel}')

        # 13c: Inactivity dialogs with RELOAD, RELOAD GAME, AND TRY AGAIN cyan buttons all match
        import numpy as np
        tpl_dir = ROOT / 'astra/templates'
        it = cv2.imread(str(tpl_dir / 'inactivity_title.png'))
        ib = cv2.imread(str(tpl_dir / 'inactivity_body.png'))
        for btn_file in ('other_device_reload.png', 'inactivity_reload.png', 'connection_error_try_again.png'):
            ba = cv2.imread(str(tpl_dir / btn_file))
            canvas = np.full((691, 1536, 3), 66, dtype=np.uint8)
            canvas[280:280+it.shape[0], 400:400+it.shape[1]] = it
            canvas[320:320+ib.shape[0], 400:400+ib.shape[1]] = ib
            canvas[395:395+ba.shape[0], 400:400+ba.shape[1]] = ba
            full = cv2.resize(canvas, (1920, 1080))
            res = connection_dialog(full)
            self.assertIsNotNone(res, f'Missed inactivity variant {btn_file}')
            self.assertEqual(res[0], 'inactivity', f'Wrong kind for {btn_file}: {res}')

        # 13d: Offline internet pauses in waiting_internet without tapping, then auto-taps TRY AGAIN once online
        home = cv2.imread(str(fixture_path('audit/emulator-5554-live.png')))
        with tempfile.TemporaryDirectory() as tmp:
            bot = ProfileBot.__new__(ProfileBot)
            bot.controls = Path(tmp)
            bot.mode = 'run'
            bot.profile = {'recovery': True}
            bot.preview_mark = time.monotonic()
            bot.transaction_pending = False
            bot.connection_seq = 0
            bot.device = MagicMock()
            bot.log = MagicMock()
            bot.checkpoint_runtime = MagicMock()
            if conn_err is None:
                return
            states = []
            # _pc_is_online sequence: False (entry check), False (while loop), False (while loop), True (online!), True (pre-tap check)
            online_seq = iter([False, False, False, True, True])
            with patch.object(Bot, 'snapshot', side_effect=[conn_err, conn_err, home]), \
                 patch.object(Bot, 'status', side_effect=lambda s, **kw: states.append(s)), \
                 patch.object(ProfileBot, '_pc_is_online', side_effect=lambda *a, **kw: next(online_seq)), \
                 patch.object(ProfileBot, '_interruptible_sleep') as slp:
                with self.assertRaisesRegex(GuardFailure, 'Game connection dialog cleared'):
                    bot.snapshot()
            self.assertIn('waiting_internet', states)
            self.assertIn('game_reconnecting', states)
            self.assertNotIn('paused_error', states)
            self.assertEqual(slp.call_count, 2)  # waited 2 offline ticks, ZERO backoff after internet restored!
            bot.device.tap.assert_called_once()
            tx, ty = bot.device.tap.call_args[0]
            self.assertTrue(500 <= tx <= 630 and 600 <= ty <= 660)

    def test_14_live_capacities_default_and_royal_champion_builtin(self):
        import inspect, numpy as np
        from farmbot_heroes import references, find_heroes
        from farmbot_core import default_profile
        from policy import decide

        # 14a: ProfileBot.home_storage MUST default to live_capacities=True
        sig = inspect.signature(ProfileBot.home_storage)
        self.assertIs(sig.parameters['live_capacities'].default, True)

        # Verify policy with 29.5M/29.5M gold & 7.4M/29.5M elixir & 0 builders -> elixir-only farming
        st = Storage(29_500_000, 7_400_000, 29_500_000, 29_500_000, 0, 36)
        self.assertEqual(decide(st).action, 'farm')
        self.assertEqual(decide(st).resource, 'elixir')
        # With 1 free builder -> immediately upgrades walls
        st_b = Storage(29_500_000, 7_400_000, 29_500_000, 29_500_000, 1, 36)
        self.assertEqual(decide(st_b).action, 'upgrade_wall')
        # With both full & 0 builders -> stops
        st_full = Storage(29_500_000, 29_500_000, 29_500_000, 29_500_000, 0, 36)
        self.assertEqual(decide(st_full).action, 'stop')

        # 14b: Built-in Royal Champion template detects Royal Champion in battle & has 0 false positives on home
        refs = references(ROOT / 'astra', 'emulator-5554', {'hero_confidence': 0.89, 'hero_refs': []})
        self.assertTrue(any(r[0] == 'Royal Champion' and 'farm_hero_champion' in r[3] for r in refs))
        bp = fixture_path('astra/captures/emulator-5554/20261128_060030_432218_battle_recovery.png')
        if bp.is_file():
            battle = cv2.imread(str(bp))
            self.assertIsNotNone(battle)
            bright_battle = np.clip(battle.astype(np.float32) * 2.49, 0, 255).astype(np.uint8)
            found = find_heroes(bright_battle, refs)
            rc = [h for h in found if h[0] == 'Royal Champion']
            self.assertEqual(len(rc), 1)
            self.assertTrue(680 <= rc[0][4] <= 780 and 930 <= rc[0][5] <= 1050)
        home = cv2.imread(str(fixture_path('audit/emulator-5554-live.png')))
        if home is not None:
            self.assertFalse(any(h[0] == 'Royal Champion' for h in find_heroes(home, refs)))

    def test_15_items_delivered_okay_popup_detected_and_dismissed(self):
        from reward_recovery import reward_action

        # Build realistic 1920x1080 composite with the user's Items Delivered + Free Gift + blue OKAY modal
        home = cv2.imread(str(fixture_path('audit/emulator-5554-live.png')))
        self.assertIsNotNone(home)
        # Negative check: normal home screen must NOT trigger items_okay
        self.assertIsNone(reward_action(home))

        # Construct realistic 1920x1080 screen matching observed Supercell Store modal box (485..1435, 252..828)
        tpl_title = cv2.imread(str(ROOT / 'astra/templates/reward_items_delivered_title.png'))
        tpl_okay = cv2.imread(str(ROOT / 'astra/templates/reward_items_okay.png'))
        self.assertIsNotNone(tpl_title)
        self.assertIsNotNone(tpl_okay)
        composite = (home.astype('float32') * 0.4).astype('uint8')
        composite[252:828, 485:1435] = 255
        t_scaled = cv2.resize(tpl_title, (240, 32))
        composite[272:304, 840:1080] = t_scaled
        o_scaled = cv2.resize(tpl_okay, (190, 84))
        composite[710:794, 865:1055] = o_scaled

        hit = reward_action(composite)
        self.assertIsNotNone(hit)
        self.assertEqual(hit[0], 'items_okay')
        self.assertTrue(865 <= hit[1][0] <= 1055 and 710 <= hit[1][1] <= 794, f'Unexpected OKAY pt: {hit}')

        # Verify ProfileBot.handle_reward taps OKAY cleanly and clears the popup
        bot = ProfileBot.__new__(ProfileBot)
        bot.reward_blocked = False
        bot.device = MagicMock()
        bot.log = MagicMock()
        with patch.object(Bot, 'snapshot', return_value=home):
            out = bot.handle_reward(composite)
        bot.device.tap.assert_called_once()
        self.assertIn('OKAY', bot.device.tap.call_args.kwargs['reason'])
        self.assertIs(out, home)

    def test_16_batch_wall_ignores_overlapping_clan_castle_label(self):
        from batch_wall import selection
        checked = 0
        for rel in (
            'astra/captures/emulator-5556/20261128_190223_558932_batch_title_retry.png',
            'astra/captures/emulator-5556/20261128_190316_826909_batch_title_retry.png',
            'astra/captures/emulator-5556/20261128_190318_747276_batch_title_retry.png',
        ):
            p = fixture_path(rel)
            if not p.is_file():
                continue
            im = cv2.imread(str(p))
            self.assertIsNotNone(im, rel)
            level, count = selection(self.vision, im)
            self.assertEqual((level, count), (15, 1), rel)
            checked += 1
        if checked == 0:
            self.skipTest('Historical batch_title_retry captures pruned by 30-capture retention policy')

    def test_17_batch_plus1_green_control_verified_on_level15_failure(self):
        from batch_wall import control
        p = fixture_path('astra/captures/emulator-5556/20261129_015328_913977_failure.png')
        if not p.is_file():
            self.skipTest('Historical plus1 capture pruned by 30-capture retention policy')
        im = cv2.imread(str(p))
        self.assertIsNotNone(im)
        pt = control(im, 'plus1')
        self.assertTrue(950 <= pt[0] <= 1030 and 795 <= pt[1] <= 865, f'Unexpected plus1 pt: {pt}')

    def test_18_attack_cooldown_detected_and_waits_cleanly(self):
        import numpy as np
        home = cv2.imread(str(fixture_path('audit/emulator-5554-live.png')))
        self.assertIsNotNone(home)
        self.assertIsNone(self.vision.attack_cooldown(home))

        # Build realistic 1920x1080 battle card with gray 'Attack available in: 1m 10s' button
        frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        frame[725:860, 60:530] = (175, 175, 175)
        cv2.putText(frame, 'Attack available in:', (95, 780), cv2.FONT_HERSHEY_SIMPLEX, 1.15, (255, 255, 255), 3)
        cv2.putText(frame, '1m 10s', (210, 832), cv2.FONT_HERSHEY_SIMPLEX, 1.15, (255, 255, 255), 3)
        detected = self.vision.attack_cooldown(frame)
        self.assertIsNotNone(detected)
        self.assertIn('attack', detected.lower())

        # Verify start_search waits on cooldown without throwing timeout
        bot = Bot.__new__(Bot)
        bot.vision = MagicMock()
        bot.vision.require_home = MagicMock()
        bot.vision.attack_cooldown.side_effect = ['Attack available in: 1m 10s', None]
        bot.vision.matchmaking_unavailable.return_value = None
        bot.vision.match.return_value = None
        bot.tap_match = MagicMock()
        bot.status = MagicMock()
        bot._sleep = MagicMock()
        bot.scout = MagicMock(return_value=True)
        bot.snapshot = MagicMock(side_effect=[home, frame, 'menu_ready', 'scout_ready'])
        bot.match_any = MagicMock(side_effect=['battle_btn', None, 'find_btn', 'find_btn'])
        bot.start_search()
        states = [c.args[0] for c in bot.status.call_args_list]
        self.assertIn('waiting_attack_cooldown', states)
        bot._sleep.assert_any_call(20)

    def test_19_items_delivered_carousel_next_and_close_x(self):
        from reward_recovery import reward_action

        home = cv2.imread(str(fixture_path('audit/emulator-5554-live.png')))
        tpl_title = cv2.imread(str(ROOT / 'astra/templates/reward_items_delivered_title.png'))
        tpl_okay = cv2.imread(str(ROOT / 'astra/templates/reward_items_okay.png'))
        self.assertIsNotNone(home)
        self.assertIsNotNone(tpl_title)
        self.assertIsNotNone(tpl_okay)

        # Slide 1: Items Delivered modal with blue 'NEXT' link (no OKAY pill)
        slide1 = (home.astype('float32') * 0.4).astype('uint8')
        slide1[252:828, 485:1435] = 255
        slide1[272:304, 840:1080] = cv2.resize(tpl_title, (240, 32))
        cv2.putText(slide1, 'NEXT', (900, 765), cv2.FONT_HERSHEY_SIMPLEX, 1.5, (235, 130, 20), 4)
        hit1 = reward_action(slide1)
        self.assertIsNotNone(hit1)
        self.assertEqual(hit1[0], 'items_next')

        # Slide 2: Items Delivered modal with top-right dark 'X' close button only
        slide2 = (home.astype('float32') * 0.4).astype('uint8')
        slide2[252:828, 485:1435] = 255
        slide2[272:304, 840:1080] = cv2.resize(tpl_title, (240, 32))
        cv2.line(slide2, (1375, 270), (1405, 300), (40, 40, 40), 5)
        cv2.line(slide2, (1405, 270), (1375, 300), (40, 40, 40), 5)
        hit2 = reward_action(slide2)
        self.assertIsNotNone(hit2)
        self.assertEqual(hit2[0], 'items_next')

        # Slide 3: Final OKAY slide
        slide3 = (home.astype('float32') * 0.4).astype('uint8')
        slide3[252:828, 485:1435] = 255
        slide3[272:304, 840:1080] = cv2.resize(tpl_title, (240, 32))
        slide3[710:794, 865:1055] = cv2.resize(tpl_okay, (190, 84))

        bot = ProfileBot.__new__(ProfileBot)
        bot.reward_blocked = False
        bot.device = MagicMock()
        bot.log = MagicMock()
        with patch.object(Bot, 'snapshot', side_effect=[slide3, home]):
            out = bot.handle_reward(slide1)
        self.assertEqual(bot.device.tap.call_count, 2)
        self.assertIs(out, home)

    def test_20_standby_full_profile_validation_and_overnight_loop(self):
        import json
        from farmbot_core import default_profile, validate_profile
        from astra_bot import Storage

        cfg = json.loads((ROOT / 'astra/config.json').read_text(encoding='utf-8'))
        limits = json.loads((ROOT / 'astra/wall_limits.json').read_text(encoding='utf-8'))
        prof = default_profile(cfg, limits, 'emulator-5554')
        self.assertIn('standby_full', prof)
        self.assertFalse(prof['standby_full'])

        # Backward compatibility: legacy profile dict without standby_full still validates
        legacy = dict(prof)
        legacy.pop('standby_full')
        self.assertFalse(validate_profile(legacy)['standby_full'])
        prof['standby_full'] = True
        self.assertTrue(validate_profile(prof)['standby_full'])

        # Bot.run enters standby_waiting_builder when full & 0 builders with standby_full=True
        bot = Bot.__new__(Bot)
        bot.mode = 'run'
        bot.instance = {'serial': 'emulator-5554', 'name': 'test'}
        bot.config = {'storage_check_interval': 5, 'standby_poll_seconds': 1200, 'farmbot_profile': {'standby_full': True}}
        bot.profile = {'standby_full': True}
        bot.exclusive = MagicMock()
        bot.device = MagicMock()
        bot.log = MagicMock()
        bot.status = MagicMock()
        full_st = Storage(29_500_000, 29_500_000, 29_500_000, 29_500_000, 0, 50)
        bot.home_storage = MagicMock(return_value=full_st)
        bot._sleep = MagicMock(side_effect=StopRequested())
        with self.assertRaises(StopRequested):
            bot.run(0)
        states = [c.args[0] for c in bot.status.call_args_list]
        self.assertIn('standby_waiting_builder', states)
        bot._sleep.assert_called_once_with(1200)

    def test_21_wall_rings_batch_layout_gems_crop_and_ldplayer_promo_real_captures(self):
        from batch_wall import currency_pair, control
        from reward_recovery import reward_action

        # 21a: 5554 Wall Ring 5-button layout (gold x=1036) must verify cleanly without Unrecognized batch layout
        with self.subTest('historical wall-ring capture'):
            if not fixture_path('astra/captures/emulator-5554/20261130_110250_153769_failure.png').is_file():
                self.skipTest('Historical wall-ring capture is absent from both checkouts')
            im_ring = cv2.imread(str(fixture_path('astra/captures/emulator-5554/20261130_110250_153769_failure.png')))
            self.assertIsNotNone(im_ring)
            markers, layout = currency_pair(im_ring)
            self.assertEqual(layout, 4)
            p1 = control(im_ring, 'plus1')
            self.assertTrue(720 <= p1[0] <= 860 and 780 <= p1[1] <= 920, f'Unexpected Wall-Ring plus1 pt: {p1}')

        # 21b: 5556 Gems HUD crops (previously Invalid numeric text alignment) now read 292 cleanly
        for rel in (
            'astra/captures/emulator-5556/20261130_161619_477906_failure.png',
            'astra/captures/emulator-5556/20261130_165050_458212_failure.png',
        ):
            im = cv2.imread(str(fixture_path(rel)))
            self.assertIsNotNone(im, rel)
            res = self.vision.resources(im)
            self.assertEqual(res['gems'], 292, rel)

        # 21c: Real LDPlayer Top-Up promotion popup is detected and returns exact top-right X button
        promo = cv2.imread(str(fixture_path('astra/captures/emulator-5556/20261201_105222_299603_battle_recovery.png')))
        self.assertIsNotNone(promo)
        hit = reward_action(promo)
        self.assertIsNotNone(hit)
        self.assertEqual(hit[0], 'ldplayer_promo')
        self.assertTrue(1430 <= hit[1][0] <= 1490 and 175 <= hit[1][1] <= 225, f'Unexpected promo X pt: {hit}')

        # Normal home screen must NOT trigger ldplayer_promo
        home = cv2.imread(str(fixture_path('audit/emulator-5554-live.png')))
        if home is not None:
            self.assertIsNone(reward_action(home))

    def test_22_atomic_sqlite_receipt_and_safe_autocollect_rejects_plain_circle(self):
        import numpy as np
        from farmbot_stats import Ledger, read_totals

        # Bug 7: Crash between SQLite commit and file receipt write cannot double-count a raid!
        with tempfile.TemporaryDirectory() as tmp:
            stats_file = Path(tmp) / 'statistics.json'
            receipt = '{"bonus":[100,100,5],"loot":[500,600,10]}'
            l1 = Ledger(stats_file)
            self.assertTrue(l1.apply(('battle', 1), {'loot_gold': 500, 'results_read': 1}, receipt=receipt))
            # Simulated restart with brand-new session UUID and NO json receipt file on disk
            l2 = Ledger(stats_file)
            self.assertFalse(l2.apply(('battle', 1), {'loot_gold': 500, 'results_read': 1}, receipt=receipt))
            self.assertEqual(read_totals(stats_file)['loot_gold'], 500)
            # Clearing receipt on returning home allows future identical raid to count
            l2.clear_receipt()
            self.assertTrue(l2.apply(('battle', 2), {'loot_gold': 500, 'results_read': 1}, receipt=receipt))
            self.assertEqual(read_totals(stats_file)['loot_gold'], 1000)

        # Bug 3: Plain yellow circle on green grass must NOT trigger an auto-collect tap
        fake_home = np.full((1080, 1920, 3), (45, 130, 55), dtype=np.uint8)
        cv2.circle(fake_home, (900, 450), 16, (20, 235, 250), -1)
        bot = ProfileBot.__new__(ProfileBot)
        bot.profile = {'auto_collect': True}
        bot.vision = MagicMock()
        bot.vision.home.return_value = True
        bot.device = MagicMock()
        bot.log = MagicMock()
        bot.snapshot = MagicMock(return_value=fake_home)
        bot.maybe_collect_resources()
        bot.device.tap.assert_not_called()

    def test_23_v544_highlights_index_sqlite_failure_quiet_hours_and_de_stall(self):
        import json as _json
        import tempfile
        import numpy as np
        from unittest.mock import MagicMock, patch
        import farmbot_worker
        from farmbot_worker import ProfileBot, StopRequested
        from astra_bot import Bot

        # 1. Highlights write highlights.json index and keep strictly top 5 JPEGs
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            bot = ProfileBot.__new__(ProfileBot)
            bot.instance = {'serial': 'emulator-5554'}
            bot.log = MagicMock()
            frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
            with patch.object(farmbot_worker, 'ROOT', td):
                for i in range(6):
                    bot._record_highlight(frame, (300_000 + i * 50_000, 300_000, 5000), (100_000, 100_000, 500))
                idx = td / 'best_raids' / 'emulator-5554' / 'highlights.json'
                self.assertTrue(idx.is_file(), 'highlights.json must be written!')
                entries = _json.loads(idx.read_text(encoding='utf-8'))
                self.assertEqual(len(entries), 5)
                jpgs = list((td / 'best_raids' / 'emulator-5554').glob('*.jpg'))
                self.assertEqual(len(jpgs), 5)

        # 2. Failed SQLite write must NOT be treated as duplicate (saves diagnostic screenshot)
        bot = ProfileBot.__new__(ProfileBot)
        bot.ledger = MagicMock()
        bot.ledger.apply.side_effect = RuntimeError('database is locked')
        bot.log = MagicMock()
        bot.stats_battle = 1
        bot.stats_result_seen = False
        bot.combat_duration = MagicMock(return_value=30)
        bot._matches_result_receipt = MagicMock(return_value=False)
        bot._save_result_receipt = MagicMock()
        bot._record_highlight = MagicMock()
        with patch('farmbot_worker.read_result', return_value=((700_000, 700_000, 4000), (100_000, 100_000, 500))), \
             patch('capture_policy.save_error_frame') as mock_save:
            bot.account_result('frame', 'button')
            self.assertFalse(bot.stats_result_seen)
            mock_save.assert_called_once()
            bot._save_result_receipt.assert_not_called()

        # 3. Quiet hours at startup must NOT call home_storage(), and Pause interrupts quiet sleep
        with tempfile.TemporaryDirectory() as tmp:
            ctl = Path(tmp)
            bot = ProfileBot.__new__(ProfileBot)
            bot.mode = 'run'
            bot.controls = ctl
            bot.instance = {'serial': 'emulator-5554', 'name': 'test'}
            bot.config = {'storage_check_interval': 5, 'farmbot_profile': {'quiet_start': '00:00', 'quiet_end': '23:59'}}
            bot.profile = {'quiet_start': '00:00', 'quiet_end': '23:59'}
            bot.exclusive = MagicMock()
            bot.device = MagicMock()
            bot.log = MagicMock()
            bot.status = MagicMock()
            bot.home_storage = MagicMock(side_effect=AssertionError('home_storage must not run during quiet hours!'))
            bot.reconcile = MagicMock()
            bot.reward_blocked = False
            bot.transaction_pending = False

            def _fake_sleep(secs, check_pause=False):
                if not (ctl / 'pause').exists():
                    (ctl / 'pause').touch()
                    return
                raise StopRequested()

            def _fake_pause(self_bot, st):
                if (ctl / 'pause').exists():
                    self_bot.status('paused_by_user')
                    raise StopRequested()
                return None

            bot._interruptible_sleep = _fake_sleep
            with patch.object(ProfileBot, 'pause_boundary', _fake_pause), \
                 patch('astra_bot.in_quiet_window', return_value=True):
                with self.assertRaises(StopRequested):
                    Bot.run(bot, 0)
            states = [c.args[0] for c in bot.status.call_args_list]
            self.assertIn('quiet_hours_wait', states)
            self.assertIn('paused_by_user', states)
            bot.home_storage.assert_not_called()

        # 4. Dark Elixir raids must NOT stall-end early when DE OCR returns None
        bot = ProfileBot.__new__(ProfileBot)
        bot.profile = {
            'early_end_battle': True, 'minimum_dark_elixir': 5000, 'improved_heroes': True,
            'siege_point': [0.5, 0.5], 'hero_point': [0.5, 0.5],
            'troop_points': [[0.5, 0.5]], 'spells': [], 'hero_abilities': False,
        }
        bot.config = {'battle_seconds': 30, 'max_troop_holds': 5, 'siege': 'siege', 'heroes': []}
        bot.refs = []
        bot.last_raid_dark_target = True
        bot.log = MagicMock()
        bot.status = MagicMock()
        bot.device = MagicMock()
        bot.vision = MagicMock()
        bot.vision.match.return_value = None
        bot.xy = lambda pt: (960, 540)
        bot.zoom_out = MagicMock()
        bot.scout = MagicMock(side_effect=[True, False])
        bot.cast_spells = MagicMock(return_value=False)
        bot.snapshot = MagicMock(return_value=np.zeros((1080, 1920, 3), dtype=np.uint8))
        bot.result = MagicMock(return_value=False)
        bot.read_battle_remaining_loot = MagicMock(return_value=(10_000, 10_000))
        bot.read_dark_elixir = MagicMock(return_value=None)
        bot.combat_start = None
        bot.combat_end = None
        clock = [0.0]
        def _adv_sleep(secs, check_pause=False):
            clock[0] += 5.0
        bot._interruptible_sleep = _adv_sleep
        badges_seq = [[(200, 900)], [(200, 900)], [], [], []]
        with patch('farmbot_worker.time.monotonic', side_effect=lambda: clock[0]), \
             patch('farmbot_worker.time.sleep'), \
             patch('army_reader.troop_badges', side_effect=badges_seq):
            bot.deploy()
        states = [c.args[0] for c in bot.status.call_args_list]
        self.assertIn('battle_wait', states)
        self.assertNotIn('early_end_battle', states)

    def test_24_v546_humanize_jitter_quiet_drift_daily_cap_and_bg_break(self):
        import datetime as _dt
        import json
        from unittest.mock import MagicMock, patch
        from astra_bot import Device, daily_quiet_drift_minutes, in_quiet_window
        from farmbot_core import default_profile, validate_profile

        # 1. New v5.4.6 profile fields default and validate cleanly (backward compatible)
        cfg = json.loads((ROOT / 'astra/config.json').read_text(encoding='utf-8'))
        limits = json.loads((ROOT / 'astra/wall_limits.json').read_text(encoding='utf-8'))
        p = default_profile(cfg, limits, 'emulator-5554')
        self.assertTrue(p['humanize_input'])
        self.assertTrue(p['background_on_break'])
        self.assertEqual(p['daily_max_minutes'], 0)
        legacy = dict(p)
        for k in ('humanize_input', 'background_on_break', 'daily_max_minutes'):
            legacy.pop(k)
        vl = validate_profile(legacy)
        self.assertTrue(vl['humanize_input'])
        self.assertTrue(vl['background_on_break'])
        self.assertEqual(vl['daily_max_minutes'], 0)

        # 2. Humanized tap & hold stay strictly within bounded safe radius and hold includes thumb micro-drift
        dev = Device('adb', 'emulator-5554', True, MagicMock())
        dev.humanize = True
        calls = []
        dev.command = lambda *a, **kw: calls.append(a)
        with patch('astra_bot.time.sleep'):
            for _ in range(15):
                dev.tap(1335, 915, 'confirm verified single wall with gold', delay=0.1)
            dev.hold(500, 500, milliseconds=2000)
        taps = [(int(c[3]), int(c[4])) for c in calls if c[1:3] == ('input', 'tap')]
        self.assertTrue(all(abs(x - 1335) <= 5 and abs(y - 915) <= 5 for x, y in taps))
        swipes = [c for c in calls if c[1:3] == ('input', 'swipe')]
        self.assertEqual(len(swipes), 1)
        sx, sy, ex, ey, ms = [int(v) for v in swipes[0][3:8]]
        self.assertNotEqual((sx, sy), (ex, ey), 'Humanized hold must include subtle thumb micro-drift')
        self.assertTrue(1600 <= ms <= 2400)

        # 3. Daily quiet drift is deterministic per day and stays within +/-18m
        d0 = _dt.datetime(2026, 12, 3, 22, 10)
        drift_a = daily_quiet_drift_minutes('emulator-5554', d0)
        self.assertTrue(-18 <= drift_a <= 18)
        self.assertEqual(drift_a, daily_quiet_drift_minutes('emulator-5554', d0))
        self.assertTrue(in_quiet_window('22:00', '06:00', _dt.datetime(2026, 12, 3, 22, 15), drift_minutes=10))
        self.assertFalse(in_quiet_window('22:00', '06:00', _dt.datetime(2026, 12, 3, 22, 5), drift_minutes=10))


if __name__ == '__main__':
    unittest.main(verbosity=2)
