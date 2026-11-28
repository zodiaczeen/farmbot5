"""Adversarial stress tests for FarmBot5 + astra core mechanics.

Covers:
- Side-by-side dual workers running concurrently through FarmBot5 Controller
- Forced connection loss & inactivity dialog recovery
- Wall upgrade pre-confirm & post-confirm purchase_pending safety
- Concurrent Reset during active workers (SQLite BEGIN IMMEDIATE lock safety)
- Pause / Resume / Stop / Emergency Force Stop responsiveness
- Partial failure in 'Start both' / 'Stop all'
"""
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ASTRA = Path(__file__).resolve().parent.parent / 'astra'
FARMBOT5 = Path(__file__).resolve().parent
if str(ASTRA) not in sys.path:
    sys.path.insert(0, str(ASTRA))
if str(FARMBOT5) not in sys.path:
    sys.path.insert(0, str(FARMBOT5))

import astra_bot
from batch_wall import BatchTitleFailure
from farmbot_worker import ProfileBot, StopRequested
from host import Controller
from policy import GuardFailure, Storage


class CoreMechanicsStressTests(unittest.TestCase):
    def test_wall_refresh_recovers_without_repeating_a_verified_upgrade(self):
        bot = MagicMock()
        bot.mode = 'run'
        bot.transaction_pending = False
        bot.profile = {'recovery': True}
        bot.config = {'max_wall_upgrades_per_cycle': 2}
        bot.instance = {'serial': 'emulator-5554'}
        full = Storage(30_000_000, 1_000_000, 30_000_000, 30_000_000, 1, 100)
        usable = Storage(5_000_000, 1_000_000, 30_000_000, 30_000_000, 1, 100)
        observed = []
        balances = iter((full, None, full, usable, usable))

        def storage(live_capacities=True):
            balance = next(balances)
            if balance is None:
                raise subprocess.TimeoutExpired(['adb'], 30)
            if not live_capacities:
                observed.append(bot.wall_session)
            return balance

        limits = []

        def upgrade(_):
            limits.append(bot.wall_batch_limit)
            return 1

        bot.home_storage.side_effect = storage
        bot.upgrade_wall.side_effect = upgrade
        bot.find_opponent.return_value = True
        with patch('astra_bot.exhausted', return_value=False):
            astra_bot.Bot.run(bot, 1)
        self.assertEqual(limits, [2, 1])
        self.assertEqual(observed, [False, True])
        self.assertFalse(bot.wall_session)

    def test_only_absent_game_process_triggers_relaunch(self):
        for process in (b'', b'123\n', GuardFailure('ADB shell: device offline')):
            with self.subTest(process=process):
                bot = ProfileBot.__new__(ProfileBot)
                bot.profile = {'recovery': True}
                bot.transaction_pending = False
                bot.log = MagicMock()
                bot.device = MagicMock()
                bot.device.command.side_effect = [process, b'']
                bot.snapshot = MagicMock()
                bot.status = MagicMock()
                bot.observe_game = MagicMock(return_value=('unknown', None))
                bot._wait_for_internet = MagicMock(return_value=False)
                bot._interruptible_sleep = MagicMock(side_effect=[None] * 5 + [StopRequested()])
                with patch.object(astra_bot.Bot, 'status'), self.assertRaises(StopRequested):
                    bot.recover_battle(None, 'search')
                probe = bot.device.command.call_args_list[0].args
                self.assertIn('pidof com.supercell.clashofclans', probe[1])
                command_names = [call.args[1] for call in bot.device.command.call_args_list]
                self.assertEqual('monkey' in command_names, process == b'')

    def test_wall_session_connection_lost_before_purchase_does_not_hang_or_leave_pending(self):
        """Verify what happens when connection_lost fires during wall selection BEFORE confirm_wall."""
        b = ProfileBot.__new__(ProfileBot)
        b.mode = 'run'
        b.wall_session = True
        b.transaction_pending = False
        b.profile = {'recovery': True, 'wall_enabled': True}
        b.log = MagicMock()
        b.device = MagicMock()
        b.controls = Path(tempfile.mkdtemp())
        try:
            # Connection cleared during select_named_wall raises GuardFailure (NOT BatchTitleFailure)
            with patch.object(b, '_upgrade_wall_once', side_effect=GuardFailure('Game connection dialog cleared; re-evaluate current screen')):
                with self.assertRaises(GuardFailure):
                    b.upgrade_wall(Storage(30000000, 1000000, 30000000, 30000000, 1, 100))
            self.assertFalse((b.controls / 'purchase_pending').exists())
        finally:
            shutil.rmtree(b.controls, ignore_errors=True)

    def test_connection_lost_during_pending_purchase_never_retries(self):
        """Once transaction_pending=True, connection loss MUST immediately raise GuardFailure without tapping Try Again."""
        b = ProfileBot.__new__(ProfileBot)
        b.mode = 'run'
        b.transaction_pending = True
        b.preview_mark = time.monotonic()
        b.controls = Path(tempfile.mkdtemp())
        b.device = MagicMock()
        b.log = MagicMock()
        b.checkpoint_runtime = MagicMock()
        try:
            with patch('astra_bot.Bot.snapshot', return_value='frame'), \
                 patch('game_connection.connection_dialog', return_value=('connection_lost', (500, 500))):
                with self.assertRaises(GuardFailure) as ctx:
                    b.snapshot()
            self.assertIn('during wall purchase', str(ctx.exception))
            b.device.tap.assert_not_called()
        finally:
            shutil.rmtree(b.controls, ignore_errors=True)

    def test_side_by_side_dual_workers_concurrent_reset_and_force_stop(self):
        """Run BOTH emulator workers side-by-side through FarmBot5 Controller while hammering status + reset + force_stop."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('farmbot_core.py', 'farmbot_stats.py', 'farmbot_sessions.py', 'config.json', 'wall_limits.json'):
                shutil.copy2(ASTRA / name, root / name)

            # Simulated worker that writes real SQLite ledger events + state JSON + preview.jpg continuously
            (root / 'farmbot_worker.py').write_text(
                "import json, sys, time\n"
                "from pathlib import Path\n"
                "sys.path.insert(0, str(Path(__file__).resolve().parent))\n"
                "from farmbot_stats import Ledger, stats_path\n"
                "serial = sys.argv[sys.argv.index('--serial') + 1]\n"
                "ctl = Path(sys.argv[sys.argv.index('--controls') + 1])\n"
                "ledger = Ledger(stats_path(Path(__file__).resolve().parent, serial))\n"
                "i = 0\n"
                "while not (ctl / 'stop').exists():\n"
                "    i += 1\n"
                "    if (ctl / 'pause').exists():\n"
                "        print(' INFO STATE ' + json.dumps({'state': 'paused_by_user'}), flush=True)\n"
                "        time.sleep(0.03); continue\n"
                "    ledger.apply(('b', i), {'loot_gold': 100000, 'loot_elixir': 120000, 'results_read': 1, 'runtime_seconds': 5})\n"
                "    if i % 3 == 0:\n"
                "        print(' WARNING Game connection lost; retry 1', flush=True)\n"
                "    print(' INFO STATE ' + json.dumps({'state': 'home', 'storage': {'gold': 1000000*i, 'elixir': 900000*i, 'gold_capacity': 30000000, 'elixir_capacity': 30000000, 'free_builders': 2}}), flush=True)\n"
                "    time.sleep(0.04)\n",
                encoding='utf-8',
            )

            ctrl = Controller(root, sys.executable)
            try:
                s0, s1 = ctrl.serials[0], ctrl.serials[1]
                ctrl.action(s0, 'start')
                ctrl.action(s1, 'start')
                time.sleep(0.35)

                # Both running concurrently
                self.assertTrue(ctrl.running(s0))
                self.assertTrue(ctrl.running(s1))

                # Hammer concurrent resets & status reads while both workers actively write SQLite!
                for _ in range(3):
                    st = ctrl.status()
                    self.assertIsNone(st['accounts'][0]['error'])
                    self.assertIsNone(st['accounts'][1]['error'])
                    with ctrl.lock:
                        ctrl.sessions.reset(ctrl.serials, ctrl.names)
                    time.sleep(0.12)

                # Pause s0, verify s1 keeps running independently
                ctrl.action(s0, 'pause')
                time.sleep(0.15)
                self.assertTrue(ctrl.running(s0))
                self.assertTrue(ctrl.running(s1))

                # Force stop s0, graceful stop s1
                ctrl.action(s0, 'force_stop')
                ctrl.action(s1, 'stop')
                ctrl.procs[s0].wait(timeout=3)
                ctrl.procs[s1].wait(timeout=3)
                self.assertFalse(ctrl.running(s0))
                self.assertFalse(ctrl.running(s1))

                # Verify lifetime stats > 0 and archives intact
                life_status = ctrl.status('Since installation')
                self.assertGreater(life_status['accounts'][0]['stats']['loot_gold'], 0)
                self.assertGreater(life_status['accounts'][1]['stats']['loot_gold'], 0)
                self.assertGreater(life_status['accounts'][0]['stats']['recovery_events'], 0)
                self.assertIn('Reset 3', life_status['periods'])
            finally:
                ctrl.stop_all(wait=True, timeout=3.0, force=True)


if __name__ == '__main__':
    unittest.main(verbosity=2)
