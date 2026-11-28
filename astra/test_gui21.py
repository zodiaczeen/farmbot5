import unittest, tempfile, queue, time
from pathlib import Path
from unittest.mock import MagicMock
import cv2
from farmbot_stats import read_result
from result_reader import result_control
from result_digits import read_number
from install_gui21 import migrate
from farmbot_core import atomic_json,load_json
from farmbot_gui import FarmBot
from astra_bot import Bot
from policy import Storage
ROOT=Path(__file__).parent
class Gui21Tests(unittest.TestCase):
    def test_actual_gold_9_not_5(self):
        im=cv2.imread(str(ROOT/'regression_fixtures/gui21_normal_result.png'))
        self.assertEqual(read_result(im,result_control(im)),((490873,389451,3630),(370500,370500,2755)))
    def test_actual_golden_digits_and_bonus_crop(self):
        im=cv2.imread(str(ROOT/'regression_fixtures/gui21_golden_result_crop.png'))
        self.assertEqual(tuple(read_number(im[y-26:y+26,195:427]) for y in (156,222,286)),(1132860,2032322,14406))
        self.assertEqual(tuple(read_number(im[y-23:y+23,725:885],True) for y in (202,251,300)),(390000,390000,2900))
    def test_migration_preserves_settings_and_is_one_time(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);cfg=root/'config.json';serials=['emulator-5554','emulator-5556'];atomic_json(cfg,{'instances':[{'serial':s} for s in serials],'storage_check_interval':10,'untouched':42})
            for s in serials:atomic_json(root/'farmbot_profiles'/s/'profile.json',{'storage_interval':10,'minimum_gold':3000000})
            self.assertTrue(migrate(root));self.assertEqual(load_json(cfg)['storage_check_interval'],5);self.assertEqual(load_json(cfg)['untouched'],42)
            for s in serials:
                p=root/'farmbot_profiles'/s/'profile.json';self.assertEqual(load_json(p),{'storage_interval':5,'minimum_gold':3000000});self.assertEqual(load_json(p.with_name('profile.json.pre_gui21.bak'))['storage_interval'],10)
            p=root/'farmbot_profiles'/serials[0]/'profile.json';atomic_json(p,{'storage_interval':7});self.assertFalse(migrate(root));self.assertEqual(load_json(p)['storage_interval'],7)
    def test_event_refresh_does_not_wait_for_timer(self):
        b=MagicMock();b.events=queue.Queue();proc=object();s='emulator-5554';b.processes={s:{'p':proc}};b.log_buffers={s:[]};b.status_widgets={};b.last_stats_refresh=time.monotonic();b.last_history_refresh=time.monotonic();b.closing=False;b.log_serial.get.return_value=s
        b.events.put(('log',s,proc,"2026-11-27 04:24:34,852 [emulator-5554] INFO STATISTICS {'loot_gold': 490873}"))
        FarmBot.poll(b);b.refresh_stats.assert_called_once()
    def test_five_attack_schedule(self):
        b=MagicMock();b.mode='run';b.config={'storage_check_interval':5};b.home_storage.return_value=Storage(1000000,1000000,30000000,30000000,0,100);b.last_loot=(300000,800000);b.find_opponent.return_value=True
        Bot.run(b,10);self.assertEqual(b.deploy.call_count,10);self.assertEqual(b.home_storage.call_count,3)
        states=[c.kwargs['completed_cycles'] for c in b.status.call_args_list if c.args[0]=='cycle_complete' and c.kwargs['storage_refreshed']];self.assertEqual(states,[5,10])
    def test_near_full_safety_remains(self):
        b=MagicMock();b.mode='run';b.config={'storage_check_interval':5};b.home_storage.return_value=Storage(28000000,1000000,30000000,30000000,0,100);b.last_loot=(1000000,200000);b.find_opponent.return_value=True
        Bot.run(b,3);self.assertEqual(b.home_storage.call_count,4)
if __name__=='__main__':unittest.main()
