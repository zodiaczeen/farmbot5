import unittest
from pathlib import Path
from unittest.mock import MagicMock
from storage_schedule import storage_interval_for
from install_gui243 import patch_source
from policy import Storage
from astra_bot import Bot

class AdaptiveTests(unittest.TestCase):
    def storage(self, gold_space, elixir_space):
        return Storage(30000000-gold_space, 30000000-elixir_space,30000000,30000000,0,100)
    def test_thresholds(self):
        for space, interval in [(5000001,5),(5000000,3),(3000001,3),(3000000,2),(1000001,2),(1000000,1),(1,1)]:
            with self.subTest(space=space):
                self.assertEqual(storage_interval_for(self.storage(space,20000000)),interval)
    def test_elixir_nearer(self):
        self.assertEqual(storage_interval_for(self.storage(25000000,2500000)),2)
    def test_config_cap(self):
        self.assertEqual(storage_interval_for(self.storage(25000000,25000000),2),2)
    def test_full_resource_ignored(self):
        self.assertEqual(storage_interval_for(self.storage(0,10000000)),5)
    def test_both_full(self):
        self.assertEqual(storage_interval_for(self.storage(0,0)),1)
    def test_source_idempotent(self):
        source=Path(__file__).with_name('astra_bot.py').read_text(encoding='utf-8-sig')
        self.assertEqual(patch_source(source),source)
    def test_unknown_rejected(self):
        with self.assertRaises(ValueError):patch_source('pass')
    def run_cycles(self,storage,loot,cycles):
        b=MagicMock(); b.mode='run'; b.config={'storage_check_interval':5}; b.home_storage.return_value=storage; b.last_loot=loot; b.find_opponent.return_value=True
        Bot.run(b,cycles)
        return [c.kwargs['completed_cycles'] for c in b.status.call_args_list if c.args[0]=='cycle_complete' and c.kwargs['storage_refreshed']]
    def test_five(self):
        self.assertEqual(self.run_cycles(self.storage(10000000,10000000),(100000,100000),10),[5,10])
    def test_three(self):
        self.assertEqual(self.run_cycles(self.storage(4500000,10000000),(100000,100000),6),[3,6])
    def test_two(self):
        self.assertEqual(self.run_cycles(self.storage(2500000,10000000),(100000,100000),4),[2,4])
    def test_one(self):
        self.assertEqual(self.run_cycles(self.storage(900000,10000000),(100000,100000),3),[1,2,3])
    def test_large_loot_early(self):
        self.assertEqual(self.run_cycles(self.storage(6000000,10000000),(5500000,100000),3),[1,2,3])
    def test_unknown_loot_early(self):
        self.assertEqual(self.run_cycles(self.storage(20000000,20000000),None,3),[1,2,3])
    def test_schedule_changes_after_read(self):
        b=MagicMock();b.mode='run';b.config={'storage_check_interval':5};b.home_storage.side_effect=[self.storage(10000000,10000000),self.storage(4500000,10000000),self.storage(2500000,10000000),self.storage(900000,10000000),self.storage(900000,10000000)];b.last_loot=(100000,100000);b.find_opponent.return_value=True
        Bot.run(b,11)
        states=[c.kwargs['completed_cycles'] for c in b.status.call_args_list if c.args[0]=='cycle_complete' and c.kwargs['storage_refreshed']]
        self.assertEqual(states,[5,8,10,11])
if __name__=='__main__':unittest.main()
