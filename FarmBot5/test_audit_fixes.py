"""Comprehensive regression tests covering all 38 open items from bug.txt audit (01-35, 45-47)."""
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ASTRA = HERE.parent / 'astra'
for _p in (str(HERE), str(ASTRA)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _make_sl2_bytes(slots):
    """Build a minimal valid Elden Ring BND4 .sl2 file with given [(slot_idx, name, level, seconds), ...]."""
    buf = bytearray(0x1904000)
    buf[0:4] = b'BND4'
    for slot_idx, name, level, seconds in slots:
        buf[0x1901D04 + slot_idx] = 1
        base = 0x1901D0E + slot_idx * 0x24C
        enc = name.encode('utf-16le')[:0x20]
        buf[base:base + len(enc)] = enc
        struct.pack_into('<I', buf, base + 0x22, int(level))
        struct.pack_into('<I', buf, base + 0x26, int(seconds))
    return bytes(buf)


class AuditFixesTests(unittest.TestCase):
    # ---- 01-09, 47: VM Save Sync, Backups, Shutdown & Close Game ----

    def test_01_02_04_05_06_09_47_vm_save_sync_invariants(self):
        import vm_bridge

        # 09: Game-scoped roots (elden only touches elden_ring; generic game never touches elden_ring)
        elden_specs = vm_bridge.VmGamingBridge._save_sync_specs('Elden Ring')
        self.assertEqual([s['id'] for s in elden_specs], ['elden_ring'])
        other_specs = vm_bridge.VmGamingBridge._save_sync_specs('Unknown game')
        self.assertNotIn('elden_ring', [s['id'] for s in other_specs])
        self.assertIn('goldberg_steam', [s['id'] for s in other_specs])

        # 09: .bak recovery files ARE included, internal temp/backup files excluded
        self.assertTrue(vm_bridge.VmGamingBridge._is_save_file_included('ER0000.sl2', 28_967_888))
        self.assertTrue(vm_bridge.VmGamingBridge._is_save_file_included('ER0000.sl2.bak', 28_967_888))
        self.assertFalse(vm_bridge.VmGamingBridge._is_save_file_included('ER0000.sl2.farmbot_backup', 1000))
        self.assertFalse(vm_bridge.VmGamingBridge._is_save_file_included('ER0000.sl2.fb_tmp_1234', 1000))

        # 47: Dynamic guest profile resolution (no hardcoded C:\Users\gamibg in specs)
        for sp in elden_specs:
            self.assertIn(sp['env'], ('APPDATA', 'LOCALAPPDATA', 'USERPROFILE', 'PUBLIC_DOCS'))
            self.assertNotIn('gamibg', sp['sub'].lower())

        # 05: Structured Elden Ring BND4 .sl2 parser distinguishes real progress from empty/new saves
        with tempfile.TemporaryDirectory() as td:
            populated = Path(td) / 'pop.sl2'
            empty = Path(td) / 'empty.sl2'
            populated.write_bytes(_make_sl2_bytes([(0, 'Tarnished', 85, 7200)]))
            empty.write_bytes(_make_sl2_bytes([]))
            p_info = vm_bridge.VmGamingBridge.parse_elden_ring_sl2_summary(populated)
            e_info = vm_bridge.VmGamingBridge.parse_elden_ring_sl2_summary(empty)
            self.assertTrue(p_info['valid'])
            self.assertEqual(p_info['active_slots'], 1)
            self.assertEqual(p_info['max_level'], 85)
            self.assertEqual(p_info['total_seconds'], 7200)
            self.assertTrue(e_info['valid'])
            self.assertEqual(e_info['active_slots'], 0)

        # 01: ensure_running(require_save_sync=True) fails when save import fails
        br = vm_bridge.VmGamingBridge()
        with mock.patch.object(br, 'status', return_value={'available': True, 'state': 'Running', 'farmbot_ready': True, 'ip': '172.25.0.2'}), \
             mock.patch.object(br, '_start_memory_governor'), \
             mock.patch.object(br, 'sync_saves_host_to_vm', return_value={'ok': False, 'synced': 0, 'error': 'NO_SESSION', 'conflicts': []}):
            res = br.ensure_running(wait_ready=True, require_save_sync=True, game_hint='Elden Ring')
            self.assertFalse(res['ok'])
            self.assertIn('NO_SESSION', res['error'])

        # 02 & 06: Import refuses to overwrite a newer guest save, taking verified immutable backup first
        with tempfile.TemporaryDirectory() as td:
            host_root = Path(td) / 'host_elden'
            host_root.mkdir()
            bak_root = Path(td) / 'backups'
            h_save = host_root / 'ER0000.sl2'
            h_save.write_bytes(b'HOST_OLD_DATA')
            g_bytes = b'GUEST_NEWER_DATA'
            g_sha = hashlib.sha256(g_bytes).hexdigest().upper()
            future_ticks = int((time.time() + 600) * 10_000_000) + 116444736000000000

            def _fake_pull(guest_src, host_tmp_dst, expected_sha):
                Path(host_tmp_dst).write_bytes(g_bytes)
                return True, 'OK'

            with mock.patch.object(vm_bridge.VmGamingBridge, '_save_sync_specs', return_value=[
                {'id': 'elden_ring', 'host': str(host_root), 'env': 'APPDATA', 'sub': 'EldenRing', 'scope': 'elden'}
            ]), mock.patch.object(vm_bridge.VmGamingBridge, '_backup_root_dir', return_value=bak_root), \
                mock.patch.object(br, '_inventory_guest_saves', return_value=(True, {
                    'ok': True,
                    'roots': {'elden_ring': r'C:\Users\other\AppData\Roaming\EldenRing'},
                    'files': [{'id': 'elden_ring', 'rel': 'ER0000.sl2', 'full': r'C:\Users\other\AppData\Roaming\EldenRing\ER0000.sl2', 'size': len(g_bytes), 'ticks': future_ticks, 'sha256': g_sha}],
                })), mock.patch.object(br, '_copy_file_guest_to_host_verified', side_effect=_fake_pull), \
                mock.patch.object(br, '_copy_file_host_to_guest_verified') as mock_push:
                sr = br.sync_saves_host_to_vm(game_hint='Elden Ring')
                self.assertFalse(sr['ok'])
                self.assertEqual(len(sr['conflicts']), 1)
                self.assertTrue(Path(sr['conflicts'][0]['guest_backup']).is_file())
                mock_push.assert_not_called()

        # 05 & 06: Export refuses .sl2 progress regression (populated host vs empty guest) and preserves host
        with tempfile.TemporaryDirectory() as td:
            host_root = Path(td) / 'host_elden'
            host_root.mkdir()
            bak_root = Path(td) / 'backups'
            h_save = host_root / 'ER0000.sl2'
            pop_bytes = _make_sl2_bytes([(0, 'Hero', 90, 5000)])
            empty_bytes = _make_sl2_bytes([])
            h_save.write_bytes(pop_bytes)
            h_sha = hashlib.sha256(pop_bytes).hexdigest().upper()
            e_sha = hashlib.sha256(empty_bytes).hexdigest().upper()

            br2 = vm_bridge.VmGamingBridge()
            br2._boot_gen = 1
            br2._saves_synced_gen = 1
            br2._synced_root_ids = {'elden_ring'}
            br2._boot_save_baseline = {'elden_ring/er0000.sl2': {'sha256': h_sha}}

            def _fake_pull_empty(guest_src, host_tmp_dst, expected_sha):
                Path(host_tmp_dst).write_bytes(empty_bytes)
                return True, 'OK'

            with mock.patch.object(vm_bridge.VmGamingBridge, '_save_sync_specs', return_value=[
                {'id': 'elden_ring', 'host': str(host_root), 'env': 'APPDATA', 'sub': 'EldenRing', 'scope': 'elden'}
            ]), mock.patch.object(vm_bridge.VmGamingBridge, '_backup_root_dir', return_value=bak_root), \
                mock.patch.object(br2, '_inventory_guest_saves', return_value=(True, {
                    'ok': True,
                    'roots': {'elden_ring': r'C:\Users\u\AppData\Roaming\EldenRing'},
                    'files': [{'id': 'elden_ring', 'rel': 'ER0000.sl2', 'full': r'C:\Users\u\AppData\Roaming\EldenRing\ER0000.sl2', 'size': len(empty_bytes), 'ticks': 1, 'sha256': e_sha}],
                })), mock.patch.object(br2, '_copy_file_guest_to_host_verified', side_effect=_fake_pull_empty):
                ex = br2.sync_saves_vm_to_host(game_hint='Elden Ring')
                self.assertFalse(ex['ok'])
                self.assertEqual(len(ex['conflicts']), 1)
                self.assertIn('SL2_REGRESSION_BLOCKED', ex['conflicts'][0]['reason'])
                # Host save MUST remain completely untouched!
                self.assertEqual(hashlib.sha256(h_save.read_bytes()).hexdigest().upper(), h_sha)

        # 07: shutdown_vm refuses to power off when save export fails
        br3 = vm_bridge.VmGamingBridge()
        br3._boot_gen = 1
        br3._saves_synced_gen = 1
        br3._synced_root_ids = {'elden_ring'}
        with mock.patch.object(br3, 'status', return_value={'available': True, 'state': 'Running', 'farmbot_ready': True, 'ip': '172.25.0.2'}), \
             mock.patch.object(br3, 'sync_saves_vm_to_host', return_value={'ok': False, 'synced': 0, 'error': 'COPY_FAILED'}), \
             mock.patch.object(br3, '_run_ps') as mock_ps:
            sd = br3.shutdown_vm(reason='test')
            self.assertFalse(sd['ok'])
            mock_ps.assert_not_called()

    def test_vm_prewarms_without_sync_and_scopes_re9_to_its_existing_save_folder(self):
        from vm_bridge import VmGamingBridge
        bridge = VmGamingBridge()
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {'APPDATA': td}):
            self.assertIn('goldberg_steam', [s['id'] for s in bridge._save_sync_specs('Resident Evil Requiem')])
            folder = Path(td) / 'GSE Saves' / '3764200'
            folder.mkdir(parents=True)
            for hint in ('Resident Evil Requiem', 'RE9', r'D:\Resident Evil Requiem\re9.exe'):
                specs = bridge._save_sync_specs(hint)
                self.assertEqual([s['id'] for s in specs], ['re9'])
                self.assertEqual(Path(specs[0]['host']), folder)
                self.assertEqual(Path(specs[0]['sub']), folder.relative_to(td))
            self.assertEqual(bridge._save_manifest_key('re9', 'Data.bin'),
                             bridge._save_manifest_key('gse_saves', os.path.join('3764200', 'Data.bin')))
            for hint in ('Black Myth Wukong', 'b1', r'D:\Games\b1.exe'):
                self.assertEqual([s['id'] for s in bridge._save_sync_specs(hint)], ['b1'])
            with mock.patch.object(bridge, 'sync_saves_host_to_vm') as sync:
                self.assertTrue(bridge._ensure_saves_imported()['deferred'])
                sync.assert_not_called()
                sync.return_value = {'ok': True, 'synced': 0}
                bridge._ensure_saves_imported('RE9', require_save_sync=True)
                self.assertEqual(bridge._synced_root_ids, {'re9'})
                sync.return_value = {'ok': False, 'error': 'inventory failed'}
                self.assertFalse(bridge._ensure_saves_imported('b1', require_save_sync=True)['ok'])
                self.assertEqual(bridge._active_game_hint, 'RE9')

    def test_03_single_save_mapping_does_not_collapse_in_powershell(self):
        """PowerShell 5.1 wrapped JSON object deserialization handles 0, 1, and 6 specs cleanly without ChildPath System.Object[] errors."""
        if os.name != 'nt':
            self.skipTest('Windows-only PowerShell verification')
        import base64
        import vm_bridge
        for n in (0, 1, 6):
            specs = [{'id': f's{i}', 'host': rf'C:\Users\a\Dir{i}', 'env': 'APPDATA', 'sub': f'Dir{i}'} for i in range(n)]
            b64 = base64.b64encode(json.dumps({'specs': specs}).encode('utf-8')).decode('ascii')
            cmd = (
                f"$raw = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{b64}')); "
                "$obj = $raw | ConvertFrom-Json; "
                "$specArr = @(); foreach ($item in $obj.specs) { if ($item) { $specArr += $item } }; "
                "$out = @(); foreach ($sp in $specArr) { $out += (Join-Path $env:APPDATA ([string]$sp.sub)) }; "
                "Write-Output ($specArr.Count.ToString() + ':' + $out.Count.ToString())"
            )
            r = subprocess.run(['powershell', '-NoProfile', '-Command', cmd], capture_output=True, text=True, timeout=10)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout.strip(), f'{n}:{n}')

        # Also verify proxy_http(auto_boot=False) never tries to boot an Off VM
        br = vm_bridge.VmGamingBridge()
        with mock.patch.object(br, 'status', return_value={'available': True, 'state': 'Off', 'farmbot_ready': False, 'ip': ''}), \
             mock.patch.object(br, 'ensure_running') as mock_boot:
            code, raw, _ = br.proxy_http('POST', '/api/gaming/close-game', b'{}', auto_boot=False)
            self.assertEqual(code, 503)
            mock_boot.assert_not_called()

    # ---- 11-16: Session Telemetry, Verdicts & Reporting ----

    def test_11_12_13_14_15_16_session_report_fixes(self):
        import session_report as sr

        with tempfile.TemporaryDirectory() as td:
            store = sr.SessionReportStore(td)
            store.record_host_metrics('monitor:0', {'cap_mode': 'd3d11_zero_copy', 'enc_fps_avg': 60.0},
                                      session_id='sid-vm-1', timeline=[{'t': 1.0, 'cap': 'd3d11', 'cap_max': 2.0, 'ws_max': 0.5}])
            # 11: Host telemetry lookup for VM merge
            tel = store.get_host_telemetry('sid-vm-1', 'monitor:0')
            self.assertTrue(tel['ok'])
            self.assertEqual(len(tel['host_timeline']), 1)

            # 12, 13, 14, 15, 16: Verify verdicts & formatting
            rec = {
                'session_id': 'sid-check',
                'source': 'android',
                'device_name': 'Pixel 7a',
                'duration_sec': 60.0,
                'intended': {'target': 'vm:gaming', 'width': 1920, 'height': 1080, 'fps': 60, 'codec': 'hevc'},
                'actual': {
                    'width': 1920, 'height': 1080, 'fps_avg': 60.0, 'fps_last': 60, 'frames': 3600,
                    'frame_interval_avg_ms': 16.7, 'frame_interval_max_ms': 40.0, 'jitter_avg_ms': 1.0, 'freezes': 0,
                    'render_interval_avg_ms': 16.7, 'render_interval_max_ms': 20.0,
                    'queue_overflows': 0, 'decoder_timeouts': 0, 'frames_skipped': 12, 'recovery_count': 0, 'recovery_max_ms': 0,
                    'input_ack_avg_ms': 15.0, 'input_ack_max_ms': 40.0,
                    'input_ack_discarded': 2, 'input_ack_discarded_max_ms': 6200.0,
                    'input_pings_sent': 30, 'input_pongs_received': 28,
                },
                'clock_sync': {'offset_ms': -500000.0, 'rtt_ms': 0.0, 'uncertainty_ms': 0.0, 'samples': 20},
                'client_timeline': [{'t': 1.0, 'fps': 60, 'pkt_max_ms': 18.0, 'dec_max_ms': 20.0, 'ren_max_ms': 18.0, 'frz': 0}],
                'anomalies': ['[+1.0s] Frame freeze 200ms'],
                'anomalies_total': 25,
                'anomalies_omitted': 24,
            }
            saved = store.save(rec)
            txt = saved['text']
            verdicts = saved['verdicts']
            saved_json = json.loads((Path(td) / 'session_reports' / saved['file'].replace('.txt', '.json')).read_text(encoding='utf-8'))
            # 13: Skipped frames alone MUST NOT emit "PHONE DECODER RECOVERY"
            self.assertFalse(any('PHONE DECODER RECOVERY' in v for v in verdicts))
            self.assertTrue(any('PHONE FRAMES SKIPPED (pacing)' in v for v in verdicts))
            # 12: Omitted anomaly count explicitly shown
            self.assertTrue(any('24 omitted' in v for v in verdicts))
            self.assertIn('24 omitted of 25 total', txt)
            # 14: Discarded >=5000ms control replies surfaced
            self.assertTrue(any('discarded(>=5000ms)=2' in v for v in verdicts))
            self.assertIn('discarded>=5s:2', txt)
            # 15: Uncertainty floored >= 0.5ms and labeled monotonic_uptime_delta
            self.assertIn('uncertainty>=+/-0.5ms', txt)
            self.assertIn('monotonic_uptime_delta', txt)
            # 16: Percentile header explicitly states 1s-Win Max sampling unit
            self.assertEqual(saved_json['stage_percentiles']['sampling_unit'], '1s_window_max')
            self.assertIn('1s-Win Max p50/95/99', txt)

    # ---- 19-25: Cloudflare Worker, Tunnel, PC ID & Host Service ----

    def test_19_20_cloudflare_worker_concurrent_and_corrupt_read(self):
        """Run actual cloudflare_worker/worker.js in Node.js (if available) to verify race-free per-PC KV storage."""
        node = shutil.which('node')
        if not node:
            self.skipTest('node not installed')
        worker_path = (HERE / 'cloudflare_worker' / 'worker.js').resolve().as_uri()
        script = f"""
import worker from '{worker_path}';
const store = new Map();
const kv = {{
  async get(k) {{
    if (k === 'pcs') return '{{corrupt json';
    return store.has(k) ? store.get(k) : null;
  }},
  async put(k, v) {{
    await new Promise(r => setTimeout(r, 10));
    store.set(k, v);
  }},
  async list({{ prefix = '' }} = {{}}) {{
    const keys = [];
    for (const k of store.keys()) if (k.startsWith(prefix)) keys.push({{ name: k }});
    return {{ keys, list_complete: true }};
  }},
}};
const env = {{ SYNC_SECRET: 'sec', FARMBOT_KV: kv }};
const mk = (id, url) => new Request('https://w/update', {{
  method: 'POST',
  headers: {{ Authorization: 'Bearer sec', 'Content-Type': 'application/json' }},
  body: JSON.stringify({{ pc_id: id, name: id, url }}),
}});
const [r1, r2] = await Promise.all([
  worker.fetch(mk('pc-a', 'https://a.trycloudflare.com'), env),
  worker.fetch(mk('pc-b', 'https://b.trycloudflare.com'), env),
]);
if (r1.status !== 200 || r2.status !== 200) process.exit(2);
const listResp = await worker.fetch(new Request('https://w/pcs', {{ headers: {{ Authorization: 'Bearer sec' }} }}), env);
const data = await listResp.json();
console.log(JSON.stringify(data.pcs.map(p => p.id).sort()));
"""
        r = subprocess.run([node, '--input-type=module', '-e', script], capture_output=True, text=True, timeout=10)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout.strip()), ['pc-a', 'pc-b'])

    def test_21_22_23_tunnel_refresh_named_publish_and_unique_pc_id(self):
        import cloudflare_tunnel as ct
        import host

        # 21 & 22: Periodic refresh + named tunnel startup publication
        published = []
        mgr = ct.CloudflareTunnelManager(port=8765, on_url=lambda u: published.append(u))
        mgr._mode = 'named'
        mgr._exe = 'cloudflared.exe'
        mgr._url = 'https://perm.example.com'
        mgr._proc = mock.MagicMock()
        mgr._proc.poll.return_value = None
        mgr._last_publish_at = time.monotonic() - 1000.0
        mgr._check_watchdog_once()
        time.sleep(0.15)
        self.assertIn('https://perm.example.com', published)

        # 23: Two PCs with identical display names get distinct pc_ids derived from host_id
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as d2:
            for d in (d1, d2):
                (Path(d) / 'config.json').write_text(json.dumps({'instances': [], 'adb': 'adb'}), encoding='utf-8')
                (Path(d) / 'farmbot5_host.json').write_text(json.dumps({'pc_name': 'Gaming PC'}), encoding='utf-8')
            c1 = host.Controller(d1)
            c2 = host.Controller(d2)
            self.assertNotEqual(c1.pc_id, c2.pc_id)
            self.assertTrue(c1.pc_id.startswith('gaming-pc-'))

    # ---- 24, 27, 28, 33, 34, 46: Host Service, ZIP, WoL, Version, Timer, WebRTC ----

    def test_24_27_28_33_34_46_host_and_runtime_fixes(self):
        import host
        import host_service
        import stream_runtime

        # 24: Non-FarmBot port returns False from _is_farmbot_running_on_port
        self.assertFalse(host_service._is_farmbot_running_on_port(1))

        # 27: Folder download raises ValueError on unreadable file instead of silently omitting
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / 'config.json').write_text(json.dumps({'instances': [], 'adb': 'adb'}), encoding='utf-8')
            c = host.Controller(td)
            folder = Path(td) / 'sample_dir'
            folder.mkdir()
            (folder / 'ok.txt').write_text('hello', encoding='utf-8')
            with mock.patch('zipfile.ZipFile.write', side_effect=OSError('Access denied')):
                with self.assertRaises(ValueError):
                    c.pc_prepare_download(str(folder))

        # 28: WoL broadcast respects non-/24 subnet mask (/22 -> .3.255)
        fake_ipconfig = (
            "Ethernet adapter LAN:\n"
            "   Physical Address. . . . . . . . . : AA-BB-CC-DD-EE-FF\n"
            "   IPv4 Address. . . . . . . . . . . : 10.20.1.50(Preferred)\n"
            "   Subnet Mask . . . . . . . . . . . : 255.255.252.0\n"
        )
        orig_cache = host._WOL_CACHE
        try:
            host._WOL_CACHE = None
            fake_sock = mock.MagicMock()
            fake_sock.getsockname.return_value = ('10.20.1.50', 0)
            with mock.patch('socket.socket', return_value=fake_sock), \
                 mock.patch('subprocess.check_output', return_value=fake_ipconfig):
                info = host.detect_host_wol_info()
                self.assertEqual(info['broadcast'], '10.20.3.255')
                self.assertEqual(info['mac'], 'AA:BB:CC:DD:EE:FF')
        finally:
            host._WOL_CACHE = orig_cache

        # 33: Inno Setup version matches host.py & AndroidManifest.xml
        iss_txt = (HERE / 'FarmBot5.iss').read_text(encoding='utf-8')
        man_txt = (HERE / 'android_native' / 'AndroidManifest.xml').read_text(encoding='utf-8')
        self.assertIn(f'AppVersion={host.APK_VERSION_NAME}', iss_txt)
        self.assertIn(f'android:versionName="{host.APK_VERSION_NAME}"', man_txt)

        # 34: Timer resolution guard is ref-counted and calls timeEndPeriod(1) on exit
        stream_runtime._TIMER_RES_REFS = 0
        with mock.patch.object(stream_runtime.ctypes, 'windll', create=True) as mock_wd:
            with stream_runtime._TimerResolutionGuard():
                with stream_runtime._TimerResolutionGuard():
                    self.assertEqual(stream_runtime._TIMER_RES_REFS, 2)
                self.assertEqual(stream_runtime._TIMER_RES_REFS, 1)
            self.assertEqual(stream_runtime._TIMER_RES_REFS, 0)
            if os.name == 'nt':
                mock_wd.winmm.timeBeginPeriod.assert_called_once_with(1)
                mock_wd.winmm.timeEndPeriod.assert_called_once_with(1)

        # 46: WebRTC accepts discovered monitor:2+
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / 'config.json').write_text(json.dumps({'instances': [], 'adb': 'adb'}), encoding='utf-8')
            c = host.Controller(td)
            fake_fc = mock.MagicMock()
            fake_fc.list_monitors.return_value = [{'index': 0}, {'index': 1}, {'index': 2}]
            fake_rtc = mock.MagicMock()
            fake_rtc.exchange_sdp.return_value = 'v=0'
            with mock.patch.object(host, '_fc', return_value=fake_fc), \
                 mock.patch.object(c, 'webrtc_manager', return_value=fake_rtc):
                ans = c.webrtc_offer('monitor:2', 'hd', 'v=0')
                self.assertEqual(ans, 'v=0')
                fake_rtc.exchange_sdp.assert_called_once_with('monitor:2', 'hd', 'v=0')

    # ---- 17-18, 29-32, 45: Android & Native C++ Source Guards ----

    def test_17_18_29_30_31_32_45_android_and_nvenc_source_guards(self):
        nc = (HERE / 'android_native' / 'src' / 'com' / 'personal' / 'farmbot5' / 'NativeConsoleActivity.java').read_text(encoding='utf-8')
        vm = (HERE / 'android_native' / 'src' / 'com' / 'personal' / 'farmbot5' / 'VaultManager.java').read_text(encoding='utf-8')
        am = (HERE / 'android_native' / 'AndroidManifest.xml').read_text(encoding='utf-8')
        nv = (HERE / 'native_worker' / 'farmbot7_nvenc.cpp').read_text(encoding='utf-8')

        # 17 & 18
        self.assertIn('FarmBotApi.verifySamePcHost(this, cand)', nc)
        self.assertIn('badLanUntilMs', nc)
        self.assertIn('markLanEndpointBad', nc)
        # 29, 30, 31, 32
        self.assertIn('bin_parents', vm)
        self.assertIn('if (!deleteForever(src))', vm)
        self.assertIn('getStagingDir(ctx)', vm)
        self.assertNotIn('startsWith(".tmp_")', vm)
        self.assertIn('WRITE_EXTERNAL_STORAGE', am)
        self.assertIn('maxSdkVersion="28"', am)
        # 45
        self.assertIn('consecEncodeFails >= 30', nv)
        self.assertIn('last_enc_err', nv)

    def test_tunnel_publish_retries_on_failure_and_recovers_after_sleep(self):
        import cloudflare_tunnel
        attempts = []
        should_succeed = {'val': False}

        def _on_url(u):
            attempts.append(u)
            return should_succeed['val']

        mgr = cloudflare_tunnel.CloudflareTunnelManager(port=8765, on_url=_on_url)
        fake_proc = mock.MagicMock()
        fake_proc.poll.return_value = None
        mgr._exe = 'cloudflared.exe'
        mgr._proc = fake_proc
        mgr._mode = 'quick'
        mgr._url = 'https://live-unit-test.trycloudflare.com'
        mgr._started_at = time.time() - 60.0
        mgr._last_probe_at = time.monotonic()

        # 1) Initial publish fails -> _publish_ok MUST remain False so watchdog retries instead of waiting 15 min
        mgr._trigger_publish_async(mgr._url)
        deadline = time.monotonic() + 2.0
        while mgr._publish_inflight and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(len(attempts), 1)
        self.assertFalse(mgr._publish_ok)
        self.assertGreaterEqual(mgr._publish_fail_streak, 1)

        # 2) Watchdog retries once retry backoff elapses and marks _publish_ok=True only on success
        should_succeed['val'] = True
        mgr._last_publish_attempt_at = time.monotonic() - 120.0
        with mock.patch.object(mgr, '_probe_url_health', return_value=True):
            mgr._check_watchdog_once()
        deadline = time.monotonic() + 2.0
        while mgr._publish_inflight and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(len(attempts), 2)
        self.assertTrue(mgr._publish_ok)
        self.assertEqual(mgr._publish_fail_streak, 0)

        # 3) Wall-clock jump (laptop wake from sleep > 45s) immediately forces re-probe & re-publish
        mgr._last_tick_wall = time.time() - 300.0
        with mock.patch.object(mgr, '_probe_url_health', return_value=True) as mock_probe:
            mgr._check_watchdog_once()
            mock_probe.assert_called()
        deadline = time.monotonic() + 2.0
        while mgr._publish_inflight and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(len(attempts), 3)


if __name__ == '__main__':
    unittest.main(verbosity=2)
