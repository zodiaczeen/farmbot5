import unittest
from pathlib import Path
import cv2
from batch_wall import selection, offer, control
from vision import Vision
from policy import GuardFailure
ROOT = Path(__file__).resolve().parent

class BatchTitleRegression(unittest.TestCase):
    def setUp(self):
        self.v = Vision('tesseract')
        self.im = cv2.imread(str(ROOT/'regression_fixtures'/'batch_level14_count1.png'))
    def test_new_title(self):
        self.assertEqual(selection(self.v,self.im),(14,1))
    def test_new_controls_and_offers(self):
        for r in ('gold','elixir'):
            self.assertEqual(offer(self.v,self.im,r)[0],3000000)
        x,y=control(self.im,'plus1')
        self.assertTrue(850<x<1070 and 755<y<945)
    def test_no_count_rejected(self):
        image=self.im.copy()
        image[680:745,1150:1320]=0
        with self.assertRaises(GuardFailure): selection(self.v,image)

if __name__=='__main__': unittest.main()
