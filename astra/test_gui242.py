import unittest
from pathlib import Path
from unittest.mock import MagicMock,patch
import cv2
from farmbot_worker import ProfileBot,StopRequested
from result_reader import result_control
from policy import GuardFailure
ROOT=Path(__file__).resolve().parent
class StateRecoveryTests(unittest.TestCase):
    def bot(self):
        b=ProfileBot.__new__(ProfileBot);b.log=MagicMock();b.device=MagicMock();b.vision=MagicMock();b.vision.welcome_back.return_value=None;b.vision.matchmaking_unavailable.return_value=None;b.profile={'recovery':True};b.transaction_pending=False;b.stats_result_seen=False;b.status=MagicMock();b.snapshot=MagicMock();b.ensure_storage_home=MagicMock();b.combat_start=None;b.combat_end=None;b._wait_for_internet=MagicMock()
        return b
    def test_result_visual_without_ocr(self):
        for n in ('gui242_stuck_victory.png','gui21_normal_result.png','victory_results.jpg'):
            im=cv2.imread(str(ROOT/'regression_fixtures'/n))
            for frame in (im,cv2.resize(im,(1920,1080)),cv2.resize(im,(1280,720))):
                with patch('result_reader.pytesseract.image_to_string',return_value='') as ocr:
                    self.assertIsNotNone(result_control(frame),n);ocr.assert_not_called()
    def test_visual_rejects_other_screens(self):
        for p in (ROOT/'regression_fixtures').iterdir():
            if p.name in ('gui242_stuck_victory.png','gui21_normal_result.png','victory_results.jpg'):continue
            im=cv2.imread(str(p));
            if im is None:continue
            with patch('result_reader.pytesseract.image_to_string',return_value=''):
                self.assertIsNone(result_control(im),p.name)
    def test_result_priority(self):
        b=self.bot();b.result=MagicMock(return_value='return');self.assertEqual(b.observe_game('frame'),('result','return'));b.vision.home.assert_not_called()
    def test_detector_error_does_not_block_next_state(self):
        b=self.bot();b.result=MagicMock(side_effect=ValueError('ocr'));b.vision.home.return_value=True;self.assertEqual(b.observe_game('frame'),('home',True))
    def test_accounting_failure_does_not_block_exit(self):
        b=self.bot();b.account_result=MagicMock(side_effect=OSError('db'));b.snapshot.return_value='fresh';b.result=MagicMock(return_value='fresh control')
        with patch('astra_bot.Bot.tap_match') as tap:
            self.assertTrue(b.leave_result('original','control'));tap.assert_called_once_with('fresh control','return home',3)
        b.account_result.assert_called_once_with('original','control')
    def test_changed_frame_no_blind_tap(self):
        b=self.bot();b.stats_result_seen=True;b.result=MagicMock(return_value=None)
        with patch('astra_bot.Bot.tap_match') as tap:
            self.assertFalse(b.leave_result('old','control'));tap.assert_not_called()
    def test_already_recorded_no_duplicate(self):
        b=self.bot();b.stats_result_seen=True;b.account_result=MagicMock();b.result=MagicMock(return_value='fresh')
        with patch('astra_bot.Bot.tap_match'):b.leave_result('old','control')
        b.account_result.assert_not_called()
    def test_recovery_from_result_then_home(self):
        b=self.bot();b.observe_game=MagicMock(side_effect=[('result','button'),('home',True)]);b.exit_step=MagicMock(return_value=True)
        with patch('farmbot_worker.time.sleep'):
            self.assertEqual(b.recover_battle(None,'return'),'completed')
        b.exit_step.assert_called_once();self.assertEqual(b.snapshot.call_count,2);b.ensure_storage_home.assert_called_once()
    def test_recovery_rechecks_changed_result(self):
        b=self.bot();b.observe_game=MagicMock(side_effect=[('result','button'),('unknown',None),('result','button2'),('home',True)]);b.exit_step=MagicMock(side_effect=[False,True])
        with patch('farmbot_worker.time.sleep'):
            self.assertEqual(b.recover_battle(None,'return'),'completed')
        self.assertEqual(b.exit_step.call_count,2)
    def test_match_confirmation_not_gated_by_stale_phase(self):
        b=self.bot();b.observe_game=MagicMock(side_effect=[('match_confirmation','attack'),('home',True)])
        with patch('farmbot_worker.time.sleep'),patch('astra_bot.Bot.tap_match') as tap:
            self.assertEqual(b.recover_battle(None,'return'),'retry');tap.assert_called_once_with('attack','recover matchmaking confirmation',2)
    def test_return_home_rechecks_state(self):
        b=self.bot();b.observe_game=MagicMock(side_effect=[('result','button'),('unknown',None),('result','button2'),('home',True)]);b.exit_step=MagicMock(side_effect=[False,True])
        with patch('farmbot_worker.time.sleep'):b.return_home()
        self.assertEqual(b.exit_step.call_count,2);b.device.tap.assert_not_called()
    def test_actual_stuck_screen_recovery_integration(self):
        b=self.bot();image=cv2.imread(str(ROOT/'regression_fixtures/gui242_stuck_victory.png'));image=cv2.resize(image,(1920,1080))
        home=object();b.snapshot.side_effect=[image,image,home];b.vision.home.side_effect=lambda f:f is home
        b.account_result=MagicMock(side_effect=ValueError('unreadable loot'));b.capture_dir=ROOT/'regression_fixtures'
        with patch('farmbot_worker.time.sleep'),patch('astra_bot.Bot.tap_match') as tap,patch('cv2.imwrite',return_value=True),patch('result_reader.pytesseract.image_to_string',return_value=''):
            # Real visual detector on the two battle frames, simulated device/home.
            original=b.result
            b.result=lambda f:None if f is home else original(f)
            self.assertEqual(b.recover_battle(None,'return'),'completed')
        self.assertEqual(tap.call_count,1);control,reason,_=tap.call_args.args;self.assertEqual(reason,'return home');self.assertTrue(850<control.x<1150 and 850<control.y<1050)
        b.account_result.assert_called_once();b.ensure_storage_home.assert_called_once_with(home)
    def test_storage_recovery_always_reconciles_nonhome(self):
        b=self.bot();b.mode='run';b.wall_session=False;b.resume_initial=False;b.vision.home.return_value=False;b.reconcile=MagicMock()
        with patch('astra_bot.Bot._home_storage_once',return_value='storage') as read:
            self.assertEqual(b._home_storage_once(False),'storage');read.assert_called_once_with(False)
        b.reconcile.assert_called_once()
    def test_wall_session_does_not_run_general_recovery(self):
        b=self.bot();b.mode='run';b.wall_session=True;b.resume_initial=False;b.reconcile=MagicMock()
        with patch('astra_bot.Bot._home_storage_once',return_value='storage'):
            self.assertEqual(b._home_storage_once(False),'storage')
        b.reconcile.assert_not_called();b.snapshot.assert_not_called()
    def test_pending_purchase_blocks_recovery(self):
        b=self.bot();b.transaction_pending=True
        with self.assertRaises(GuardFailure):b.recover_battle(None,'return')
        b.snapshot.assert_not_called()
    def test_stop_interrupts_recovery(self):
        b=self.bot();b.device.connected.side_effect=StopRequested()
        with self.assertRaises(StopRequested):b.recover_battle(None,'return')
if __name__=='__main__':unittest.main()
