"""Comprehensive unit tests for FarmBot v7 (7.0.0-alpha1) streaming, telemetry, ABR, and P2P upgrades."""
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import host
import stream_runtime
import telemetry_journal as tj
import udp_p2p
import vm_bridge


class TestPhase1BugFixes(unittest.TestCase):
    def test_bug1_vm_proxy_respects_wan_classification_header(self):
        """Bug 1: VM proxy must forward X-FarmBot-Client-Link: wan when client is WAN."""
        src = (HERE / 'vm_bridge.py').read_text(encoding='utf-8')
        self.assertIn('X-FarmBot-Client-Link:', src)
        self.assertIn('client_is_lan=None', src)
        host_src = (HERE / 'host.py').read_text(encoding='utf-8')
        self.assertIn("self.headers.get('X-FarmBot-Client-Link'", host_src)
        self.assertIn('client_is_lan=client_is_lan_vm', host_src)

    def test_bug2_host_uses_imported_urlencode_for_vm_telemetry(self):
        """Bug 2: Final VM telemetry fetch must not raise NameError for urllib.parse.urlencode."""
        host_src = (HERE / 'host.py').read_text(encoding='utf-8')
        self.assertNotIn('urllib.parse.urlencode', host_src)
        self.assertTrue(callable(host.urlencode))

    def test_bug3_freeze_span_attributes_encoder_stall_not_network(self):
        """Bug 3: A 2.9s freeze whose encoder dropped to 0.4 FPS inside the span must blame encoder, not network."""
        rec = {
            'intended': {'fps': 60, 'target': 'vm:gaming'},
            'actual': {'freezes': 1, 'frame_interval_max_ms': 2949.0},
            'client_timeline': [
                {'t': 10.0, 'fps': 58, 'pkt_max_ms': 18.0, 'dec_max_ms': 18.0, 'ren_max_ms': 18.0, 'frz': 0},
                {'t': 13.0, 'fps': 12, 'pkt_max_ms': 2949.0, 'dec_max_ms': 2949.0, 'ren_max_ms': 2949.0, 'frz': 1},
            ],
            'host_timeline': [
                {'t': 10.0, 'enc': 60.0, 'cap_max': 2.5, 'ws_max': 4.0},
                # Encoder collapsed mid-freeze (+11.0s), then recovered to 60 FPS by +13.0s!
                {'t': 11.0, 'enc': 0.4, 'cap_max': 14.0, 'ws_max': 5.0},
                {'t': 13.0, 'enc': 60.0, 'cap_max': 2.0, 'ws_max': 3.0},
            ],
        }
        incidents = tj.analyze_incidents_v3(rec)
        self.assertTrue(incidents)
        top = incidents[0]
        self.assertEqual(top['confidence'], 'confirmed')
        self.assertEqual(top['owner'], 'FarmBot5/native_worker/farmbot7_nvenc.cpp')
        self.assertIn('0.4', top['unknown'])
        self.assertIn('freeze_span', top['recorded'])

    def test_bug4_android_does_not_exclude_render_stalls_ge_500ms(self):
        """Bug 4: onFrameRendered must record >= 500ms render stalls instead of dropping them."""
        java_src = (HERE / 'android_native' / 'src' / 'com' / 'personal' / 'farmbot5' / 'NativeConsoleActivity.java').read_text(encoding='utf-8')
        self.assertNotIn('if (rdt < 500.0)', java_src)
        self.assertIn('rdt < 60_000.0', java_src)
        self.assertIn('render_stalls_ge_500ms', java_src)

    def test_bug5_cap_ms_avg_is_distinct_from_cap_ms_max(self):
        """Bug 5: stream_runtime must read cap_ms_avg (not copy cap_ms_max)."""
        sr_src = (HERE / 'stream_runtime.py').read_text(encoding='utf-8')
        self.assertIn("st.get('cap_ms_avg')", sr_src)
        self.assertIn("st.get('enc_ms_avg')", sr_src)
        self.assertNotIn("'cap_ms_avg': round(float(st.get('cap_ms_max')", sr_src)

    def test_bug6_per_session_proxy_stats_isolated(self):
        """Bug 6: VM proxy stats must be isolated by run_id and never leak across sessions."""
        br = vm_bridge.VmGamingBridge()
        with br._lock:
            b1 = br._get_or_create_proxy_bucket_unlocked('run_aaa')
            b1['tx_bytes'] = 1024
            b1['write_stalls'] = 2
            b2 = br._get_or_create_proxy_bucket_unlocked('run_bbb')
            b2['tx_bytes'] = 4096
            b2['write_stalls'] = 0
        s1 = br.get_proxy_stats('run_aaa')
        s2 = br.get_proxy_stats('run_bbb')
        s3 = br.get_proxy_stats('run_missing')
        self.assertEqual(s1['tx_bytes'], 1024)
        self.assertEqual(s1['write_stalls'], 2)
        self.assertEqual(s2['tx_bytes'], 4096)
        self.assertEqual(s2['write_stalls'], 0)
        self.assertEqual(s3['tx_bytes'], 0)


class TestPhase2AsyncNativeEngine(unittest.TestCase):
    def test_cpp_async_3stage_pipeline_and_compiled_binary(self):
        cpp = (HERE / 'native_worker' / 'farmbot7_nvenc.cpp').read_text(encoding='utf-8')
        self.assertIn('ID3D10Multithread', cpp)
        self.assertIn('SetMultithreadProtected(TRUE)', cpp)
        self.assertIn('kRingSize = 4', cpp)
        self.assertIn('async_3stage', cpp)
        self.assertIn('std::thread outThread', cpp)
        self.assertIn('std::thread capThread', cpp)
        self.assertIn('cap_ms_avg', cpp)
        self.assertIn('enc_ms_avg', cpp)
        self.assertIn('raw_dropped', cpp)
        self.assertIn('out_dropped', cpp)
        exe = HERE / 'bin' / 'farmbot7_nvenc.exe'
        self.assertTrue(exe.is_file() and exe.stat().st_size > 100_000)


class TestPhase3AbrAndVmUdpP2p(unittest.TestCase):
    def test_abr_steps_down_on_lan_network_congestion_and_recovers(self):
        abr = stream_runtime.AdaptiveBitrateController(base_kbps=12000, fps=60, is_lan=True, quality='1080u')
        # Tick 1 high send -> pressure only (no knee-jerk drop)
        kb1, r1 = abr.evaluate(eff_send_ms=42.0, enc_fps=58.0)
        self.assertIsNone(kb1)
        self.assertEqual(r1, 'network_pressure')
        # Tick 2 sustained high send -> smooth step-down
        kb2, r2 = abr.evaluate(eff_send_ms=48.0, enc_fps=56.0)
        self.assertIsNotNone(kb2)
        self.assertLess(kb2, 12000)
        self.assertEqual(r2, 'network_congestion')
        # Sustained stability (5 clean ticks on LAN) -> gradual recovery
        recovered = None
        for _ in range(5):
            recovered, reason = abr.evaluate(eff_send_ms=6.0, enc_fps=59.5)
        self.assertIsNotNone(recovered)
        self.assertGreater(recovered, kb2)
        self.assertEqual(reason, 'stability_recovery')

    def test_abr_separates_encoder_overload_from_network_congestion(self):
        abr = stream_runtime.AdaptiveBitrateController(base_kbps=10000, fps=60, is_lan=True, quality='1080')
        reasons = []
        for _ in range(3):
            kb, r = abr.evaluate(eff_send_ms=5.0, enc_fps=45.0, enc_ms_max=34.0, raw_dropped=8)
            reasons.append((kb, r))
        self.assertEqual(reasons[-1][1], 'encoder_overload')
        self.assertTrue(abr.encoder_overloaded)
        self.assertFalse(abr.network_congested)
        self.assertIsNotNone(reasons[-1][0])
        self.assertLess(reasons[-1][0], 10000)

    def test_system_resource_sampler_returns_valid_bounds(self):
        sampler = stream_runtime._SystemResourceSampler()
        s1 = sampler.sample()
        s2 = sampler.sample()
        for s in (s1, s2):
            self.assertGreaterEqual(s['cpu_pct'], 0.0)
            self.assertLessEqual(s['cpu_pct'], 100.0)
            self.assertGreaterEqual(s['ram_pct'], 0.0)
            self.assertLessEqual(s['ram_pct'], 100.0)
            if os.name == 'nt':
                self.assertGreater(s['ram_avail_mb'], 0)

    def test_udp_p2p_allows_vm_gaming_and_skips_stun_on_lan(self):
        host_src = (HERE / 'host.py').read_text(encoding='utf-8')
        self.assertNotIn('vm:gaming uses zero-decode WebSocket proxy', host_src)
        p2p_src = (HERE / 'udp_p2p.py').read_text(encoding='utf-8')
        self.assertIn('def _video_loop_vm(', p2p_src)
        self.assertIn('class _VmWsClient', p2p_src)
        with mock.patch.object(udp_p2p, 'stun_discover', side_effect=AssertionError('STUN should be skipped on LAN')):
            mgr = udp_p2p.UdpP2pManager()
            fake_ctrl = mock.MagicMock()
            offer = mgr.create_offer(fake_ctrl, 'dev1', {'admin': True}, {
                'target': 'vm:gaming', 'quality': '1080', 'fps': 60, 'codec': 'hevc',
                'gaming': True, 'prefer_lan': True, 'run_id': 'run_test123',
            })
            try:
                self.assertTrue(offer['ok'])
                self.assertEqual(offer['host_public_ip'], '')
                self.assertGreater(offer['host_port'], 0)
            finally:
                mgr.close_all()


class TestPhase4AndroidAndVersionSync(unittest.TestCase):
    def test_android_enables_lan_and_vm_p2p_and_adaptive_vsync_pacing(self):
        java_src = (HERE / 'android_native' / 'src' / 'com' / 'personal' / 'farmbot5' / 'NativeConsoleActivity.java').read_text(encoding='utf-8')
        self.assertIn('"vm:gaming".equals(currentTarget)', java_src)
        self.assertNotIn('if (!p2pStarted && !usedLan && currentTarget.startsWith("monitor:"))', java_src)
        self.assertIn('boolean useVsyncPacing =', java_src)
        self.assertIn('snapToNextVsync(desiredNs, nowNs)', java_src)

    def test_v7_version_alignment_across_host_manifest_and_installer(self):
        self.assertEqual(host.APK_VERSION_CODE, 700)
        self.assertEqual(host.APK_VERSION_NAME, '7.0.0-alpha1')
        manifest = (HERE / 'android_native' / 'AndroidManifest.xml').read_text(encoding='utf-8')
        self.assertIn('android:versionCode="700"', manifest)
        self.assertIn('android:versionName="7.0.0-alpha1"', manifest)
        iss = (HERE / 'FarmBot5.iss').read_text(encoding='utf-8')
        self.assertIn('AppVersion=7.0.0-alpha1', iss)


if __name__ == '__main__':
    unittest.main()
