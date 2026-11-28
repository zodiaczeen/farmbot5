import unittest
from unittest.mock import patch
from pathlib import Path
import cv2
from vision import Vision
from policy import GuardFailure
from batch_wall import BatchTitleFailure
from wall_confirm_digits import verified_level,target_glyphs
from install_gui248 import patch_engine,patch_vision

class ConfirmTests(unittest.TestCase):
    def setUp(self):
        self.v=Vision('tesseract');self.frame=cv2.imread('regression_fixtures/wall_level15_gold.png')
        q=self.v.strict_match(self.frame,'wall_title_question',(1100,40,1340,108),.95)
        self.crop=self.frame[40:108,590:q.x-q.width//2-1]
    def test_actual_glyphs(self):self.assertEqual(target_glyphs(self.crop,self.v.digits),15)
    def test_exact_failure(self):
        with patch.object(self.v,'text',return_value='Upgrade Wall to Level 15'),patch('vision.pytesseract.image_to_string',return_value='Upgrade Wall to Level 1S'),patch.object(self.v,'number',return_value=3000000):
            self.assertEqual(self.v.wall_dialog(self.frame,'gold'),(15,3000000))
            with self.assertRaises(GuardFailure):self.v.wall_dialog(self.frame,'elixir')
    def test_numeric_disagreement(self):
        with self.assertRaises(BatchTitleFailure):verified_level('Upgrade Wall to Level 15','Upgrade Wall to Level 16',self.crop,self.v.digits)
    def test_glyph_disagreement(self):
        with self.assertRaises(BatchTitleFailure):verified_level('Upgrade Wall to Level 16','Upgrade Wall to Level 1S',self.crop,self.v.digits)
    def test_wrong_building(self):
        with self.assertRaises(BatchTitleFailure):verified_level('Upgrade Archer to Level 15','Upgrade Wall to Level 1S',self.crop,self.v.digits)
    def test_missing_digits(self):
        with self.assertRaises(BatchTitleFailure):verified_level('Upgrade Wall to Level 15','Upgrade Wall to Level 1S',self.crop*0,self.v.digits)
    def test_both_ambiguous(self):
        with self.assertRaises(BatchTitleFailure):verified_level('Upgrade Wall to Level 1S','Upgrade Wall to Level 1S',self.crop,self.v.digits)
    def test_real_dialog(self):self.assertEqual(self.v.wall_dialog(self.frame,'gold'),(15,3000000))
    def test_level20_originals(self):
        for resource,name in [('gold','emulator-5556_wall_gold_preview_20261125_165627_277452.png'),('elixir','emulator-5556_wall_elixir_preview_20261125_165659_713069.png')]:
            frame=cv2.imread('regression_fixtures/'+name)
            self.assertEqual(self.v.wall_dialog(frame,resource),(20,10000000))
    def test_install_idempotent(self):
        for name,patcher in [('vision.py',patch_vision),('astra_bot.py',patch_engine)]:
            s=Path(name).read_text();self.assertEqual(patcher(s),s)
if __name__=='__main__':unittest.main()
