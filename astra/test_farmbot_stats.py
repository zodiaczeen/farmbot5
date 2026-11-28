import unittest,tempfile,os
from pathlib import Path
from farmbot_stats import Ledger,read_totals,result_delta,wall_delta,stats_path,read_result
class StatsTests(unittest.TestCase):
    def test_independent_and_persistent(self):
        with tempfile.TemporaryDirectory() as d:
            a=stats_path(d,'emulator-5554');b=stats_path(d,'emulator-5556')
            l=Ledger(a);self.assertTrue(l.apply('battle',result_delta((619239,1540689,10205),(369000,369000,2700))))
            self.assertFalse(l.apply('battle',result_delta((1,2,3),None)))
            self.assertEqual(read_totals(a)['loot_gold']+read_totals(a)['bonus_gold'],988239)
            self.assertEqual(read_totals(b)['loot_gold'],0)
            Ledger(a).apply('next',{'loot_gold':100});self.assertEqual(read_totals(a)['loot_gold'],619339)
    def test_verified_wall_cost_not_multiplied(self):
        self.assertEqual(wall_delta('wall_batch_upgraded',dict(resource='gold',cost=9000000,count=3)),{'wall_gold':9000000,'walls':3})
        self.assertEqual(wall_delta('wall_upgraded',dict(resource='elixir',cost=3000000)),{'wall_elixir':3000000,'walls':1})
        self.assertEqual(wall_delta('confirm_wall',{}),{})
    def test_missing_result(self):
        self.assertEqual(result_delta(None,None),{'results_missing':1});self.assertEqual(result_delta((1,2,3),None)['bonus_missing'],1)
    def test_victory_fixture(self):
        root=Path(os.environ.get('FARMBOT_TEST_ENGINE',Path(__file__).resolve().parent));f=root/'regression_fixtures'/'victory_results.jpg'
        if not f.exists():self.skipTest('No original victory fixture')
        import cv2
        from result_reader import result_control
        im=cv2.imread(str(f))
        for frame in (im,cv2.resize(im,(1920,1080))):self.assertEqual(read_result(frame,result_control(frame)),((619239,1540689,10205),(369000,369000,2700)))
if __name__=='__main__':unittest.main()
