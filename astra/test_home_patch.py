"""Regression checks for the stuck tooltip. No ADB or game input."""
import unittest
from pathlib import Path
from unittest.mock import MagicMock
from astra_bot import Bot
from policy import GuardFailure
from vision import Vision
ROOT = Path(__file__).resolve().parent

class HomeTests(unittest.TestCase):
    def setUp(self):
        self.v = Vision('tesseract')
        self.clean = self.v.frame((ROOT/'captures'/'emulator-5556_village_20261125_165430_029707.png').read_bytes())
        self.stuck = self.v.frame((ROOT/'captures'/'emulator-5556'/'20261126_045422_677881_home.png').read_bytes())
    def test_stuck_home_not_clean(self):
        self.assertTrue(self.v.home(self.stuck))
        self.assertEqual(self.v.resource_tooltip(self.stuck), 'gold')
        self.assertTrue(self.v.wall_selected(self.stuck))
        self.assertFalse(self.v.clean_storage_home(self.stuck))
        self.assertEqual(self.v.ui_number(self.stuck, (1585,91,1809,132)), 29500000)
        with self.assertRaisesRegex(GuardFailure, 'tooltip covers HUD'):
            self.v.resources(self.stuck)
    def test_clean_home(self):
        self.assertTrue(self.v.clean_storage_home(self.clean))
        self.assertEqual(self.v.resources(self.clean), dict(gold=16809010,elixir=13333807,gems=292))
    def test_read_only_refuses_blocked_hud(self):
        bot = MagicMock(); bot.vision = self.v; bot.device.allow_input = False
        with self.assertRaisesRegex(GuardFailure,'read-only'):
            Bot.ensure_storage_home(bot, self.stuck)
        bot.device.tap.assert_not_called()
    def test_verified_dismissal(self):
        bot = MagicMock(); bot.vision = self.v; bot.device.allow_input = True
        bot.snapshot.return_value = self.clean
        self.assertIs(Bot.ensure_storage_home(bot, self.stuck), self.clean)
        bot.device.tap.assert_called_once()
    def test_stuck_dismissal_bounded(self):
        bot = MagicMock(); bot.vision = self.v; bot.device.allow_input = True
        bot.snapshot.return_value = self.stuck
        with self.assertRaisesRegex(GuardFailure,'Could not clear'):
            Bot.ensure_storage_home(bot,self.stuck)
        self.assertEqual(bot.device.tap.call_count,3)

if __name__=='__main__':unittest.main()
