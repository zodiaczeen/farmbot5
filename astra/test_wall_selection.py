"""Offline regression for the selected-wall Level 15 -> 1S OCR failure."""
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import cv2

from policy import GuardFailure
from vision import Vision


ROOT = Path(__file__).resolve().parent


class WallSelectionTests(unittest.TestCase):
    def setUp(self):
        config = json.loads((ROOT / 'config.json').read_text(encoding='utf-8'))
        self.vision = Vision(config['tesseract'])
        self.frame = self.vision.frame(
            (ROOT / 'regression_fixtures' / 'wall_selection_level15.png').read_bytes())

    def read_as(self, title, frame=None):
        with patch('vision.pytesseract.image_to_string', side_effect=['', title]):
            return self.vision.wall_level(self.frame if frame is None else frame)

    def test_actual_failure_capture(self):
        self.assertEqual(self.vision.wall_level(self.frame), 15)

    def test_ambiguous_five_verified_from_glyphs(self):
        self.assertEqual(self.read_as('Wall (Level 1S)'), 15)

    def test_numeric_title_keeps_existing_behavior(self):
        self.assertEqual(self.read_as('Wall (Level 15)'), 15)

    def test_closed_list_title_position(self):
        frame = self.frame * 0
        frame[695:740, 770:1160] = self.frame[597:642, 510:900]
        # The village title region is 15 pixels narrower; retain the complete
        # title (ending at x=881 in the builder-list crop).
        with patch('vision.pytesseract.image_to_string', side_effect=['Wall (Level 1S)', '']):
            self.assertEqual(self.vision.wall_level(frame), 15)

    def test_wrong_building_and_incomplete_titles_rejected(self):
        for title in ('Archer Tower (Level 1S)', 'Wall Level 1S',
                      'Wall (Level 1S) x 2', 'Wall (Level IS)', 'Wall (Level 0)'):
            with self.subTest(title=title), self.assertRaises(GuardFailure):
                self.read_as(title)

    def test_ocr_digit_disagreement_rejected(self):
        with self.assertRaises(GuardFailure):
            self.read_as('Wall (Level 2S)')

    def test_missing_digit_rejected(self):
        frame = self.frame.copy()
        frame[597:642, 837:862] = 0
        with self.assertRaises(GuardFailure):
            self.read_as('Wall (Level 1S)', frame)

    def test_both_color_masks_must_verify(self):
        frame = self.frame.copy()
        color = frame[597:642, 510:900]
        mask = cv2.inRange(color, (100, 240, 240), (255, 255, 255))
        color[mask != 0] = (150, 242, 242)
        with self.assertRaises(GuardFailure):
            self.read_as('Wall (Level 1S)', frame)

    def test_ambiguous_glyph_bank_rejected(self):
        with patch.object(self.vision.digits, 'samples', self.vision.digits.samples * 0):
            with self.assertRaises(GuardFailure):
                self.read_as('Wall (Level 1S)')

    def test_multiple_titles_rejected(self):
        with patch('vision.pytesseract.image_to_string',
                   side_effect=['Wall (Level 14)', 'Wall (Level 15)']):
            with self.assertRaises(GuardFailure):
                self.vision.wall_level(self.frame)


if __name__ == '__main__':
    unittest.main()
