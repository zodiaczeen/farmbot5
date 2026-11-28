import unittest
from unittest.mock import MagicMock
from astra_bot import Bot
from policy import Storage, GuardFailure, check_wall_purchase


def sample(gold=18000000, builders=1):
    return Storage(gold, 3000000, 29500000, 29000000, builders, 294)


def bot(count, samples, purchases, limit=100):
    b = MagicMock()
    b.mode = 'test-wall'
    b.config = {'wall_test_count':count, 'max_wall_upgrades_per_cycle':limit}
    b.home_storage.side_effect = samples
    b.upgrade_wall.side_effect = purchases
    return b


class WallBatchTests(unittest.TestCase):
    def test_three_from_nonfull(self):
        b=bot(3, [sample(18000000),sample(14000000),sample(10000000),sample(6000000)], [True]*3)
        Bot.run(b,1)
        self.assertEqual(b.upgrade_wall.call_count,3)
        self.assertEqual(b.status.call_args.kwargs['upgraded_walls'],3)
        self.assertEqual(b.status.call_args.kwargs['reason'],'requested_count')
        b.find_opponent.assert_not_called()
        self.assertFalse(b.wall_session)

    def test_until_candidate_unaffordable(self):
        b=bot(0, [sample(18000000),sample(10000000),sample(2000000)], [True,True,False])
        Bot.run(b,1)
        self.assertEqual(b.status.call_args.kwargs['upgraded_walls'],2)
        self.assertEqual(b.status.call_args.kwargs['reason'],'selected_candidate_unaffordable_other_walls_unverified')

    def test_builder_disappears(self):
        b=bot(3,[sample(),sample(10000000,0)],[True])
        Bot.run(b,1)
        self.assertEqual(b.upgrade_wall.call_count,1)
        self.assertEqual(b.status.call_args.kwargs['reason'],'no_regular_builder')

    def test_safety_limit(self):
        b=bot(0,[sample(),sample(10000000)],[True],limit=1)
        Bot.run(b,1)
        self.assertEqual(b.status.call_args.kwargs['reason'],'safety_limit')

    def test_manual_authorization_only_relaxes_full(self):
        args=dict(storage=sample(),resource='gold',cost=8000000,selected_level=18,target_level=19,currency='gold',instant=True,premium=False)
        with self.assertRaises(GuardFailure): check_wall_purchase(**args)
        check_wall_purchase(**args,manual_test_authorized=True)
        for changes in ({'premium':True},{'storage':sample(builders=0)},{'currency':'gems'},{'cost':19000000}):
            with self.assertRaises(GuardFailure): check_wall_purchase(**dict(args,**changes),manual_test_authorized=True)

if __name__=='__main__': unittest.main()
