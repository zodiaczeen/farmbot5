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
    def test_cpp_async_4stage_nvenc_and_native_udp_compiled_binary(self):
        cpp = (HERE / 'native_worker' / 'farmbot7_nvenc.cpp').read_text(encoding='utf-8')
        # True hardware async NVENC (no blocking bitstream lock on submit thread!)
        self.assertIn('ID3D10Multithread', cpp)
        self.assertIn('SetMultithreadProtected(TRUE)', cpp)
        self.assertIn('kRingSize = 5', cpp)
        self.assertIn('kAsyncDepth = 3', cpp)
        self.assertIn('NV_ENC_CAPS_ASYNC_ENCODE_SUPPORT', cpp)
        self.assertIn('enableEncodeAsync', cpp)
        self.assertIn('nvEncRegisterAsyncEvent', cpp)
        self.assertIn('std::thread lockThread', cpp)
        self.assertIn('std::thread capThread', cpp)
        self.assertIn('std::thread netThread', cpp)
        # Complete native C++ Winsock2 UDP + 64-bit XOR-FEC network delivery
        self.assertIn('struct NativeUdpTransport', cpp)
        self.assertIn('WSAStartup', cpp)
        self.assertIn('PKT_FEC_PARITY', cpp)
        self.assertIn('async_4stage_native_udp', cpp)
        self.assertIn('cap_ms_avg', cpp)
        self.assertIn('enc_ms_avg', cpp)
        self.assertIn('raw_dropped', cpp)
        self.assertIn('out_dropped', cpp)
        exe = HERE / 'bin' / 'farmbot7_nvenc.exe'
        self.assertTrue(exe.is_file() and exe.stat().st_size > 100_000)

    def test_native_cpp_udp_session_attaches_to_running_worker_with_zero_python_video(self):
        fake_wk = mock.MagicMock()
        fake_wk.native_udp = True
        fake_wk.closed = False
        fake_wk.start_native_udp.return_value = {'ok': True, 'port': 49123, 'public_ip': '', 'public_port': 0}
        fake_ch = mock.MagicMock()
        fake_ch.info_json = '{"type":"stream_info","codec":"hevc"}'
        fake_ctrl = mock.MagicMock()
        mgr = udp_p2p.UdpP2pManager()
        with mock.patch.object(stream_runtime, 'find_active_native_worker', return_value=(fake_wk, fake_ch)):
            offer = mgr.create_offer(fake_ctrl, 'dev_nat', {'admin': True}, {
                'target': 'monitor:0', 'quality': '1080', 'fps': 60, 'codec': 'hevc', 'prefer_lan': True,
            })
            try:
                self.assertTrue(offer['ok'])
                self.assertEqual(offer['transport_engine'], 'native_cpp_udp')
                self.assertEqual(offer['host_port'], 49123)
                fake_wk.start_native_udp.assert_called_once()
            finally:
                mgr.close_all()

    def test_direct_vm_p2p_offer_supports_kernel_winnat_and_external_vswitch(self):
        br = vm_bridge.VmGamingBridge()
        # 1. Kernel WinNAT direct path (0 host user-space bridge!)
        vm_resp = json.dumps({
            'ok': True, 'session_id': 'vm_sid1', 'token': 'aa' * 16,
            'host_port': 47998, 'host_lan_ips': ['172.25.37.86'],
            'host_public_ip': '', 'host_public_port': 0, 'transport_engine': 'native_cpp_udp',
        }).encode('utf-8')
        with mock.patch.object(br, 'status', return_value={'farmbot_ready': True, 'ip': '172.25.37.86'}), \
             mock.patch.object(br, 'detect_direct_udp_route', return_value={'mode': 'kernel_winnat', 'kernel_nat_port': 47998, 'vm_direct_lan_ips': []}), \
             mock.patch.object(br, 'proxy_http', return_value=(200, vm_resp, 'application/json')):
            res = br.create_direct_p2p_offer({'target': 'vm:gaming', 'prefer_lan': True})
            self.assertTrue(res['ok'])
            self.assertTrue(res['direct_vm'])
            self.assertEqual(res['direct_mode'], 'kernel_winnat')
            self.assertEqual(res['host_port'], 47998)
            self.assertEqual(res['transport_engine'], 'native_cpp_udp')
        # 2. External vSwitch direct path
        with mock.patch.object(br, 'status', return_value={'farmbot_ready': True, 'ip': '192.168.1.90'}), \
             mock.patch.object(br, 'detect_direct_udp_route', return_value={'mode': 'external_vswitch', 'kernel_nat_port': 0, 'vm_direct_lan_ips': ['192.168.1.90']}), \
             mock.patch.object(br, 'proxy_http', return_value=(200, vm_resp, 'application/json')):
            res2 = br.create_direct_p2p_offer({'target': 'vm:gaming', 'prefer_lan': True})
            self.assertTrue(res2['direct_vm'])
            self.assertEqual(res2['direct_mode'], 'external_vswitch')
            self.assertEqual(res2['host_lan_ips'], ['192.168.1.90'])
        # 3. Direct VM setup script present
        ps1 = HERE / 'gpup_vm' / 'Enable-DirectVmLan.ps1'
        self.assertTrue(ps1.is_file())
        self.assertIn('Add-NetNatStaticMapping', ps1.read_text(encoding='utf-8'))

    def test_bulk_xor_fec_encode_decode_bit_exact_and_stats_seq_guard(self):
        import struct
        tok = b'\x11\x22\x33\x44\x55\x66\x77\x88'
        # Non-multiple of MAX_CHUNK_DATA (1152) so final chunk is shorter (tests zero tail padding!)
        payload = bytes((i * 37 + 13) & 0xFF for i in range(1152 * 3 + 317))
        pkts = udp_p2p.encode_video_frame_packets(tok, 42, False, 12345, payload)
        chunks = {}
        fecs = []
        for raw in pkts:
            ptype, body = udp_p2p.parse_packet(raw, tok)
            if ptype == udp_p2p.PKT_VIDEO_CHUNK:
                fid, idx, cnt, flags, ts_ms = struct.unpack_from('>IBBBI', body, 0)
                chunks[idx] = body[11:]
            elif ptype == udp_p2p.PKT_FEC_PARITY:
                fid, gs, gl, flags, ts_ms, lxor, cnt = struct.unpack_from('>IBBBIHB', body, 0)
                fecs.append((gs, gl, lxor, body[14:]))
        self.assertEqual(len(chunks), 4)
        self.assertTrue(fecs)
        # Verify recovery of every missing chunk (including short final chunk if grouped)
        for gs, gl, lxor, pdata in fecs:
            # Verify parity matches reference byte-by-byte XOR
            grp = [chunks[i] for i in range(gs, gs + gl)]
            ref = bytearray(max(len(c) for c in grp))
            for c in grp:
                for i, b in enumerate(c):
                    ref[i] ^= b
            self.assertEqual(pdata, bytes(ref))
            for drop_i in range(gs, gs + gl):
                partial = {k: v for k, v in chunks.items() if k != drop_i}
                rec = udp_p2p.decode_xor_fec_recovery(partial, gs, gl, lxor, pdata)
                self.assertIsNotNone(rec)
                self.assertEqual(rec[0], drop_i)
                self.assertEqual(rec[1], chunks[drop_i])
        # Verify stats_seq stale-window guard in C++ and stream_runtime.py
        cpp = (HERE / 'native_worker' / 'farmbot7_nvenc.cpp').read_text(encoding='utf-8')
        sr = (HERE / 'stream_runtime.py').read_text(encoding='utf-8')
        self.assertIn('stats_seq', cpp)
        self.assertIn('stats_stale', sr)
        self.assertIn('auBufPool', cpp)
        self.assertIn('present_sync_fps', cpp)
        self.assertIn('g_fec_group_size', cpp)

    def test_gaming_active_vm_governor_allows_100pct_and_protects_host(self):
        import vm_governor as vg
        self.assertEqual(vg.MODE_PROFILES['GAMING_ACTIVE']['max_pct'], 100)
        self.assertEqual(vg.MODE_PROFILES['GAMING_ACTIVE']['weight'], 100)
        # During gameplay with host headroom -> 100% GAMING_ACTIVE (not capped at 85%!)
        self.assertEqual(vg.select_orchestrator_mode(2.0, 45.0, 'explorer.exe', prev_mode='BALANCED', gaming_active=True), 'GAMING_ACTIVE')
        # Hysteresis holds GAMING_ACTIVE until critical host saturation (>= 88%)
        self.assertEqual(vg.select_orchestrator_mode(1.0, 84.0, 'chrome.exe', prev_mode='GAMING_ACTIVE', gaming_active=True), 'GAMING_ACTIVE')
        self.assertEqual(vg.select_orchestrator_mode(1.0, 90.0, 'chrome.exe', prev_mode='GAMING_ACTIVE', gaming_active=True), 'GUEST_BURST')
        # Active IDE + heavy host CPU yields gracefully to BALANCED
        self.assertEqual(vg.select_orchestrator_mode(1.0, 70.0, 'code.exe', prev_mode='GAMING_ACTIVE', gaming_active=True), 'BALANCED')
        # Non-gaming behavior preserved 100%
        self.assertEqual(vg.select_orchestrator_mode(2.0, 30.0, 'code.exe', prev_mode='BALANCED', gaming_active=False), 'HOST_CODING')

    def test_receiver_driven_abr_adaptive_fec_and_dynamic_resolution_scaling(self):
        abr = stream_runtime.AdaptiveBitrateController(base_kbps=12000, fps=60, is_lan=True, quality='1080u')
        # 1. Spotless LAN receiver feedback -> Adaptive FEC disables parity overhead (group=0) after 6 clean ticks
        for _ in range(6):
            abr.ingest_receiver_feedback({'loss_pct': 0.0, 'fec_rec': 0, 'jitter_ms': 1.2, 'q_age_ms': 1.5, 'ren_fps': 60, 'late': 0, 'rtt_ms': 5.0})
            abr.evaluate(eff_send_ms=2.0, enc_fps=60.0)
        self.assertEqual(abr.recommended_fec_group(), 6)
        # 2. Sudden receiver packet loss on UDP (even while local send_ms=2ms looks fast!) -> steps bitrate down + tightens FEC to group=2
        abr.ingest_receiver_feedback({'loss_pct': 4.5, 'fec_rec': 5, 'jitter_ms': 18.0, 'q_age_ms': 40.0, 'ren_fps': 48, 'late': 6, 'rtt_ms': 45.0})
        kb, reason = abr.evaluate(eff_send_ms=2.0, enc_fps=59.0)
        self.assertIsNotNone(kb)
        self.assertLess(kb, 12000)
        self.assertEqual(reason, 'receiver_congestion')
        self.assertEqual(abr.recommended_fec_group(), 2)
        # 3a. LAN must NEVER trigger DRS (killing C++ NVENC/UDP worker) or flag 38 FPS game late_frames as congestion
        abr.scale = abr.min_scale
        for _ in range(5):
            abr.ingest_receiver_feedback({'loss_pct': 0.0, 'fec_rec': 0, 'jitter_ms': 4.0, 'q_age_ms': 2.0, 'ren_fps': 38, 'late': 38, 'rtt_ms': 5.0})
            _, r_lan = abr.evaluate(eff_send_ms=2.0, enc_fps=38.0, enc_ms_avg=10.0)
            self.assertNotIn(r_lan, ('drs_step_down', 'receiver_congestion', 'receiver_pressure'))
        # 3b. Sustained severe WAN packet loss at bitrate floor -> Dynamic Resolution Scaling steps down 1080u -> 1080
        abr_wan = stream_runtime.AdaptiveBitrateController(3800, fps=60, is_lan=False, quality='1080u', base_quality='1080u')
        abr_wan.scale = abr_wan.min_scale
        stepped_q = None
        for _ in range(4):
            abr_wan.ingest_receiver_feedback({'loss_pct': 5.5, 'fec_rec': 6, 'jitter_ms': 28.0, 'q_age_ms': 50.0, 'ren_fps': 42, 'late': 9, 'rtt_ms': 120.0})
            _, r = abr_wan.evaluate(eff_send_ms=2.0, enc_fps=58.0)
            if r == 'drs_step_down':
                stepped_q = abr_wan.recommended_quality()
        self.assertEqual(stepped_q, '1080')

    def test_vm_ping_forwards_to_vm_and_android_transport_handover_isolated(self):
        p2p_src = (HERE / 'udp_p2p.py').read_text(encoding='utf-8')
        self.assertIn("if self.target == 'vm:gaming' and self._vm_ctrl_ws is not None:", p2p_src)
        self.assertIn('UdpVmCtrlRx', p2p_src)
        java_src = (HERE / 'android_native' / 'src' / 'com' / 'personal' / 'farmbot5' / 'NativeConsoleActivity.java').read_text(encoding='utf-8')
        self.assertIn('transportHandoverLock', java_src)
        self.assertIn('activeTransportIsUdp', java_src)
        self.assertIn('qau.transportGen != activeTransportGen', java_src)
        self.assertIn('boolean isFrameLate =', java_src)
        self.assertIn('"rx_feedback"', java_src)
        self.assertIn('resetTransportToWebSocket()', java_src)
        self.assertIn('diagLastInputRttMs', java_src)

    def test_v7_alpha3_integration_regressions(self):
        # 1. vm_bridge uses self._orchestrator (never nonexistent self.governor!)
        vb_src = (HERE / 'vm_bridge.py').read_text(encoding='utf-8')
        self.assertNotIn('self.governor', vb_src)
        br = vm_bridge.VmGamingBridge()
        fake_orch = mock.MagicMock()
        br._orchestrator = fake_orch
        br._adjust_gaming_stream_refs(+1)
        br._adjust_gaming_stream_refs(+1)
        fake_orch.set_gaming_active.assert_called_with(True)
        br._adjust_gaming_stream_refs(-1)
        fake_orch.set_gaming_active.assert_called_with(True)
        br._adjust_gaming_stream_refs(-1)
        fake_orch.set_gaming_active.assert_called_with(False)

        # 2. Direct VM offer passes bind_ip on kernel_winnat & close_direct_p2p_session forwards /api/p2p/close
        vm_resp = json.dumps({
            'ok': True, 'session_id': 'vm_sid_close', 'token': 'bb' * 16,
            'host_port': 47998, 'host_lan_ips': ['172.25.37.86'],
            'host_public_ip': '', 'host_public_port': 0, 'transport_engine': 'native_cpp_udp',
        }).encode('utf-8')
        with mock.patch.object(br, 'status', return_value={'farmbot_ready': True, 'ip': '172.25.37.86'}), \
             mock.patch.object(br, 'detect_direct_udp_route', return_value={
                 'mode': 'kernel_winnat', 'kernel_nat_port': 47998,
                 'kernel_nat_internal_ip': '10.77.0.2', 'vm_direct_lan_ips': [],
             }), \
             mock.patch.object(br, 'proxy_http', return_value=(200, vm_resp, 'application/json')) as m_px:
            offer = br.create_direct_p2p_offer({'target': 'vm:gaming', 'prefer_lan': True})
            self.assertTrue(offer['direct_vm'])
            sent_cfg = json.loads(m_px.call_args.kwargs['body_bytes'].decode('utf-8'))
            self.assertEqual(sent_cfg['bind_ip'], '10.77.0.2')
            self.assertEqual(sent_cfg['bind_port'], 47998)
            self.assertTrue(br.close_direct_p2p_session('vm_sid_close'))

        # 3. DRS retains original base_quality across encoder restarts and steps back up after 20 clean ticks
        abr_restarted = stream_runtime.AdaptiveBitrateController(
            base_kbps=8000, fps=60, is_lan=True, quality='1080', base_quality='1080u',
        )
        restored = None
        for _ in range(20):
            _, r = abr_restarted.evaluate(eff_send_ms=2.0, enc_fps=60.0)
            if r == 'drs_step_up':
                restored = abr_restarted.recommended_quality()
        self.assertEqual(restored, '1080u')

        # 4. Hotfix regressions: no bare CREATE_NO_WINDOW NameError in detect_direct_udp_route & valid import in host.py
        host_src = (HERE / 'host.py').read_text(encoding='utf-8')
        self.assertNotIn('stream_runtime.record_rx_feedback_for_target', host_src)
        self.assertIn('from stream_runtime import record_rx_feedback_for_target', host_src)
        self.assertNotIn('creationflags=CREATE_NO_WINDOW', vb_src)
        fake_cp = mock.MagicMock(returncode=0, stdout='{"ExternalPort":47998,"InternalPort":47998,"InternalIPAddress":"10.77.0.2"}')
        br2 = vm_bridge.VmGamingBridge()
        with mock.patch.object(br2, 'status', return_value={'farmbot_ready': True, 'ip': '172.25.37.86'}), \
             mock.patch('vm_bridge.subprocess.run', return_value=fake_cp):
            rt = br2.detect_direct_udp_route()
            self.assertEqual(rt['mode'], 'kernel_winnat')
            self.assertEqual(rt['kernel_nat_port'], 47998)
            self.assertEqual(rt['kernel_nat_internal_ip'], '10.77.0.2')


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
        self.assertEqual(host.APK_VERSION_CODE, 810)
        self.assertEqual(host.APK_VERSION_NAME, '8.0.0-alpha11')
        manifest = (HERE / 'android_native' / 'AndroidManifest.xml').read_text(encoding='utf-8')
        self.assertIn('android:versionCode="810"', manifest)
        self.assertIn('android:versionName="8.0.0-alpha11"', manifest)
        self.assertIn('android:label="FarmBot"', manifest)
        iss = (HERE / 'FarmBot5.iss').read_text(encoding='utf-8')
        self.assertIn('AppVersion=8.0.0-alpha11', iss)


class TestV8MidnightVioletUiRedesign(unittest.TestCase):
    def test_web_dashboard_has_5_tab_nav_subnav_hero_and_all_pages(self):
        html = (HERE / 'web' / 'index.html').read_text(encoding='utf-8')
        for token in (
            'id="v8Rail"', 'data-v8-group="home"', 'data-v8-group="play"',
            'data-v8-group="pc"', 'data-v8-group="farm"', 'data-v8-group="more"',
            'id="v8Subnav"', 'id="v8Hero"', 'id="v8HomeFarmList"',
            'id="v8HealthChart"', 'id="grHealthStrip"', 'id="grSearchInput"',
            'id="v8ThemeBtn"', 'id="v8SearchBtn"',
        ):
            self.assertIn(token, html)
        for page_id in (
            'pcoverview', 'gamingroom', 'desktop', 'previews', 'overview',
            'accounts', 'strategy', 'analytics', 'pcfiles', 'logs', 'diagnostics',
        ):
            self.assertIn(f'id="{page_id}" class="page"', html)

    def test_style_css_has_midnight_violet_and_theme_variants(self):
        css = (HERE / 'web' / 'style.css').read_text(encoding='utf-8').lower()
        for token in (
            '#080a10', '#101521', '#171e2c', '#b9a6ff', '#69e0b6', '#ffca78', '#ff8895',
            'data-theme="oled"', 'data-theme="light"', 'data-theme="system"',
            'prefers-reduced-motion', '.v8-shell', '.v8-hero', '.v8-sparkline',
        ):
            self.assertIn(token, css)

    def test_app_js_wires_v8_navigation_themes_presets_and_hub(self):
        js = (HERE / 'web' / 'app.js').read_text(encoding='utf-8')
        for fn in (
            'function syncV8Navigation(', 'function applyV8Theme(',
            'function openV8PresetPicker(', 'function openV8QuickSearch(',
            'function updateV8HomeHub(', 'function updateV8PlayHealthChecks(',
            'function filterV8GameLibrary(',
        ):
            self.assertIn(fn, js)

    def test_android_native_midnight_violet_and_gaming_desktop_separation(self):
        main_java = (HERE / 'android_native' / 'src' / 'com' / 'personal' / 'farmbot5' / 'MainActivity.java').read_text(encoding='utf-8')
        for token in ('#080A10', '#171E2C', '#B9A6FF', '#69E0B6', '#FF8895', 'Connect to FarmBot'):
            self.assertIn(token, main_java)

        console_java = (HERE / 'android_native' / 'src' / 'com' / 'personal' / 'farmbot5' / 'NativeConsoleActivity.java').read_text(encoding='utf-8')
        for token in (
            '#EC101521', '#69E0B6', '#FF8895',
            'if (gamingMode) clipboardRow.setVisibility(View.GONE);',
            'if (gamingMode) shortcutsToggle.setVisibility(View.GONE);',
            'if (gamingMode) vaultBtnRef.setVisibility(View.GONE);',
            'if (gamingMode) penPsRow.setVisibility(View.GONE);',
            'private void showGamingLeaveDialog()',
            '"Leave Stream"',
            '"End Game"',
        ):
            self.assertIn(token, console_java)

    def test_v8_alpha2_dashboard_reporting_and_safety_fixes(self):
        host_src = (HERE / 'host.py').read_text(encoding='utf-8')
        self.assertIn("elif path in ('/api/session-report', '/api/session-reports/chunk'):", host_src)
        self.assertIn('max_len = 4 * 1024 * 1024', host_src)

        js = (HERE / 'web' / 'app.js').read_text(encoding='utf-8')
        # Browser session reports, pin, and delete must pass raw payload object to api(), not fetch-opts wrapper
        self.assertIn("api('/api/session-report', payload)", js)
        self.assertNotIn("api('/api/session-report', { method: 'POST'", js)
        self.assertNotIn("api('/api/session-reports/pin', { method: 'POST'", js)
        self.assertNotIn("api('/api/session-reports/delete', { method: 'POST'", js)
        # Save Sync must not lie as Protected without real verification
        self.assertNotIn("setV8CheckPill('grChkSave', 'Protected", js)
        self.assertIn("ss && ss.verified === true", js)
        # End Game / End Session confirmations, dirty account settings, GPU boost polling guard
        self.assertIn("title: 'End active game?'", js)
        self.assertIn("title: 'End Gaming Session for everyone?'", js)
        self.assertIn('let settingsDirty = false;', js)
        self.assertIn("title: 'Discard unsaved settings?'", js)
        self.assertIn('let grRemoteGpuBoostDirty = false;', js)
        self.assertIn('!grRemoteGpuBoostDirty', js)

        html = (HERE / 'web' / 'index.html').read_text(encoding='utf-8')
        self.assertIn('id="grChkSave">Unverified<', html)
        self.assertIn('id="pcOverviewOpenFiles" class="secondary" type="button" data-page="pcfiles"', html)
        css = (HERE / 'web' / 'style.css').read_text(encoding='utf-8')
        self.assertIn('.view-only #pcOverviewOpenFiles', css)
        self.assertIn('.guest-no-files #pcOverviewOpenFiles', css)

    def test_v8_alpha2_native_udp_isolation_stream_matching_and_vm_ip_check(self):
        import threading
        # 1. find_active_native_worker must match quality/fps/codec and skip occupied UDP owners
        hub = stream_runtime.VideoBroadcastHub()
        wk = mock.MagicMock()
        wk.native_udp = True
        wk.closed = False
        wk.udp_active = False
        wk.has_native_udp_owner.return_value = False
        ch = mock.MagicMock()
        ch.stop.is_set.return_value = False
        ch.key = ('monitor:0', '720', 60, 'h264', True, False, None)
        ch.lock = threading.Lock()
        ch._active_encoder = wk
        hub._channels[ch.key] = ch

        # Wrong codec or resolution must NOT match
        self.assertEqual(hub.find_active_native_worker('monitor:0', quality='1080u', fps=60, codec='hevc'), (None, None))
        self.assertEqual(hub.find_active_native_worker('monitor:0', quality='1080', fps=60, codec='h264'), (None, None))
        # Exact match succeeds when unoccupied
        self.assertEqual(hub.find_active_native_worker('monitor:0', quality='720', fps=60, codec='h264'), (wk, ch))
        # Occupied native UDP worker must NOT be handed to a second viewer
        wk.has_native_udp_owner.return_value = True
        self.assertEqual(hub.find_active_native_worker('monitor:0', quality='720', fps=60, codec='h264'), (None, None))

        # 2. NativeNvencWorker exclusive UDP ownership prevents second viewer hijack/stop
        from native_nvenc_encoder import NativeNvencWorker
        inst = NativeNvencWorker.__new__(NativeNvencWorker)
        inst.closed = False
        inst.native_udp = True
        inst.udp_active = False
        inst._udp_owner = None
        inst._lock = threading.Lock()
        inst._udp_ready_ev = threading.Event()
        inst.udp_port = 0
        inst.udp_public_ip = ''
        inst.udp_public_port = 0
        inst.udp_error = ''
        inst._on_udp_ctrl = None
        inst._on_udp_closed = None
        def _fake_send(cmd):
            if cmd.get('cmd') == 'udp_start':
                inst.udp_port = 48123
                inst.udp_active = True
                inst._udp_ready_ev.set()
            return True
        inst._send_cmd = _fake_send
        r1 = inst.start_native_udp('aa' * 16, owner_id='sess1')
        self.assertTrue(r1['ok'])
        r2 = inst.start_native_udp('bb' * 16, owner_id='sess2')
        self.assertFalse(r2['ok'])
        self.assertEqual(r2['error'], 'native_udp_busy')
        # Non-owner cannot stop sess1's UDP stream
        self.assertFalse(inst.stop_native_udp(owner_id='sess2'))
        self.assertTrue(inst.udp_active)
        # Owner CAN stop cleanly
        self.assertTrue(inst.stop_native_udp(owner_id='sess1'))
        self.assertFalse(inst.udp_active)

        # 3. Internal/ICS/NAT VM IPs must never be misclassified as External vSwitch
        import vm_bridge
        self.assertFalse(vm_bridge.VmGamingBridge._is_vm_ip_on_host_lan('192.168.137.42', ['192.168.137.1', '192.168.1.50']))
        self.assertFalse(vm_bridge.VmGamingBridge._is_vm_ip_on_host_lan('172.25.37.86', ['172.25.32.1', '192.168.1.50']))
        self.assertFalse(vm_bridge.VmGamingBridge._is_vm_ip_on_host_lan('10.0.0.5', ['192.168.1.50']))
        self.assertTrue(vm_bridge.VmGamingBridge._is_vm_ip_on_host_lan('192.168.1.99', ['192.168.1.50']))
        # 4. Per-machine graphics configs must never cause a 409 save conflict while real saves + .bak stay included
        self.assertFalse(vm_bridge.VmGamingBridge._is_save_file_included('GraphicsConfig.xml', 2562))
        self.assertFalse(vm_bridge.VmGamingBridge._is_save_file_included('GameUserSettings.ini', 1024))
        self.assertTrue(vm_bridge.VmGamingBridge._is_save_file_included('ER0000.sl2', 28967888))
        self.assertTrue(vm_bridge.VmGamingBridge._is_save_file_included('ER0000.sl2.bak', 28967888))
        # 5. Native C++ UDP room_ping must parse double via strtod (handles Java scientific notation)
        cpp = (HERE / 'native_worker' / 'farmbot7_nvenc.cpp').read_text(encoding='utf-8')
        self.assertIn('std::strtod(body.c_str() + tc + 1, nullptr)', cpp)
        self.assertIn('"{\\"type\\":\\"room_pong\\",\\"t\\":%.3f', cpp)
        # 6. Shared video channel must retain 1 Hz host_timeline during native C++ UDP sessions
        sr_src = (HERE / 'stream_runtime.py').read_text(encoding='utf-8')
        self.assertIn('def bind_udp_telemetry(self, run_id):', sr_src)
        self.assertIn('if len(self._udp_timeline) >= 1800:', sr_src)

    def test_independent_ram_and_network_orchestrator_agent(self):
        import resource_network_agent as rna

        orch = rna.IndependentResourceNetworkOrchestrator()
        orch.start()
        try:
            snap = orch.snapshot()
            self.assertTrue(snap['ok'])
            self.assertTrue(snap['ram_agent']['running'])
            self.assertTrue(snap['network_agent']['running'])
            self.assertIn('SCReAM', snap['network_agent']['algorithm'])

            # 1. RAM recommender scales smoothly up to 8 GB without starving Elden Ring at 3 GB
            self.assertEqual(rna.RamManagerAgent.recommend_vm_ram_mb(2.5), 0)
            self.assertEqual(rna.RamManagerAgent.recommend_vm_ram_mb(5.5), 0)
            self.assertEqual(rna.RamManagerAgent.recommend_vm_ram_mb(7.2), 4608)
            self.assertEqual(rna.RamManagerAgent.recommend_vm_ram_mb(8.5), 5632)
            self.assertEqual(rna.RamManagerAgent.recommend_vm_ram_mb(10.5), 7680)
            # Protected processes must never be in reclaimable list
            self.assertFalse(rna.PROTECTED_PROCS & rna.RECLAIMABLE_BG_PROCS)

            # 2. SCReAM + GCC Trendline NetworkFlowAgent: dampens single Wi-Fi spike, cuts on sustained queue/loss, pushes C++ pacing
            fake_wk = mock.MagicMock()
            fake_wk.closed = False
            fake_wk.set_udp_pacing.return_value = True
            orch.net.register_flow('monitor:0', base_kbps=10000, is_lan=True, worker=fake_wk)
            fake_wk.set_udp_pacing.assert_called_with(12500)

            # Prime baseline min_rtt ~ 3ms (always keeps light 1-in-6 Wi-Fi FEC shield)
            for _ in range(4):
                d = orch.net.observe('monitor:0', rtt_ms=3.0, loss_pct=0.0, jitter_ms=1.5)
            self.assertEqual(d['state'], 'steady')
            self.assertEqual(d['fec_group'], 6)

            # Sustained queuing delay + Wi-Fi packet loss -> reduces bitrate, tightens pacing, enables proactive FEC
            for rtt in (25.0, 48.0, 75.0, 95.0):
                d = orch.net.observe('monitor:0', rtt_ms=rtt, loss_pct=4.0, jitter_ms=22.0, fec_recovered=3)
            self.assertIn(d['state'], ('congested', 'queuing'))
            self.assertLess(d['target_kbps'], 10000)
            self.assertLess(d['pacing_kbps'], 12500)
            self.assertIn(d['fec_group'], (2, 4))
            self.assertGreaterEqual(fake_wk.set_udp_pacing.call_count, 2)

            # Clean recovery ramps smoothly back up
            low_kb = d['target_kbps']
            for _ in range(8):
                d_rec = orch.net.observe('monitor:0', rtt_ms=3.5, loss_pct=0.0, jitter_ms=1.0, fec_recovered=0)
            self.assertGreater(d_rec['target_kbps'], low_kb)
        finally:
            orch.stop()

        # 3. C++ pacer handles dynamic pace_kbps without colliding with bitrate kbps
        cpp = (HERE / 'native_worker' / 'farmbot7_nvenc.cpp').read_text(encoding='utf-8')
        self.assertIn('g_udp_pacing_kbps', cpp)
        self.assertIn('"pace_kbps"', cpp)
        self.assertIn('pace_wait(pktLen)', cpp)
        # 4. vm_bridge auto-remounts FarmBotGames SMB credentials on Default Switch IP rotation after PC reboot
        vmb = (HERE / 'vm_bridge.py').read_text(encoding='utf-8')
        self.assertIn('def ensure_guest_games_share(self, force=False):', vmb)
        self.assertIn('self.ensure_guest_games_share()', vmb)
        self.assertIn('def sync_guest_streaming_runtime(self):', vmb)

    def test_v8_pacing_repeat_gate_and_lan_udp_escape(self):
        import host as hmod
        import udp_p2p as u2p
        import vm_bridge as vmb_mod

        # 1. Internal Hyper-V vSwitch IPs must never pollute LAN discovery or UDP LAN candidates
        self.assertTrue(hmod._is_virtual_vswitch_ip('10.77.0.1'))
        self.assertTrue(hmod._is_virtual_vswitch_ip('172.19.64.1'))
        self.assertTrue(hmod._is_virtual_vswitch_ip('169.254.10.2'))
        self.assertFalse(hmod._is_virtual_vswitch_ip('10.113.127.177'))
        self.assertFalse(hmod._is_virtual_vswitch_ip('192.168.1.42'))
        self.assertTrue(u2p._is_virtual_vswitch_ip('10.77.0.1'))
        self.assertTrue(u2p._is_virtual_vswitch_ip('172.25.32.1'))
        self.assertFalse(u2p._is_virtual_vswitch_ip('10.113.127.177'))

        # 2. create_direct_p2p_offer must still bind WinNAT 47998 and expose physical host_lan_ips even when HTTP came via WAN
        vb = vmb_mod.VmGamingBridge()
        vb.status = mock.MagicMock(return_value={'farmbot_ready': True, 'ip': '172.19.66.133'})
        vb.detect_direct_udp_route = mock.MagicMock(return_value={
            'mode': 'kernel_winnat',
            'kernel_nat_port': 47998,
            'kernel_nat_internal_ip': '10.77.0.2',
            'vm_direct_lan_ips': [],
        })
        captured = {}
        def fake_proxy(method, path, body_bytes=b'', **kw):
            captured['body'] = json.loads(body_bytes.decode('utf-8'))
            return 200, json.dumps({
                'ok': True, 'session_id': 's1', 'token': 'a' * 32,
                'host_port': 47998, 'host_public_ip': '1.2.3.4', 'host_public_port': 47998,
            }).encode('utf-8'), {}
        vb.proxy_http = fake_proxy
        with mock.patch.object(u2p, '_get_local_ipv4s', return_value=['10.113.127.177']):
            offer = vb.create_direct_p2p_offer({'target': 'vm:gaming', 'client_is_lan': False, 'prefer_lan': False})
        self.assertIsNotNone(offer)
        self.assertEqual(captured['body'].get('bind_port'), 47998)
        self.assertEqual(offer.get('host_lan_ips'), ['10.113.127.177'])
        self.assertEqual(offer.get('host_public_ip'), '1.2.3.4')
        self.assertEqual(offer.get('direct_mode'), 'kernel_winnat')

        # 3. C++ capture loop enforces drift-free <= targetFps metronome, P1 preset, and GPU-pressure repeat throttling
        cpp = (HERE / 'native_worker' / 'farmbot7_nvenc.cpp').read_text(encoding='utf-8')
        self.assertIn('gEncEwmaX10', cpp)
        self.assertIn('NV_ENC_PRESET_P1_GUID', cpp)
        self.assertIn('copy_last_to_rtx', cpp)
        self.assertIn('remAfterUs', cpp)
        self.assertIn('repeatGapUs', cpp)

        # 4. ABR recovers bitrate at 34 FPS (smart repeat skip) and ignores single 29ms GPU-P peak when avg is healthy
        import stream_runtime as sr
        abr = sr.AdaptiveBitrateController(12000, fps=60, is_lan=True, quality='1080u', base_quality='1080u')
        abr.scale = 0.70
        abr.cur_kbps = abr.target_kbps()
        # Single 29ms peak with healthy 9ms avg must NOT trigger encoder_pressure
        _, r0 = abr.evaluate(eff_send_ms=2.0, enc_fps=34.0, enc_ms_max=29.0, enc_ms_avg=9.0, raw_dropped=0, out_dropped=0)
        self.assertEqual(r0, 'stable')
        # Sustained clean 34 FPS (0 duplicate frames) recovers bitrate cleanly
        recovered = False
        for _ in range(6):
            nk, rr = abr.evaluate(eff_send_ms=2.0, enc_fps=34.0, enc_ms_max=18.0, enc_ms_avg=9.5, raw_dropped=0, out_dropped=0)
            if rr == 'stability_recovery' and nk and nk > 8400:
                recovered = True
        self.assertTrue(recovered)


class CloudflareTurnTests(unittest.TestCase):
    """Verify Cloudflare Realtime TURN integration across Worker, Host, WebRTC go2rtc, Browser, and C++ UDP."""

    SAMPLE_CF_ICE = [
        {'urls': ['stun:stun.cloudflare.com:3478', 'stun:stun.cloudflare.com:53']},
        {
            'urls': [
                'turn:turn.cloudflare.com:3478?transport=udp',
                'turn:turn.cloudflare.com:53?transport=udp',
                'turn:turn.cloudflare.com:3478?transport=tcp',
                'turns:turn.cloudflare.com:5349?transport=tcp',
            ],
            'username': 'cf_test_user_123',
            'credential': 'cf_test_cred_xyz',
        },
    ]

    def test_extract_turn_udp_creds_and_manager_caching(self):
        import cloudflare_turn as cft

        creds = cft.extract_turn_udp_creds(self.SAMPLE_CF_ICE)
        self.assertIsNotNone(creds)
        self.assertEqual(creds['host'], 'turn.cloudflare.com')
        self.assertEqual(creds['port'], 3478)
        self.assertEqual(creds['username'], 'cf_test_user_123')
        self.assertEqual(creds['credential'], 'cf_test_cred_xyz')

        # STUN-only fallback when unconfigured
        mgr0 = cft.CloudflareTurnManager()
        r0 = mgr0.get_ice_servers(force=True)
        self.assertTrue(r0['ok'])
        self.assertFalse(r0['turn_enabled'])
        self.assertEqual(r0['source'], 'stun_only')
        self.assertIsNone(mgr0.get_turn_udp_creds())

        # Direct API mock + caching + safe status (never leaks secret)
        calls = {'n': 0}
        def fake_http(method, url, headers=None, payload=None, timeout=6.0):
            calls['n'] += 1
            self.assertIn('rtc.live.cloudflare.com', url)
            return 200, {'iceServers': self.SAMPLE_CF_ICE}

        mgr = cft.CloudflareTurnManager(key_id='kid1', api_token='tok_secret_value', ttl_sec=43200)
        with mock.patch.object(cft, '_http_json', side_effect=fake_http):
            r1 = mgr.get_ice_servers()
            r2 = mgr.get_ice_servers()
            udp_c = mgr.get_turn_udp_creds()
        self.assertEqual(calls['n'], 1, 'TURN credentials must be cached across calls')
        self.assertTrue(r1['turn_enabled'])
        self.assertEqual(r1['source'], 'direct')
        self.assertEqual(r2['iceServers'][1]['username'], 'cf_test_user_123')
        self.assertEqual(udp_c['port'], 3478)
        st = mgr.status()
        self.assertTrue(st['direct_configured'])
        self.assertTrue(st['turn_enabled'])
        self.assertNotIn('tok_secret_value', json.dumps(st))
        self.assertNotIn('cf_test_cred_xyz', json.dumps(st))

        # Worker /turn proxy mock
        def fake_worker(method, url, headers=None, payload=None, timeout=6.0):
            self.assertIn('/turn?', url)
            self.assertEqual(headers.get('Authorization'), 'Bearer my_sync_secret')
            return 200, {'ok': True, 'turn_enabled': True, 'iceServers': self.SAMPLE_CF_ICE}

        mgr_w = cft.CloudflareTurnManager(sync_url='https://example.workers.dev', sync_secret='my_sync_secret')
        with mock.patch.object(cft, '_http_json', side_effect=fake_worker):
            rw = mgr_w.get_ice_servers(force=True)
        self.assertTrue(rw['turn_enabled'])
        self.assertEqual(rw['source'], 'worker')

        # Custom / Self-hosted Azure coturn (zero card / zero Cloudflare dependency)
        mgr_c = cft.CloudflareTurnManager(custom_url='20.193.10.20', custom_user='farmbot', custom_pass='s3cr3t_turn')
        rc = mgr_c.get_ice_servers(force=True)
        self.assertTrue(rc['turn_enabled'])
        self.assertEqual(rc['source'], 'custom_turn')
        udp_cc = mgr_c.get_turn_udp_creds()
        self.assertEqual(udp_cc['host'], '20.193.10.20')
        self.assertEqual(udp_cc['port'], 3478)
        self.assertEqual(udp_cc['username'], 'farmbot')
        self.assertEqual(udp_cc['credential'], 's3cr3t_turn')
        self.assertEqual(udp_cc['source'], 'custom_turn')
        self.assertNotIn('s3cr3t_turn', json.dumps(mgr_c.status()))

        # Continuous latency selector picks lowest-RTT healthy relay (Azure vs Cloudflare) and fails over cleanly
        mgr_dual = cft.CloudflareTurnManager(
            key_id='kid1', api_token='tok_cf',
            custom_url='172.198.51.73:3478', custom_user='farmbot', custom_pass='az_pass',
        )
        with mock.patch.object(cft, '_http_json', side_effect=fake_http):
            # Case 1: Azure faster (28ms vs 55ms) -> chooses custom_turn
            with mock.patch.object(cft, 'probe_udp_stun_rtt', side_effect=lambda h, p=3478, timeout=1.2: 28.0 if '172.198' in h else 55.0):
                snap1 = mgr_dual.probe_paths(force=True)
            self.assertEqual(snap1['best_relay_source'], 'custom_turn')
            self.assertEqual(mgr_dual.get_ice_servers()['source'], 'custom_turn')
            # Case 2: Cloudflare becomes >8ms faster (22ms vs 68ms) -> switches to Cloudflare direct
            with mock.patch.object(cft, 'probe_udp_stun_rtt', side_effect=lambda h, p=3478, timeout=1.2: 68.0 if '172.198' in h else 22.0):
                snap2 = mgr_dual.probe_paths(force=True)
                snap2 = mgr_dual.probe_paths(force=True)
                snap2 = mgr_dual.probe_paths(force=True)
            self.assertEqual(snap2['best_relay_source'], 'direct')
            self.assertEqual(mgr_dual.get_ice_servers()['source'], 'direct')
            # Case 3: Cloudflare unreachable -> fails over immediately back to Azure
            with mock.patch.object(cft, 'probe_udp_stun_rtt', side_effect=lambda h, p=3478, timeout=1.2: 32.0 if '172.198' in h else None):
                snap3 = mgr_dual.probe_paths(force=True)
            self.assertEqual(snap3['best_relay_source'], 'custom_turn')
            self.assertEqual(mgr_dual.get_ice_servers()['source'], 'custom_turn')

    def test_webrtc_yaml_includes_cloudflare_turn_ice_servers(self):
        import webrtc_media as wm
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            mgr = wm.WebRTCMediaManager(
                td, sys.executable, serials=(),
                ice_provider=lambda: self.SAMPLE_CF_ICE,
            )
            mgr._encoder_mode = 'x264'
            yml = mgr._build_yaml()
        self.assertIn('ice_servers:', yml)
        self.assertIn('turn:turn.cloudflare.com:3478?transport=udp', yml)
        self.assertIn('username: "cf_test_user_123"', yml)
        self.assertIn('credential: "cf_test_cred_xyz"', yml)
        self.assertIn('"stun:8555"', yml)
        self.assertTrue(mgr._turn_enabled)

    def test_native_cpp_udp_session_forwards_turn_and_advertises_relay(self):
        import udp_p2p as u2p

        captured = {}
        class FakeWorker:
            def start_native_udp(self, **kw):
                captured.update(kw)
                return {
                    'ok': True,
                    'port': 47998,
                    'public_ip': '198.51.100.10',
                    'public_port': 47998,
                    'relay_ip': '162.159.193.20',
                    'relay_port': 51234,
                }
            def stop_native_udp(self, **_kw):
                return True

        class FakeCtrl:
            def gaming(self):
                class G:
                    def register_rumble_sink(self, *_a, **_kw): pass
                    def unregister_rumble_sink(self, *_a, **_kw): pass
                return G()
            def release_stream_input(self, *_a, **_kw): pass

        mgr = u2p.UdpP2pManager()
        turn_udp = {'host': 'turn.cloudflare.com', 'port': 3478, 'username': 'u1', 'credential': 'p1'}
        cfg = {
            'target': 'monitor:0',
            'client_is_lan': False,
            'prefer_lan': False,
            'client_public_ip': '203.0.113.55',
            'client_public_port': 41000,
            'client_http_ip': '203.0.113.56',
            'turn_udp': turn_udp,
        }
        sess = u2p.NativeCppUdpSession(mgr, 's_turn', FakeCtrl(), 'dev1', {'admin': True}, cfg, FakeWorker(), object())
        try:
            self.assertEqual(captured.get('turn_udp'), turn_udp)
            self.assertIn('203.0.113.55', captured.get('perm_ips', []))
            self.assertIn('203.0.113.56', captured.get('perm_ips', []))
            self.assertEqual(sess.public_ip, '162.159.193.20')
            self.assertEqual(sess.public_port, 51234)
            self.assertEqual(sess.stun_public_ip, '198.51.100.10')
        finally:
            sess.close()

    def test_worker_js_app_js_and_cpp_turn_symbols(self):
        worker_js = (HERE / 'cloudflare_worker' / 'worker.js').read_text(encoding='utf-8')
        self.assertIn("url.pathname === '/turn'", worker_js)
        self.assertIn('rtc.live.cloudflare.com/v1/turn/keys/', worker_js)
        self.assertIn('TURN_KEY_ID', worker_js)

        app_js = (HERE / 'web' / 'app.js').read_text(encoding='utf-8')
        self.assertIn("fetch('/api/ice-servers'", app_js)
        self.assertIn('new RTCPeerConnection(rtcCfg)', app_js)
        self.assertIn("rtcCfg.iceTransportPolicy = 'relay'", app_js)

        cpp = (HERE / 'native_worker' / 'farmbot7_nvenc.cpp').read_text(encoding='utf-8')
        for sym in ('md5_digest', 'hmac_sha1', 'turn_allocate_and_permit', 'send_turn_channel_bind', 'send_peer_packet'):
            self.assertIn(sym, cpp)

    def test_manual_route_selector_e2e_rtt_and_accurate_transport_labels(self):
        import cloudflare_turn as cft

        mgr = cft.CloudflareTurnManager(custom_url='172.198.51.73:3478', custom_user='farmbot', custom_pass='pw')
        mgr.record_e2e_rtt(34.5, transport='udp-azure-turn', link='wan', target='vm:gaming')
        mgr.record_e2e_rtt(30.5, transport='udp-azure-turn', link='wan', target='vm:gaming')
        snap = mgr.latency_snapshot()
        self.assertIsNotNone(snap['e2e'])
        self.assertEqual(snap['e2e']['transport'], 'udp-azure-turn')
        self.assertEqual(snap['e2e']['last_ms'], 30.5)
        self.assertGreater(snap['e2e']['ewma_ms'], 30.0)

        # Android UDP client compares WAN RTTs & emits distinct transport labels (never lumping all under udp-p2p)
        u2p_java = (HERE / 'android_native' / 'src' / 'com' / 'personal' / 'farmbot5' / 'UdpP2pClient.java').read_text(encoding='utf-8')
        for label in ('udp-lan', 'udp-direct-wan', 'udp-azure-turn', 'udp-cf-turn', 'bestPickDeadlineMs', 'route_mode'):
            self.assertIn(label, u2p_java)
        nca_java = (HERE / 'android_native' / 'src' / 'com' / 'personal' / 'farmbot5' / 'NativeConsoleActivity.java').read_text(encoding='utf-8')
        for sym in ('openRoutePickerDialog', 'route_candidates_ms', 'ws-cloudflare', 'quickRoute'):
            self.assertIn(sym, nca_java)
        # Windows/Android shared Settings UI exposes all 5 route options and live latency cards
        idx_html = (HERE / 'web' / 'index.html').read_text(encoding='utf-8')
        self.assertIn('id="networkRoutingPanel"', idx_html)
        self.assertIn('id="networkRouteButtons"', idx_html)
        self.assertIn('id="routeE2eVal"', idx_html)
        app_js = (HERE / 'web' / 'app.js').read_text(encoding='utf-8')
        for sym in ('NETWORK_ROUTE_OPTIONS', 'selectNetworkRouteMode', '/api/network/route', '/api/network/latency'):
            self.assertIn(sym, app_js)

    def test_dscp_ef_qos_and_wan_cellular_jitter_guard(self):
        import stream_runtime as sr

        # DSCP AF41 Video (0x88 -> WMM AC_VI) on high-bitrate PC video senders + DSCP EF (0xB8) on Android input
        cpp = (HERE / 'native_worker' / 'farmbot7_nvenc.cpp').read_text(encoding='utf-8')
        self.assertIn('IP_TOS', cpp)
        self.assertIn('0x88', cpp)
        u2p_py = (HERE / 'udp_p2p.py').read_text(encoding='utf-8')
        self.assertIn('IP_TOS, 0x88', u2p_py)
        u2p_java = (HERE / 'android_native' / 'src' / 'com' / 'personal' / 'farmbot5' / 'UdpP2pClient.java').read_text(encoding='utf-8')
        self.assertIn('setTrafficClass(0xB8)', u2p_java)

        # Cellular high-jitter guard caps WAN bitrate at <=2400 kbps & holds FEC <= 4, but NEVER touches LAN
        abr_wan = sr.AdaptiveBitrateController(3800, fps=60, is_lan=False, quality='1080u', base_quality='1080u')
        abr_wan.ingest_receiver_feedback({'jitter_ms': 32.0, 'rtt_ms': 175.0, 'loss_pct': 0.0, 'fec_rec': 0})
        abr_wan.evaluate(eff_send_ms=10.0, enc_fps=60.0, enc_ms_avg=8.0)
        abr_wan.ingest_receiver_feedback({'jitter_ms': 34.0, 'rtt_ms': 185.0, 'loss_pct': 0.0, 'fec_rec': 0})
        new_kbps, reason = abr_wan.evaluate(eff_send_ms=10.0, enc_fps=60.0, enc_ms_avg=8.0)
        self.assertTrue(abr_wan.cellular_jitter_active)
        self.assertEqual(reason, 'cellular_jitter_guard')
        self.assertLessEqual(new_kbps, 2400)
        self.assertLessEqual(abr_wan.recommended_fec_group(), 4)

        # Clean WAN ticks release the cellular jitter guard
        for _ in range(7):
            abr_wan.ingest_receiver_feedback({'jitter_ms': 8.0, 'rtt_ms': 55.0, 'loss_pct': 0.0, 'fec_rec': 0})
            abr_wan.evaluate(eff_send_ms=8.0, enc_fps=60.0, enc_ms_avg=8.0)
        self.assertFalse(abr_wan.cellular_jitter_active)

        # LAN 12 Mbps is NEVER capped by the cellular guard
        abr_lan = sr.AdaptiveBitrateController(12000, fps=60, is_lan=True, quality='1080u', base_quality='1080u')
        for _ in range(3):
            abr_lan.ingest_receiver_feedback({'jitter_ms': 32.0, 'rtt_ms': 20.0, 'loss_pct': 0.0, 'fec_rec': 0})
            abr_lan.evaluate(eff_send_ms=4.0, enc_fps=60.0, enc_ms_avg=8.0)
        self.assertFalse(abr_lan.cellular_jitter_active)

        # LAN Discovery UDP 8766 responder + Android zero-Cloudflare LAN reconnect hooks
        host_src = (HERE / 'host.py').read_text(encoding='utf-8')
        self.assertIn('_lan_discovery_loop', host_src)
        self.assertIn("b'FB_DISCOVER'", host_src)
        api_java = (HERE / 'android_native' / 'src' / 'com' / 'personal' / 'farmbot5' / 'FarmBotApi.java').read_text(encoding='utf-8')
        self.assertIn('discoverLanHost', api_java)
        self.assertIn('FB_DISCOVER', api_java)
        main_java = (HERE / 'android_native' / 'src' / 'com' / 'personal' / 'farmbot5' / 'MainActivity.java').read_text(encoding='utf-8')
        self.assertIn('switchToVerifiedSamePcUrl', main_java)
        self.assertIn('FarmBotApi.discoverLanHost', main_java)

    def test_biometric_removed_and_master_pdf_book(self):
        import report_book

        # 1. Biometric / fingerprint lock is completely removed from APK
        manifest = (HERE / 'android_native' / 'AndroidManifest.xml').read_text(encoding='utf-8')
        self.assertNotIn('USE_BIOMETRIC', manifest)
        main_java = (HERE / 'android_native' / 'src' / 'com' / 'personal' / 'farmbot5' / 'MainActivity.java').read_text(encoding='utf-8')
        self.assertNotIn('BiometricPrompt', main_java)
        self.assertNotIn('BiometricManager', main_java)
        self.assertIn('downloadAndOpenReport', main_java)
        self.assertIn('/api/session-reports/master-pdf', main_java)
        # VM runtime sync MUST include session_report.py & report_book.py so guest /ws/stream never crashes with AttributeError
        vmb = (HERE / 'vm_bridge.py').read_text(encoding='utf-8')
        for mod in ('session_report.py', 'report_book.py', 'telemetry_journal.py'):
            self.assertIn(mod, vmb)
        # No permanent floating top-center FPS bar cluttering gameplay; Gaming Mode sidebar exposes Touch override + Wi-Fi failover
        nca = (HERE / 'android_native' / 'src' / 'com' / 'personal' / 'farmbot5' / 'NativeConsoleActivity.java').read_text(encoding='utf-8')
        self.assertNotIn('if (gamingMode) buildQuickBar(root, bQual);', nca)
        self.assertIn('gamingTouchOverride', nca)
        self.assertIn('FarmBotApi.discoverLanHost(this)', nca)
        self.assertIn('FarmBotApi.resolveLatestUrl(this)', nca)

        # 2. Master PDF route & UI button wired cleanly
        host_src = (HERE / 'host.py').read_text(encoding='utf-8')
        self.assertIn('/api/session-reports/master-pdf', host_src)
        self.assertIn('export_master_pdf', host_src)
        app_js = (HERE / 'web' / 'app.js').read_text(encoding='utf-8')
        self.assertIn('repMasterPdfBtn', app_js)
        self.assertIn('downloadAndOpenReport', app_js)

        # 3. MasterBook generates valid multi-page vector PDF with all requested sections
        sample_records = [
            {
                'build': '8.0.0-alpha8', 'timestamp': '2026-12-16 19:00:00', 'saved_at': 1700000100,
                'source': 'android', 'duration_sec': 185.0, 'session_id': 'run_best', 'game_name': 'Elden Ring',
                'intended': {'target': 'vm:gaming', 'fps': 60, 'quality': '1080u'},
                'actual': {
                    'fps_avg': 59.4, 'input_ack_avg_ms': 4.7, 'input_ack_max_ms': 14.0, 'jitter_avg_ms': 2.1,
                    'freezes': 0, 'frames': 10980, 'transport': 'udp-lan', 'link': 'lan',
                    'backend': 'nvenc_async', 'codec': 'hevc', 'frame_interval_avg_ms': 16.8,
                    'frame_interval_max_ms': 28.0,
                    'route_candidates': [{'label': 'LAN UDP', 'rtt_ms': 4.7, 'selected': True}],
                },
                'host_metrics': {'enc_fps_avg': 59.8, 'fresh_cap_fps_avg': 56.2, 'repeat_fps_avg': 3.6, 'ws_send_ms_max_session': 3.1, 'bitrate_kbps': 8000},
                'client_timeline': [
                    {'t': 10, 'fps': 59.5, 'pkt_max_ms': 18, 'dec_max_ms': 18, 'ren_max_ms': 18, 'frz': 0},
                    {'t': 70, 'fps': 59.2, 'pkt_max_ms': 20, 'dec_max_ms': 19, 'ren_max_ms': 19, 'frz': 0},
                    {'t': 130, 'fps': 59.4, 'pkt_max_ms': 19, 'dec_max_ms': 18, 'ren_max_ms': 19, 'frz': 0},
                ],
                'host_timeline': [
                    {'t': 10, 'fresh': 56, 'rep': 4, 'enc': 60, 'cap_max': 4, 'enc_max': 5, 'ws_max': 3, 'ovf': 0, 'kbps': 8000, 'cpu': 45, 'ram': 62, 'ram_mb': 6100},
                    {'t': 70, 'fresh': 57, 'rep': 3, 'enc': 60, 'cap_max': 5, 'enc_max': 6, 'ws_max': 3, 'ovf': 0, 'kbps': 8000, 'cpu': 47, 'ram': 63, 'ram_mb': 5980},
                    {'t': 130, 'fresh': 55, 'rep': 5, 'enc': 60, 'cap_max': 4, 'enc_max': 5, 'ws_max': 2, 'ovf': 0, 'kbps': 8000, 'cpu': 46, 'ram': 63, 'ram_mb': 5950},
                ],
                'verdicts': ['OK: Smooth 59.4 FPS over udp-lan (4.7 ms RTT)'],
                'anomalies': ['[19:01:10] Minor 28 ms decode spike'],
            },
            {
                'build': '8.0.0-alpha6', 'timestamp': '2026-12-15 18:00:00', 'saved_at': 1700000000,
                'source': 'android', 'duration_sec': 120.0, 'session_id': 'run_older', 'game_name': 'Elden Ring',
                'intended': {'target': 'vm:gaming', 'fps': 60},
                'actual': {'fps_avg': 46.2, 'input_ack_avg_ms': 87.5, 'jitter_avg_ms': 14.2, 'freezes': 8, 'frames': 5540, 'transport': 'ws-cloudflare', 'link': 'wan', 'backend': 'nvenc_async', 'codec': 'h264'},
                'verdicts': ['HIGH JITTER on ws-cloudflare'],
            },
            {
                'build': '8.0.0-alpha8', 'timestamp': '2026-12-16 18:55:00', 'saved_at': 1700000050,
                'source': 'android', 'duration_sec': 1.6, 'session_id': 'run_zero',
                'intended': {'target': 'vm:gaming', 'fps': 60},
                'actual': {'fps_avg': 0, 'frames': 0, 'transport': 'websocket', 'link': 'lan'},
                'verdicts': ['NO MEASUREMENTS: no displayed frames or timing samples were recorded'],
            },
        ]
        book = report_book.MasterBook(sample_records)
        pdf = book.pdf()
        txt = book.text()
        self.assertTrue(pdf.startswith(b'%PDF-1.4'))
        self.assertGreaterEqual(len(book.pages), 20)
        for expected in ('All-Sessions Performance Book', 'Best update vs Last update', 'Engine & transport comparison',
                         'What changed in each update', 'Failed & 0-frame attempts', 'Every-minute telemetry',
                         'Verdicts, route probes & anomalies'):
            self.assertIn(expected, txt)


if __name__ == '__main__':
    unittest.main()
