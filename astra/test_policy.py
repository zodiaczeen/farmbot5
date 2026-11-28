"""Offline decision/transaction tests. No emulator input or purchases."""
import unittest
from policy import GuardFailure, Storage, accept_loot, check_wall_purchase, choose_wall_currency, decide


def storage(gold=30000000, elixir=12000000, builders=1, gems=115):
    return Storage(gold, elixir, 30000000, 30000000, builders, gems)


class DecisionTests(unittest.TestCase):
    def test_storage_builder_matrix(self):
        for gold_full in (False, True):
            for elixir_full in (False, True):
                for builders in (0, 1):
                    with self.subTest(gold=gold_full, elixir=elixir_full, builders=builders):
                        sample = storage(30000000 if gold_full else 10000000,
                                         30000000 if elixir_full else 10000000, builders)
                        expected = ('upgrade_wall' if builders and (gold_full or elixir_full)
                                    else 'stop' if gold_full and elixir_full else 'farm')
                        self.assertEqual(decide(sample).action, expected)
    def test_one_full_without_builder_farms_other(self):
        self.assertEqual(decide(storage(builders=0)).resource, 'elixir')
        self.assertEqual(decide(storage(10000000, 30000000, 0)).resource, 'gold')

    def test_instances_do_not_share_decisions(self):
        stopped = storage(30000000, 30000000, 0)
        active = storage(10000000, 12000000, 1)
        self.assertEqual(decide(stopped).action, 'stop')
        self.assertEqual(decide(active).action, 'farm')

    def test_overflow_counts_as_full(self):
        self.assertEqual(decide(storage(31000000)).action, 'upgrade_wall')

    def test_combined_loot_boundary(self):
        self.assertTrue(accept_loot(400000, 600000))
        self.assertFalse(accept_loot(400000, 599999))
        self.assertTrue(accept_loot(0, 1000000))

    def test_other_resource_must_have_collectable_loot(self):
        self.assertFalse(accept_loot(2000000, 0, 'elixir'))
        self.assertFalse(accept_loot(999999, 1, 'elixir'))
        self.assertTrue(accept_loot(0, 1000000, 'elixir'))

    def test_ambiguous_inputs_rejected(self):
        for value in (None, -1, True, '1000000'):
            with self.subTest(value=value), self.assertRaises(GuardFailure):
                accept_loot(value, 1000000)

    def test_invalid_capacity_rejected(self):
        with self.assertRaises(GuardFailure):
            Storage(1, 1, 0, 1, 1, 0)


class WallTests(unittest.TestCase):
    def purchase(self, sample=None, **changes):
        arguments = dict(storage=sample or storage(), resource='gold', cost=4000000,
                         selected_level=15, target_level=16, currency='gold',
                         instant=True, premium=False)
        arguments.update(changes)
        return check_wall_purchase(**arguments)

    def test_verified_purchase(self):
        self.purchase()

    def test_gold_only_low_level_wall(self):
        self.assertEqual(choose_wall_currency(storage(), 1000, None), 'gold')
        self.assertIsNone(choose_wall_currency(storage(1800, 30000000), 1000, None))

    def test_trigger_allows_nonfull_resource(self):
        self.purchase(resource='elixir', currency='elixir')

    def test_session_continues_after_both_below_capacity(self):
        self.purchase(storage(8000000, 6000000), session_started_full=True)

    def test_no_session_when_neither_full(self):
        with self.assertRaises(GuardFailure):
            self.purchase(storage(8000000, 6000000))

    def test_currency_choices_exhaust_both_resources(self):
        sample = storage(30000000, 12000000)
        choices = []
        while True:
            choice = choose_wall_currency(sample, 4000000, 4000000)
            if choice is None:
                break
            choices.append(choice)
            self.purchase(sample, resource=choice, currency=choice, session_started_full=True)
            sample = storage(sample.gold - (4000000 if choice == 'gold' else 0),
                             sample.elixir - (4000000 if choice == 'elixir' else 0))
        self.assertIn('gold', choices)
        self.assertIn('elixir', choices)
        self.assertLess(sample.gold - 1800, 4000000)
        self.assertLess(sample.elixir, 4000000)

    def test_no_builder_rejected(self):
        with self.assertRaises(GuardFailure):
            self.purchase(storage(builders=0))

    def test_premium_currency_noninstant_and_wrong_level_rejected(self):
        for change in ({'premium': True}, {'currency': 'gems'}, {'currency': 'elixir'},
                       {'resource': 'dark_elixir'}, {'instant': False}, {'target_level': 18}):
            with self.subTest(change=change), self.assertRaises(GuardFailure):
                self.purchase(**change)

    def test_cost_rejected_without_affordable_balance(self):
        for cost in (0, -1, 31000000, None, True):
            with self.subTest(cost=cost), self.assertRaises(GuardFailure):
                self.purchase(cost=cost)

    def test_matchmaking_reserve(self):
        self.assertIsNone(choose_wall_currency(storage(4000000, 0), 4000000, 4000000))
        with self.assertRaises(GuardFailure):
            self.purchase(storage(4000000, 0), session_started_full=True)


if __name__ == '__main__':
    unittest.main()
