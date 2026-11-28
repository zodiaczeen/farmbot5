import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
import cv2
from batch_wall import BatchTitleFailure, parse_title, selection, read_selection
from vision import Vision
from astra_bot import Bot
from policy import GuardFailure, Storage
from install_gui244 import patch_source

ROOT=Path(__file__).resolve().parent
class WallTitleTests(unittest.TestCase):
    def test_actual_count_five(self):
        image=cv2.imread(str(ROOT/'regression_fixtures'/'gui244_count5.png'))
        self.assertIsNotNone(image)
        self.assertEqual(selection(Vision('tesseract'),image),(14,5))
    def test_existing_counts(self):
        for filename,expected in [('batch_level14_count1.png',(14,1)),('batch_selection.png',(18,3))]:
            self.assertEqual(selection(Vision('tesseract'),cv2.imread(str(ROOT/'regression_fixtures'/filename))),expected)
    def test_count_confusion_only(self):
        for s in ['Wall (Level 14)x S','Wall (Level 14)x 5','Wall (Level 14) × s']:
            self.assertEqual(parse_title(s),(14,5))
        for s in ['Wall (Level S)x 5','Wall (Level 14)x SS','Wall (Level 14)x 5S','Wall (Level 14)x','Archer (Level 14)x S']:
            with self.assertRaises(BatchTitleFailure):parse_title(s)
    def test_retry_fresh_frame_no_tap(self):
        b=MagicMock();b.snapshot.return_value='fresh'
        with patch('batch_wall.selection',side_effect=[BatchTitleFailure('blur'),(14,5)]),patch('time.sleep'):
            self.assertEqual(read_selection(b,'old'),('fresh',14,5))
        b.snapshot.assert_called_once();b.device.tap.assert_not_called()
    def test_retry_bounded(self):
        b=MagicMock()
        with patch('batch_wall.selection',side_effect=BatchTitleFailure('blur')),patch('time.sleep'):
            with self.assertRaises(BatchTitleFailure):read_selection(b,'old')
        self.assertEqual(b.snapshot.call_count,2);b.device.tap.assert_not_called()
    def storage(self):return Storage(29500000,26825328,29500000,29000000,3,294)
    def bot(self):
        b=MagicMock();b.transaction_pending=False;b.profile={'recovery':True};b.home_storage.return_value=self.storage();return b
    def test_reselect_preconfirm(self):
        b=self.bot();b._upgrade_wall_once.side_effect=[BatchTitleFailure('blur'),5]
        self.assertEqual(Bot.upgrade_wall(b,self.storage()),5);b.deselect.assert_called_once();self.assertEqual(b._upgrade_wall_once.call_count,2)
    def test_never_reselect_pending_purchase(self):
        b=self.bot();b.transaction_pending=True;b._upgrade_wall_once.side_effect=BatchTitleFailure('blur')
        with self.assertRaises(BatchTitleFailure):Bot.upgrade_wall(b,self.storage())
        b.deselect.assert_not_called()
    def test_changed_balances_stop(self):
        b=self.bot();b._upgrade_wall_once.side_effect=BatchTitleFailure('blur');b.home_storage.return_value=Storage(14500000,26825328,29500000,29000000,3,294)
        with self.assertRaises(GuardFailure):Bot.upgrade_wall(b,self.storage())
        b._upgrade_wall_once.assert_called_once()
    def test_other_purchase_failure_not_retried(self):
        b=self.bot();b._upgrade_wall_once.side_effect=GuardFailure('Batch purchase outcome uncertain')
        with self.assertRaises(GuardFailure):Bot.upgrade_wall(b,self.storage())
        b.deselect.assert_not_called()
    def test_final_price_mismatch_rejected(self):
        b=self.bot();b.mode='run';b.wall_session=True;b.config={'gold_reserve':1800};st=self.storage()
        b.vision.builders.return_value=3;b.vision.resources.return_value={'gold':st.gold,'elixir':st.elixir,'gems':st.gems}
        with patch('batch_wall.selection',return_value=(14,5)),patch('batch_wall.offer',return_value=(12000000,(1,2,3,4))):
            with self.assertRaisesRegex(GuardFailure,'count times unit price'):Bot.upgrade_wall_batch(b,st,'selected',14,'gold',3000000,5)
        b.tap_region.assert_not_called();b.device.tap.assert_not_called()
    def test_install_idempotent(self):
        s=(ROOT/'astra_bot.py').read_text();self.assertEqual(patch_source(s),s)
if __name__=='__main__':unittest.main()
