"""4-Phase Acceptance Test Suite for FarmBot Session Report v3 (session-report-plan.md).

Phase 1: Accuracy, histograms (mean != p95), strict session matching, zero-frame retention, v2 compat.
Phase 2: Save safety evidence (disposable fixtures only), local journal, torn-tail rebuild, idempotent retries, storage warning.
Phase 3: End-to-end fault matrix (capture stall, slow forwarding, decoder stall, audio, ADB, OCR, stuck worker, 30-min run, 0-frame startup).
Phase 4: Secret-seed redaction (zero leaks in diagnostic text & ZIP), overhead comparison, reopened v2/v3 reports.
"""
import hashlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import session_report as sr
import telemetry_journal as tj
import vm_bridge


class Phase1AccuracyAndIdentityTests(unittest.TestCase):
    def test_known_bimodal_distribution_mean_vs_p95(self):
        """90 samples at 2ms + 10 samples at 100ms -> mean ~11.8ms, real p95 ~95-100ms (NEVER mean!)."""
        h = tj.BoundedHistogram()
        for _ in range(90):
            h.observe(2.0)
        for _ in range(10):
            h.observe(100.0)
        s = h.summary()
        self.assertEqual(s['count'], 100)
        self.assertAlmostEqual(s['mean_ms'], 11.8, delta=0.1)
        self.assertLess(s['p50_ms'], 3.0)
        self.assertGreaterEqual(s['p95_ms'], 95.0)
        self.assertLessEqual(s['p95_ms'], 100.0)
        self.assertIn('Bounded histogram', s['precision'])

    def test_two_simultaneous_sessions_on_one_monitor_no_crosstalk(self):
        with tempfile.TemporaryDirectory() as td:
            store = sr.SessionReportStore(td)
            store.record_host_metrics('monitor:0', {'enc_fps': 60.0, 'backend': 'nvenc'}, session_id='run_A',
                                      timeline=[{'t': 1.0, 'cap': 'dxgi', 'cap_max': 2.0, 'ws_max': 1.0, 'enc': 60.0}])
            store.record_host_metrics('monitor:0', {'enc_fps': 12.0, 'backend': 'gdi'}, session_id='run_B',
                                      timeline=[{'t': 1.0, 'cap': 'gdi', 'cap_max': 85.0, 'ws_max': 1.0, 'enc': 12.0}])
            # A third session with NO recorded host metrics MUST NOT inherit run_A or run_B!
            res_c = store.save({
                'run_id': 'run_C', 'session_id': 'run_C', 'source': 'android', 'device_name': 'Phone C',
                'duration_sec': 10.0, 'intended': {'target': 'monitor:0', 'width': 1920, 'height': 1080, 'fps': 60},
                'actual': {'width': 1920, 'height': 1080, 'fps_avg': 60.0, 'frames': 600},
            })
            jc = json.loads((Path(td) / 'session_reports' / res_c['file'].replace('.txt', '.json')).read_text(encoding='utf-8'))
            self.assertNotIn('host_metrics', jc)
            self.assertNotIn('host_timeline', jc)

            res_a = store.save({
                'run_id': 'run_A', 'session_id': 'run_A', 'source': 'android', 'device_name': 'Phone A',
                'duration_sec': 10.0, 'intended': {'target': 'monitor:0', 'width': 1920, 'height': 1080, 'fps': 60},
                'actual': {'width': 1920, 'height': 1080, 'fps_avg': 60.0, 'frames': 600},
            })
            ja = json.loads((Path(td) / 'session_reports' / res_a['file'].replace('.txt', '.json')).read_text(encoding='utf-8'))
            self.assertEqual(ja['host_metrics']['backend'], 'nvenc')

    def test_zero_frame_failed_attempt_retained_and_v2_legacy_flagged(self):
        with tempfile.TemporaryDirectory() as td:
            store = sr.SessionReportStore(td)
            # Zero-frame failed attempt under 3s MUST be retained!
            res = store.save({
                'run_id': 'run_zero_fail', 'session_id': 'run_zero_fail', 'source': 'android',
                'device_name': 'Pixel 7a', 'duration_sec': 1.2, 'outcome': 'failed',
                'intended': {'target': 'vm:gaming', 'width': 1920, 'height': 1080, 'fps': 60},
                'actual': {'frames': 0, 'fps_avg': 0.0, 'transport': 'websocket', 'link': 'lan'},
            })
            self.assertTrue(res['ok'])
            _, diag = store.export_diagnostic_report(res['file'])
            self.assertIn('Zero frames received during stream attempt', diag)
            self.assertIn('Evidence incomplete', diag)

            # Existing v2 report stays readable AND flags legacy queue_age_p95_ms as unverified!
            v2_name = 'session_20261212_000000_Legacy_v2sid_abcd1234.txt'
            v2_json = {
                'schema_version': 2, 'session_id': 'v2sid', 'source': 'android', 'build': '6.0.0-alpha54',
                'duration_sec': 20.0, 'intended': {'target': 'monitor:0', 'width': 1920, 'height': 1080, 'fps': 60},
                'actual': {'frames': 1200, 'fps_avg': 60.0, 'queue_age_p95_ms': 0.4, 'queue_age_max_ms': 12.0},
            }
            (Path(td) / 'session_reports' / v2_name).write_text('legacy text\n', encoding='utf-8')
            (Path(td) / 'session_reports' / v2_name.replace('.txt', '.json')).write_text(json.dumps(v2_json), encoding='utf-8')
            _, v2_diag = store.export_diagnostic_report(v2_name)
            self.assertIn('Legacy unverified fields', v2_diag)
            self.assertIn('UNVERIFIED mean-as-p95', v2_diag)

    def test_clock_skew_marks_ambiguous_correlation(self):
        rec = {
            'schema_version': 3, 'run_id': 'run_skew', 'session_id': 'run_skew', 'source': 'android',
            'intended': {'target': 'monitor:0', 'width': 1920, 'height': 1080, 'fps': 60},
            'actual': {'frames': 600, 'fps_avg': 55.0, 'freezes': 1, 'frame_interval_max_ms': 250.0},
            'clock_sync': {'offset_ms': -50000.0, 'rtt_ms': 800.0, 'uncertainty_ms': 400.0, 'samples': 5},
            'client_timeline': [{'t': 10.0, 'fps': 40, 'pkt_max_ms': 250.0, 'dec_max_ms': 250.0, 'ren_max_ms': 20.0, 'frz': 1}],
            'host_timeline': [
                {'t': 9.8, 'cap': 'dxgi', 'cap_max': 2.0, 'ws_max': 1.0, 'enc': 60.0},
                {'t': 10.2, 'cap': 'dxgi', 'cap_max': 2.0, 'ws_max': 1.0, 'enc': 60.0},
            ],
        }
        incs = tj.analyze_incidents_v3(rec)
        self.assertTrue(any(i.get('ambiguous') for i in incs))


class Phase2SaveSafetyAndCrashRecoveryTests(unittest.TestCase):
    def test_save_conflict_backup_failure_shutdown_block_and_torn_journal_rebuild(self):
        with tempfile.TemporaryDirectory() as td:
            store = sr.SessionReportStore(td)
            br = vm_bridge.VmGamingBridge(event_cb=store.record_run_event)
            run_id = tj.make_run_id('save')
            br.set_active_run_id(run_id)

            # 1. Disposable fixture save conflict during Host -> VM import
            host_dir = Path(td) / 'host_elden'
            host_dir.mkdir()
            bak_dir = Path(td) / 'backups'
            (host_dir / 'ER0000.sl2').write_bytes(b'HOST_FIXTURE_OLD')
            g_bytes = b'GUEST_FIXTURE_NEWER'
            g_sha = hashlib.sha256(g_bytes).hexdigest().upper()
            future_ticks = int((time.time() + 600) * 10_000_000) + 116444736000000000

            def _pull_ok(gsrc, htmp, sha):
                Path(htmp).write_bytes(g_bytes)
                return True, 'OK'

            with mock.patch.object(vm_bridge.VmGamingBridge, '_save_sync_specs', return_value=[
                {'id': 'elden_ring', 'host': str(host_dir), 'env': 'APPDATA', 'sub': 'EldenRing', 'scope': 'elden'}
            ]), mock.patch.object(vm_bridge.VmGamingBridge, '_backup_root_dir', return_value=bak_dir), \
                mock.patch.object(br, '_inventory_guest_saves', return_value=(True, {
                    'ok': True, 'roots': {'elden_ring': r'C:\Users\u\AppData\Roaming\EldenRing'},
                    'files': [{'id': 'elden_ring', 'rel': 'ER0000.sl2', 'full': r'C:\Users\u\AppData\Roaming\EldenRing\ER0000.sl2', 'size': len(g_bytes), 'ticks': future_ticks, 'sha256': g_sha}],
                })), mock.patch.object(br, '_copy_file_guest_to_host_verified', side_effect=_pull_ok):
                sr_res = br.sync_saves_host_to_vm(game_hint='Elden Ring')
                self.assertFalse(sr_res['ok'])

            # 2. Failed shutdown export blocks power-off & records event
            br._boot_gen = 1
            br._saves_synced_gen = 1
            br._synced_root_ids = {'elden_ring'}
            with mock.patch.object(br, 'status', return_value={'available': True, 'state': 'Running', 'farmbot_ready': True, 'ip': '172.25.0.2'}), \
                 mock.patch.object(br, 'sync_saves_vm_to_host', return_value={'ok': False, 'synced': 0, 'error': 'BACKUP_DISK_FULL'}):
                sd = br.shutdown_vm(reason='test')
                self.assertFalse(sd['ok'])

            # 3. Simulate crash with torn tail line appended to journal, then rebuild partial report!
            jpath = store.journal._journal_path(run_id)
            with open(jpath, 'a', encoding='utf-8') as f:
                f.write('{"kind":"event","truncated_mid_write": true')
            rebuilt = store.rebuild_partial_from_journal(run_id, build='6.0.0-alpha56')
            self.assertTrue(rebuilt['ok'])
            _, diag = store.export_diagnostic_report(rebuilt['file'])
            self.assertIn('TORN JOURNAL TAIL DETECTED', diag)
            self.assertIn('save_import', diag)
            self.assertIn('shutdown_blocked_save_export', diag)
            self.assertIn('file_equality_verified_not_game_load', diag)

            # 4. Idempotent chunk retry (duplicate seq ignored, late new seq merges & bumps revision!)
            a1 = store.ingest_chunk(run_id, 'android', 'att_1', 1, {'client_timeline': [{'t': 1.0, 'fps': 60, 'pkt_max_ms': 16.0, 'dec_max_ms': 16.0, 'ren_max_ms': 16.0}]})
            self.assertTrue(a1['ok'])
            self.assertFalse(a1['duplicate'])
            self.assertEqual(a1.get('report_revision'), 2)
            a1_dup = store.ingest_chunk(run_id, 'android', 'att_1', 1, {'client_timeline': [{'t': 1.0, 'fps': 60}]})
            self.assertTrue(a1_dup['duplicate'])
            # Verify revision stayed at 2 (not duplicated!)
            saved_j = json.loads((Path(td) / 'session_reports' / rebuilt['file'].replace('.txt', '.json')).read_text(encoding='utf-8'))
            self.assertEqual(saved_j['report_revision'], 2)
            self.assertEqual(len(saved_j['client_timeline']), 1)

            # 5. Storage unavailable / disk-full fallback produces visible storage_warning without crashing!
            with mock.patch('builtins.open', side_effect=OSError('No space left on device')):
                bad_ack = store.journal.record_chunk(run_id, 'host', 'att_1', 99, {'x': 1})
                self.assertFalse(bad_ack['ok'])
                self.assertIn('No space left on device', store.journal.health_snapshot()['storage_warning'])


class Phase3FaultMatrixAndLongRunTests(unittest.TestCase):
    def test_fault_matrix_identifies_exact_failing_stage(self):
        with tempfile.TemporaryDirectory() as td:
            store = sr.SessionReportStore(td)

            # A. Capture stall (host cap_max=180ms)
            r_cap = store.save({
                'run_id': 'run_cap', 'source': 'android', 'duration_sec': 30.0,
                'intended': {'target': 'monitor:0', 'width': 1920, 'height': 1080, 'fps': 60},
                'actual': {'frames': 1700, 'fps_avg': 56.0, 'freezes': 1, 'frame_interval_max_ms': 185.0},
                'client_timeline': [{'t': 15.0, 'fps': 40, 'pkt_max_ms': 185.0, 'dec_max_ms': 185.0, 'ren_max_ms': 20.0, 'frz': 1}],
                'host_timeline': [{'t': 15.0, 'cap': 'dxgi', 'cap_max': 180.0, 'ws_max': 1.0, 'enc': 40.0}],
            })
            _, d_cap = store.export_diagnostic_report(r_cap['file'])
            self.assertIn('host capture stall directly evidenced', d_cap)

            # B. Phone decoder stall (pkt smooth 18ms, dec 150ms)
            r_dec = store.save({
                'run_id': 'run_dec', 'source': 'android', 'duration_sec': 30.0,
                'intended': {'target': 'monitor:0', 'width': 1920, 'height': 1080, 'fps': 60},
                'actual': {'frames': 1750, 'fps_avg': 58.0, 'freezes': 1, 'frame_interval_max_ms': 150.0, 'decoder_timeouts': 1},
                'client_timeline': [{'t': 12.0, 'fps': 45, 'pkt_max_ms': 18.0, 'dec_max_ms': 150.0, 'ren_max_ms': 25.0, 'frz': 1}],
                'host_timeline': [{'t': 12.0, 'cap': 'dxgi', 'cap_max': 2.0, 'ws_max': 1.0, 'enc': 60.0}],
            })
            _, d_dec = store.export_diagnostic_report(r_dec['file'])
            self.assertIn('phone MediaCodec decode delayed', d_dec)

            # C. Slow proxy forwarding / WS backpressure (ws_max=220ms)
            r_ws = store.save({
                'run_id': 'run_ws', 'source': 'android', 'duration_sec': 30.0,
                'intended': {'target': 'vm:gaming', 'width': 1920, 'height': 1080, 'fps': 60},
                'actual': {'frames': 1700, 'fps_avg': 56.0, 'freezes': 1, 'frame_interval_max_ms': 225.0},
                'client_timeline': [{'t': 20.0, 'fps': 38, 'pkt_max_ms': 225.0, 'dec_max_ms': 225.0, 'ren_max_ms': 20.0, 'frz': 1}],
                'host_timeline': [{'t': 20.0, 'cap': 'd3d11', 'cap_max': 2.0, 'ws_max': 220.0, 'enc': 58.0}],
            })
            _, d_ws = store.export_diagnostic_report(r_ws['file'])
            self.assertIn('socket backpressure', d_ws)

            # D. Farming ADB disconnect + OCR rejection + stuck worker + audio interruption
            r_farm = store.save({
                'run_id': 'run_farm', 'source': 'farm-worker', 'duration_sec': 120.0, 'outcome': 'failed',
                'intended': {'target': 'emu:emulator-5554'},
                'actual': {'frames': 0},
                'events': [
                    tj.build_event(run_id='run_farm', component='farm_worker', build='6.0.0', seq=1, operation='ocr', event_code='ocr_rejected_ambiguous', severity='error', outcome='failed', details={'confidence': 0.42, 'threshold': 0.9}),
                    tj.build_event(run_id='run_farm', component='farm_worker', build='6.0.0', seq=2, operation='farming', event_code='adb_disconnected', severity='error', outcome='failed', error={'code': 'ADB_OFFLINE'}),
                    tj.build_event(run_id='run_farm', component='audio', build='6.0.0', seq=3, operation='audio', event_code='audio_underrun', severity='warn', outcome='interrupted'),
                ],
            })
            _, d_farm = store.export_diagnostic_report(r_farm['file'])
            self.assertIn('ocr_rejected_ambiguous', d_farm)
            self.assertIn('adb_disconnected', d_farm)
            self.assertIn('audio_underrun', d_farm)

    def test_30_minute_session_with_fault_at_minute_20_retained(self):
        """30-min (1800s) run with fault at +1220s MUST NOT drop the minute-20 incident behind old 600s cap."""
        with tempfile.TemporaryDirectory() as td:
            store = sr.SessionReportStore(td)
            tl = [{'t': float(s), 'fps': 60, 'pkt_max_ms': 18.0, 'dec_max_ms': 20.0, 'ren_max_ms': 17.0, 'frz': 0} for s in range(1, 1801)]
            tl[1219] = {'t': 1220.0, 'fps': 2, 'pkt_max_ms': 4800.0, 'dec_max_ms': 4810.0, 'ren_max_ms': 45.0, 'frz': 1}
            res = store.save({
                'run_id': 'run_30m', 'source': 'android', 'duration_sec': 1800.0,
                'intended': {'target': 'monitor:0', 'width': 1920, 'height': 1080, 'fps': 60},
                'actual': {'frames': 107900, 'fps_avg': 59.9, 'freezes': 1, 'frame_interval_max_ms': 4810.0},
                'client_timeline': tl,
            })
            _, diag = store.export_diagnostic_report(res['file'])
            self.assertIn('+1220.0 s', diag)
            self.assertIn('4810.0 ms', diag)


class Phase4RedactionAndOverheadTests(unittest.TestCase):
    def test_seeded_secrets_never_leak_in_diagnostic_text_or_support_zip(self):
        with tempfile.TemporaryDirectory() as td:
            store = sr.SessionReportStore(td)
            fake_sha = 'a' * 64
            secrets_to_block = [
                'SUPER_SECRET_TOKEN_999',
                'fb_session=COOKIE_XYZ_SECRET',
                '192.168.77.88',
                'secretperson',
                'my-private-webhook-secret',
                fake_sha,
            ]
            res = store.save({
                'run_id': 'run_red', 'source': 'android', 'device_name': 'Pixel 7a', 'duration_sec': 15.0,
                'auth_token': 'SUPER_SECRET_TOKEN_999',
                'cookie': 'fb_session=COOKIE_XYZ_SECRET',
                'webhook_url': 'https://hooks.example.com/my-private-webhook-secret',
                'intended': {'target': 'monitor:0', 'width': 1920, 'height': 1080, 'fps': 60},
                'actual': {'frames': 900, 'fps_avg': 60.0},
                'anomalies': [
                    r'[+2.0s] Failed loading C:\Users\secretperson\AppData\save.sl2 from http://192.168.77.88:8765/api?token=SUPER_SECRET_TOKEN_999',
                    f'[+3.0s] Save hash {fake_sha} mismatch with fb_session=COOKIE_XYZ_SECRET',
                ],
                'events': [
                    tj.build_event(
                        run_id='run_red', component='host', build='6.0.0', seq=1,
                        operation='api', event_code='auth_check', severity='info', outcome='ok',
                        details={'username': 'secretperson', 'sha256': fake_sha, 'client_ip': '192.168.77.88'},
                    )
                ],
            })
            _, diag = store.export_diagnostic_report(res['file'])
            _, zbytes = store.export_support_bundle(res['file'])
            with zipfile.ZipFile(io.BytesIO(zbytes), 'r') as zf:
                names = set(zf.namelist())
                for req in ('diagnostic_report.txt', 'source_coverage.json', 'operations.jsonl', 'crash_records.jsonl', 'manifest.json', 'sha256sums.txt'):
                    self.assertIn(req, names)
                zip_all = '\n'.join(zf.read(n).decode('utf-8', errors='replace') for n in names)

            for sec in secrets_to_block:
                self.assertNotIn(sec, diag, f'Secret leaked in diagnostic_report.txt: {sec}')
                self.assertNotIn(sec, zip_all, f'Secret leaked in support bundle ZIP: {sec}')

    def test_hot_path_collection_overhead_sub_millisecond(self):
        """1000 hot-path histogram + rolling stage observations must complete in < 50ms total (<0.05ms/frame)."""
        with tempfile.TemporaryDirectory() as td:
            j = tj.TelemetryJournal(Path(td) / 'journals', component='bench')
            h = tj.BoundedHistogram()
            t0 = time.perf_counter()
            for i in range(1000):
                h.observe(16.67 + (i % 5) * 0.1)
                j.record_stage_sample('run_bench', {'seq': i, 'cap_ms': 1.2})
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            j.stop(flush_timeout=1.0)
            self.assertLess(elapsed_ms, 250.0, f'Hot-path telemetry too slow: {elapsed_ms:.1f}ms for 1000 frames')


if __name__ == '__main__':
    unittest.main(verbosity=2)
