"""Offline tests for the wall confirmation title punctuation regression."""
import unittest
from pathlib import Path
import cv2
import json
from vision import Vision
from policy import GuardFailure, Storage, check_wall_purchase

ROOT = Path(__file__).resolve().parent

class WallTitleTests(unittest.TestCase):
    def setUp(self):
        self.v = Vision(json.loads((ROOT / 'config.json').read_text())['tesseract'])
        self.frame = self.v.frame((ROOT / 'regression_fixtures' / 'wall_level15_gold.png').read_bytes())

    def test_level15_question_mark_not_digit(self):
        self.assertEqual(self.v.wall_dialog(self.frame, 'gold'), (15, 3000000))

    def test_missing_question_mark_rejected(self):
        f = self.frame.copy()
        f[53:95, 1258:1286] = f[53:95, 1300:1328]
        with self.assertRaises(GuardFailure):
            self.v.wall_dialog(f, 'gold')

    def test_wrong_currency_rejected(self):
        with self.assertRaises(GuardFailure):
            self.v.wall_dialog(self.frame, 'elixir')

    def test_level_must_be_next(self):
        target, cost = self.v.wall_dialog(self.frame, 'gold')
        s = Storage(16510462, 5005344, 29500000, 29000000, 1, 294)
        kwargs = dict(storage=s, resource='gold', cost=cost, target_level=target, currency='gold', instant=True, premium=False, manual_test_authorized=True)
        check_wall_purchase(selected_level=14, **kwargs)
        with self.assertRaises(GuardFailure):
            check_wall_purchase(selected_level=13, **kwargs)
