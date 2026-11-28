import unittest
import json
import pytesseract
from pathlib import Path
from unittest.mock import MagicMock
import cv2
from result_reader import result_control
from astra_bot import Bot
ROOT=Path(__file__).resolve().parent
class ResultTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pytesseract.pytesseract.tesseract_cmd=json.loads((ROOT/'config.json').read_text())['tesseract']
    def test_victory_button(self):
        im=cv2.imread(str(ROOT/'regression_fixtures'/'victory_results.jpg'))
        for frame in (im,cv2.resize(im,(1920,1080))):
            result=result_control(frame)
            self.assertIsNotNone(result)
            h,w=frame.shape[:2]
            self.assertTrue(.36*w<result.x<.53*w and .70*h<result.y<.90*h)
    def test_other_screens_rejected(self):
        for path in (ROOT/'regression_fixtures'/'end_battle.jpg', ROOT/'regression_fixtures'/'surrender.jpg', ROOT/'captures'/'emulator-5556_village_20261125_165430_029707.png',ROOT/'captures'/'emulator-5556_wall_gold_preview_20261125_165627_277452.png'):
            self.assertIsNone(result_control(cv2.imread(str(path))),str(path))
    def test_runtime_uses_new_detector(self):
        frame=cv2.imread(str(ROOT/'regression_fixtures'/'victory_results.jpg'))
        self.assertIsNotNone(Bot.result(MagicMock(),frame))
if __name__=='__main__':unittest.main()
