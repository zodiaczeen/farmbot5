import unittest
from unittest.mock import MagicMock, patch
from pathlib import Path
import tempfile
from policy import Storage, GuardFailure
from wall_budget import exhausted, load_wall_limits
from astra_bot import Bot


def s(g, e, b=1):
    return Storage(g, e, 29500000, 29000000, b, 294)


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.i = {'serial': 'emulator-5556'}
        self.c = {'gold_reserve': 1800, 'wall_minimums': {
            'emulator-5556': {'gold': 3000000, 'elixir': 3000000},
            'emulator-5554': {'gold': 8000000, 'elixir': 8000000}}}

    def test_both_below(self):
        self.assertTrue(exhausted(s(2999999, 2999999), self.i, self.c))

    def test_each_currency_independently(self):
        self.assertFalse(exhausted(s(3001800, 0), self.i, self.c))
        self.assertFalse(exhausted(s(0, 3000000), self.i, self.c))
        self.assertTrue(exhausted(s(3001799, 2999999), self.i, self.c))

    def test_account_specific(self):
        self.assertTrue(exhausted(s(6000000, 6000000), {'serial':'emulator-5554'}, self.c))
        self.assertFalse(exhausted(s(6000000, 6000000), self.i, self.c))

    def test_unknown_never_claims_exhaustion(self):
        self.c['wall_minimums']['emulator-5556']['gold'] = None
        self.assertFalse(exhausted(s(0, 0), self.i, self.c))

    def test_config_invalid(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'wall_limits.json'
            p.write_text('{"emulator-5556":{"gold":true,"elixir":3}}')
            with self.assertRaises(GuardFailure):load_wall_limits(p,['emulator-5556'])

    def test_wall_test_stops_without_search(self):
        bot=MagicMock();bot.mode='test-wall';bot.instance=self.i
        bot.config=dict(self.c,wall_test_count=0,max_wall_upgrades_per_cycle=100)
        bot.home_storage.return_value=s(2999999,2999999)
        Bot.run(bot,1)
        bot.upgrade_wall.assert_not_called()
        self.assertEqual(bot.status.call_args.kwargs['reason'],'below_configured_wall_minimums')

    def test_wall_test_rechecks_after_batch(self):
        bot=MagicMock();bot.mode='test-wall';bot.instance=self.i
        bot.config=dict(self.c,wall_test_count=0,max_wall_upgrades_per_cycle=100)
        bot.home_storage.side_effect=[s(9001800,0),s(1800,0)]
        bot.upgrade_wall.return_value=3
        Bot.run(bot,1)
        bot.upgrade_wall.assert_called_once()
        self.assertEqual(bot.status.call_args.kwargs['upgraded_walls'],3)
        self.assertEqual(bot.status.call_args.kwargs['reason'],'below_configured_wall_minimums')

    def test_unaffordable_candidate_is_not_exhaustion(self):
        bot=MagicMock();bot.mode='test-wall';bot.instance=self.i
        bot.config=dict(self.c,wall_test_count=0,max_wall_upgrades_per_cycle=100)
        bot.home_storage.return_value=s(6000000,0)
        bot.upgrade_wall.return_value=False
        Bot.run(bot,1)
        self.assertEqual(bot.status.call_args.kwargs['reason'],'selected_candidate_unaffordable_other_walls_unverified')

    def test_normal_session_resumes_farming(self):
        bot=MagicMock();bot.mode='run';bot.instance=self.i
        bot.config=dict(self.c,max_wall_upgrades_per_cycle=100)
        initial=s(29500000,3000000)
        after=s(2500000,0)
        bot.home_storage.side_effect=[initial,after,after]
        bot.upgrade_wall.return_value=10
        bot.find_opponent.return_value=True
        bot.last_loot=(1000000,1000000)
        Bot.run(bot,1)
        bot.upgrade_wall.assert_called_once()
        bot.find_opponent.assert_called_once_with(None)
        bot.return_home.assert_called_once()
        self.assertTrue(any(c.args[0]=='wall_resources_exhausted' for c in bot.status.call_args_list))

    def test_parallel_dispatch(self):
        import astra_bot
        instances=[{'serial':'emulator-5554'},{'serial':'emulator-5556'}]
        with patch('sys.argv',['astra_bot.py','--mode','run','--cycles','0']), patch.object(astra_bot,'load_config',return_value={'instances':instances}), patch.object(astra_bot.multiprocessing,'Process') as proc, patch.object(astra_bot.time,'sleep'):
            proc.return_value.exitcode=0
            astra_bot.main()
            self.assertEqual(proc.call_count,2)
            self.assertEqual([call.kwargs['args'][1]['serial'] for call in proc.call_args_list],['emulator-5554','emulator-5556'])
            self.assertEqual(proc.return_value.start.call_count,2)

if __name__=='__main__':unittest.main()
