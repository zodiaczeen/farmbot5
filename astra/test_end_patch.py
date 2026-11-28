"""Offline regressions for both battle endings and one-wall diagnostic mode."""
import json
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
import cv2
import pytesseract
from astra_bot import Bot
from battle_dialog import confirmation_point
from policy import Storage, GuardFailure
ROOT=Path(__file__).resolve().parent

class EndTests(unittest.TestCase):
    def test_end_battle_prompt(self):
        pytesseract.pytesseract.tesseract_cmd=json.loads((ROOT/'config.json').read_text())['tesseract']
        frame=cv2.imread(str(ROOT/'regression_fixtures'/'end_battle.jpg'))
        for img in (frame,cv2.resize(frame,(1920,1080))):
            point=confirmation_point(img)
            self.assertIsNotNone(point)
            h,w=img.shape[:2]
            self.assertTrue(.54*w<point[0]<.74*w and .54*h<point[1]<.72*h)

    def test_already_open_confirmation_then_result_then_home(self):
        b=MagicMock(); b.snapshot.side_effect=['dialog','capture','dialog','home_capture']
        b.vision.home.side_effect=lambda f:f=='home'
        b.result.side_effect=lambda f:'home_button' if f=='result' else None
        b.wait_for.side_effect=['result','home']
        with patch('battle_dialog.confirmation_point',return_value=(1229,674)):
            Bot.return_home(b)
        b.device.tap.assert_called_once_with(1229,674,reason='confirm verified battle ending',delay=2)
        b.tap_match.assert_called_once_with('home_button','return home',3)
        self.assertEqual(b.wait_for.call_count,2)

    def test_natural_result_no_confirmation(self):
        b=MagicMock(); b.snapshot.return_value='result'; b.vision.home.return_value=False
        b.result.return_value='home_button'; b.wait_for.return_value='home'
        Bot.return_home(b)
        b.device.tap.assert_not_called()
        b.tap_match.assert_called_once_with('home_button','return home',3)

    def test_single_wall_mode(self):
        b=MagicMock(); b.mode='test-wall'; b.config={'max_wall_upgrades_per_cycle':100}
        before=Storage(30000000,10000000,30000000,30000000,1,294)
        after=Storage(22000000,10000000,30000000,30000000,1,294)
        b.home_storage.side_effect=[before,after]; b.upgrade_wall.return_value=True
        Bot.run(b,0)
        b.upgrade_wall.assert_called_once_with(before)
        b.find_opponent.assert_not_called()
        self.assertFalse(b.wall_session)
        self.assertEqual(b.status.call_args.args[0],'wall_test_complete')

    def test_wall_test_rejects_ineligible_account(self):
        for sample in (Storage(30000000,10000000,30000000,30000000,0,294),Storage(20000000,10000000,30000000,30000000,0,294)):
            b=MagicMock(); b.mode='test-wall'; b.config={'max_wall_upgrades_per_cycle':100}; b.home_storage.return_value=sample
            with self.assertRaises(GuardFailure): Bot.run(b,1)
            b.upgrade_wall.assert_not_called()

if __name__=='__main__':unittest.main()
