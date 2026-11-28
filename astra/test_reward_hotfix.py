import unittest
from pathlib import Path
import cv2
from reward_recovery import reward_action
ROOT=Path(__file__).resolve().parent
class RewardHotfixTests(unittest.TestCase):
    def test_actual_two_star_chest_and_sizes(self):
        f=cv2.imread(str(ROOT/'regression_fixtures/reward_two_star_actual.png'))
        self.assertIsNotNone(f)
        for size in (None,(1920,1080),(1280,720),(960,540),(1920,1003)):
            with self.subTest(size=size):
                frame=f if size is None else cv2.resize(f,size)
                kind,(x,y)=reward_action(frame)
                self.assertEqual(kind,'chest')
                self.assertTrue(.40<x/frame.shape[1]<.60)
                self.assertTrue(.32<y/frame.shape[0]<.65)
    def test_prior_chest_and_continue(self):
        for n,k in [('reward_chest.png','chest'),('reward_last_pin_actual.png','chest'),('reward_delivered_actual.png','continue')]:
            with self.subTest(n=n):
                f=cv2.imread(str(ROOT/'regression_fixtures'/n));self.assertIsNotNone(f)
                self.assertEqual(reward_action(f)[0],k)
    def test_unrelated_screens(self):
        for n in ['gui21_normal_result.png','connection_lost.png','golden_loot.png']:
            with self.subTest(n=n):
                f=cv2.imread(str(ROOT/'regression_fixtures'/n));self.assertIsNotNone(f)
                self.assertIsNone(reward_action(f))
if __name__=='__main__':unittest.main()
