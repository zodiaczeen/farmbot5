import tempfile, unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from farmbot_core import atomic_json
from farmbot_stats import Ledger, blank, read_totals, stats_path, FIELDS, result_delta, combat_delta, history
from farmbot_sessions import Sessions, CURRENT, LIFETIME
from farmbot_gui import FarmBot

class ResetTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.serials=['emulator-5554','emulator-5556'];self.names=dict(zip(self.serials,['Xeen','Deepurock']))
        self.ledgers={s:Ledger(stats_path(self.root,s)) for s in self.serials}
        self.session=Sessions(self.root)
    def totals(self,s):return read_totals(stats_path(self.root,s))
    def record(self,s,key,gold):
        loot=(gold,200000,1000);bonus=(10000,10000,100);d=result_delta(loot,bonus);d.update(combat_delta(loot,bonus,60));d.update({'runtime_seconds':80,'wall_gold':3000000,'walls':1,'recovery_events':1});self.ledgers[s].apply(key,d)
    def test_reset_preserves_both_accounts_lifetime_events(self):
        for i,s in enumerate(self.serials):self.record(s,'first',500000+i)
        originals={s:self.totals(s) for s in self.serials}
        archive=self.session.reset(self.serials,self.names)
        self.assertEqual(archive['number'],1);self.assertEqual(archive['accounts'],originals);self.assertEqual(archive['names'],self.names)
        for s in self.serials:
            self.assertEqual(self.session.current(s,self.totals(s)),blank());self.assertEqual(self.totals(s),originals[s]);self.assertEqual(len(history(stats_path(self.root,s))),1)
    def test_second_reset_is_delta_and_survives_restart(self):
        s=self.serials[0];self.record(s,'first',500000);self.session.reset(self.serials,self.names);self.record(s,'second',800000)
        current=self.session.current(s,self.totals(s));self.assertEqual(current['loot_gold'],800000);self.assertEqual(current['combat_seconds'],60);self.assertEqual(current['runtime_seconds'],80);self.assertEqual(current['recovery_events'],1)
        self.session.reset(self.serials,self.names);reload=Sessions(self.root)
        self.assertEqual(reload.labels()[-2:],['Reset 2','Reset 1']);self.assertEqual(reload.archive('Reset 1')['accounts'][s]['loot_gold'],500000);self.assertEqual(reload.archive('Reset 2')['accounts'][s],current);self.assertEqual(reload.current(s,self.totals(s)),blank())
    def test_legacy_json_and_empty_account(self):
        s=self.serials[0];atomic_json(stats_path(self.root,s),{'loot_gold':900,'results_read':1})
        a=self.session.reset(self.serials,self.names);self.assertEqual(a['accounts'][s]['loot_gold'],900);self.assertEqual(a['accounts'][self.serials[1]],blank());self.assertEqual(self.totals(s)['loot_gold'],900)
        self.record(s,'new',500000);self.assertEqual(self.session.current(s,self.totals(s))['loot_gold'],500000)
    def test_failed_snapshot_keeps_previous_period(self):
        s=self.serials[0];self.record(s,'first',500000)
        with patch('farmbot_sessions.atomic_json',side_effect=OSError('write failed')):
            with self.assertRaises(OSError):self.session.reset(self.serials,self.names)
        self.assertFalse(self.session.data['archives']);self.assertEqual(self.session.current(s,self.totals(s))['loot_gold'],500000);self.assertEqual(self.totals(self.serials[1]),blank())
    def test_reset_never_stops_workers(self):
        b=MagicMock();b.sessions=self.session;b.serials=self.serials;b.account_names=self.names
        with patch('farmbot_gui.messagebox.askyesno',return_value=True):FarmBot.reset_session(b)
        b.stop_all.assert_not_called();b.start_all.assert_not_called();b.refresh_stats.assert_called_once();b.stats_scope.set.assert_called_once_with(CURRENT)
    def test_cancel_does_not_reset(self):
        b=MagicMock()
        with patch('farmbot_gui.messagebox.askyesno',return_value=False):FarmBot.reset_session(b)
        b.sessions.reset.assert_not_called()
    def test_dashboard_counts_current_not_process_cumulative(self):
        s=self.serials[0];self.record(s,'first',500000);self.session.reset(self.serials,self.names)
        b=MagicMock();b.root_dir=self.root;b.serials=self.serials;b.sessions=self.session;b.stats_scope.get.return_value=LIFETIME;b.dashboard_stats={a:{k:MagicMock() for k in ('gold','elixir','dark_elixir','spent_gold','spent_elixir','total_walls','runtime','combat_time','rate','worker_rate')} for a in self.serials};b.status_widgets={a:{k:MagicMock() for k in ('cycles','walls','recovery')} for a in self.serials};b.rate_for=FarmBot.rate_for;b.worker_rate_for=FarmBot.worker_rate_for;b.duration=FarmBot.duration;b.compact=FarmBot.compact
        FarmBot.refresh_stats(b)
        for a in self.serials:
            b.dashboard_stats[a]['gold'].set.assert_called_with('0');b.status_widgets[a]['cycles'].set.assert_called_with('0');b.status_widgets[a]['walls'].set.assert_called_with('0');b.status_widgets[a]['recovery'].set.assert_called_with('0')
        self.record(s,'second',900000);FarmBot.refresh_stats(b);b.dashboard_stats[s]['gold'].set.assert_called_with('910,000');b.status_widgets[s]['cycles'].set.assert_called_with('1')

if __name__=='__main__':unittest.main()
