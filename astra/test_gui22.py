import tempfile, unittest, time
from pathlib import Path
from unittest.mock import MagicMock, patch
import cv2
import numpy as np
from farmbot_gui import FarmBot
from farmbot_worker import ProfileBot, StopRequested
from farmbot_stats import Ledger, read_totals, combat_delta, result_delta
from farmbot_core import atomic_json
from reward_recovery import reward_action
from install_gui22 import patch_source
from policy import GuardFailure, Storage
from astra_bot import Bot
ROOT=Path(__file__).resolve().parent

class Gui22Tests(unittest.TestCase):
    def test_combat_rate_preserves_legacy_and_excludes_untimed(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'statistics.json';atomic_json(p,{'loot_gold':999999,'runtime_seconds':600,'results_read':1})
            ledger=Ledger(p);loot=(1000000,2000000,30000);bonus=(200000,100000,2000)
            delta=result_delta(loot,bonus);delta.update(combat_delta(loot,bonus,60));self.assertTrue(ledger.apply('battle',delta));self.assertFalse(ledger.apply('battle',delta))
            ledger.apply('untimed',result_delta((1000000,1000000,10000),None));ledger.apply('runtime',{'runtime_seconds':600})
            t=read_totals(p);self.assertEqual(t['loot_gold'],2999999);self.assertEqual(t['combat_seconds'],60);self.assertEqual(t['runtime_seconds'],1200)
            self.assertEqual(FarmBot.rate_for(t),198000000);self.assertEqual(FarmBot.rate_for(t,'dark_elixir'),1920000)
    def test_unknown_duration_excluded_and_known_missing_time_counted(self):
        self.assertEqual(combat_delta((100,200,300),None,None),{})
        self.assertEqual(combat_delta(None,None,30),{'combat_seconds':30,'timed_missing':1})
    def test_combat_end_not_ocr_duration(self):
        b=ProfileBot.__new__(ProfileBot);b.combat_start=100;b.combat_end=None
        with patch('astra_bot.Bot.result',return_value=object()),patch('farmbot_worker.time.monotonic',return_value=160):b.result(None)
        with patch('astra_bot.Bot.result',return_value=object()),patch('farmbot_worker.time.monotonic',return_value=170):b.result(None)
        self.assertEqual(b.combat_duration(),60)
    def test_reward_scene_and_resize(self):
        im=cv2.imread(str(ROOT/'regression_fixtures/reward_chest.png'))
        for frame in (im,cv2.resize(im,(1920,1080))):
            kind,(x,y)=reward_action(frame);self.assertEqual(kind,'chest');self.assertAlmostEqual(x/frame.shape[1],.49,delta=.03)
    def test_reward_claim_crop_embedded(self):
        im=np.zeros((1080,1920,3),np.uint8);q=cv2.imread(str(ROOT/'templates/reward_claim.png'));im[700:772,900:1109]=q
        kind,(x,y)=reward_action(im);self.assertEqual(kind,'claim');self.assertAlmostEqual(x,1004,delta=8);self.assertAlmostEqual(y,736,delta=8)
    def test_reject_other_screens(self):
        for n in ('gui21_normal_result.png','wall_level15_gold.png','connection_lost.png','batch_dialog_gold.png'):
            self.assertIsNone(reward_action(cv2.imread(str(ROOT/'regression_fixtures'/n))),n)
    def test_chest_nine_taps_and_block_repeat(self):
        b=ProfileBot.__new__(ProfileBot);b.reward_blocked=False;b.device=MagicMock();b.log=MagicMock()
        with patch('reward_recovery.reward_action',return_value=('chest',(960,450))),patch('astra_bot.Bot.snapshot',return_value=None):
            with self.assertRaises(GuardFailure):b.handle_reward(None)
            with self.assertRaises(GuardFailure):b.handle_reward(None)
        self.assertEqual(b.device.tap.call_count,9)
        self.assertTrue(all(c.kwargs['delay']==.5 for c in b.device.tap.call_args_list))
    def test_reward_stops_when_scene_changes(self):
        b=ProfileBot.__new__(ProfileBot);b.reward_blocked=False;b.device=MagicMock();b.log=MagicMock()
        with patch('reward_recovery.reward_action',side_effect=[('claim',(900,700)),('chest',(960,450)),('chest',(960,450)),None,None,None,None,None]),patch('farmbot_worker.time.sleep'),patch('astra_bot.Bot.snapshot',return_value='next'),patch.object(b,'result',return_value=None):
            self.assertEqual(b.handle_reward(None),'next')
        self.assertEqual(b.device.tap.call_count,3)
    def test_resume_exited_worker_starts(self):
        with tempfile.TemporaryDirectory() as d:
            b=MagicMock();b.control_dir.return_value=Path(d);b.running.return_value=False
            FarmBot.resume(b,'emulator-5554');b.start.assert_called_once_with('emulator-5554')
    def test_stop_never_calls_resume(self):
        with tempfile.TemporaryDirectory() as d:
            b=MagicMock();p=Path(d);(p/'pause').touch();b.control_dir.return_value=p;b.running.return_value=True
            FarmBot.stop(b,'emulator-5554');self.assertTrue((p/'stop').exists());self.assertFalse((p/'pause').exists());b.resume.assert_not_called();b.start.assert_not_called()
    def test_resume_paused_reconciles_and_refreshes(self):
        with tempfile.TemporaryDirectory() as d:
            b=ProfileBot.__new__(ProfileBot);b.controls=Path(d);(b.controls/'pause').touch();b.reconcile=MagicMock();b.home_storage=MagicMock(return_value='fresh')
            with patch('astra_bot.Bot.status'),patch('farmbot_worker.time.sleep',side_effect=lambda _: (b.controls/'pause').unlink()):self.assertEqual(b.pause_boundary('old'),'fresh')
            b.reconcile.assert_called_once();b.home_storage.assert_called_once()
    def test_reconcile_non_home_uses_existing_recovery(self):
        b=ProfileBot.__new__(ProfileBot);b.transaction_pending=False;b.stats_result_seen=False;b.status=MagicMock();b.snapshot=MagicMock(return_value='frame');b.vision=MagicMock();b.vision.home.return_value=False;b.recover_battle=MagicMock()
        b.reconcile();b.recover_battle.assert_called_once_with(None,'search')
    def test_unverified_purchase_blocks_resume(self):
        with tempfile.TemporaryDirectory() as d:
            b=MagicMock();p=Path(d);(p/'purchase_pending').touch();b.control_dir.return_value=p
            with patch('farmbot_gui.messagebox.showerror') as err:FarmBot.resume(b,'emulator-5554');err.assert_called_once();b.start.assert_not_called()
    def test_hook_patch_idempotent(self):
        source=(ROOT/'astra_bot.py').read_text();self.assertEqual(patch_source(source),source)
    def test_pause_boundary_hook_replaces_stale_storage(self):
        class TestBot(Bot):
            def pause_boundary(self,storage):return self.fresh
        b=TestBot.__new__(TestBot);b.mode='run';b.config={'storage_check_interval':5};b.exclusive=MagicMock();b.device=MagicMock();b.status=MagicMock();b.home_storage=MagicMock(return_value=Storage(1000000,1000000,30000000,30000000,0,100));b.fresh=Storage(30000000,30000000,30000000,30000000,0,100);b.find_opponent=MagicMock()
        b.run(0);b.find_opponent.assert_not_called();self.assertEqual(b.status.call_args.args[0],'stopped_full_no_builder')
if __name__=='__main__':unittest.main()
