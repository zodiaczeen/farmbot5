import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
import numpy as np
from capture_policy import cleanup_captures, keep_capture
from install_gui247 import patch_engine, patch_worker
from astra_bot import Bot
from farmbot_worker import ProfileBot

class CaptureTests(unittest.TestCase):
    def test_labels(self):
        for label in ('failure','timeout','batch_title_retry','battle_recovery','loot_results_unverified','wall_search_limit'):
            self.assertTrue(keep_capture(label),label)
        for label in (None,'home','scout','wall_selected','loot_results','after_heroes','wall_after','returned_home'):
            self.assertFalse(keep_capture(label),label)
    def test_cleanup_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/'captures';d=root/'emulator-5554';d.mkdir(parents=True)
            routine=[d/'20261127_010101_123456_home.png',root/'emulator-5556_scout_20261127_010101_123456.png',d/'20261127_010101_123456_loot_results.png']
            keep=[d/'20261127_010101_123456_failure.png',d/'20261127_010101_123456_timeout.png',d/'20261127_010101_123456_loot_results_unverified.png',root/'manual.png',d/'stats.db',Path(tmp)/'20261127_010101_123456_home.png']
            for p in routine+keep:p.write_bytes(b'abc')
            self.assertEqual(cleanup_captures(root),(3,9,[]))
            self.assertTrue(all(p.exists() for p in keep));self.assertTrue(all(not p.exists() for p in routine))
            self.assertEqual(cleanup_captures(root),(0,0,[]))
    def test_snapshot_keeps_frames_not_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            b=MagicMock();b.capture_dir=Path(tmp);b.device.png.return_value=b'png';b.vision.frame.return_value='frame'
            self.assertEqual(Bot.snapshot(b,'scout'),'frame');self.assertEqual(list(Path(tmp).iterdir()),[])
            self.assertEqual(Bot.snapshot(b,'failure'),'frame');self.assertEqual(len(list(Path(tmp).iterdir())),1)
    def test_success_accounting_no_png(self):
        b=MagicMock();b.combat_duration.return_value=10;b.record_stats.return_value=True
        with patch('farmbot_worker.read_result',return_value=((1,2,3),(4,5,6))),patch('capture_policy.save_error_frame') as save:
            ProfileBot.account_result(b,'frame','button');save.assert_not_called();b.record_stats.assert_called_once()
    def test_unverified_accounting_saves_frame(self):
        b=MagicMock();b.combat_duration.return_value=10;b.record_stats.return_value=True
        with patch('farmbot_worker.read_result',side_effect=ValueError('OCR')),patch('capture_policy.save_error_frame') as save:
            ProfileBot.account_result(b,'frame','button');save.assert_called_once_with(b,'frame','loot_results_unverified')
    def test_bonus_failure_saved(self):
        b=MagicMock();b.combat_duration.return_value=10;b.record_stats.return_value=True
        with patch('farmbot_worker.read_result',return_value=((1,2,3),None)),patch('capture_policy.save_error_frame') as save:
            ProfileBot.account_result(b,'frame','button');save.assert_called_once()
    def test_database_failure_saved(self):
        b=MagicMock();b.combat_duration.return_value=10;b.record_stats.return_value=False
        with patch('farmbot_worker.read_result',return_value=((1,2,3),(4,5,6))),patch('capture_policy.save_error_frame') as save:
            ProfileBot.account_result(b,'frame','button');save.assert_called_once()
    def test_install_idempotent(self):
        for name,patcher in [('astra_bot.py',patch_engine),('farmbot_worker.py',patch_worker)]:
            source=Path(name).read_text();self.assertEqual(patcher(source),source)
    def test_preview_unchanged(self):
        source=Path('farmbot_worker.py').read_text();original=Path('farmbot_worker.pre_gui247.bak').read_text()
        self.assertEqual(source.split('    def snapshot(',1)[1].split('    def handle_reward(',1)[0],original.split('    def snapshot(',1)[1].split('    def handle_reward(',1)[0])
if __name__=='__main__':unittest.main()
