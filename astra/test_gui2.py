import tempfile
import unittest
from unittest.mock import MagicMock,patch
from pathlib import Path
import cv2
import numpy as np
import time
from digit_reader import DigitReader
from loot_color import anchor,read_golden
from game_connection import connection_action
from policy import GuardFailure
from farmbot_stats import Ledger,read_totals,history,result_delta
from farmbot_core import atomic_json
from farmbot_worker import ProfileBot
from install_gui2 import patch_source
ROOT=Path(__file__).resolve().parent

class Gui2Tests(unittest.TestCase):
    def test_golden_crop(self):
        im=cv2.imread(str(ROOT/'regression_fixtures/golden_loot.png'))
        self.assertEqual(read_golden(im,DigitReader()),(1850898,1257740,23344))
    def test_golden_scaled_and_translated(self):
        im=cv2.imread(str(ROOT/'regression_fixtures/golden_loot.png'))
        for scale in (.85,1.1,1.2):
            q=cv2.resize(im,None,fx=scale,fy=scale);h,w=q.shape[:2];frame=np.zeros((1080,1920,3),np.uint8);frame[20:20+h,12:12+w]=q
            self.assertEqual(read_golden(frame,DigitReader()),(1850898,1257740,23344))
    def test_normal_capture_not_golden(self):
        im=cv2.imread(str(ROOT/'captures/emulator-5556_search_check_20261126_031948_599049.png'))
        if im is None:self.skipTest('Archived capture not present')
        self.assertIsNone(anchor(im))
    def test_game_dialog(self):
        im=cv2.imread(str(ROOT/'regression_fixtures/connection_lost.png'))
        for frame in (im,cv2.resize(im,(1920,1080))):
            x,y=connection_action(frame);self.assertAlmostEqual(x/frame.shape[1],424/1536,delta=.03);self.assertAlmostEqual(y/frame.shape[0],431/691,delta=.03)
        self.assertIsNone(connection_action(cv2.imread(str(ROOT/'regression_fixtures/victory_results.jpg'))))
    def test_migrate_and_reopen_statistics(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'statistics.json';atomic_json(p,{'loot_gold':100,'results_read':1})
            ledger=Ledger(p);self.assertTrue(ledger.apply('one',result_delta((20,30,40),(1,2,3))));self.assertFalse(ledger.apply('one',{'loot_gold':99}));Ledger(p).apply('runtime',{'runtime_seconds':60})
            t=read_totals(p);self.assertEqual(t['loot_gold'],120);self.assertEqual(t['tracked_gold'],21);self.assertEqual(t['tracked_elixir'],32);self.assertEqual(t['runtime_seconds'],60);self.assertEqual(len(history(p)),2)
    def test_snapshot_connection_recovers_then_rechecks(self):
        im=cv2.resize(cv2.imread(str(ROOT/'regression_fixtures/connection_lost.png')),(1920,1080));blank=np.zeros_like(im)
        bot=ProfileBot.__new__(ProfileBot);bot.mode='run';bot.preview_mark=time.monotonic()+100;bot.checkpoint_runtime=MagicMock();bot.transaction_pending=False;bot.connection_seq=0;bot.device=MagicMock();bot.log=MagicMock()
        with patch('astra_bot.Bot.snapshot',side_effect=[im,im,blank]),patch('astra_bot.Bot.status'),patch('farmbot_worker.time.sleep'):
            with self.assertRaisesRegex(GuardFailure,'re-evaluate'):bot.snapshot()
        bot.device.tap.assert_called_once()
    def test_connection_during_purchase_never_retries(self):
        im=cv2.resize(cv2.imread(str(ROOT/'regression_fixtures/connection_lost.png')),(1920,1080))
        bot=ProfileBot.__new__(ProfileBot);bot.mode='run';bot.preview_mark=time.monotonic()+100;bot.checkpoint_runtime=MagicMock();bot.transaction_pending=True;bot.device=MagicMock()
        with patch('astra_bot.Bot.snapshot',return_value=im):
            with self.assertRaisesRegex(GuardFailure,'wall purchase'):bot.snapshot()
        bot.device.tap.assert_not_called()
    def test_yellow_results_simulation(self):
        from farmbot_stats import read_result
        from result_reader import result_control
        im=cv2.imread(str(ROOT/'regression_fixtures/victory_results.jpg'));b=result_control(im)
        x=b.x-b.width/2;y=b.y-b.height/2;w=b.width;h=b.height
        for dy in (-3.74,-3.04,-2.34):
            c=im[int(y+(dy-.28)*h):int(y+(dy+.28)*h),int(x-.6*w):int(x+.67*w)]
            c[cv2.inRange(c,(195,195,195),(255,255,255))>0]=[45,240,255]
        self.assertEqual(read_result(im,b),((619239,1540689,10205),(369000,369000,2700)))
    def test_installer_idempotent(self):
        s=(ROOT/'astra_bot.py').read_text();self.assertEqual(patch_source(patch_source(s)),patch_source(s))
if __name__=='__main__':unittest.main()
