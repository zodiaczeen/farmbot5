"""Comprehensive in-process HTTP & controller tests for FarmBot5/host.py."""
import base64
import csv
import email.parser
import io
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from host import Controller, Handler, discover_worker_python, probe_python

ASTRA = Path(__file__).resolve().parent.parent / 'astra'


class _MockSocket:
    def __init__(self, raw_request: bytes):
        self._rfile = io.BytesIO(raw_request)
        self._wfile = io.BytesIO()

    def makefile(self, mode, *args, **kwargs):
        return self._rfile if 'r' in mode else self._wfile

    def sendall(self, data):
        self._wfile.write(data)

    def close(self):
        pass


def dispatch(ctrl, method, path, body=None, headers=None, client_ip='127.0.0.1'):
    hdrs = {'Host': '127.0.0.1:8765'}
    if headers:
        hdrs.update(headers)
    payload = b''
    if body is not None:
        payload = json.dumps(body).encode('utf-8')
        hdrs.setdefault('Content-Type', 'application/json; charset=utf-8')
        hdrs['Content-Length'] = str(len(payload))
    lines = [f'{method} {path} HTTP/1.1'] + [f'{k}: {v}' for k, v in hdrs.items()] + ['', '']
    raw = '\r\n'.join(lines).encode('utf-8') + payload
    sock = _MockSocket(raw)
    server = SimpleNamespace(ctrl=ctrl)
    Handler(sock, (client_ip, 55000), server)
    resp = sock._wfile.getvalue()
    head, _, content = resp.partition(b'\r\n\r\n')
    status_line, _, header_block = head.decode('iso-8859-1').partition('\r\n')
    status = int(status_line.split()[1])
    parsed_headers = email.parser.Parser().parsestr(header_block)
    return status, content, parsed_headers


class HostStep2Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        for name in ('farmbot_core.py', 'farmbot_stats.py', 'farmbot_sessions.py', 'config.json', 'wall_limits.json'):
            shutil.copy2(ASTRA / name, self.root / name)
        (self.root / 'farmbot_worker.py').write_text(
            "import json, sys, time\n"
            "from pathlib import Path\n"
            "c = Path(sys.argv[sys.argv.index('--controls') + 1])\n"
            "print('2026-11-27 01:00:00 [s] WARNING Battle recovery attempt 1', flush=True)\n"
            "print('2026-11-27 01:00:01 [s] INFO STATE ' + json.dumps({'state': 'paused_error', 'error': 'temp glitch', 'storage': {'gold': 100}}), flush=True)\n"
            "print('2026-11-27 01:00:02 [s] INFO STATE ' + json.dumps({'state': 'wall_upgraded', 'after': {'gold': 500, 'elixir': 600}}), flush=True)\n"
            "while not (c / 'stop').exists():\n"
            "    time.sleep(0.02)\n",
            encoding='utf-8',
        )
        self.ctrl = Controller(self.root, sys.executable)
        self.s0, self.s1 = self.ctrl.serials[0], self.ctrl.serials[1]
        self.auth = {'Cookie': 'fb_session=' + self.ctrl.token}

    def tearDown(self):
        self.ctrl.stop_all(wait=True, timeout=3.0, force=True)
        self.tmp.cleanup()

    def test_vm_launch_requires_guest_open_and_start_confirmation(self):
        from unittest.mock import Mock
        import threading
        import game_catalog
        import vm_bridge

        room = Mock(monitor='vm:gaming', max_slots=1, mode='single',
                    game_path='', game_name='', lock=threading.RLock())
        room.snapshot.return_value = {}
        room._catalog.return_value = game_catalog
        vm = Mock()
        vm.status.return_value = {'ram_gb': 4}
        vm.ensure_running.return_value = {'ok': True}
        vm.translate_for_live_vm.side_effect = vm_bridge.VmGamingBridge.translate_game_path
        self.ctrl._vm_bridge = vm
        self.ctrl._gaming_room = room
        opened = (200, b'{"ok":true}', 'application/json')
        started = (200, b'{"ok":true,"launched":true}', 'application/json')
        cases = [
            ([(503, b'{"error":"guest unavailable"}', '')], 503, 'open'),
            ([(200, b'{"ok":false}', '')], 502, 'open'),
            ([opened, (200, b'not json', '')], 502, 'start'),
            ([opened, (200, b'{"ok":false,"error":"rejected"}', '')], 502, 'start'),
            ([opened, (200, b'{"ok":true,"launched":false}', '')], 502, 'start'),
            ([opened, (400, b'{"error":"file missing"}', '')], 400, 'start'),
            ([opened, started], 200, None),
        ]
        for game, exe in [('Black Myth Wukong', 'b1.exe'), ('Resident Evil Requiem', 're9.exe')]:
            gp = self.root / game / exe
            gp.parent.mkdir()
            gp.touch()
            for replies, expected, stage in cases:
                with self.subTest(game=game, replies=replies):
                    room.state = 'lobby'
                    vm.proxy_http.reset_mock()
                    vm.proxy_http.side_effect = replies
                    status, content, _ = dispatch(self.ctrl, 'POST', '/api/gaming/start',
                        {'game_path': str(gp), 'game_name': game}, self.auth)
                    result = json.loads(content)
                    self.assertEqual(status, expected, result)
                    self.assertEqual(result.get('stage'), stage)
                    self.assertEqual(room.state, 'playing' if expected == 200 else 'lobby')
                    self.assertEqual(vm.proxy_http.call_count, len(replies))
                    if stage is None:
                        body = json.loads(vm.proxy_http.call_args[0][2])
                        self.assertEqual(body['game_path'], vm_bridge.VmGamingBridge.translate_game_path(gp))
                        self.assertEqual(body['working_dir'], vm_bridge.VmGamingBridge.translate_game_path(gp.parent))
                    else:
                        self.assertFalse(result['ok'])
                        self.assertTrue(result['error'])

    def test_auto_discover_finds_cv2_python(self):
        found = discover_worker_python(ASTRA)
        info = probe_python(found)
        self.assertTrue(info['ok'], info)
        self.assertTrue(info['packages']['cv2'])

    @unittest.skipUnless(sys.platform == 'win32', 'LDPlayer deployment uses Win32')
    def test_run_worker_rejects_python_without_pywin32(self):
        (self.root / 'farmbot_worker.py').write_text('import astra_bot\n', encoding='utf-8')
        with patch('host.probe_python', return_value={'ok': True, 'packages': {}}), \
                patch.object(self.ctrl, '_ensure_ldplayer_running') as ensure:
            with self.assertRaisesRegex(ValueError, 'needs pywin32'):
                self.ctrl.action(self.s0, 'start')
        ensure.assert_not_called()
        self.assertFalse(self.ctrl.running(self.s0))

    def test_saving_host_settings_preserves_extra_preferences(self):
        settings = self.ctrl.load(self.ctrl.settings_path)
        settings['native_worker'] = False
        self.ctrl.write(self.ctrl.settings_path, settings)
        self.ctrl.set_remote_desktop(True)
        persisted = self.ctrl.load(self.ctrl.settings_path)
        self.assertIs(persisted['native_worker'], False)
        self.assertEqual(persisted['host_id'], settings['host_id'])
        self.assertTrue(persisted['remote_desktop'])

    def test_preview_rejects_out_of_bounds_range(self):
        video = self.root / 'video.mp4'
        video.write_bytes(b'123456')
        preview = {'name': video.name, 'mime': 'video/mp4', 'kind': 'video',
                   'mode': 'file', 'path': video}
        with patch.object(self.ctrl, 'pc_preview', return_value=preview):
            for header, expected, content, content_range in (
                ('bytes=20-', 416, b'', 'bytes */6'),
                ('bytes=5-2', 416, b'', 'bytes */6'),
                ('bytes=-2', 206, b'56', 'bytes 4-5/6'),
                ('bytes=2-4', 206, b'345', 'bytes 2-4/6'),
            ):
                with self.subTest(header=header):
                    status, body, headers = dispatch(self.ctrl, 'GET', '/api/pc/preview',
                                                     headers={**self.auth, 'Range': header})
                    self.assertEqual((status, body, headers['Content-Range']),
                                     (expected, content, content_range))

    def test_start_all_stops_new_worker_if_second_launch_fails(self):
        real_popen = subprocess.Popen

        def launch(args, **kwargs):
            if self.s1 in args:
                raise OSError('Second launch failed')
            return real_popen(args, **kwargs)

        with patch('host.subprocess.Popen', side_effect=launch):
            status, body, _ = dispatch(self.ctrl, 'POST', '/api/action',
                                       {'serial': 'all', 'action': 'start'}, headers=self.auth)
        self.assertEqual(status, 400)
        self.assertIn(b'Second launch failed', body)
        self.assertFalse(self.ctrl.running(self.s0))
        self.assertFalse(self.ctrl.running(self.s1))
        self.assertTrue((self.ctrl.ctl(self.s0) / 'stop').exists())

    def test_rotate_token_closes_registered_stream(self):
        def stream(handler, query, closed):
            self.assertIs(self.ctrl.stream_sessions[handler.connection], closed)
            self.ctrl.revoke_token()
            self.assertTrue(closed.is_set())
            handler.send(200)

        with patch.object(Handler, '_handle_ws_stream', new=stream), \
                patch.object(_MockSocket, 'shutdown', create=True) as shutdown:
            self.assertEqual(dispatch(self.ctrl, 'GET', '/ws/stream', headers=self.auth)[0], 200)
            shutdown.assert_called_once_with(socket.SHUT_RDWR)
        self.assertFalse(self.ctrl.stream_sessions)
        self.assertEqual(dispatch(self.ctrl, 'GET', '/api/status', headers=self.auth)[0], 401)

    def test_auth_cookie_bearer_and_proxy_origin(self):
        st, _, _ = dispatch(self.ctrl, 'GET', '/api/status')
        self.assertEqual(st, 401)
        st, _, _ = dispatch(self.ctrl, 'POST', '/api/pair', {'token': 'bad'})
        self.assertEqual(st, 403)
        st, _, hdrs = dispatch(
            self.ctrl, 'POST', '/api/pair', {'token': self.ctrl.token},
            headers={'X-Forwarded-Proto': 'https', 'X-Forwarded-Host': 'pc.tail.ts.net', 'Origin': 'https://pc.tail.ts.net'},
        )
        self.assertEqual(st, 200)
        self.assertIn('HttpOnly', hdrs['Set-Cookie'])
        self.assertIn('Secure', hdrs['Set-Cookie'])

        # Bearer auth works
        st, _, _ = dispatch(self.ctrl, 'GET', '/api/status', headers={'Authorization': 'Bearer ' + self.ctrl.token})
        self.assertEqual(st, 200)

        # Cross-origin rejected
        st, _, _ = dispatch(self.ctrl, 'POST', '/api/reset', {}, headers={**self.auth, 'Origin': 'https://evil.example'})
        self.assertEqual(st, 400)

        # Remote proxied client blocked from local-only settings
        st, _, _ = dispatch(
            self.ctrl, 'POST', '/api/remote-desktop', {'enabled': True},
            headers={**self.auth, 'X-Forwarded-For': '100.64.0.2', 'X-Forwarded-Host': 'pc.tail.ts.net'},
        )
        self.assertEqual(st, 403)

    def test_worker_recovery_ledger_after_storage_and_force_stop(self):
        st, _, _ = dispatch(self.ctrl, 'POST', '/api/action', {'serial': self.s0, 'action': 'start'}, headers=self.auth)
        self.assertEqual(st, 200)
        end = time.monotonic() + 3
        while self.ctrl.states[self.s0].get('state') != 'wall_upgraded' and time.monotonic() < end:
            time.sleep(0.02)
        self.assertEqual(self.ctrl.states[self.s0]['storage']['gold'], 500)
        self.assertEqual(self.ctrl.states[self.s0]['storage']['elixir'], 600)
        self.assertNotIn('error', self.ctrl.states[self.s0])

        status = self.ctrl.status()
        acc0 = status['accounts'][0]
        self.assertEqual(acc0['current']['recovery_events'], 1)

        # Rename allowed while running
        st, _, _ = dispatch(self.ctrl, 'POST', '/api/rename', {'serial': self.s0, 'name': 'Main Farm'}, headers=self.auth)
        self.assertEqual(st, 200)
        self.assertEqual(self.ctrl.names[self.s0], 'Main Farm')

        # Force stop terminates worker
        st, _, _ = dispatch(self.ctrl, 'POST', '/api/action', {'serial': self.s0, 'action': 'force_stop'}, headers=self.auth)
        self.assertEqual(st, 200)
        self.ctrl.procs[self.s0].wait(timeout=3)
        self.assertFalse(self.ctrl.running(self.s0))

    def test_clear_pending_and_copy_profile(self):
        self.ctrl.ctl(self.s0).mkdir(parents=True, exist_ok=True)
        (self.ctrl.ctl(self.s0) / 'purchase_pending').write_text('check wall', encoding='utf-8')
        st, _, _ = dispatch(self.ctrl, 'POST', '/api/action', {'serial': self.s0, 'action': 'start'}, headers=self.auth)
        self.assertEqual(st, 400)
        st, _, _ = dispatch(self.ctrl, 'POST', '/api/clear-pending', {'serial': self.s0, 'confirm': True}, headers=self.auth)
        self.assertEqual(st, 200)
        self.assertFalse((self.ctrl.ctl(self.s0) / 'purchase_pending').exists())

        # Save distinct settings on s0, keep hero_refs on s1, copy s0 -> s1
        self.ctrl.save(self.s0, {'profile': {'minimum_gold': 4200000, 'battle_seconds': 75}})
        self.ctrl.save(self.s1, {'profile': {'hero_refs': [{'hero': 'Archer Queen', 'file': 'hero_1.png'}]}})
        st, _, _ = dispatch(self.ctrl, 'POST', '/api/copy-profile', {'source': self.s0, 'target': self.s1}, headers=self.auth)
        self.assertEqual(st, 200)
        p1 = self.ctrl.profile(self.s1)
        self.assertEqual(p1['minimum_gold'], 4200000)
        self.assertEqual(p1['battle_seconds'], 75)
        self.assertEqual(p1['hero_refs'], [{'hero': 'Archer Queen', 'file': 'hero_1.png'}])

    def test_upload_capture_crop_and_delete_ref(self):
        from PIL import Image
        im = Image.new('RGB', (1920, 1080), '#112233')
        buf = io.BytesIO()
        im.save(buf, format='PNG')
        b64 = 'data:image/png;base64,' + base64.b64encode(buf.getvalue()).decode('ascii')

        st, _, _ = dispatch(self.ctrl, 'POST', '/api/upload-capture', {'serial': self.s0, 'image': b64}, headers=self.auth)
        self.assertEqual(st, 200)
        st, png, _ = dispatch(self.ctrl, 'GET', f'/api/capture-image?serial={self.s0}', headers=self.auth)
        self.assertEqual(st, 200)
        self.assertTrue(png.startswith(b'\x89PNG'))

        # Crop valid hero ref
        st, body, _ = dispatch(
            self.ctrl, 'POST', '/api/crop-ref',
            {'serial': self.s0, 'kind': 'hero', 'hero': 'Archer Queen', 'box': [300, 940, 360, 1010]},
            headers=self.auth,
        )
        self.assertEqual(st, 200, body)
        entry = json.loads(body)['entry']
        self.assertTrue((self.ctrl.refs_dir(self.s0) / entry['file']).is_file())

        # Serve ref image & block traversal
        st, _, _ = dispatch(self.ctrl, 'GET', f'/api/ref-image?serial={self.s0}&file={entry["file"]}', headers=self.auth)
        self.assertEqual(st, 200)
        st, _, _ = dispatch(self.ctrl, 'GET', f'/api/ref-image?serial={self.s0}&file=../profile.json', headers=self.auth)
        self.assertEqual(st, 400)

        # Delete ref cleans up profile and file
        st, _, _ = dispatch(self.ctrl, 'POST', '/api/delete-ref', {'serial': self.s0, 'kind': 'hero_refs', 'index': 0}, headers=self.auth)
        self.assertEqual(st, 200)
        self.assertEqual(self.ctrl.profile(self.s0)['hero_refs'], [])
        self.assertFalse((self.ctrl.refs_dir(self.s0) / entry['file']).exists())

    def test_chart_csv_export_preview_204_and_dpi_desktop(self):
        from farmbot_stats import Ledger
        Ledger(self.ctrl.stats_path(self.root, self.s0)).apply('b1', {'loot_gold': 900000, 'loot_elixir': 800000, 'results_read': 1})

        # Preview absent returns 204 instead of 400 JSON
        st, _, _ = dispatch(self.ctrl, 'GET', f'/api/preview?serial={self.s0}', headers=self.auth)
        self.assertEqual(st, 204)

        # Chart bins populated
        st, body, _ = dispatch(self.ctrl, 'GET', '/api/chart', headers=self.auth)
        self.assertEqual(st, 200)
        bins = json.loads(body)['bins']
        self.assertEqual(len(bins), 1)
        self.assertEqual(bins[0]['gold'], 900000)

        # Structured CSV export
        st, csv_bytes, _ = dispatch(self.ctrl, 'GET', '/api/export', headers=self.auth)
        self.assertEqual(st, 200)
        rows = list(csv.reader(io.StringIO(csv_bytes.decode('utf-8-sig'))))
        self.assertEqual(rows[0][:3], ['account', 'timestamp', 'loot_gold'])
        self.assertEqual(rows[1][0], self.s0)
        self.assertEqual(rows[1][2], '900000')

        # DPI-scaled desktop click (1920x1080 capture vs 1536x864 logical screen = 125% DPI)
        self.ctrl.set_remote_desktop(True)
        self.ctrl.last_bounds = (1920, 1080)
        fake_pg = SimpleNamespace(size=lambda: (1536, 864), click=lambda *a, **k: None)
        with patch.dict(sys.modules, {'pyautogui': fake_pg}):
            st, _, _ = dispatch(self.ctrl, 'POST', '/api/input', {'kind': 'click', 'x': 0.5, 'y': 0.5}, headers=self.auth)
            self.assertEqual(st, 200)

    def test_webhook_alerts_and_ldplayer_auto_start(self):
        # Reject invalid scheme
        st, _, _ = dispatch(self.ctrl, 'POST', '/api/webhook', {'url': 'ftp://bad.example'}, headers=self.auth)
        self.assertEqual(st, 400)

        # Save valid Discord webhook URL and confirm persistence across remote_desktop & token rotation
        discord_url = 'https://discord.com/api/webhooks/123456/abcdef'
        st, body, _ = dispatch(self.ctrl, 'POST', '/api/webhook', {'url': discord_url}, headers=self.auth)
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(body)['webhook_configured'])
        self.ctrl.set_remote_desktop(True)
        self.ctrl.revoke_token()
        saved = json.loads(self.ctrl.settings_path.read_text(encoding='utf-8'))
        self.assertEqual(saved['webhook_url'], discord_url)

        # Payload formatting: Discord vs generic
        self.assertIn('content', self.ctrl._build_webhook_payload(discord_url, 'Title', 'Body'))
        self.assertIn('text', self.ctrl._build_webhook_payload('https://example.com/hook', 'Title', 'Body'))

        # State event notification triggers push_alert & populates /api/alerts even without webhook
        auth_new = {'Cookie': 'fb_session=' + self.ctrl.token}
        self.ctrl.set_webhook('')
        self.ctrl._notify_state_event(self.s0, 'stopped_full_no_builder', {})
        self.ctrl._notify_state_event(self.s0, 'standby_waiting_builder', {})
        self.ctrl._notify_state_event(self.s0, 'wall_batch_upgraded', {'count': 4, 'resource': 'elixir', 'cost': 16000000})
        st, body, _ = dispatch(self.ctrl, 'GET', '/api/alerts?since=0', headers=auth_new)
        self.assertEqual(st, 200)
        parsed = json.loads(body)
        self.assertEqual(len(parsed['alerts']), 3)
        latest = parsed['latest_id']
        st, body, _ = dispatch(self.ctrl, 'POST', '/api/alerts/test', {}, headers=auth_new)
        self.assertEqual(st, 200)
        st, body, _ = dispatch(self.ctrl, 'GET', f'/api/alerts?since={latest}', headers=auth_new)
        self.assertEqual(st, 200)
        self.assertEqual(len(json.loads(body)['alerts']), 1)

        # LDPlayer auto-start launches ldconsole.exe when ADB device is offline and waits until online
        fake_adb = self.root / 'adb.exe'
        fake_ld = self.root / 'ldconsole.exe'
        fake_adb.write_text('stub', encoding='utf-8')
        fake_ld.write_text('stub', encoding='utf-8')
        self.ctrl.cfg['adb'] = str(fake_adb)
        self.ctrl.ldconsole = str(fake_ld)
        run_results = [
            SimpleNamespace(returncode=1, stdout=''),
            SimpleNamespace(returncode=0, stdout='device\n'),
        ]
        with patch('host.subprocess.run', side_effect=run_results), \
             patch('host.subprocess.Popen') as mock_popen, \
             patch('host.time.sleep'):
            ok = self.ctrl._ensure_ldplayer_running(self.s0)
        self.assertTrue(ok)
        mock_popen.assert_called_once()
        cmd = mock_popen.call_args.args[0]
        self.assertEqual(cmd[:3], [str(fake_ld), 'launch', '--index'])

    def test_v54_eta_health_watchdog_highlights_and_quiet_window(self):
        import datetime as _dt
        astra_dir = str(Path(__file__).resolve().parent.parent / 'astra')
        if astra_dir not in sys.path:
            sys.path.insert(0, astra_dir)
        from astra_bot import in_quiet_window
        from farmbot_core import default_profile, validate_profile

        # Quiet window handles daytime and overnight ranges
        self.assertTrue(in_quiet_window('22:00', '06:00', _dt.datetime(2026, 1, 1, 23, 30)))
        self.assertTrue(in_quiet_window('22:00', '06:00', _dt.datetime(2026, 1, 1, 5, 59)))
        self.assertFalse(in_quiet_window('22:00', '06:00', _dt.datetime(2026, 1, 1, 12, 0)))

        # New profile fields validate and remain backward compatible
        p = default_profile(self.ctrl.cfg, self.ctrl.limits, self.s0)
        p.update(early_end_battle=True, auto_collect=True, minimum_dark_elixir=8000, quiet_start='23:00', quiet_end='06:00', break_every_minutes=120, break_duration_minutes=15)
        vp = validate_profile(p)
        self.assertTrue(vp['early_end_battle'])
        self.assertEqual(vp['minimum_dark_elixir'], 8000)

        # ETA to full calculation
        eta = self.ctrl._estimate_eta_full_minutes(
            {'gold': 20_000_000, 'elixir': 25_000_000, 'gold_capacity': 30_000_000, 'elixir_capacity': 30_000_000},
            {'runtime_seconds': 3600, 'loot_gold': 10_000_000, 'bonus_gold': 0, 'loot_elixir': 10_000_000, 'bonus_elixir': 0},
        )
        self.assertEqual(eta, 60)

        # System health & watchdog toggle & highlights endpoint
        st, body, _ = dispatch(self.ctrl, 'GET', '/api/system-health', headers=self.auth)
        self.assertEqual(st, 200)
        self.assertIn('ram_percent', json.loads(body))
        st, body, _ = dispatch(self.ctrl, 'POST', '/api/watchdog', {'enabled': True}, headers=self.auth)
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(body)['watchdog_enabled'])
        st, body, _ = dispatch(self.ctrl, 'GET', f'/api/highlights?serial={self.s0}', headers=self.auth)
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body)['highlights'], [])

        # Absurd >24h ETA is suppressed cleanly
        self.assertIsNone(self.ctrl._estimate_eta_full_minutes(
            {'gold': 1000, 'elixir': 1000, 'gold_capacity': 30_000_000, 'elixir_capacity': 30_000_000},
            {'runtime_seconds': 50000, 'loot_gold': 100_000, 'bonus_gold': 0, 'loot_elixir': 100_000, 'bonus_elixir': 0},
        ))
        # /api/update/check returns structured version status and reports failed git fetch honestly
        st, body, _ = dispatch(self.ctrl, 'POST', '/api/update/check', {}, headers=self.auth)
        self.assertEqual(st, 200)
        self.assertIn('current_version', json.loads(body))
        with patch.object(self.ctrl, '_repo_dir', return_value=self.root), \
             patch('host.shutil.which', return_value='git'), \
             patch('host.subprocess.run', return_value=SimpleNamespace(returncode=128, stdout='', stderr='fatal: unable to access')):
            res = self.ctrl.check_for_updates()
            self.assertFalse(res['ok'])
            self.assertFalse(res['up_to_date'])

        # Bug 1: Resume All must NOT start stopped accounts (only resumes running/paused ones)
        self.ctrl.action(self.s0, 'start')
        self.ctrl.action(self.s0, 'pause')
        self.assertTrue(self.ctrl.running(self.s0))
        self.assertFalse(self.ctrl.running(self.s1))
        self.ctrl.action_all('resume')
        self.assertTrue(self.ctrl.running(self.s0))
        self.assertFalse(self.ctrl.running(self.s1))
        self.ctrl.stop_all(wait=True, timeout=2.0, force=True)

        # Bug 2: Alert epoch prevents skipping alert #1 after a host restart
        self.ctrl.push_alert('test', 'After Restart', 'Alert 1', force=True)
        res = self.ctrl.get_alerts(since=99, epoch='old_epoch_before_restart')
        self.assertTrue(any(a['title'] == 'After Restart' for a in res['alerts']))
        self.assertEqual(res['epoch'], self.ctrl.alert_epoch)

        # Bug 5: ETA returns None when one unfilled storage has zero income
        self.assertIsNone(self.ctrl._estimate_eta_full_minutes(
            {'gold': 0, 'elixir': 0, 'gold_capacity': 10_000_000, 'elixir_capacity': 10_000_000},
            {'runtime_seconds': 600, 'loot_gold': 10_000_000, 'bonus_gold': 0, 'loot_elixir': 0, 'bonus_elixir': 0},
        ))

        # Decision timeline records scouting & wall decisions cleanly (including fractional M wall costs)
        self.ctrl._record_timeline_event(self.s0, 'scouting', {'attempt': 2, 'gold': 600000, 'elixir': 500000, 'accepted': True})
        self.assertTrue(any('Accepted base #2' in x['detail'] for x in self.ctrl.timelines[self.s0]))
        self.ctrl._record_timeline_event(self.s0, 'wall_upgraded', {'count': 1, 'resource': 'gold', 'cost': 4_500_000})
        self.assertTrue(any('4.5M' in x['detail'] for x in self.ctrl.timelines[self.s0]))

    def test_v544_audit_regressions(self):
        import host as host_mod
        import webrtc_media

        # 1. Stopped account with purchase_pending must NOT block Resume All on another paused account
        self.ctrl.action(self.s0, 'start')
        self.ctrl.action(self.s0, 'pause')
        self.ctrl.ctl(self.s1).mkdir(parents=True, exist_ok=True)
        (self.ctrl.ctl(self.s1) / 'purchase_pending').write_text('pending', encoding='utf-8')
        try:
            self.ctrl.action_all('resume')
            self.assertTrue(self.ctrl.running(self.s0))
            self.assertFalse((self.ctrl.ctl(self.s0) / 'pause').exists())
            self.assertFalse(self.ctrl.running(self.s1))
        finally:
            (self.ctrl.ctl(self.s1) / 'purchase_pending').unlink(missing_ok=True)
            self.ctrl.stop_all(wait=True, timeout=2.0, force=True)

        # 2. Timed-out git check never returns ok=True / up_to_date=True
        with patch.object(self.ctrl, '_repo_dir', return_value=self.root), \
             patch('host.shutil.which', return_value='git'), \
             patch('host.subprocess.run', side_effect=subprocess.TimeoutExpired(['git'], 15)):
            res = self.ctrl.check_for_updates()
            self.assertFalse(res['ok'])
            self.assertFalse(res['up_to_date'])

        # 3. apply_update aborts restart if a worker starts while git pull is running
        def _pull_while_worker_starts(*args, **kwargs):
            self.ctrl.action(self.s0, 'start')
            return SimpleNamespace(returncode=0, stdout='Already up to date.', stderr='')

        try:
            with patch.object(self.ctrl, '_repo_dir', return_value=self.root), \
                 patch('host.shutil.which', return_value='git'), \
                 patch('host.subprocess.run', side_effect=_pull_while_worker_starts):
                with self.assertRaises(ValueError):
                    self.ctrl.apply_update(restart=True)
        finally:
            self.ctrl.stop_all(wait=True, timeout=2.0, force=True)

        # 4. /api/apk/version must NOT advertise an unverified APK without .apk.json sidecar
        with tempfile.TemporaryDirectory() as tmpdir:
            td = Path(tmpdir)
            (td / 'FarmBot5.apk').write_bytes(b'fake-apk-bytes')
            with patch.object(host_mod, 'HERE', td):
                st, body, _ = dispatch(self.ctrl, 'GET', '/api/apk/version', headers=self.auth)
                self.assertEqual(st, 200)
                info = json.loads(body)
                self.assertFalse(info['available'])
                self.assertEqual(info['version_code'], 0)
                self.assertEqual(info['version_name'], '')

        # 5. Watchdog re-checks purchase_pending right before reboot (no race)
        self.ctrl.action(self.s0, 'start')
        self.ctrl.ldconsole = 'ldconsole.exe'
        self.ctrl._watchdog_misses[self.s0] = 1
        def _probe_starts_purchase(serial, adb):
            (self.ctrl.ctl(serial) / 'purchase_pending').write_text('pending', encoding='utf-8')
            return False
        try:
            with patch.object(self.ctrl, '_probe_emulator_health', side_effect=_probe_starts_purchase), \
                 patch('host.subprocess.Popen') as mock_popen:
                self.ctrl._watchdog_tick('adb')
                mock_popen.assert_not_called()
        finally:
            (self.ctrl.ctl(self.s0) / 'purchase_pending').unlink(missing_ok=True)
            self.ctrl.stop_all(wait=True, timeout=2.0, force=True)

        # 6. WebRTC 720p ('md') maps to its own 1280x720 stream preset distinct from 360p ('sd')
        self.assertEqual(webrtc_media.stream_key_for('emu:emulator-5554', 'sd'), 'emu_emulator-5554_sd')
        self.assertEqual(webrtc_media.stream_key_for('emu:emulator-5554', 'md'), 'emu_emulator-5554_md')
        self.assertEqual(webrtc_media.stream_key_for('emu:emulator-5554', 'hd'), 'emu_emulator-5554_hd')
        mgr = webrtc_media.WebRTCMediaManager(self.root, sys.executable)
        with patch.object(mgr, '_detect_encoder_once', return_value='x264'):
            yml = mgr._build_yaml()
        self.assertIn('emu_emulator-5554_md:', yml)
        self.assertIn('--width 1280 --height 720', yml)
        self.assertIn('--width 640 --height 360', yml)


if __name__ == '__main__':
    unittest.main(verbosity=2)
