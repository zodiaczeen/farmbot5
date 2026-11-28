import unittest
from unittest.mock import MagicMock
from pathlib import Path
from astra_bot import Bot
from policy import Storage, GuardFailure
from install_gui246 import patch_source, NEW, OLD

class FallbackTests(unittest.TestCase):
    def setUp(self):
        self.s=Storage(2500000,26846540,29500000,30000000,3,294)
        self.b=MagicMock(); b=self.b
        b.mode='run'; b.wall_session=True;b.wall_batch_limit=100
        b.config={'gold_reserve':1800,'max_wall_upgrades_per_cycle':100}
        b.select_named_wall.return_value='selected';b.vision.wall_level.side_effect=lambda f:15 if f=='after' else 14
        b.vision.wall_offers.return_value={'gold':(3000000,(1,2,3,4)),'elixir':(3000000,(5,6,7,8))}
        b.vision.match.return_value=None;b.vision.builders.return_value=3
        self.before={'gold':self.s.gold,'elixir':self.s.elixir,'gems':294}
        self.after=dict(self.before,elixir=self.s.elixir-3000000)
        b.vision.resources.side_effect=lambda f:self.after if f=='after' else self.before
        b.vision.wall_dialog.return_value=(15,3000000)
        b.snapshot.side_effect=['fresh','preview','current','after']
    def test_disabled_batch_single_elixir_then_return(self):
        self.assertTrue(Bot._upgrade_wall_once(self.b,self.s));b=self.b
        b.upgrade_wall_batch.assert_not_called();b.tap_region.assert_called_once_with((5,6,7,8),'preview single wall upgrade')
        b.device.tap.assert_called_once_with(1335,915,'confirm verified single wall with elixir',delay=2)
        b.status.assert_any_call('wall_upgraded',resource='elixir',cost=3000000,level=15)
    def test_enabled_batch_unchanged(self):
        self.b.vision.match.return_value='found';self.b.upgrade_wall_batch.return_value=8
        self.assertEqual(Bot._upgrade_wall_once(self.b,self.s),8)
        self.b.upgrade_wall_batch.assert_called_once_with(self.s,'selected',14,'elixir',3000000,8)
        self.b.device.tap.assert_not_called()
    def test_changed_level(self):
        self.b.vision.wall_level.side_effect=[14,15]
        with self.assertRaisesRegex(GuardFailure,'selection changed'):Bot._upgrade_wall_once(self.b,self.s)
        self.b.device.tap.assert_not_called();self.b.tap_region.assert_not_called()
    def test_changed_price(self):
        offers=self.b.vision.wall_offers.return_value
        self.b.vision.wall_offers.side_effect=[offers,dict(offers,elixir=(4000000,(5,6,7,8)))]
        with self.assertRaisesRegex(GuardFailure,'offer changed'):Bot._upgrade_wall_once(self.b,self.s)
        self.b.device.tap.assert_not_called();self.b.tap_region.assert_not_called()
    def test_changed_balance(self):
        self.b.vision.resources.side_effect=None;self.b.vision.resources.return_value=dict(self.before,elixir=1)
        with self.assertRaisesRegex(GuardFailure,'balances changed'):Bot._upgrade_wall_once(self.b,self.s)
        self.b.device.tap.assert_not_called()
    def test_no_builder(self):
        self.b.vision.builders.return_value=0
        with self.assertRaisesRegex(GuardFailure,'No free regular builder'):Bot._upgrade_wall_once(self.b,self.s)
        self.b.device.tap.assert_not_called()
    def test_wrong_confirmation_cost(self):
        self.b.vision.wall_dialog.return_value=(15,4000000)
        with self.assertRaisesRegex(GuardFailure,'price changed'):Bot._upgrade_wall_once(self.b,self.s)
        self.b.device.tap.assert_not_called()
    def test_uncertain_purchase_not_success(self):
        self.after['elixir']=self.s.elixir
        with self.assertRaisesRegex(GuardFailure,'Unexpected resource change'):Bot._upgrade_wall_once(self.b,self.s)
        self.b.device.tap.assert_called_once()
        self.assertFalse(any(c.args[0]=='wall_upgraded' for c in self.b.status.call_args_list))
    def test_installer_exact_idempotent(self):
        s=Path('astra_bot.py').read_text();self.assertEqual(patch_source(s),s)
        self.assertEqual(patch_source(s.replace(NEW,OLD)),s)
    def test_installer_rejects_missing_guards(self):
        s=Path('astra_bot.py').read_text().replace(NEW,OLD).replace('self.vision.wall_dialog(current, resource)','None')
        with self.assertRaises(ValueError):patch_source(s)
if __name__=='__main__':unittest.main()
