"""Offline regressions against captured UI; never connects to an emulator."""
import json
import unittest
from pathlib import Path
import cv2

from policy import GuardFailure
from vision import Vision

ROOT = Path(__file__).resolve().parent


class CaptureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        settings = json.loads((ROOT / 'config.json').read_text(encoding='utf-8'))
        cls.vision = Vision(settings['tesseract'])

    def frame(self, filename):
        path = ROOT / 'captures' / filename
        if not path.is_file():
            self.skipTest(f'Archived capture not present: {filename}')
        data = path.read_bytes()
        return self.vision.frame(data)

    def test_home_resource_readings(self):
        fixtures = [
            ('emulator-5554_village_20261125_165428_666884.png', 27111161, 12881472, 115, 0),
            ('emulator-5556_village_20261125_165430_029707.png', 16809010, 13333807, 292, 1),
        ]
        for name, gold, elixir, gems, builders in fixtures:
            with self.subTest(name=name):
                frame = self.frame(name)
                self.assertTrue(self.vision.home(frame))
                self.assertEqual(self.vision.resources(frame), dict(gold=gold, elixir=elixir, gems=gems))
                self.assertEqual(self.vision.builders(frame), builders)

    def test_wall_selection_title(self):
        frame = self.frame('emulator-5556_wall_selected_20261125_165603_473786.png')
        self.assertEqual(self.vision.wall_level(frame), 19)

    def test_rushed_wall_selected_by_name(self):
        frame = self.frame('emulator-5556_named_wall_selection_20261125_215824_013051.png')
        self.assertEqual(self.vision.wall_level(frame), 14)
        self.assertIsNotNone(self.vision.wall_entry(frame))
        offers = self.vision.wall_offers(frame)
        self.assertEqual({key: value[0] for key, value in offers.items()},
                         {'gold': 3000000, 'elixir': 3000000})

    def test_existing_wall_offer_layout(self):
        frame = self.frame('emulator-5556_wall_selected_20261125_165603_473786.png')
        offers = self.vision.wall_offers(frame)
        self.assertEqual({key: value[0] for key, value in offers.items()},
                         {'gold': 10000000, 'elixir': 10000000})

    def test_builder_list_and_filter_detection(self):
        frame = self.frame('emulator-5556_permanent_top_20261125_215657_914517.png')
        self.assertTrue(self.vision.builder_list(frame))
        self.assertIsNotNone(self.vision.wall_entry(frame))
        filters = self.frame('emulator-5556_building_filters_20261125_215341_339711.png')
        self.assertTrue(self.vision.building_filters(filters))
        self.assertTrue(self.vision.selected_filter(filters, (960, 220, 1200, 300)))
        self.assertFalse(self.vision.selected_filter(filters, (685, 220, 925, 300)))

    def test_filtered_list_without_wall(self):
        frame = self.frame('emulator-5556_builder_list_20261125_215317_923080.png')
        self.assertIsNone(self.vision.wall_entry(frame))

    def test_gold_and_elixir_confirmation(self):
        for currency, filename in (
            ('gold', 'emulator-5556_wall_gold_preview_20261125_165627_277452.png'),
            ('elixir', 'emulator-5556_wall_elixir_preview_20261125_165659_713069.png'),
        ):
            with self.subTest(currency=currency):
                frame = self.frame(filename)
                self.assertEqual(self.vision.wall_dialog(frame, currency), (20, 10000000))
                other = 'gold' if currency == 'elixir' else 'elixir'
                with self.assertRaises(GuardFailure):
                    self.vision.wall_dialog(frame, other)

    def test_home_is_not_a_wall_confirmation(self):
        frame = self.frame('emulator-5554_village_20261125_165428_666884.png')
        with self.assertRaises(GuardFailure):
            self.vision.wall_dialog(frame, 'gold')

    def test_wrong_building_title_blocked(self):
        frame = self.frame('emulator-5556_wall_selected_20261125_165603_473786.png')
        frame[680:746, 700:1210] = 0
        cv2.putText(frame, 'Archer Tower (Level 19)', (720, 725), cv2.FONT_HERSHEY_SIMPLEX, 1, (255, 255, 255), 2)
        with self.assertRaises(GuardFailure):
            self.vision.wall_level(frame)

    def test_removed_currency_marker_blocks_purchase(self):
        frame = self.frame('emulator-5556_wall_gold_preview_20261125_165627_277452.png')
        frame[925:1000, 1420:1495] = 0
        with self.assertRaises(GuardFailure):
            self.vision.wall_dialog(frame, 'gold')

    def test_dimmed_confirmation_behind_popup_rejected(self):
        frame = self.frame('emulator-5556_wall_gold_preview_20261125_165627_277452.png')
        frame = (frame.astype('float32') * 0.65).astype('uint8')
        with self.assertRaises(GuardFailure):
            self.vision.wall_dialog(frame, 'gold')

    def test_unexpected_resolution_rejected(self):
        with self.assertRaises(GuardFailure):
            self.vision.frame(b'not a png')


if __name__ == '__main__':
    unittest.main()
