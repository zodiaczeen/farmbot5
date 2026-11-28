import unittest
from pathlib import Path
from unittest.mock import MagicMock
from vision import Vision
from astra_bot import Device

ROOT = Path(__file__).resolve().parent

class WallSearchTests(unittest.TestCase):
    def setUp(self):
        self.v = Vision('tesseract')
    def frame(self, part):
        return self.v.frame(next((ROOT/'captures').glob('*'+part+'*')).read_bytes())
    def test_visual_word_without_ocr(self):
        self.v.named_control = MagicMock(side_effect=AssertionError('OCR must not be needed'))
        self.assertIsNotNone(self.v.wall_entry(self.frame('permanent_top')))
    def test_other_rows_not_wall(self):
        self.v.named_control = MagicMock(return_value=None)
        for part in ('gold_defense_list', 'builder_list_20261125'):
            self.assertIsNone(self.v.wall_entry(self.frame(part)))
    def test_list_change(self):
        first = self.frame('permanent_top')
        self.assertTrue(self.v.same_list_position(first, first.copy()))
        self.assertFalse(self.v.same_list_position(first,self.frame('builder_list_20261125')))
    def test_short_scroll(self):
        d=Device('adb','test',True,MagicMock()); d.command=MagicMock()
        from unittest.mock import patch
        with patch('astra_bot.time.sleep'):
            d.swipe_list(short=True)
        d.command.assert_called_once_with('shell','input','swipe','1700','780','1700','460','650')

if __name__ == '__main__': unittest.main()
