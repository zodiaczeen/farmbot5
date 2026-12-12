"""Offline regressions. The army fixture is a rescaled crop, not a raw ADB frame."""
import unittest
import json
from unittest.mock import MagicMock
from pathlib import Path
import cv2
from astra_bot import Bot
from vision import Vision
from policy import Storage
from army_reader import troop_badges, hero_slots, has_health_bar
from battle_dialog import confirmation_point
ROOT=Path(__file__).resolve().parent

class FastTests(unittest.TestCase):
    def test_remaining_card_and_four_heroes(self):
        im=cv2.imread(str(ROOT/'regression_fixtures'/'remaining_army.png'))
        self.assertEqual(len(troop_badges(im)),1)
        self.assertEqual(len(hero_slots(Vision('tesseract'),im)),4)
    def test_hero_health_bars(self):
        matches = list((ROOT/'captures'/'emulator-5556').glob('*032147*'))
        if not matches:
            self.skipTest('Archived capture not present')
        im=cv2.imread(str(matches[0]))
        self.assertTrue(all(has_health_bar(im,x) for x in (477,592,707,823)))
    def test_surrender_button(self):
        import pytesseract
        pytesseract.pytesseract.tesseract_cmd=json.loads((ROOT/'config.json').read_text())['tesseract']
        im=cv2.imread(str(ROOT/'regression_fixtures'/'surrender.jpg'))
        point=confirmation_point(im)
        self.assertIsNotNone(point)
        self.assertTrue(975<point[0]<1320 and 580<point[1]<730)
    def test_no_confirmation_for_wall_purchase(self):
        import pytesseract
        pytesseract.pytesseract.tesseract_cmd=json.loads((ROOT/'config.json').read_text())['tesseract']
        p = ROOT/'captures'/'emulator-5556_wall_gold_preview_20261125_165627_277452.png'
        if not p.is_file():
            self.skipTest('Archived capture not present')
        im=cv2.imread(str(p))
        self.assertIsNone(confirmation_point(im))
    def make_bot(self,storage,loot):
        b=MagicMock();b.mode='run';b.config={'storage_check_interval':10};b.home_storage.return_value=storage
        b.last_loot=loot;b.find_opponent.return_value=True
        return b
    def test_ten_attacks_two_storage_checks(self):
        b=self.make_bot(Storage(1000000,1000000,30000000,30000000,0,100),(300000,800000))
        Bot.run(b,10)
        self.assertEqual(b.deploy.call_count,10)
        self.assertEqual(b.home_storage.call_count,2)
    def test_near_full_checks_earlier(self):
        b=self.make_bot(Storage(28000000,1000000,30000000,30000000,0,100),(1000000,200000))
        Bot.run(b,3)
        self.assertEqual(b.home_storage.call_count,4)

if __name__=='__main__':unittest.main()
