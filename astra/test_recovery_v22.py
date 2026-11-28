import unittest
from unittest.mock import MagicMock, patch
from astra_bot import Bot
from policy import Storage, GuardFailure

class RecoveryV22(unittest.TestCase):
    def sample(self):
        b=MagicMock(); b.mode='run'; b.config={'storage_check_interval':10,'max_wall_upgrades_per_cycle':100}
        b.home_storage.return_value=Storage(1000000,1000000,30000000,30000000,0,100)
        b.last_loot=(1000,1000); b.find_opponent.return_value=True
        return b
    @patch('astra_bot.time.sleep')
    def test_unexpected_battle_exception_retries(self, sleep):
        b=self.sample(); b.deploy.side_effect=[ValueError('transient parser failure'),None]
        b.recover_battle.return_value='retry'
        Bot.run(b,1)
        b.recover_battle.assert_called_once_with(None,'deploy')
        self.assertEqual(b.find_opponent.call_count,2)
        self.assertEqual(b.status.call_args.args[0],'finished')
    @patch('astra_bot.time.sleep')
    def test_recovery_itself_retries(self,sleep):
        b=self.sample(); b.device.connected.side_effect=[ValueError('temporary'),None]
        b.vision.home.return_value=True
        self.assertEqual(Bot.recover_battle(b,None,'return'),'completed')
        self.assertEqual(b.device.connected.call_count,2)
    @patch('astra_bot.time.sleep')
    def test_startup_connection_retry(self,sleep):
        b=self.sample(); b.device.connected.side_effect=[OSError('offline'),None]
        Bot.run(b,1)
        self.assertEqual(b.device.connected.call_count,2)
        self.assertEqual(b.status.call_args.args[0],'finished')
    @patch('astra_bot.time.sleep')
    def test_storage_parser_retry(self,sleep):
        b=self.sample(); b.wall_session=False
        b._home_storage_once.side_effect=[ValueError('temporary'),b.home_storage.return_value]
        self.assertEqual(Bot.home_storage(b),b.home_storage.return_value)
        self.assertEqual(b._home_storage_once.call_count,2)
    def test_wall_ambiguity_not_retried(self):
        b=self.sample(); b.home_storage.return_value=Storage(30000000,30000000,30000000,30000000,1,100)
        b.upgrade_wall.side_effect=GuardFailure('ambiguous purchase')
        with self.assertRaisesRegex(GuardFailure,'ambiguous purchase'): Bot.run(b,1)
        b.upgrade_wall.assert_called_once(); b.recover_battle.assert_not_called()
    def test_wall_observation_not_retried(self):
        b=self.sample(); b.wall_session=True; b._home_storage_once.side_effect=ValueError('uncertain')
        with self.assertRaises(ValueError): Bot.home_storage(b)
        b._home_storage_once.assert_called_once()

if __name__=='__main__': unittest.main()
