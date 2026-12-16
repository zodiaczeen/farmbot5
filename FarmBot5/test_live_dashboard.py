"""Dashboard telemetry, permissions and final-report retries."""
import json
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import test_host_unit as fixtures
from session_report import SessionReportStore


class LiveDashboardTests(unittest.TestCase):
    setUp = fixtures.HostStep2Tests.setUp
    tearDown = fixtures.HostStep2Tests.tearDown

    def test_active_and_stale_samples(self):
        c = self.ctrl
        c.gpu_next_sample = time.monotonic() + 60
        conn = object()
        c.stream_sessions[conn] = threading.Event()
        c.stream_meta[conn] = dict(dev_key='one', run_id='abc')
        c.record_dashboard_sample(conn, 'monitor:0', dict(enc_fps=60, fresh_cap_fps=39))
        c.record_dashboard_sample(conn, 'monitor:0', dict(ren_fps=58, rtt_ms=4.2), True)
        code, raw, _ = fixtures.dispatch(c, 'GET', '/api/status?live=1', headers=self.auth)
        self.assertEqual(code, 200)
        result = json.loads(raw)['live']
        row = result['streams'][0]
        self.assertEqual(row['receiver']['ren_fps'], 58)
        self.assertEqual(row['fresh_cap_fps'], 39)
        self.assertNotIn('run_id', row)
        self.assertEqual(c.dashboard_health(True)['streams'][0]['run_id'], 'abc')
        c.stream_meta[conn]['receiver']['at'] -= 6
        self.assertFalse(c.dashboard_health()['streams'][0]['receiver'])
        c.stream_sessions[conn].set()
        self.assertFalse(c.dashboard_health()['streams'])
        c.stream_sessions.clear()

    def test_guest_cannot_read_admin_metrics(self):
        c = self.ctrl
        invite = c.access.view_invitation()
        _, _, hdr = fixtures.dispatch(c, 'POST', '/api/pair', {'token': invite['token']})
        guest = {'Cookie': hdr['Set-Cookie'].split(';')[0]}
        code, raw, _ = fixtures.dispatch(c, 'GET', '/api/status?live=1', headers=guest)
        self.assertEqual(code, 200)
        self.assertNotIn('live', json.loads(raw))
        self.assertEqual(fixtures.dispatch(c, 'GET', '/api/pc/stream-samples', headers=guest)[0], 403)

    def test_memory_plan_and_process_details_are_admin_only(self):
        import vm_bridge
        c = self.ctrl
        vm = vm_bridge.VmGamingBridge()
        vm.status = Mock(return_value=dict(available=True, state='Off', orchestrator=dict(mode='IDLE')))
        vm._host_free_ram_gb = Mock(return_value=7.2)
        vm._run_ps = Mock(return_value=(True, '[]'))
        c._vm_bridge = vm
        c._gaming_room = Mock()
        c._gaming_room.snapshot.return_value = {}
        code, raw, _ = fixtures.dispatch(c, 'GET', '/api/gaming/room', headers=self.auth)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)['vm']['memory']['planned_mb'], 4608)
        code, raw, _ = fixtures.dispatch(c, 'POST', '/api/gaming/host-ram', {}, headers=self.auth)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)['planned_mb'], 4608)
        invite = c.access.view_invitation()
        _, _, hdr = fixtures.dispatch(c, 'POST', '/api/pair', {'token': invite['token']})
        guest = {'Cookie': hdr['Set-Cookie'].split(';')[0]}
        for url in ['/api/gaming/room', '/api/gaming/vm-status']:
            code, raw, _ = fixtures.dispatch(c, 'GET', url, headers=guest)
            self.assertIn(code, (200, 403))
            self.assertNotIn(b'planned_mb', raw)
            self.assertNotIn(b'orchestrator', raw)
        self.assertEqual(fixtures.dispatch(c, 'POST','/api/gaming/host-ram',{},headers=guest)[0],403)
        vm._run_ps.assert_called_once()

    def test_feedback_distinguishes_guest_ram_and_expired_queue(self):
        import resource_network_agent as agents
        c = self.ctrl
        conn = object()
        c.stream_meta[conn] = dict(dev_key='one')
        sample = dict(ram_pct=75, ram_avail_mb=768, net_state='queuing',
                      qdelay_fresh=False, qdelay_ms=144, fec_group=4, pacing_kbps=12000)
        with patch.object(agents,'get_orchestrator') as manager:
            c.record_dashboard_sample(conn, 'monitor:0', sample)
            manager.assert_not_called()
            c.record_dashboard_sample(conn, 'vm:gaming', sample)
            manager.return_value.ram.ingest_guest_ram.assert_called_once_with(75,768)
        sender = c.stream_meta[conn]['sender']
        self.assertNotIn('qdelay_ms', sender)
        self.assertEqual(sender['fec_group'], 4)
        self.assertEqual(sender['net_state'], 'queuing')

    def test_guest_vm_sample_only_matches_exact_run(self):
        c = self.ctrl
        conn = object()
        c.stream_meta[conn] = dict(dev_key='one', target='vm:gaming', run_id='abc')
        vm = Mock()
        vm.proxy_http.return_value = (200, json.dumps({'streams': [
            dict(run_id='other', enc_fps=23), dict(run_id='abc', enc_fps=59)
        ]}), 'application/json')
        with patch.object(c, 'vm', return_value=vm):
            c._sample_guest_stream([(conn, 'abc')])
        self.assertFalse(vm.proxy_http.call_args.kwargs['auto_boot'])
        self.assertEqual(c.stream_meta[conn]['sender']['enc_fps'], 59)


class ResourcePlanningTests(unittest.TestCase):
    def test_ram_bounds_and_windows_reserve(self):
        from resource_network_agent import RamManagerAgent
        size = RamManagerAgent.recommend_vm_ram_mb
        for tenth in range(201):
            free = tenth / 10
            budget = size(free)
            if budget:
                self.assertGreaterEqual(budget, 3072)
                self.assertLessEqual(budget, 8192)
                self.assertGreaterEqual(free - budget / 1024 + 1e-9, 2.6)
                self.assertEqual(budget % 512, 0)
        self.assertEqual(size(5.6), 3072)
        self.assertEqual(size(7.2, reserve_host_gb=4), 3072)
        self.assertEqual(size(7.2, min_gb=5), 0)
        self.assertEqual(size(15, max_gb=4.5), 4608)

    def test_preflight_and_actual_boot_agree(self):
        import vm_bridge
        import resource_network_agent as agent
        vm = vm_bridge.VmGamingBridge()
        vm.status = Mock(return_value=dict(available=True, state='Off'))
        vm._run_ps = Mock(return_value=(True, ''))
        vm._start_memory_governor = Mock()
        ram = agent.RamManagerAgent()
        ram.prepare_for_vm_boot = Mock()
        with patch.object(agent, 'get_orchestrator', return_value=Mock(ram=ram)):
            vm._host_free_ram_gb = Mock(return_value=5.5)
            self.assertFalse(vm.ensure_running(wait_ready=False)['ok'])
            vm._run_ps.assert_not_called()
            vm._host_free_ram_gb.return_value = 10
            self.assertEqual(vm.memory_plan(max_gb=5)['planned_mb'], 5120)
            self.assertTrue(vm.ensure_running(wait_ready=False, max_gb=5)['ok'])
            command = vm._run_ps.call_args[0][0]
            self.assertIn('-StartupBytes 5368709120 -ErrorAction Stop', command)
            self.assertIn('-DynamicMemoryEnabled $false', command)

    def test_unavailable_agent_and_failed_measurement(self):
        import vm_bridge
        vm = vm_bridge.VmGamingBridge()
        vm._host_free_ram_gb = Mock(return_value=0)
        with patch.dict('sys.modules', resource_network_agent=None):
            self.assertFalse(vm.memory_plan()['can_boot'])
            vm._host_free_ram_gb.return_value = 8
            self.assertEqual(vm.memory_plan()['manager'], 'fallback')
            self.assertEqual(vm.memory_plan()['planned_mb'], 3072)

    def test_ignore_expired_rtt(self):
        import stream_runtime
        abr = stream_runtime.AdaptiveBitrateController(8000, fps=60, is_lan=True, quality='1080')
        abr.ingest_receiver_feedback({'rtt_ms':400, 'rtt_fresh':False, 'loss_pct':1})
        rx, baseline = abr._fresh_rx_feedback()
        self.assertNotIn('rtt_ms', rx)
        self.assertIsNone(baseline)

    def test_agent_in_both_windows_manifests(self):
        from pathlib import Path
        for name in ('FarmBot5.spec','build_windows.bat'):
            self.assertIn('resource_network_agent.py', Path(__file__).with_name(name).read_text(encoding='utf8'))


class PlayHistoryTests(unittest.TestCase):
    def test_only_confirmed_room_time_counts_and_no_double_close(self):
        from gaming_room import GamingRoomManager
        with tempfile.TemporaryDirectory() as root:
            games = [dict(id="a", path="a.exe"), dict(id="b", path="b.exe")]
            writes = Mock()
            room = GamingRoomManager(root, lambda p,d: games, writes, Mock(), lambda: [])
            with room.lock, patch('gaming_room.time.monotonic', side_effect=[2, 3, 68, 93, 143, 155, 180]):
                room.track_play('unpinned.exe')
                writes.assert_not_called()
                room.track_play('a.exe')
                active = room._library_snapshot()
                self.assertEqual(active[0]['play_seconds'], 65)
                self.assertNotIn('play_seconds', games[0])
                room.track_play('b.exe')
                self.assertEqual(games[0]['play_seconds'], 90)
                room.track_play()
                room.track_play()
                self.assertEqual(games[1]['play_seconds'], 50)
                self.assertEqual(room._library_snapshot(), games)
                self.assertEqual(writes.call_count, 3)


class ReportRetryTests(unittest.TestCase):
    def test_decoder_and_display_gaps_are_separate(self):
        from session_report import analyze_verdicts
        verdicts = analyze_verdicts(dict(source='android', actual=dict(frames=12, freezes=2,
                                   frame_interval_max_ms=182, render_interval_max_ms=50)))
        self.assertTrue(any('decoder output gaps' in v for v in verdicts))
        self.assertTrue(any('PRESENTATION GAP' in v for v in verdicts))

    def test_repeated_upload_and_changed_sample(self):
        with tempfile.TemporaryDirectory() as temp:
            store = SessionReportStore(temp)
            payload = dict(source='android', run_id='a', session_id='a', duration_sec=9,
                           intended=dict(target='vm:gaming', fps=60),
                           actual=dict(fps_avg=59, frames=531, input_ack_avg_ms=4.2, jitter_avg_ms=2.7),
                           client_timeline=[dict(t=1, fps=60)])
            first = store.save(payload)
            second = store.save(payload)
            self.assertEqual(first['file'], second['file'])
            self.assertTrue(second['duplicate'])
            self.assertEqual(len(store.list_reports()), 1)
            self.assertEqual(store.list_reports()[0]['fps_tail'], [60])
            self.assertEqual(store.list_reports()[0]['jitter_ms'], 2.7)
            payload['actual']['frames'] += 1
            self.assertNotEqual(first['file'], store.save(payload)['file'])
            rows = store.list_reports()
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]['history_id'], rows[1]['history_id'])
            store.journal.stop()
