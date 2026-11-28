import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
import cv2
import numpy as np
from batch_wall import selection, glyph_count, title_mask, price_count, BatchTitleFailure
from vision import Vision
from digit_reader import DigitReader
from policy import GuardFailure
from install_gui245 import patch_source
ROOT=Path(__file__).resolve().parent
class CountTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.v=Vision('tesseract')
    def fixture(self,name):return cv2.imread(str(ROOT/'regression_fixtures'/name))
    def test_cropped_actual_six(self):
        # User's screenshot is cropped; align visible UI to nominal geometry.
        im=self.fixture('gui245_count6_crop.png')
        image=cv2.warpAffine(im,np.float32([[1.12,0,320],[0,1.12,390]]),(1920,1080))
        self.assertEqual(selection(self.v,image),(14,6))
    def test_old_screenshot_counts(self):
        for name,expected in [('gui244_count5.png',(14,5)),('batch_level14_count1.png',(14,1)),('batch_selection.png',(18,3))]:
            with self.subTest(name=name):self.assertEqual(selection(self.v,self.fixture(name)),expected)
    def test_all_synthetic_counts(self):
        dr=DigitReader(); clean=title_mask(self.v,self.fixture('batch_level14_count1.png'))
        _,_,stats,_=cv2.connectedComponentsWithStats(clean)
        parts=sorted((int(x),int(y),int(w),int(h)) for x,y,w,h,a in stats[1:] if a>=85)
        x,y,w,h=parts[-1]; prefix=clean.copy();prefix[:,x:]=0
        for n in range(1,101):
            frame=prefix.copy(); pos=x
            for ch in str(n):
                ids=np.where(dr.labels==int(ch))[0]; idx=int(ids[0]); width=int(round(dr.widths[idx]*1.5)); width=max(10,width)
                g=(cv2.resize(dr.samples[idx],(width,34))>=.5).astype(np.uint8)*255
                frame[y:y+34,pos:pos+width]=g;pos+=width+6
            with self.subTest(n=n):self.assertEqual(glyph_count(frame,dr),n)
    def test_price_exact_multiple(self):
        with patch('batch_wall.offer',return_value=(18000000,None)):
            self.assertEqual(price_count(self.v,None,'gold',3000000),6)
    def test_price_invalid(self):
        for price in (0,18000001,303000000,-3000000):
            with self.subTest(price=price),patch('batch_wall.offer',return_value=(price,None)):
                with self.assertRaises(BatchTitleFailure):price_count(self.v,None,'gold',3000000)
    def test_price_guard(self):
        with patch('batch_wall.offer',side_effect=GuardFailure('no verified offer')):
            with self.assertRaises(BatchTitleFailure):price_count(self.v,None,'gold',3000000)
    def test_fallback_on_ambiguous_glyphs(self):
        image=self.fixture('gui244_count5.png')
        with patch('batch_wall.glyph_count',side_effect=BatchTitleFailure('ambiguous')),patch('batch_wall.offer',return_value=(15000000,None)):
            self.assertEqual(selection(self.v,image,resource='gold',unit=3000000),(14,5))
    def test_wrong_level_title_never_fallback(self):
        image=self.fixture('gui244_count5.png')
        with patch('batch_wall.pytesseract.image_to_string',return_value='Archer (Level 14)x 6'),patch('batch_wall.offer') as offer:
            with self.assertRaises(BatchTitleFailure):selection(self.v,image,resource='gold',unit=3000000)
            offer.assert_not_called()
    def test_installer_idempotent(self):
        s=(ROOT/'astra_bot.py').read_text();self.assertEqual(patch_source(s),s)
if __name__=='__main__':unittest.main()
