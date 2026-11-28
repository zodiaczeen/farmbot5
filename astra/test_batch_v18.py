import unittest
from unittest.mock import MagicMock,patch
from pathlib import Path
import cv2
from astra_bot import Bot
from batch_wall import affordable, selection, control, offer, dialog
from policy import GuardFailure,Storage
from vision import Vision
ROOT=Path(__file__).resolve().parent

class BatchTests(unittest.TestCase):
    def test_budget(self):
        self.assertEqual(affordable(16510462,3000000,1800),5)
        self.assertEqual(affordable(5005344,3000000),1)
        self.assertEqual(affordable(24000000,8000000,1800),2)
        self.assertEqual(affordable(16510462,3000000,1800,3),3)
        self.assertEqual(affordable(100,8000000,1800),0)
    def test_selection_and_offer_cropped_fixture(self):
        v=Vision('tesseract');im=cv2.imread(str(ROOT/'regression_fixtures'/'batch_selection.png'))
        self.assertEqual(selection(v,im),(18,3))
        for r in ('gold','elixir'):self.assertEqual(offer(v,im,r)[0],24000000)
        for n,(lo,hi) in {'minus':(420,650),'plus10':(635,855),'plus1':(850,1070)}.items():
            self.assertTrue(lo<control(im,n)[0]<hi)
    def test_dialog_and_wrong_dialog(self):
        im=cv2.imread(str(ROOT/'regression_fixtures'/'batch_dialog_gold.png'))
        r,c,p=dialog(im);self.assertEqual((r,c),('gold',24000000));self.assertTrue(480<p[0]<820 and 400<p[1]<560)
        with self.assertRaises(GuardFailure):dialog(cv2.imread(str(ROOT/'regression_fixtures'/'end_battle.jpg')))
    def test_batch_count_integrated(self):
        b=MagicMock();b.mode='test-wall';b.config={'wall_test_count':3,'max_wall_upgrades_per_cycle':100}
        b.home_storage.side_effect=[Storage(16510462,5005344,29500000,29000000,1,294),Storage(7510462,5005344,29500000,29000000,1,294)]
        b.upgrade_wall.return_value=3
        Bot.run(b,1)
        b.upgrade_wall.assert_called_once()
        self.assertEqual(b.status.call_args.kwargs['upgraded_walls'],3)
        self.assertEqual(b.wall_batch_limit,3)
    def test_recovery_result(self):
        b=MagicMock();b.vision.home.return_value=False;b.result.return_value=True
        self.assertEqual(Bot.recover_battle(b,None,'return'),'completed');b.return_home.assert_called_once()
    def test_recovery_home_restarts(self):
        b=MagicMock();b.vision.home.return_value=True
        self.assertEqual(Bot.recover_battle(b,None,'deploy'),'retry');b.return_home.assert_not_called()
    def test_recovery_scout_resumes(self):
        b=MagicMock();b.vision.home.return_value=False;b.result.return_value=False;b.scout.return_value=True
        with patch('battle_dialog.confirmation_point',return_value=None):
            self.assertEqual(Bot.recover_battle(b,'gold','search'),'completed')
        b.find_opponent.assert_called_once_with('gold',resume=True);b.deploy.assert_called_once();b.return_home.assert_called_once()
    def test_batch_rejects_wrong_confirmation_before_spending(self):
        b=MagicMock();b.mode='test-wall';b.wall_session=True;b.config={'gold_reserve':1800}
        st=Storage(16510462,5005344,29500000,29000000,1,294)
        b.vision.builders.return_value=1;b.vision.resources.return_value={'gold':st.gold,'elixir':st.elixir,'gems':st.gems}
        with patch('batch_wall.selection',return_value=(14,3)),patch('batch_wall.offer',return_value=(9000000,(1,2,3,4))),patch('batch_wall.dialog',return_value=('elixir',9000000,(123,456))):
            with self.assertRaises(GuardFailure):Bot.upgrade_wall_batch(b,st,'selected',14,'gold',3000000,3)
        b.device.tap.assert_not_called()

if __name__=='__main__':unittest.main()
