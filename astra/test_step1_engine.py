"""Regression tests for Step 1 engine upgrade (2.4.18 + worker/wall fixes)."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import wall_confirm_digits
from batch_wall import BatchTitleFailure
from farmbot_worker import ProfileBot, StopRequested

ROOT = Path(__file__).resolve().parent


class Step1EngineTests(unittest.TestCase):
    def test_2418_modules_and_templates_present(self):
        import filter_navigation
        import game_connection
        import result_settle
        import selected_wall_digits
        import wall_price_digits
        import batch_wall

        self.assertTrue(hasattr(filter_navigation, 'prepare_wall_filters'))
        self.assertTrue(hasattr(selected_wall_digits, 'selected_level'))
        self.assertTrue(hasattr(wall_price_digits, 'read_price'))
        self.assertTrue(hasattr(result_settle, 'settled_result'))
        self.assertTrue(hasattr(game_connection, 'connection_dialog'))
        self.assertTrue(hasattr(batch_wall, 'glyph_level'))
        self.assertTrue(hasattr(batch_wall, 'currency_pair'))

        # Verify all required binary assets & templates load cleanly
        self.assertEqual(len(game_connection.inactivity_refs()), 2)
        self.assertTrue(all(im is not None for im in game_connection.inactivity_refs()))
        self.assertEqual(len(filter_navigation.templates()), 6)
        self.assertTrue((ROOT / 'selected_wall_glyphs.npz').is_file())

    def test_desktop_python_configured_and_exists(self):
        cfg_path = ROOT / 'farmbot_desktop.json'
        if not cfg_path.is_file():
            self.skipTest('Local-only farmbot_desktop.json not present')
        cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
        py_path = Path(cfg.get('python', ''))
        if not py_path.is_file():
            self.skipTest(f'Local desktop python path not present on this machine: {py_path}')
        self.assertTrue(py_path.is_file())

    def test_wall_confirm_single_s_uses_glyphs(self):
        with patch.object(wall_confirm_digits, 'target_glyphs', return_value=15) as mock_glyphs:
            level = wall_confirm_digits.verified_level(
                'Upgrade Wall to Level 15',
                'Upgrade Wall to Level 1S',
                None,
                None,
            )
            self.assertEqual(level, 15)
            mock_glyphs.assert_called_once()

    def test_wall_confirm_rejects_numeric_disagreement(self):
        with self.assertRaises(BatchTitleFailure):
            wall_confirm_digits.verified_level(
                'Upgrade Wall to Level 15',
                'Upgrade Wall to Level 16',
                None,
                None,
            )

    def test_wall_confirm_rejects_both_ambiguous(self):
        with self.assertRaises(BatchTitleFailure):
            wall_confirm_digits.verified_level(
                'Upgrade Wall to Level 1S',
                'Upgrade Wall to Level 1S',
                None,
                None,
            )

    def test_wall_confirm_rejects_glyph_mismatch(self):
        with patch.object(wall_confirm_digits, 'target_glyphs', return_value=18):
            with self.assertRaises(BatchTitleFailure):
                wall_confirm_digits.verified_level(
                    'Upgrade Wall to Level 15',
                    'Upgrade Wall to Level 1S',
                    None,
                    None,
                )

    def test_interruptible_sleep_stops_immediately(self):
        with tempfile.TemporaryDirectory() as tmp:
            controls = Path(tmp)
            bot = SimpleNamespace(
                controls=controls,
                transaction_pending=False,
                _wait_for_human=lambda *a, **k: None,
            )
            (controls / 'stop').touch()
            with self.assertRaises(StopRequested):
                ProfileBot._interruptible_sleep(bot, 30)

            # Must not interrupt when a purchase is pending
            bot.transaction_pending = True
            ProfileBot._interruptible_sleep(bot, 0.05)

    def test_result_settle_requires_stability(self):
        from result_settle import settled_result
        frames = [((100, 200, 30), (10, 20, 3)), ((100, 200, 30), (10, 20, 3))]
        idx = {'i': 0}

        def sample():
            idx['i'] += 1
            return 'f', 'ctrl'

        def read(f, c):
            return frames[min(idx['i'], len(frames) - 1)]

        loot, bonus, _, reason = settled_result('f0', 'ctrl', sample, read, sleep=lambda _: None)
        self.assertEqual(loot, (100, 200, 30))
        self.assertEqual(bonus, (10, 20, 3))
        self.assertEqual(reason, '')


if __name__ == '__main__':
    unittest.main(verbosity=2)
