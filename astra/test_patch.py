import unittest
from pathlib import Path
from unittest.mock import MagicMock
from astra_bot import Bot
from policy import Storage
from vision import Vision
from army_reader import troop_badges

ROOT=Path(__file__).resolve().parent
class RegressionTests(unittest.TestCase):
    def setUp(self):
        self.v=Vision('tesseract')
    def frame(self, fragment):
        return self.v.frame(next((ROOT/'captures'/'emulator-5556').glob('*'+fragment+'*')).read_bytes())
    def test_loot_held_out(self):
        for fragment,truth in [('031934',(404727,379112)),('031945',(578903,493254))]:
            im=self.frame(fragment)
            self.assertEqual((self.v.ui_number(im,(95,135,280,185)),self.v.ui_number(im,(95,196,280,248))),truth)
    def test_capacity_held_out(self):
        self.assertEqual(self.v.ui_number(self.frame('031909'),(1585,165,1809,207)),29000000)
    def test_visible_troops(self):
        self.assertEqual(troop_badges(self.frame('031934')),[(80,943),(205,943)])
        self.assertEqual(troop_badges(self.frame('032147')),[])
    def test_upgrade_before_matchmaking(self):
        bot=MagicMock(); bot.mode='run'; bot.config={'max_wall_upgrades_per_cycle':100}
        full=Storage(30000000,30000000,30000000,30000000,1,100)
        low=Storage(2000000,2000000,30000000,30000000,1,100)
        bot.home_storage.side_effect=[full,low,low]
        actions=[]
        def upgrade(storage):
            actions.append('upgrade');return storage==full
        bot.upgrade_wall.side_effect=upgrade
        bot.find_opponent.side_effect=lambda resource: actions.append('farm') or True
        Bot.run(bot,1)
        self.assertEqual(actions,['upgrade','upgrade','farm'])
    def test_stop_full_no_builder(self):
        bot=MagicMock();bot.mode='run';bot.home_storage.return_value=Storage(30000000,30000000,30000000,30000000,0,100)
        Bot.run(bot,1);bot.find_opponent.assert_not_called();bot.upgrade_wall.assert_not_called()

if __name__=='__main__':unittest.main()
