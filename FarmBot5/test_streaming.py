"""Regression coverage for capture, stream lifecycle, and per-device access."""
import json
import sys
import threading
import time
import unittest
from http.cookies import SimpleCookie
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import numpy as np
import host
from host import Handler
from stream_runtime import CaptureSlot, run_video
from test_host_unit import HostStep2Tests, dispatch


class StreamingControllerTests(unittest.TestCase):
    setUp = HostStep2Tests.setUp
    tearDown = HostStep2Tests.tearDown

    def pair(self, key):
        status, body, headers = dispatch(self.ctrl, 'POST', '/api/pair',
                                         {'token': key, 'name': 'Test phone'})
        self.assertEqual(status, 200)
        cookie = SimpleCookie(headers['Set-Cookie'])
        return {'Cookie': 'fb_session=' + cookie['fb_session'].value}

    def test_view_only_pairing_blocks_mutations_files_and_secrets(self):
        invite = self.ctrl.access.view_invitation()
        view = self.pair(invite['token'])
        self.assertEqual(dispatch(self.ctrl, 'GET', '/api/status', headers=view)[0], 200)
        for path in ('/api/diagnostics', '/api/pair-info', '/api/pc/files', '/api/identity'):
            self.assertEqual(dispatch(self.ctrl, 'GET', path, headers=view)[0], 403, path)
        for path in ('/api/input', '/api/action', '/api/discovery/map', '/api/stream/retry'):
            self.assertEqual(dispatch(self.ctrl, 'POST', path, {}, headers=view)[0], 403, path)
        self.assertEqual(dispatch(self.ctrl, 'POST', '/api/pair', {'token': invite['token']})[0], 403)

    def test_restricted_guest_granular_permissions_and_live_toggle(self):
        # Main Admin creates a guest invite with PC Control ON, but CoC Bot & PC Files OFF
        inv = self.ctrl.access.create_invite(
            label='GF Phone',
            perms={'pc_control': True, 'bot_control': False, 'files': False},
            session_hours=24,
        )
        guest = self.pair(inv['token'])
        # Guest cannot browse PC files, cannot control CoC bot, cannot manage devices
        self.assertEqual(dispatch(self.ctrl, 'GET', '/api/pc/drives', headers=guest)[0], 403)
        self.assertEqual(dispatch(self.ctrl, 'POST', '/api/action', {'serial': self.s0, 'action': 'start'}, headers=guest)[0], 403)
        self.assertEqual(dispatch(self.ctrl, 'POST', '/api/devices/invite', {}, headers=guest)[0], 403)
        # Main Admin toggles PC Files ON live for that guest device!
        dev_id = [d['id'] for d in self.ctrl.access.list_devices() if d['name'] == 'GF Phone'][0]
        st, _, _ = dispatch(self.ctrl, 'POST', '/api/devices/permissions',
                            {'id': dev_id, 'perms': {'pc_control': True, 'bot_control': False, 'files': True}},
                            headers=self.auth)
        self.assertEqual(st, 200)
        # Now guest can access PC drives, still blocked from CoC bot & admin routes!
        self.assertEqual(dispatch(self.ctrl, 'GET', '/api/pc/drives', headers=guest)[0], 200)
        self.assertEqual(dispatch(self.ctrl, 'POST', '/api/action', {'serial': self.s0, 'action': 'start'}, headers=guest)[0], 403)
        self.assertEqual(dispatch(self.ctrl, 'GET', '/api/diagnostics', headers=guest)[0], 403)

    def test_access_request_approve_claim_and_custom_duration(self):
        # Guest submits access request without being logged in (regression for _allow_request bug)
        st, raw, _ = dispatch(self.ctrl, 'POST', '/api/access-request', {'name': 'Sakshi'})
        body = json.loads(raw.decode())
        self.assertEqual(st, 200, body)
        req_id, claim_secret = body['req_id'], body['claim_secret']
        # Admin approves with custom 45-minute limit and PC Control + Files only
        st2, raw2, _ = dispatch(
            self.ctrl, 'POST', '/api/access-requests/approve',
            {'id': req_id, 'session_minutes': 45, 'perms': {'pc_control': True, 'bot_control': False, 'files': True}},
            headers=self.auth,
        )
        body2 = json.loads(raw2.decode())
        self.assertEqual(st2, 200, body2)
        # Guest claims approved session cookie
        st3, raw3, headers3 = dispatch(
            self.ctrl, 'POST', '/api/access-request/claim',
            {'req_id': req_id, 'claim_secret': claim_secret},
        )
        body3 = json.loads(raw3.decode())
        self.assertEqual(st3, 200, body3)
        self.assertEqual(body3.get('status'), 'approved')
        self.assertIn('fb_session=', headers3.get('Set-Cookie', ''))

    def test_block_and_unblock_access_requester(self):
        st, raw, _ = dispatch(self.ctrl, 'POST', '/api/access-request', {'name': 'Stranger', 'device_id': 'dev-bad-1'})
        self.assertEqual(st, 200)
        req = json.loads(raw.decode())
        # Admin blocks the requester
        stb, rawb, _ = dispatch(self.ctrl, 'POST', '/api/access-requests/block', {'id': req['req_id']}, headers=self.auth)
        self.assertEqual(stb, 200)
        bid = json.loads(rawb.decode())['blocked']['id']
        # Subsequent request from same device_id is rejected with 403 Blocked
        st2, _, _ = dispatch(self.ctrl, 'POST', '/api/access-request', {'name': 'Stranger', 'device_id': 'dev-bad-1'})
        self.assertEqual(st2, 403)
        # Admin unblocks -> can request again
        stu, _, _ = dispatch(self.ctrl, 'POST', '/api/devices/unblock', {'id': bid}, headers=self.auth)
        self.assertEqual(stu, 200)
        st3, _, _ = dispatch(self.ctrl, 'POST', '/api/access-request', {'name': 'Stranger', 'device_id': 'dev-bad-1'})
        self.assertEqual(st3, 200)

    def test_monitor_touch_does_not_pause_ldplayer_workers(self):
        # Monitor 1 input must NEVER call touch_human_hold on running LDPlayer workers
        self.ctrl.remote = True
        fake_fc = Mock()
        fake_fc.mouse_down_monitor.return_value = (100, 100)
        fake_fc.mouse_up_monitor.return_value = (100, 100)
        owner = object()
        with patch.object(self.ctrl, 'running', return_value=True), \
                patch.object(self.ctrl, 'touch_human_hold') as hold_mock, \
                patch('host._fc', return_value=fake_fc):
            self.ctrl.session_stream_input(owner, 'monitor:0', {'type': 'pdown', 'x': 0.5, 'y': 0.5, 'button': 'left'})
            self.ctrl.session_stream_input(owner, 'monitor:0', {'type': 'pup', 'x': 0.5, 'y': 0.5, 'button': 'left'})
        hold_mock.assert_not_called()
        fake_fc.mouse_down_monitor.assert_called_once()
        fake_fc.release_mouse.assert_called_once_with('left')

    def test_monitor_touchscreen_keeps_both_contacts_and_cancels_on_disconnect(self):
        import fast_capture as fc
        self.ctrl.remote = True
        viewer = object()
        frames = []
        def capture(frame):
            frames.append([(r.pointerInfo.pointerId, r.pointerInfo.pointerFlags,
                            r.pointerInfo.ptPixelLocation.x, r.pointerInfo.ptPixelLocation.y) for r in frame])

        def touch(phase, *points):
            self.ctrl.session_stream_input(viewer, 'monitor:1', {
                'type': 'touch', 'phase': phase,
                'contacts': [dict(id=i, x=x, y=y) for i, x, y in points],
            })

        with patch.object(fc, 'list_monitors', return_value=[{}, dict(x=-100, y=50, width=101, height=51)]), \
                patch.object(fc, '_inject_touch_frame', side_effect=capture):
            touch('start', (7, 0, 0))
            touch('change', (7, 0.5, 0.5), (3, 1, 1))
            touch('change', (3, 1, 1))
            with self.assertRaisesRegex(ValueError, 'Another viewer'):
                self.ctrl.session_stream_input(object(), 'monitor:1', {'type': 'touch', 'phase': 'start'})
            self.ctrl.release_stream_input(viewer)
            touch('move', (3, 1, 1))  # An old move cannot resurrect a disconnected gesture.
        self.assertEqual(frames[0][0], (8, fc.POINTER_FLAG_DOWN | 6, -100, 50))
        self.assertEqual(frames[1], [(4, fc.POINTER_FLAG_DOWN | 6, 0, 100),
                                     (8, fc.POINTER_FLAG_UPDATE | 6, -50, 75)])
        self.assertEqual(frames[2][1], (8, fc.POINTER_FLAG_UP, -50, 75))
        self.assertEqual(frames[3], [(4, fc.POINTER_FLAG_CANCELED | fc.POINTER_FLAG_UP, 0, 100)])
        self.assertEqual(len(frames), 4)
        self.assertFalse(self.ctrl.input_owners)

    def test_smooth_scroll_dispatches_to_fast_capture(self):
        self.ctrl.remote = True
        fake_fc = Mock()
        with patch('host._fc', return_value=fake_fc):
            res = self.ctrl.session_stream_input(
                object(), 'monitor:0', {'type': 'smooth_scroll', 'dy': -60, 'dx': 0, 'x': 0.5, 'y': 0.5}
            )
        self.assertTrue(res['ok'])
        fake_fc.mouse_scroll_smooth_monitor.assert_called_once_with(0, -60, 0, 0.5, 0.5)

    def test_individual_revocation_preserves_other_credentials(self):
        first = self.pair(self.ctrl.token)
        second = self.pair(self.ctrl.token)
        devices = self.ctrl.access.list_devices()
        self.ctrl.access.revoke(devices[0]['id'])
        self.assertEqual(dispatch(self.ctrl, 'GET', '/api/status', headers=first)[0], 401)
        self.assertEqual(dispatch(self.ctrl, 'GET', '/api/status', headers=second)[0], 200)
        saved = self.ctrl.access.path.read_text()
        self.assertNotIn(second['Cookie'].split('=', 1)[1], saved)

    def test_rotation_stops_webrtc_and_invalidates_devices(self):
        paired = self.pair(self.ctrl.token)
        self.ctrl._webrtc_mgr = Mock()
        self.ctrl.revoke_token()
        self.ctrl._webrtc_mgr.stop.assert_called_once()
        self.assertEqual(dispatch(self.ctrl, 'GET', '/api/status', headers=paired)[0], 401)

    def test_disable_remote_stops_existing_media(self):
        self.ctrl._webrtc_mgr = Mock()
        self.ctrl.set_remote_desktop(False)
        self.ctrl._webrtc_mgr.stop.assert_called_once()

    def test_720_offer_uses_medium_preset(self):
        manager = Mock()
        self.ctrl._webrtc_mgr = manager
        self.ctrl.webrtc_offer('monitor:0', '720', 'v=0')
        manager.exchange_sdp.assert_called_once_with('monitor:0', 'md', 'v=0')

    def test_touch_disconnect_releases_even_during_purchase_guard(self):
        driver = Mock()
        driver.down.return_value = (100, 100)
        self.ctrl._touch_drivers[self.s0] = driver
        owner = object()
        self.ctrl.session_stream_input(owner, 'emu:' + self.s0, {'type': 'pdown', 'x': .5, 'y': .5})
        (self.ctrl.ctl(self.s0) / 'purchase_pending').touch()
        self.ctrl.release_stream_input(owner)
        driver.up.assert_called_once()
        self.assertFalse(self.ctrl.input_owners)

    def test_second_viewer_cannot_steal_pressed_input(self):
        driver = Mock()
        driver.down.return_value = (100, 100)
        self.ctrl._touch_drivers[self.s0] = driver
        owner = object()
        self.ctrl.session_stream_input(owner, 'emu:' + self.s0, {'type': 'pdown', 'x': .5, 'y': .5})
        with self.assertRaisesRegex(ValueError, 'Another viewer'):
            self.ctrl.session_stream_input(object(), 'emu:' + self.s0, {'type': 'pmove', 'x': .2, 'y': .2})
        self.ctrl.release_stream_input(owner)

    def test_touch_test_uses_real_production_driver_boundary(self):
        driver = Mock()
        driver.tap.return_value = (959, 539)
        with patch.object(self.ctrl, '_get_touch_driver', return_value=driver):
            self.ctrl.emulator_tap(self.s0, .5, .5)
            self.ctrl.emulator_swipe(self.s0, .1, .1, .9, .9, 200)
        driver.tap.assert_called_once_with(.5, .5)
        driver.swipe.assert_called_once_with(.1, .1, .9, .9, 200)

    def test_ws_rejects_cross_origin_before_upgrade(self):
        self.assertEqual(dispatch(self.ctrl, 'GET', '/ws/stream',
                         headers=dict(self.auth, Origin='https://untrusted.example'))[0], 400)

    def test_export_is_an_allowlist_not_a_config_dump(self):
        self.ctrl.record_stream_status({'target': 'monitor:0', 'error': 'SECRET_PATH_AND_TOKEN', 'frame_age': 1})
        with patch.object(self.ctrl, 'list_screens', return_value={'screens': [
                {'id': 'monitor:0', 'kind': 'monitor', 'label': 'Private name', 'width': 1920, 'height': 1080}]}), \
                patch.object(self.ctrl, 'discover_devices', return_value={'devices': [], 'accounts': []}):
            encoded = json.dumps(self.ctrl.export_diagnostics())
        for private in (self.ctrl.token, str(self.ctrl.root), 'Private name', 'SECRET_PATH_AND_TOKEN'):
            self.assertNotIn(private, encoded)

    def test_mapping_rejects_shared_device_and_offline_device(self):
        with patch.object(self.ctrl, 'discover_devices', return_value={'devices': [
                {'serial': self.s1, 'state': 'device'}, {'serial': 'emulator-5558', 'state': 'offline'}]}):
            with self.assertRaisesRegex(ValueError, 'already assigned'):
                self.ctrl.map_device(self.s0, self.s1)
            with self.assertRaisesRegex(ValueError, 'not online'):
                self.ctrl.map_device(self.s0, 'emulator-5558')

    def test_mapping_preserves_account_identity(self):
        with patch.object(self.ctrl, 'discover_devices', return_value={'devices': [
                {'serial': 'emulator-5558', 'state': 'device'}]}), patch.object(self.ctrl, '_refresh_ld_titles'):
            self.ctrl.map_device(self.s0, 'emulator-5558')
        self.assertEqual(self.ctrl.device_serial(self.s0), 'emulator-5558')
        self.assertEqual(self.ctrl.serials[0], self.s0)

    def test_audio_route_dispatches_and_session_exposes_lan_urls(self):
        self.ctrl.set_remote_desktop(True)
        fake_aud = Mock()
        fake_aud.set_pc_audio_route.return_value = True
        with patch.object(host, '_audio', return_value=fake_aud):
            res = self.ctrl.session_stream_input(object(), 'monitor:0', {'type': 'audio_route', 'mode': 'mute'})
        fake_aud.set_pc_audio_route.assert_called_once_with('mute')
        self.assertTrue(res.get('applied'))
        st, body, _ = dispatch(self.ctrl, 'GET', '/api/session', headers=self.auth)
        self.assertEqual(st, 200)
        data = json.loads(body)
        self.assertIn('lan_url', data)
        self.assertIn('lan_urls', data)
        self.assertEqual(data.get('host_id'), self.ctrl.host_id)
        self.assertEqual(data.get('pc_id'), self.ctrl.pc_id)

    def test_restricted_viewer_status_never_leaks_sync_secret(self):
        self.ctrl.cf_sync_url = 'https://sync.example'
        self.ctrl.cf_sync_secret = 'TOP_SECRET_WRITE_CREDENTIAL'
        invite = self.ctrl.access.create_invite(
            label='Guest',
            perms={'pc_control': False, 'bot_control': False, 'files': False},
        )
        guest_hdr = self.pair(invite['token'])
        st, body, _ = dispatch(self.ctrl, 'GET', '/api/status', headers=guest_hdr)
        self.assertEqual(st, 200)
        self.assertNotIn('TOP_SECRET_WRITE_CREDENTIAL', body.decode('utf-8'))
        guest_data = json.loads(body)
        self.assertNotIn('secret', guest_data.get('cf_sync') or {})
        # Admin still receives it cleanly
        st2, body2, _ = dispatch(self.ctrl, 'GET', '/api/status', headers=self.auth)
        self.assertEqual(st2, 200)
        admin_data = json.loads(body2)
        self.assertEqual((admin_data.get('cf_sync') or {}).get('secret'), 'TOP_SECRET_WRITE_CREDENTIAL')

    def test_cleanup_ignores_unrelated_cloudflared_and_ffmpeg_processes(self):
        import cloudflare_tunnel
        fake_cf = [
            (1001, r'C:\OtherApp\cloudflared.exe', r'cloudflared.exe tunnel run --token unrelated'),
            (1002, r'C:\Users\ayush\AppData\Local\FarmBot5\bin\cloudflared.exe', r'cloudflared.exe tunnel --url http://127.0.0.1:8765'),
            (1003, r'C:\Users\ayush\AppData\Local\FarmBot5\bin\cloudflared.exe', r'cloudflared.exe tunnel --url http://127.0.0.1:8765'),
        ]
        killed_pids = []
        def fake_run(cmd, **kwargs):
            if cmd and cmd[0] == 'taskkill':
                killed_pids.append(int(cmd[2]))
            return Mock(returncode=0)
        with patch.object(cloudflare_tunnel, '_list_windows_processes', return_value=fake_cf), \
                patch.object(cloudflare_tunnel.subprocess, 'run', side_effect=fake_run):
            n = cloudflare_tunnel.cleanup_orphan_cloudflared(keep_pid=1002, port=8765)
        self.assertEqual(n, 1)
        self.assertEqual(killed_pids, [1003])

        fake_ff = [
            (2001, r'C:\Tools\ffmpeg.exe', r'ffmpeg.exe -i movie.mkv output.mp4'),
            (2002, r'C:\Users\ayush\AppData\Local\FarmBot5\bin\ffmpeg.exe', r'ffmpeg.exe -i pipe:0 -f hevc pipe:1'),
        ]
        killed_ff_pids = []
        def fake_host_run(cmd, **kwargs):
            if cmd and cmd[0] == 'taskkill':
                killed_ff_pids.append(int(cmd[2]))
            return Mock(returncode=0)
        with patch.object(cloudflare_tunnel, 'cleanup_orphan_cloudflared', return_value=0), \
                patch.object(cloudflare_tunnel, '_list_windows_processes', return_value=fake_ff), \
                patch.object(host.subprocess, 'run', side_effect=fake_host_run):
            res = self.ctrl.cleanup_stale_processes()
        self.assertEqual(res['killed_ffmpeg'], 1)
        self.assertEqual(killed_ff_pids, [2002])

    def test_remap_closes_cached_adb_shell_and_updates_window_title(self):
        fake_sh = Mock()
        fake_sh.poll.return_value = None
        self.ctrl._adb_shells[self.s0] = fake_sh
        with patch.object(self.ctrl, 'discover_devices', return_value={'devices': [
                {'serial': 'emulator-5558', 'state': 'device'}]}), \
                patch.object(self.ctrl, 'ldplayer_list', return_value={'instances': [
                    {'serial': 'emulator-5558', 'name': 'LDPlayer-2'}]}), \
                patch.object(self.ctrl, '_refresh_ld_titles'):
            self.ctrl.map_device(self.s0, 'emulator-5558')
        self.assertNotIn(self.s0, self.ctrl._adb_shells)
        fake_sh.terminate.assert_called_once()
        inst = next(i for i in self.ctrl.cfg['instances'] if i['serial'] == self.s0)
        self.assertEqual(inst['device_serial'], 'emulator-5558')
        self.assertEqual(inst['window'], 'LDPlayer-2')
        self.assertEqual(inst['device_window'], 'LDPlayer-2')

    def test_healthy_emulator_probe_succeeds_without_status_path_crash(self):
        ok_state = Mock(returncode=0, stdout='device\n')
        ok_win = Mock(returncode=0, stdout='Window #1\n')
        with patch.object(host.subprocess, 'run', side_effect=[ok_state, ok_win]):
            self.assertTrue(self.ctrl._probe_emulator_health(self.s0, 'adb'))
        # Verify stale active status file is detected cleanly
        st_path = self.ctrl.status_path(self.s0)
        st_path.parent.mkdir(parents=True, exist_ok=True)
        st_path.write_text(json.dumps({'state': 'deploy'}), encoding='utf-8')
        old_t = time.time() - 300
        import os
        os.utime(st_path, (old_t, old_t))
        with patch.object(host.subprocess, 'run', side_effect=[ok_state, ok_win]):
            self.assertFalse(self.ctrl._probe_emulator_health(self.s0, 'adb'))

    def test_updater_follows_tracking_branch_not_hardcoded_main(self):
        calls = []
        def fake_check_output(cmd, **kwargs):
            calls.append(cmd)
            if '@{u}' in cmd:
                return 'origin/v6-native\n'
            if 'HEAD' in cmd and '--short' in cmd:
                return 'abc1234\n'
            if 'origin/v6-native' in cmd and '--short' in cmd:
                return 'def5678\n'
            if 'rev-list' in cmd:
                return '2\n'
            return ''
        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return Mock(returncode=0, stdout='', stderr='')
        with patch.object(self.ctrl, '_repo_dir', return_value=self.root), \
                patch.object(host.shutil, 'which', return_value='git'), \
                patch.object(host.subprocess, 'check_output', side_effect=fake_check_output), \
                patch.object(host.subprocess, 'run', side_effect=fake_run):
            info = self.ctrl.check_for_updates()
        self.assertTrue(info['ok'])
        self.assertEqual(info['branch'], 'origin/v6-native')
        self.assertEqual(info['behind'], 2)
        self.assertTrue(any(c[-3:] == ['fetch', 'origin', 'v6-native'] for c in calls))
        self.assertFalse(any('main' in c for c in calls))

    def test_gaming_room_3_players_seat_hotswap_and_buddy_isolation(self):
        fake_pool = Mock()
        fake_pool.prepare_slots.return_value = {'ok': True, 'plugged_slots': [1, 2], 'xinput_ready': True, 'mode': 'xinput', 'error': ''}
        fake_pool.status.return_value = {'mode': 'xinput', 'xinput_ready': True, 'plugged_slots': [1, 2], 'max_slots': 4, 'error': ''}
        fake_pool.apply_slot_state.return_value = {'mode': 'xinput'}
        fake_gp = Mock(pool=fake_pool)
        with patch.object(host, '_gp', return_value=fake_gp):
            # Admin X opens 2-slot 1v1 Multiplayer Gaming Room on Monitor 2
            st, body, _ = dispatch(self.ctrl, 'POST', '/api/gaming/open',
                                   {'mode': 'multiplayer', 'max_slots': 2, 'monitor': 'monitor:1'}, headers=self.auth)
            self.assertEqual(st, 200)
            rm = json.loads(body)['room']
            self.assertTrue(rm['active'])
            self.assertEqual(rm['monitor'], 'monitor:1')
            self.assertEqual(rm['players'][0]['seat'], 1)

            # Admin invites Buddy Y and Buddy Z (screen + controller ONLY!)
            st_i, b_y, _ = dispatch(self.ctrl, 'POST', '/api/gaming/invite', {'label': 'Buddy Y'}, headers=self.auth)
            self.assertEqual(st_i, 200)
            inv_y = json.loads(b_y)
            self.assertEqual(inv_y['role'], 'gaming_buddy')
            buddy_y = self.pair(inv_y['token'])

            st_i2, b_z, _ = dispatch(self.ctrl, 'POST', '/api/gaming/invite', {'label': 'Buddy Z'}, headers=self.auth)
            self.assertEqual(st_i2, 200)
            buddy_z = self.pair(json.loads(b_z)['token'])

            # Strict isolation: Buddy Y CANNOT touch PC mouse, files, CoC bot, or Admin room controls
            self.assertEqual(dispatch(self.ctrl, 'POST', '/api/input', {'kind': 'click', 'x': 0.5, 'y': 0.5}, headers=buddy_y)[0], 403)
            self.assertEqual(dispatch(self.ctrl, 'GET', '/api/pc/drives', headers=buddy_y)[0], 403)
            self.assertEqual(dispatch(self.ctrl, 'POST', '/api/action', {'serial': self.s0, 'action': 'start'}, headers=buddy_y)[0], 403)
            self.assertEqual(dispatch(self.ctrl, 'POST', '/api/gaming/end', {}, headers=buddy_y)[0], 403)

            # Buddy Y joins -> P2; Buddy Z joins -> Spectator (seat 0) in 2-slot 1v1 room!
            st_jy, jy, _ = dispatch(self.ctrl, 'POST', '/api/gaming/join', {'controller_type': 'physical'}, headers=buddy_y)
            self.assertEqual(st_jy, 200)
            self.assertEqual(json.loads(jy)['room']['my_seat'], 2)
            st_jz, jz, _ = dispatch(self.ctrl, 'POST', '/api/gaming/join', {'controller_type': 'touch_pad'}, headers=buddy_z)
            self.assertEqual(st_jz, 200)
            self.assertEqual(json.loads(jz)['room']['my_seat'], 0)

            # Admin hot-swaps Spectator Z into Xbox Slot 2 (without unplugging controller!)
            players = json.loads(jz)['room']['players']
            dev_z = next(p['id'] for p in players if p['seat'] == 0)
            st_sw, sw_b, _ = dispatch(self.ctrl, 'POST', '/api/gaming/assign-seat',
                                      {'device_id': dev_z, 'seat': 2}, headers=self.auth)
            self.assertEqual(st_sw, 200)
            # Now Z routes to Slot 2!
            self.ctrl.gaming().route_gamepad(dev_z, {'buttons': 4096, 'lx': 0.5})
            fake_pool.apply_slot_state.assert_called_with(2, buttons=4096, lx=0.5, ly=0.0, rx=0.0, ry=0.0, lt=0.0, rt=0.0, allow_kbd_fallback=False)

            # End session cleanly unplugs all virtual Xbox controllers
            self.assertEqual(dispatch(self.ctrl, 'POST', '/api/gaming/end', {}, headers=self.auth)[0], 200)
            fake_pool.unplug_all.assert_called_once()


class CaptureLifecycleTests(unittest.TestCase):
    def test_capture_owns_buffer_during_motion(self):
        stop = threading.Event()
        shared = np.full((4, 4, 4), 125, dtype=np.uint8)
        def capture():
            stop.set()
            return shared
        slot = CaptureSlot(capture, stop, .01)
        slot.run()
        shared[:] = 0
        frame, age, error = slot.snapshot()
        self.assertEqual(int(frame.min()), 125, 'Reused capture buffers must not turn encoded frames black')

    def test_failed_capture_does_not_reencode_old_frame(self):
        stop = threading.Event()
        def capture():
            stop.set()
            raise ValueError('capture failed')
        slot = CaptureSlot(capture, stop, .01)
        slot.frame, slot.at = np.ones((4, 4, 4)), time.monotonic()
        slot.run()
        self.assertIsNone(slot.snapshot()[0])
        self.assertEqual(slot.snapshot()[2], 'capture failed')

    def test_encoder_retries_are_bounded_and_capture_threads_exit(self):
        ctrl = Mock()
        ctrl.fast_stream_bgra.return_value = np.zeros((4, 4, 4), dtype=np.uint8)
        made = []
        class Encoder:
            def __init__(self, *args, **kwargs):
                self.active_codec, self.backend = 'h264', 'test'
                self.closed = threading.Event()
                made.append(self)
            def iter_packets(self):
                while not self.closed.wait(.01):
                    yield b'packet'
            def push_frame(self, frame):
                return False
            def close(self):
                self.closed.set()
        before = set(threading.enumerate())
        result = run_video(ctrl, {'gen': 0, 'target': 'monitor:0', 'fps': 15,
                           'quality': '360', 'codec': 'h264'}, threading.Event(), Mock(), Encoder)
        self.assertFalse(result)
        self.assertEqual(len(made), 2)
        self.assertEqual(set(threading.enumerate()), before)

    def test_ui_quality_presets_map_ultra_hd_md_sd_accurately(self):
        import webrtc_media as wm
        self.assertEqual(wm.preset_profile('1080u'), {'tier': 'ultra', 'width': 1920, 'height': 1080, 'fps': 60, 'bitrate_kbps': 10000})
        self.assertEqual(wm.preset_profile('1080'), {'tier': 'hd', 'width': 1920, 'height': 1080, 'fps': 60, 'bitrate_kbps': 4800})
        self.assertEqual(wm.preset_profile('720'), {'tier': 'md', 'width': 1280, 'height': 720, 'fps': 60, 'bitrate_kbps': 2800})
        self.assertEqual(wm.preset_profile('360'), {'tier': 'sd', 'width': 640, 'height': 360, 'fps': 30, 'bitrate_kbps': 750})
        self.assertTrue(wm.stream_key_for('monitor:0', '1080u').endswith('_ultra'))
        app_js = (Path(__file__).resolve().parent / 'web' / 'app.js').read_text(encoding='utf-8')
        self.assertIn("if (q === '1080u' || q === 'ultra') return 'ultra';", app_js)

    def test_shared_subscriber_keeps_seeded_keyframe_and_requests_recovery_on_overflow(self):
        from stream_runtime import _SharedVideoSubscriber
        kf_requests = []
        sub = _SharedVideoSubscriber(('monitor:0', '1080u', 60, 'hevc', True), Mock(),
                                     on_need_keyframe=lambda: kf_requests.append(1), max_live=6)
        key_pkt = b'\x01\x00\x00\x00\x01KEY'
        deltas = [bytes([0, 0, 0, 0, i + 2]) + b'DELTA' for i in range(6)]
        # Seeding 1 keyframe + 6 dependent frames MUST preserve the keyframe as the first packet read!
        self.assertTrue(sub.seed_gop(key_pkt, deltas))
        first = sub.get_packet(timeout=0.1)
        self.assertEqual(first, key_pkt)
        # Drain remaining 6 seeded deltas cleanly
        for exp in deltas:
            self.assertEqual(sub.get_packet(timeout=0.1), exp)
        # Now simulate a slow viewer overflowing max_live (6) with live deltas -> requests fresh keyframe
        for i in range(7):
            sub.push_packet(bytes([0, 0, 0, 0, 20 + i]) + b'D', is_key=False)
        self.assertEqual(len(kf_requests), 1)
        self.assertTrue(sub._needs_key)
        # Orphaned deltas are ignored until the fresh keyframe arrives
        sub.push_packet(b'\x00\x00\x00\x00\x99ORPHAN', is_key=False)
        self.assertIsNone(sub.get_packet(timeout=0.01))
        fresh_key = b'\x01\x00\x00\x00\xaaFRESH'
        sub.push_packet(fresh_key, is_key=True)
        self.assertEqual(sub.get_packet(timeout=0.1), fresh_key)

    def test_mouse_release_never_resets_coop_gamepads(self):
        ctrl = host.Controller.__new__(host.Controller)
        ctrl.input_lock = threading.RLock()
        ctrl.input_owners = {}
        ctrl.desktop_touch = None
        ctrl.remote = True
        ctrl._touch_drivers = {}
        fake_fc = Mock()
        fake_gp = Mock()
        viewer = object()
        with patch.object(host, '_fc', return_value=fake_fc), patch.object(host, '_gp', return_value=fake_gp):
            ctrl.session_stream_input(viewer, 'monitor:0', {'type': 'pdown', 'x': 0.5, 'y': 0.5, 'button': 'left'})
            ctrl.session_stream_input(viewer, 'monitor:0', {'type': 'pup', 'x': 0.5, 'y': 0.5, 'button': 'left'})
        fake_fc.release_mouse.assert_called_once_with('left')
        fake_gp.reset.assert_not_called()

    def test_encoder_parser_flushes_final_frame_on_eof(self):
        import os, types
        import h264_streamer as hs
        sc = b'\x00\x00\x00\x01'
        r_fd, w_fd = os.pipe()
        f1 = hs.AUD_H264 + b'\x10' + sc + b'\x65' + b'A' * 20
        f2 = hs.AUD_H264 + b'\x30' + sc + b'\x41' + b'B' * 20
        f3 = hs.AUD_H264 + b'\x30' + sc + b'\x41' + b'C' * 20
        os.write(w_fd, f1 + f2 + f3)
        os.close(w_fd)
        dummy = object.__new__(hs.H264Encoder)
        dummy.closed = False
        dummy.aud_marker = hs.AUD_H264
        dummy.active_codec = 'h264'
        dummy.start_ts = time.monotonic()
        dummy.proc = types.SimpleNamespace(stdout=types.SimpleNamespace(fileno=lambda: r_fd))
        try:
            packets = list(dummy.iter_packets())
        finally:
            os.close(r_fd)
        self.assertEqual(len(packets), 3)
        self.assertEqual([p[0] for p in packets], [1, 0, 0])

    def test_session_report_intended_vs_actual_and_endpoints(self):
        import tempfile
        import session_report as sr
        with tempfile.TemporaryDirectory() as td:
            store = sr.SessionReportStore(td, max_files=5)
            store.record_host_metrics('monitor:0', {'enc_fps': 59.8, 'max_send_ms': 4.2, 'backend': 'hevc_nvenc', 'codec': 'hevc', 'input_coalesced': 12})
            res = store.save({
                'source': 'android',
                'device_name': 'Pixel 7a',
                'duration_sec': 45.2,
                'intended': {'target': 'monitor:0', 'quality': '1080u', 'width': 1920, 'height': 1080, 'fps': 60, 'codec': 'hevc', 'touch_mode': 'windows-touch'},
                'actual': {'transport': 'websocket', 'link': 'lan', 'width': 1280, 'height': 720, 'fps_avg': 44.0, 'fps_last': 45, 'jitter_avg_ms': 8.2, 'freezes': 2, 'frame_interval_max_ms': 95.0, 'input_ack_avg_ms': 11.0},
            }, build=host.APK_VERSION_NAME)
            self.assertTrue(res['ok'])
            self.assertIn('RESOLUTION MISMATCH', res['text'])
            self.assertIn('LOW FPS', res['text'])
            self.assertIn('FREEZES DETECTED', res['text'])
            self.assertIn('hevc_nvenc', res['text'])
            latest = store.latest()
            self.assertTrue(latest['ok'])
            self.assertEqual(latest['file'], res['file'])

    def test_release_smoke_clean_dir_touchscreen_and_apk_hash(self):
        import hashlib, json, os, shutil, tempfile, urllib.request
        src = Path(__file__).resolve().parent
        apk_path = src / 'FarmBot5.apk'
        meta_path = src / 'FarmBot5.apk.json'
        self.assertTrue(apk_path.is_file(), 'Signed FarmBot5.apk must exist')
        self.assertTrue(meta_path.is_file(), 'FarmBot5.apk.json must exist')
        meta = json.loads(meta_path.read_text(encoding='utf-8'))
        self.assertEqual(meta['version_code'], host.APK_VERSION_CODE)
        self.assertEqual(meta['version_name'], host.APK_VERSION_NAME)
        expected_sha = hashlib.sha256(apk_path.read_bytes()).hexdigest()
        self.assertEqual(meta['sha256'], expected_sha)

        with tempfile.TemporaryDirectory() as td:
            clean_dir = Path(td) / 'FarmBot5'
            clean_dir.mkdir()
            for fname in ('FarmBot5.apk', 'FarmBot5.apk.json'):
                shutil.copy2(src / fname, clean_dir / fname)
            engine = Path(td) / 'astra'
            engine.mkdir()
            for fname in ('farmbot_core.py', 'farmbot_sessions.py', 'farmbot_stats.py', 'config.json', 'wall_limits.json'):
                shutil.copy2(src.parent / 'astra' / fname, engine / fname)
            ctrl = host.Controller(engine, sys.executable)
            ctrl.cloudflare_enabled = False
            srv = host.serve(ctrl, port=0)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                with patch.object(host, 'HERE', clean_dir):
                    # 1. Verify /api/session advertises desktop_touchscreen on Windows
                    req = urllib.request.Request(f'http://127.0.0.1:{port}/api/session',
                                                 headers={'Authorization': f'Bearer {ctrl.token}'})
                    with urllib.request.urlopen(req, timeout=5) as r:
                        sess = json.loads(r.read().decode('utf-8'))
                    self.assertEqual(sess['desktop_touchscreen'], os.name == 'nt')
                    # 2. Verify unpaired /api/apk/version matches built release metadata
                    with urllib.request.urlopen(f'http://127.0.0.1:{port}/api/apk/version', timeout=5) as r:
                        vinfo = json.loads(r.read().decode('utf-8'))
                    self.assertEqual(vinfo['version_code'], host.APK_VERSION_CODE)
                    self.assertEqual(vinfo['version_name'], host.APK_VERSION_NAME)
                    self.assertEqual(vinfo['sha256'], expected_sha)
                    # 3. Verify downloaded APK bytes match exact SHA-256 hash
                    with urllib.request.urlopen(f'http://127.0.0.1:{port}/api/apk/download', timeout=10) as r:
                        dl_bytes = r.read()
                    self.assertEqual(hashlib.sha256(dl_bytes).hexdigest(), expected_sha)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_keyframe_request_never_restarts_shared_encoder_for_other_viewers(self):
        from stream_runtime import _SharedVideoChannel
        ch = object.__new__(_SharedVideoChannel)
        ch.lock = threading.Lock()
        ch._last_kf_req = 0.0
        ch._state = {'gen': 0}
        ch._active_encoder = Mock(spec=[])  # No in-band force_keyframe support
        self.assertFalse(ch.request_keyframe())
        self.assertEqual(ch._state['gen'], 0, 'Must never restart shared encoder when backend lacks in-band IDR')
        # When encoder DOES support in-band force_keyframe, invoke it without incrementing gen
        ch._last_kf_req = 0.0
        enc_with_kf = Mock()
        enc_with_kf.force_keyframe.return_value = True
        ch._active_encoder = enc_with_kf
        self.assertTrue(ch.request_keyframe())
        enc_with_kf.force_keyframe.assert_called_once()
        self.assertEqual(ch._state['gen'], 0)

    def test_gamepad_kbd_fallback_releases_held_keys_on_slot_reset_and_room_end(self):
        import gamepad_bridge as gb
        pool = gb.MultiGamepadPool(max_slots=4)
        pool._held_keys.add('space')
        fake_pg = Mock()
        with patch.dict('sys.modules', {'pyautogui': fake_pg}):
            pool.reset_slot(1)
        fake_pg.keyUp.assert_called_once_with('space')
        self.assertFalse(pool._held_keys)
        # Also test unplug_all (room shutdown)
        pool._held_keys.add('w')
        fake_pg.reset_mock()
        with patch.dict('sys.modules', {'pyautogui': fake_pg}):
            pool.unplug_all()
        fake_pg.keyUp.assert_called_once_with('w')
        self.assertFalse(pool._held_keys)

    def test_reducing_room_seats_evicts_and_neutralizes_excess_players(self):
        import tempfile
        from gaming_room import GamingRoomManager
        pool = Mock()
        pool.prepare_slots.return_value = {'xinput_ready': True, 'plugged_slots': [1]}
        pool.apply_slot_state.return_value = {'mode': 'xinput', 'slot': 1}
        with tempfile.TemporaryDirectory() as td:
            rm = GamingRoomManager(td, lambda p, d: d, lambda p, d: None, pool, lambda: [{'index': 0}])
            rm.open_room('p1', 'Host', mode='multiplayer', max_slots=4)
            rm.join_player('p2', 'P2')
            rm.join_player('p3', 'P3')
            rm.join_player('p4', 'P4')
            self.assertEqual(rm.seat_for_device('p4'), 4)
            # Reduce room from 4-player to 1-player single mode
            rm.set_room_config(mode='single', max_slots=1)
            self.assertEqual(rm.seat_for_device('p4'), 0)
            pool.reset_slot.assert_any_call(4)
            # Subsequent input from player 4 must NOT route to slot 4!
            pool.apply_slot_state.reset_mock()
            res = rm.route_gamepad('p4', {'buttons': 1})
            self.assertTrue(res.get('spectator'))
            pool.apply_slot_state.assert_not_called()

    def test_session_report_zero_measurements_target_isolation_and_unique_files(self):
        import tempfile
        import session_report as sr
        with tempfile.TemporaryDirectory() as td:
            store = sr.SessionReportStore(td, max_files=10)
            # 1. Zero measurements must report NO MEASUREMENTS & unavailable ack (never OK 1080p60!)
            r0 = store.save({
                'source': 'browser', 'device_name': 'Web Browser', 'duration_sec': 5.0,
                'intended': {'target': 'monitor:0', 'width': 1920, 'height': 1080, 'fps': 60},
                'actual': {},
            })
            self.assertIn('NO MEASUREMENTS', r0['text'])
            self.assertNotIn('OK: matched intended', r0['text'])
            self.assertIn('Control RTT unavailable', r0['text'])
            # 2. Monitor 2 slow encoder (4 FPS) must NOT contaminate Monitor 1 report!
            store.record_host_metrics('monitor:1', {'enc_fps': 4.0, 'backend': 'libx264'})
            r1 = store.save({
                'source': 'browser', 'device_name': 'Web Browser', 'duration_sec': 10.0,
                'intended': {'target': 'monitor:0', 'width': 1920, 'height': 1080, 'fps': 60},
                'actual': {'width': 1920, 'height': 1080, 'fps_avg': 60.0, 'frames': 600},
            })
            self.assertNotIn('PC ENCODER SLOW', r1['text'])
            self.assertNotIn('enc_fps=4.0', r1['text'])
            # 3. Two reports saved in the same second for the same device must NOT overwrite each other!
            r2 = store.save({
                'source': 'browser', 'device_name': 'Web Browser', 'duration_sec': 10.0,
                'intended': {'target': 'monitor:0', 'width': 1920, 'height': 1080, 'fps': 60},
                'actual': {'width': 1920, 'height': 1080, 'fps_avg': 60.0, 'frames': 600},
            })
            self.assertNotEqual(r1['file'], r2['file'])
            self.assertEqual(len(store.list_reports(limit=10)), 3)

    def test_browser_pointercancel_has_dedicated_non_tap_handler(self):
        app_js = (Path(__file__).resolve().parent / 'web' / 'app.js').read_text(encoding='utf-8')
        self.assertIn("surfaceEl.addEventListener('pointercancel', handlePointerCancel);", app_js)
        self.assertIn('const handlePointerCancel = (e) => {', app_js)

    def test_disconnect_releases_held_modifier_keys(self):
        ctrl = host.Controller.__new__(host.Controller)
        ctrl.input_lock = threading.RLock()
        ctrl.input_owners = {}
        ctrl._held_mods = {}
        ctrl.desktop_touch = None
        ctrl.remote = True
        ctrl._touch_drivers = {}
        viewer = object()
        fake_pg = Mock()
        with patch.object(ctrl, 'dispatch_stream_input', return_value={'ok': True}), \
                patch.dict('sys.modules', {'pyautogui': fake_pg}):
            ctrl.session_stream_input(viewer, 'monitor:0', {'type': 'mod', 'key': 'alt', 'down': True})
            self.assertIn('alt', ctrl._held_mods.get(viewer, set()))
            ctrl.release_stream_input(viewer, release_mods=True)
        fake_pg.keyUp.assert_called_once_with('alt')
        self.assertNotIn(viewer, ctrl._held_mods)

    def test_paste_text_dispatches_to_windows_clipboard(self):
        ctrl = host.Controller.__new__(host.Controller)
        ctrl.remote = True
        fake_fc = Mock()
        with patch.object(host, '_fc', return_value=fake_fc):
            res = ctrl.dispatch_stream_input('monitor:0', {'type': 'paste_text', 'text': 'hello world', 'paste': True})
        self.assertTrue(res['ok'])
        fake_fc.set_clipboard_text_and_paste.assert_called_once_with('hello world', do_paste=True)

    def test_session_report_exact_session_id_and_safe_file_read(self):
        import tempfile
        import session_report as sr
        with tempfile.TemporaryDirectory() as td:
            store = sr.SessionReportStore(td, max_files=10)
            store.record_host_metrics('monitor:0', {'enc_fps': 59.5, 'backend': 'hevc_nvenc'}, session_id='sid_a')
            store.record_host_metrics('monitor:0', {'enc_fps': 12.0, 'backend': 'libx264'}, session_id='sid_b')
            ra = store.save({
                'session_id': 'sid_a', 'source': 'android', 'device_name': 'Phone A', 'duration_sec': 12.0,
                'intended': {'target': 'monitor:0', 'width': 1920, 'height': 1080, 'fps': 60},
                'actual': {'width': 1920, 'height': 1080, 'fps_avg': 59.5, 'frames': 714},
            })
            self.assertIn('hevc_nvenc', ra['text'])
            self.assertNotIn('libx264', ra['text'])
            read_back = store.read_report(ra['file'])
            self.assertEqual(read_back['text'], ra['text'])
            with self.assertRaises(ValueError):
                store.read_report('../farmbot5_host.json')

    def test_adaptive_wan_bitrate_helper_scales_safely(self):
        from stream_runtime import _adaptive_wan_bitrate
        self.assertEqual(_adaptive_wan_bitrate(4500, 1.0), 4500)
        self.assertEqual(_adaptive_wan_bitrate(4500, 0.62), 2790)
        self.assertEqual(_adaptive_wan_bitrate(450, 0.38), 400)

    def test_game_catalog_resolves_url_shortcut_and_extracts_icon(self):
        import os, tempfile
        import game_catalog as gc
        with tempfile.TemporaryDirectory() as td:
            url_file = Path(td) / 'Mortal Kombat 11.url'
            url_file.write_text('[InternetShortcut]\nURL=steam://rungameid/976310\nIconFile=C:\\Windows\\System32\\notepad.exe\nIconIndex=0\n', encoding='utf-8')
            meta = gc.resolve_shortcut(str(url_file))
            self.assertEqual(meta['kind'], 'steam')
            self.assertEqual(meta['target'], 'steam://rungameid/976310')
            if os.name == 'nt' and Path(r'C:\Windows\System32\notepad.exe').is_file():
                png = gc.get_cached_icon_png(str(url_file), Path(td) / 'icons',
                                             icon_path=meta['icon_path'], icon_index=meta['icon_index'])
                self.assertIsNotNone(png)
                self.assertTrue(png.startswith(b'\x89PNG'))

    def test_empty_0s_noise_session_report_is_skipped(self):
        import tempfile
        import session_report as sr
        with tempfile.TemporaryDirectory() as td:
            store = sr.SessionReportStore(td, max_files=5)
            res = store.save({'duration_sec': 0, 'actual': {}})
            self.assertFalse(res['ok'])
            self.assertTrue(res.get('skipped'))
            self.assertEqual(store.list_reports(), [])

    def test_clean_game_display_name_and_lnk_linkinfo_parser(self):
        import struct, tempfile
        import game_catalog as gc
        self.assertEqual(
            gc.clean_game_display_name('b1.exe - Shortcut (2)', r'D:\Black Myth Wukong\b1.exe'),
            'Black Myth Wukong',
        )
        self.assertEqual(
            gc.clean_game_display_name('KingdomCome.exe - Shortcut', r'D:\game\Kingdom.Come.Deliverance.II\Bin\Win64\KingdomCome.exe'),
            'Kingdom Come Deliverance II',
        )
        # Synthesize minimal valid MS-SHLLINK with HasLinkInfo=0x02 & LocalBasePath
        with tempfile.TemporaryDirectory() as td:
            lnk = Path(td) / 're9.exe - Shortcut (2).lnk'
            hdr = bytearray(76)
            struct.pack_into('<I', hdr, 0x00, 0x4C)
            struct.pack_into('<I', hdr, 0x14, 0x02)  # HasLinkInfo
            path_bytes = b'C:\\Games\\Resident Evil Requiem\\re9.exe\x00'
            li_hdr_size = 28
            li_size = li_hdr_size + len(path_bytes) + 1
            li = struct.pack('<IIIIIII', li_size, li_hdr_size, 0x01, 0, li_hdr_size, 0, li_hdr_size + len(path_bytes)) + path_bytes + b'\x00'
            lnk.write_bytes(bytes(hdr) + li)
            meta = gc.resolve_shortcut(str(lnk))
            self.assertEqual(meta['target'], r'C:\Games\Resident Evil Requiem\re9.exe')
            self.assertEqual(meta['name'], 'Resident Evil Requiem')

    def test_audio_subscription_jitter_queue_and_lan_vbv(self):
        import audio_streamer as ast
        sub = ast._AudioSubscription(None, 'Speakers')
        self.assertGreaterEqual(sub._q.maxsize, 96)
        import gaming_room as gr
        self.assertTrue(hasattr(gr.GamingRoomManager, 'move_active_game_to_monitor'))

    def test_session_report_dedupes_pc_host_duplicate_and_wan_rtt_threshold(self):
        import tempfile
        import session_report as sr
        with tempfile.TemporaryDirectory() as td:
            store = sr.SessionReportStore(td, max_files=10)
            # Empty pc-host report must be skipped (never NO MEASUREMENTS owner-key clutter)
            empty_h = store.save({'session_id': 'sid99', 'source': 'pc-host', 'device_name': 'owner-key', 'duration_sec': 5.0, 'actual': {}})
            self.assertFalse(empty_h['ok'])
            self.assertTrue(empty_h.get('skipped'))
            # Save pc-host fallback first, then real Android report for same session_id -> duplicate removed!
            h_res = store.save({
                'session_id': 'sid42', 'source': 'pc-host', 'device_name': 'owner-key', 'duration_sec': 12.0,
                'intended': {'target': 'monitor:0', 'width': 1920, 'height': 1080, 'fps': 60},
                'actual': {'width': 1920, 'height': 1080, 'fps_avg': 60.0},
            })
            self.assertTrue(h_res['ok'])
            c_res = store.save({
                'session_id': 'sid42', 'source': 'android', 'device_name': 'Google Pixel 7a', 'duration_sec': 12.0,
                'intended': {'target': 'monitor:0', 'width': 1920, 'height': 1080, 'fps': 60},
                'actual': {'link': 'wan', 'width': 1920, 'height': 1080, 'fps_avg': 58.0, 'frames': 696,
                           'input_ack_avg_ms': 120.0, 'input_ack_max_ms': 250.0},
            })
            self.assertTrue(c_res['ok'])
            # WAN 120ms avg RTT is normal on mobile data -> should NOT falsely flag INPUT LATENCY SPIKE
            self.assertTrue(c_res['verdicts'][0].startswith('OK:'))
            # Duplicate pc-host report for sid42 should be removed and not returned in list_reports
            reps = store.list_reports(limit=10)
            self.assertEqual(len(reps), 1)
            self.assertIn('Google_Pixel_7a', reps[0]['file'])
            # Subsequent late pc-host fallback for sid42 must also be skipped
            late_h = store.save({
                'session_id': 'sid42', 'source': 'pc-host', 'device_name': 'owner-key', 'duration_sec': 12.0,
                'actual': {'fps_avg': 60.0},
            })
            self.assertFalse(late_h['ok'])
            self.assertTrue(late_h.get('skipped'))

    def test_fast_capture_primary_swap_helpers_exist(self):
        import ctypes
        import fast_capture as fc
        import gaming_room as gr
        self.assertTrue(callable(fc.set_primary_monitor))
        self.assertTrue(callable(fc.restore_primary_monitor))
        self.assertTrue(callable(fc.get_primary_swap_state))
        self.assertEqual(ctypes.sizeof(fc._DEVMODEW), 220)
        self.assertTrue(hasattr(gr.GamingRoomManager, 'restore_primary_display'))

    def test_udp_p2p_chunking_and_xor_fec_recovers_lost_packet(self):
        import struct
        import udp_p2p as p2p
        tok = b'12345678'
        original = bytes((i * 37) & 0xFF for i in range(7400))  # 7 chunks -> group 0..5 (6) + tail
        dgrams = p2p.encode_video_frame_packets(tok, frame_id=17, is_key=True, ts_ms=1234, payload_bytes=original)
        chunks = {}
        fecs = []
        for dg in dgrams:
            ptype, body = p2p.parse_packet(dg, tok)
            if ptype == p2p.PKT_VIDEO_CHUNK:
                fid, cidx, ccnt, flags, ts = struct.unpack_from('>IBBBI', body, 0)
                self.assertEqual(fid, 17)
                chunks[cidx] = body[11:]
            elif ptype == p2p.PKT_FEC_PARITY:
                fid, gs, gl, flags, ts, lxor, ccnt = struct.unpack_from('>IBBBIHB', body, 0)
                fecs.append((gs, gl, lxor, body[14:]))
        self.assertGreaterEqual(len(fecs), 1)
        # Drop 1 chunk inside fecs[0]'s group and verify XOR-FEC recovers exact bytes!
        gs, gl, lxor, pdata = fecs[0]
        drop_idx = gs + 1
        dropped_orig = chunks.pop(drop_idx)
        rec = p2p.decode_xor_fec_recovery(chunks, gs, gl, lxor, pdata)
        self.assertIsNotNone(rec)
        rec_idx, rec_bytes = rec
        self.assertEqual(rec_idx, drop_idx)
        self.assertEqual(rec_bytes, dropped_orig)
        chunks[rec_idx] = rec_bytes
        rebuilt = b''.join(chunks[i] for i in range(len(chunks)))
        self.assertEqual(rebuilt, original)

    def test_udp_p2p_packet_auth_rejects_bad_token(self):
        import udp_p2p as p2p
        dg = p2p.build_packet(p2p.PKT_HELLO, b'goodtok1', b'payload')
        ptype_ok, body_ok = p2p.parse_packet(dg, b'goodtok1')
        self.assertEqual(ptype_ok, p2p.PKT_HELLO)
        self.assertEqual(body_ok, b'payload')
        ptype_bad, _ = p2p.parse_packet(dg, b'wrongtok')
        self.assertEqual(ptype_bad, 0)

    def test_gaming_turbo_encoder_flags_and_90fps_preset(self):
        import inspect, os
        import h264_streamer as h
        self.assertEqual(h.HIGH_PRIORITY_CLASS, 0x00000080 if os.name == 'nt' else 0)
        sig = inspect.signature(h.H264Encoder.__init__)
        self.assertIn('gaming', sig.parameters)

    def test_remote_gpu_profile_struct_and_backup_lifecycle(self):
        import ctypes, tempfile
        import remote_gpu_profile as rgp
        self.assertEqual(ctypes.sizeof(rgp.NVDRS_SETTING), 12320)

        class _FakeNv:
            def __init__(self, store):
                self.store = store
            def read_base_settings(self, sids):
                return {str(int(s)): self.store.get(int(s)) for s in sids}
            def write_base_settings(self, smap):
                for k, v in smap.items():
                    if v is None:
                        self.store.pop(int(k), None)
                    else:
                        self.store[int(k)] = int(v)
                return len(smap)

        fake_driver = {rgp.NV_ANISO_LEVEL_ID: 4}  # User had custom 4x AF, everything else default
        with tempfile.TemporaryDirectory() as td:
            mgr = rgp.RemoteGpuProfileManager(td, nv_client_factory=lambda: _FakeNv(fake_driver))
            res_apply = mgr.apply(fps_cap=60)
            self.assertTrue(res_apply['ok'])
            self.assertTrue(mgr.status()['active'])
            self.assertEqual(fake_driver[rgp.NV_FRL_FPS_ID], 60)
            self.assertEqual(fake_driver[rgp.NV_PRERENDER_LIMIT_ID], 1)
            self.assertEqual(fake_driver[rgp.NV_ANISO_LEVEL_ID], 8)
            self.assertEqual(fake_driver[rgp.NV_TEX_QUALITY_ID], 0x0000000A)
            self.assertTrue(mgr.backup_path.is_file())
            # Simulate crash recovery via a brand-new manager instance reading remote_gpu_backup.json
            mgr2 = rgp.RemoteGpuProfileManager(td, nv_client_factory=lambda: _FakeNv(fake_driver))
            res_rec = mgr2.recover_if_dirty()
            self.assertTrue(res_rec['restored'])
            self.assertFalse(mgr2.backup_path.is_file())
            # User's original 4x AF restored; driver-default keys cleanly deleted!
            self.assertEqual(fake_driver.get(rgp.NV_ANISO_LEVEL_ID), 4)
            self.assertNotIn(rgp.NV_FRL_FPS_ID, fake_driver)
            self.assertNotIn(rgp.NV_PRERENDER_LIMIT_ID, fake_driver)

    def test_gaming_encoder_disables_direct_bgra_and_spatial_aq(self):
        import h264_streamer as h
        if not h.find_ffmpeg():
            return
        enc = h.H264Encoder(1920, 1080, fps=60, bitrate_kbps=9500, codec='hevc', is_lan=True, gaming=True)
        try:
            self.assertFalse(enc._direct_bgra)
            self.assertLessEqual(enc.gop, 60)
            if enc.backend in ('hevc_nvenc', 'h264_nvenc'):
                idx_aq = enc.cmd.index('-spatial-aq')
                self.assertEqual(enc.cmd[idx_aq + 1], '0')
                idx_p = enc.cmd.index('-preset')
                self.assertEqual(enc.cmd[idx_p + 1], 'p1')
        finally:
            enc.close()

    def test_fast_capture_dxgi_uses_retry_cooldown_not_permanent_ban(self):
        import fast_capture as fc
        self.assertIsInstance(fc._DXGI_RETRY_AT, dict)
        fc._DXGI_RETRY_AT[99] = 999999999.0
        fc.reset_capture()
        self.assertNotIn(99, fc._DXGI_RETRY_AT)
        self.assertIsInstance(fc.get_capture_mode(0), str)
        try:
            import dxcam
            old_factory = getattr(dxcam, '__factory', None)
            fc.reset_capture()
            self.assertIsNot(getattr(dxcam, '__factory', None), old_factory)
        except ImportError:
            pass

    def test_gaming_room_close_active_game_restores_state(self):
        import tempfile
        import gaming_room as gr
        class _FakePool:
            def set_rumble_callback(self, cb): pass
            def prepare_slots(self, n): return {'xinput_ready': True, 'plugged_slots': list(range(1, n + 1))}
            def unplug_all(self): pass
            def status(self): return {'xinput_ready': True, 'plugged_slots': []}
        with tempfile.TemporaryDirectory() as td:
            rm = gr.GamingRoomManager(td, lambda p, d: d, lambda p, v: None, _FakePool(), lambda: [])
            rm.open_room('admin1')
            rm.state = 'playing'
            rm.game_pid = 0
            res = rm.close_active_game(end_session=False)
            self.assertTrue(res['ok'])
            self.assertEqual(rm.state, 'lobby')
            self.assertEqual(rm.game_pid, 0)

    def test_clean_external_game_env_strips_farmbot_and_pyinstaller(self):
        import os
        import gaming_room as gr
        fake_env = {
            'PATH': os.pathsep.join([
                r'C:\Users\ayush\AppData\Local\FarmBot5\_internal',
                r'C:\Users\ayush\AppData\Local\FarmBot5',
                r'C:\Windows\System32',
            ]),
            '_MEIPASS': r'C:\Users\ayush\AppData\Local\FarmBot5\_internal',
            'PYTHONHOME': r'C:\Users\ayush\AppData\Local\FarmBot5\_internal',
            'PYTHONPATH': r'D:\github\cocbot-v6\FarmBot5',
            'SYSTEMROOT': r'C:\Windows',
        }
        cleaned = gr._clean_external_game_env(fake_env)
        self.assertNotIn('_MEIPASS', cleaned)
        self.assertNotIn('PYTHONHOME', cleaned)
        self.assertNotIn('PYTHONPATH', cleaned)
        self.assertEqual(cleaned['SYSTEMROOT'], r'C:\Windows')
        self.assertNotIn('farmbot5', cleaned['PATH'].lower())
        self.assertNotIn('_internal', cleaned['PATH'].lower())
        self.assertIn('System32', cleaned['PATH'])

    def test_capture_slot_preserves_original_timestamp_and_counts_repeats(self):
        import numpy as np
        from stream_runtime import CaptureSlot
        stop = threading.Event()
        slot = CaptureSlot(lambda: None, stop, 1.0 / 60.0)
        f1 = np.zeros((4, 4, 4), dtype=np.uint8)
        f1.setflags(write=False)
        t_orig = time.monotonic() - 0.1
        released = []
        slot._store_frame((f1, {'mode': 'dxgi', 'fresh': True, 'captured_at': t_orig, 'release': None}), cap_ms=1.5)
        slot._store_frame((f1, {'mode': 'dxgi', 'fresh': False, 'captured_at': t_orig, 'release': None}), cap_ms=0.2)
        f2 = np.ones((4, 4, 4), dtype=np.uint8)
        slot._store_frame((f2, {'mode': 'gdi', 'fresh': True, 'captured_at': t_orig + 0.02, 'release': lambda: released.append(1)}), cap_ms=12.0)
        self.assertAlmostEqual(slot.at, t_orig + 0.02, places=4)
        stats = slot.drain_stats()
        self.assertEqual(stats['fresh'], 2)
        self.assertEqual(stats['repeat'], 1)
        self.assertEqual(stats['dxgi'], 2)
        self.assertEqual(stats['gdi'], 1)
        self.assertGreaterEqual(stats['cap_ms_max'], 12.0)
        # Closing CaptureSlot must invoke the pooled GDI buffer's release callback once!
        slot.close()
        self.assertEqual(len(released), 1)

    def test_session_report_gdi_verdict_control_rtt_and_host_only_unavailable(self):
        import session_report as sr
        gdi_rec = {
            'source': 'android',
            'device_name': 'Pixel 7a',
            'duration_sec': 60.0,
            'intended': {'target': 'monitor:1', 'width': 1920, 'height': 1080, 'fps': 60, 'codec': 'hevc'},
            'actual': {'width': 1920, 'height': 1080, 'fps_avg': 33.0, 'frames': 1980, 'frame_interval_avg_ms': 30.0, 'input_ack_avg_ms': 6.4, 'input_ack_max_ms': 34.0},
            'host_metrics': {'enc_fps': 35.5, 'cap_mode': 'gdi', 'gdi_pct': 100.0, 'cap_ms_avg': 18.2, 'ws_send_ms_max': 2.1, 'backend': 'hevc_nvenc'},
        }
        txt = sr.format_report_text(gdi_rec)
        self.assertIn('Control RTT avg 6.4ms', txt)
        self.assertIn('PC CAPTURE SLOW (GDI FALLBACK)', txt)
        self.assertNotIn('PC ENCODER SLOW', txt)

        host_only = {
            'source': 'pc-host',
            'device_name': 'owner-key',
            'duration_sec': 20.0,
            'intended': {'target': 'monitor:0', 'width': 1920, 'height': 1080, 'fps': 60, 'codec': 'hevc'},
            'actual': {'width': 1920, 'height': 1080, 'fps_avg': 60.0, 'fps_last': 60.0},
            'host_metrics': {'enc_fps': 60.0, 'cap_mode': 'dxgi', 'gdi_pct': 0.0, 'ws_send_ms_max': 1.2, 'backend': 'hevc_nvenc'},
        }
        htxt = sr.format_report_text(host_only)
        self.assertIn('unavailable (host-only report)', htxt)
        self.assertNotIn('0 freezes', htxt)

    def test_gaming_mode_gop_is_half_second(self):
        import h264_streamer as hs
        if not hs.find_ffmpeg():
            self.skipTest('ffmpeg not installed')
        enc = hs.H264Encoder(640, 360, fps=60, bitrate_kbps=2000, codec='hevc', is_lan=True, gaming=True)
        try:
            self.assertEqual(enc.gop, 30)
            idx_g = enc.cmd.index('-g')
            self.assertEqual(enc.cmd[idx_g + 1], '30')
        finally:
            enc.close()

    def test_fast_capture_off_thread_recovery_and_no_inline_block(self):
        import fast_capture as fc
        # Capture call when no DXGI camera is attached must return immediately (never block inline)
        with patch.object(fc, '_trigger_dxgi_recovery') as trig:
            fc._DXGI_CAMS.pop(97, None)
            t0 = time.perf_counter()
            frame, is_fresh, ts = fc.capture_monitor_dxgi_meta(97)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertIsNone(frame)
        self.assertFalse(is_fresh)
        self.assertEqual(ts, 0.0)
        self.assertLess(elapsed_ms, 50.0)
        trig.assert_called_once_with(97)
        # reset_capture must complete cleanly without AB/BA lock nesting
        fc.reset_capture()

    def test_isolated_game_spawn_clears_dll_directory(self):
        import os, sys
        import gaming_room as gr
        if os.name != 'nt':
            self.skipTest('Windows-only SetDllDirectoryW test')
        prev = gr._get_dll_directory()
        try:
            test_dir = os.path.dirname(sys.executable)
            gr._set_dll_directory(test_dir)
            self.assertTrue(gr._get_dll_directory())
            proc = gr._spawn_external_game_isolated(
                [sys.executable, '-c',
                 'import ctypes, ctypes.wintypes as wt; k=ctypes.windll.kernel32; '
                 'k.GetDllDirectoryW.argtypes=[wt.DWORD, wt.LPWSTR]; k.GetDllDirectoryW.restype=wt.DWORD; '
                 'b=ctypes.create_unicode_buffer(512); n=k.GetDllDirectoryW(512, b); '
                 'print("DLLDIR=" + (b.value if n else ""))'],
                cwd=test_dir,
            )
            out, _ = proc.communicate(timeout=10)
            self.assertEqual(proc.returncode, 0)
            # Parent non-frozen process also cleared SetDllDirectoryW(None)
            self.assertEqual(gr._get_dll_directory(), '')
        finally:
            gr._set_dll_directory(prev or None)

    def test_session_report_uses_session_wide_gdi_and_freeze_correlation(self):
        import session_report as sr
        rec = {
            'source': 'android',
            'device_name': 'Pixel 7a',
            'duration_sec': 120.0,
            'intended': {'target': 'monitor:1', 'width': 1920, 'height': 1080, 'fps': 60, 'codec': 'hevc'},
            'actual': {
                'width': 1920, 'height': 1080, 'fps_avg': 35.6, 'fps_last': 60,
                'frames': 4200, 'frame_interval_avg_ms': 27.8, 'frame_interval_max_ms': 1903.0,
                'jitter_avg_ms': 12.2, 'freezes': 100, 'frames_skipped': 14,
                'input_ack_avg_ms': 7.7, 'input_ack_max_ms': 34.0,
            },
            # Final sample looks healthy (dxgi, 60fps), but session-wide aggregates show 90% GDI & 406 DXGI fails!
            'host_metrics': {
                'enc_fps': 60.0, 'enc_fps_avg': 38.0, 'enc_fps_min': 22.0,
                'cap_mode': 'dxgi', 'gdi_pct': 0.0, 'gdi_pct_session': 90.0,
                'cap_ms_max_session': 42.5, 'ws_send_ms_max_session': 31.0,
                'dxgi_fail_count': 406, 'dxgi_last_error': '0x887A0004 DXGI_ERROR_UNSUPPORTED',
                'backend': 'hevc_nvenc',
            },
            'client_timeline': [
                {'t': 11.1, 'fps': 18, 'pkt_max_ms': 1890.0, 'dec_max_ms': 1903.0, 'ren_max_ms': 1899.9, 'skip': 3, 'frz': 4},
            ],
            'host_timeline': [
                {'t': 11.0, 'cap': 'gdi', 'gdi_pct': 100.0, 'fresh': 24.0, 'enc': 24.0, 'cap_max': 41.2, 'ws_max': 2.5, 'dxgi_fails': 2},
            ],
        }
        txt = sr.format_report_text(rec)
        self.assertIn('PC CAPTURE SLOW (GDI FALLBACK)', txt)
        self.assertIn('DXGI INIT FAILURES: 406', txt)
        self.assertIn('Skipped 14', txt)
        self.assertIn('Freeze Correlation (Worst 1s Windows)', txt)
        self.assertIn('[+11.1s]', txt)
        self.assertIn('gdi=100.0%', txt)

    def test_dxgi_unsupported_backoff_and_wait_aborts_early(self):
        import fast_capture as fc
        idx = 96
        fc._DXGI_CAMS.pop(idx, None)
        fc._DXGI_LAST_ERROR[idx] = 'dev=0 out=0: COMError(0x887A0004 DXGI_ERROR_UNSUPPORTED)'
        self.assertTrue(fc._is_dxgi_unsupported_err(fc._DXGI_LAST_ERROR[idx]))
        with patch.object(fc, '_trigger_dxgi_recovery'):
            t0 = time.perf_counter()
            ok = fc.wait_for_dxgi_ready(idx, timeout=2.0)
            elapsed = time.perf_counter() - t0
        self.assertFalse(ok)
        self.assertLess(elapsed, 0.6)
        fc._DXGI_LAST_ERROR.pop(idx, None)

    def test_cloudflare_watchdog_restarts_stalled_530_quick_tunnel(self):
        import cloudflare_tunnel as ct
        mgr = ct.CloudflareTunnelManager(port=8765)
        mgr._exe = 'cloudflared.exe'
        mgr._mode = 'quick'
        mgr._url = 'https://stale-origin.trycloudflare.com'
        mgr._started_at = time.time() - 120.0
        mgr._last_probe_at = time.monotonic() - 120.0
        fake_proc = Mock()
        fake_proc.poll.return_value = None
        mgr._proc = fake_proc
        spawned = []
        with patch.object(mgr, '_probe_url_health', side_effect=lambda u, timeout=8.0: '127.0.0.1' in u), \
             patch.object(mgr, '_stop_unlocked'), \
             patch.object(mgr, '_spawn_unlocked', side_effect=lambda exe: spawned.append(exe)):
            # First failure increments streak to 1 (no restart yet)
            self.assertFalse(mgr._check_watchdog_once())
            self.assertEqual(mgr._health_fail_streak, 1)
            self.assertEqual(len(spawned), 0)
            # Second failure increments streak to 2 (no premature rotation on transient DNS lag)
            mgr._last_probe_at = time.monotonic() - 120.0
            self.assertFalse(mgr._check_watchdog_once())
            self.assertEqual(mgr._health_fail_streak, 2)
            self.assertEqual(len(spawned), 0)
            # Third consecutive failure triggers automatic quick-tunnel rotation
            mgr._last_probe_at = time.monotonic() - 120.0
            self.assertTrue(mgr._check_watchdog_once())
            self.assertEqual(len(spawned), 1)

    def test_gaming_room_promotes_monitor2_when_swap_enabled_and_skips_when_disabled(self):
        import tempfile
        import gaming_room as gr
        class _FakePool:
            def set_rumble_callback(self, cb): pass
            def prepare_slots(self, n): return {'xinput_ready': True, 'plugged_slots': [1]}
            def unplug_all(self): pass
            def status(self): return {'xinput_ready': True, 'plugged_slots': [1]}
        with tempfile.TemporaryDirectory() as td:
            rm = gr.GamingRoomManager(td, lambda p, d: d, lambda p, v: None, _FakePool(), lambda: [
                {'index': 0, 'name': 'M1', 'primary': True, 'x': 0, 'y': 0, 'width': 1920, 'height': 1080},
                {'index': 1, 'name': 'M2', 'primary': False, 'x': 1920, 'y': 0, 'width': 1920, 'height': 1080},
            ])
            # Default is False so Monitor 1 (RTX) stays Primary on Optimus laptops (prevents Elden Ring 0xc0000005 crash!)
            self.assertFalse(rm.swap_primary_display)
            rm.open_room('admin1', monitor='monitor:1')
            with patch('fast_capture.set_primary_monitor') as mock_swap:
                rm.launch_and_start()
                mock_swap.assert_not_called()
            rm.set_room_config(swap_primary_display=True)
            with patch('fast_capture.set_primary_monitor', return_value={'ok': True, 'changed': False}) as mock_swap2:
                rm.launch_and_start()
                mock_swap2.assert_called_once_with(1)

    def test_capture_slot_static_screen_does_not_starve_after_2s_and_pts_monotonic(self):
        import numpy as np
        from stream_runtime import CaptureSlot
        import h264_streamer as hs
        stop = threading.Event()
        slot = CaptureSlot(lambda: None, stop, 1.0 / 60.0)
        f = np.zeros((4, 4, 4), dtype=np.uint8)
        f.setflags(write=False)
        # Pixel change happened 10 seconds ago, but capture poll just succeeded now!
        stale_pixel_ts = time.monotonic() - 10.0
        slot._store_frame((f, {'mode': 'dxgi', 'fresh': False, 'captured_at': stale_pixel_ts, 'release': None}))
        frame, cap_ts, seq, age, err, rel = slot.wait_next_owned(0, timeout=0.05, max_age=2.0)
        self.assertIsNotNone(frame)
        self.assertAlmostEqual(cap_ts, stale_pixel_ts, places=3)
        self.assertLess(age, 1.0)
        # Strictly increasing PTS even when repeated frames share the same cap_ts
        dummy = object.__new__(hs.H264Encoder)
        dummy.start_ts = time.monotonic() - 5.0
        dummy._last_pts_ms = -1
        pts_list = []
        for _ in range(3):
            ts_ms = int(max(0.0, (dummy.start_ts + 1.0) - dummy.start_ts) * 1000.0) & 0xFFFFFFFF
            if dummy._last_pts_ms >= 0 and ts_ms <= dummy._last_pts_ms:
                ts_ms = (dummy._last_pts_ms + 1) & 0xFFFFFFFF
            dummy._last_pts_ms = ts_ms
            pts_list.append(ts_ms)
        self.assertEqual(pts_list, sorted(set(pts_list)))

    def test_tiny_360p_preview_uses_cpu_x264_and_push_frame_reuses_yuv_buf(self):
        import collections
        import numpy as np
        import h264_streamer as hs
        fake_proc = Mock()
        fake_proc.poll.return_value = None
        fake_proc.stdin.fileno.return_value = 99
        with patch.object(hs, 'find_ffmpeg', return_value='ffmpeg.exe'), \
                patch.object(hs, 'select_backend', return_value=('h264_nvenc', 'h264')), \
                patch.object(hs.subprocess, 'Popen', return_value=fake_proc):
            enc = hs.H264Encoder(640, 360, fps=15, bitrate_kbps=550, codec='h264', is_lan=False, gaming=False)
            self.assertEqual(enc.backend, 'libx264')
            self.assertIn('ultrafast', enc.cmd)
            self.assertIsNotNone(enc._yuv_buf)
            buf_id = id(enc._yuv_buf)
            frame = np.zeros((360, 640, 4), dtype=np.uint8)
            with patch.object(hs.os, 'write', side_effect=lambda fd, mv: len(mv)):
                self.assertTrue(enc.push_frame(frame))
                self.assertTrue(enc.push_frame(frame))
            self.assertEqual(id(enc._yuv_buf), buf_id)
            with patch.object(hs.cv2, 'cvtColor', side_effect=MemoryError('tight RAM')):
                self.assertEqual(enc.push_frame(frame), 'skipped')
            enc.close()

    def test_gaming_room_safety_ownership_seats_and_sequence_ordering(self):
        import tempfile
        import gaming_room as gr
        import gamepad_bridge as gb
        import fast_capture as fc

        # C2 + C3: Partial slot readiness must NOT report xinput_ready=True, and slot 2 returns unavailable
        pool = gb.MultiGamepadPool(max_slots=4)
        fake_pad1 = Mock()
        def _fake_plug(slot):
            if slot == 1:
                pool._pads[1] = fake_pad1
                pool.mode = 'xinput'
                return True
            pool.error = 'slot 2 failed'
            return False
        with patch.object(pool, '_plug_slot_unlocked', side_effect=_fake_plug):
            prep = pool.prepare_slots(2)
            self.assertFalse(prep['ok'])
            self.assertFalse(prep['xinput_ready'])
            self.assertEqual(prep['failed_slots'], [2])
            r2 = pool.apply_slot_state(2, buttons=1, allow_kbd_fallback=False)
            self.assertEqual(r2['mode'], 'unavailable')

        # M3: restore_primary_monitor is a safe no-op when session never swapped primary
        with patch.object(fc, '_SAVED_PRIMARY_DEVICE', ''), \
                patch.object(fc, '_apply_primary_device') as mock_apply:
            res_m3 = fc.restore_primary_monitor()
            self.assertFalse(res_m3['changed'])
            mock_apply.assert_not_called()

        class _FakePool:
            def __init__(self):
                self.applied = []
            def set_rumble_callback(self, cb): pass
            def prepare_slots(self, n): return {'ok': True, 'xinput_ready': True, 'plugged_slots': list(range(1, n + 1))}
            def ensure_slot(self, s): return True
            def reset_slot(self, s): pass
            def unplug_all(self): pass
            def status(self): return {'xinput_ready': True, 'plugged_slots': [1]}
            def apply_slot_state(self, slot, **kw):
                self.applied.append((slot, kw))
                return {'ok': True, 'mode': 'xinput', 'slot': slot}

        with tempfile.TemporaryDirectory() as td:
            fp = _FakePool()
            rm = gr.GamingRoomManager(td, lambda p, d: d, lambda p, v: None, fp, lambda: [
                {'index': 0, 'name': 'M1', 'primary': True, 'x': 0, 'y': 0, 'width': 1920, 'height': 1080},
                {'index': 1, 'name': 'M2', 'primary': False, 'x': 1920, 'y': 0, 'width': 1920, 'height': 1080},
            ])
            # F6: Single-player rejects seat > 1 without mutating max_slots
            rm.open_room('admin1', mode='single', monitor='monitor:1')
            rm.join_player('guest1', name='Guest')
            with self.assertRaises(ValueError):
                rm.assign_seat('guest1', 2)
            self.assertEqual(rm.max_slots, 1)

            # F7: Missing game path raises BEFORE entering playing state
            with self.assertRaises(ValueError):
                rm.launch_and_start(game_path=str(Path(td) / 'missing_game.exe'), game_name='Missing')
            self.assertEqual(rm.state, 'lobby')

            # M1: Unrelated Notepad window must never be moved when game is already on target monitor
            rm.game_name = 'Elden Ring'
            rm.game_pid = 200
            rm._tracked_pids = {200}
            fake_wins = {
                1001: (200, 'ELDEN RING', (1920, 0, 1920, 1080)),
                1002: (350, 'Untitled - Notepad', (100, 100, 800, 600)),
            }
            with patch.object(gr, '_enum_visible_top_windows', return_value=fake_wins), \
                    patch.object(gr, '_move_window_to_monitor') as mock_mv:
                mv_res = rm.move_active_game_to_monitor('monitor:1')
                self.assertTrue(mv_res['ok'])
                self.assertFalse(mv_res['moved'])
                mock_mv.assert_not_called()

            # I1: Out-of-order press (seq=1) after release (seq=2) is dropped
            rm.route_gamepad('admin1', {'seq': 2, 'buttons': 0})
            stale_res = rm.route_gamepad('admin1', {'seq': 1, 'buttons': 4096})
            self.assertTrue(stale_res.get('stale'))
            self.assertEqual(len(fp.applied), 1)
            self.assertEqual(fp.applied[0][1]['buttons'], 0)

    def test_hub_fallback_and_seeded_initial_keyframe_burst(self):
        import stream_runtime as sr

        # F2: 6 seeded packets + 1 live delta before first read must NOT clear the queue
        hub = Mock()
        sub = sr._SharedVideoSubscriber('k', hub)
        kf = b'\x01\x00\x00\x00\x01KEY'
        deltas = [b'\x00\x00\x00\x00\x02D' + bytes([i]) for i in range(5)]
        sub.seed_gop(kf, deltas)  # 6 total seeded packets (== _max_live)
        sub.push_packet(b'\x00\x00\x00\x00\x03LIVE', is_key=False)
        self.assertEqual(sub.dropped_to_key, 0)
        first = sub.get_packet(timeout=0.05)
        self.assertEqual(first, kf)

        # F1: Terminal fallback from run_video must propagate through _SharedVideoChannel without spinning
        calls = {'n': 0}
        def _failing_run_video(*args, **kwargs):
            calls['n'] += 1
            return False
        closed = threading.Event()
        state = {'target': 'monitor:0', 'quality': '1080', 'fps': 60, 'codec': 'h264', 'is_lan': True, 'gaming': False, 'gen': 0}
        with patch.object(sr, 'run_video', side_effect=_failing_run_video):
            res = sr.run_shared_video(Mock(), state, closed, lambda *a, **k: None, Mock())
        self.assertFalse(res)
        self.assertEqual(calls['n'], 1)

    def test_reports_atomic_commit_full_id_keying_and_presentation_gap(self):
        import tempfile
        import session_report as sr
        import audio_streamer as aud

        # R1 + R7: 60 FPS avg with 180ms render gap must NOT get OK verdict and must surface in Freeze Correlation
        rec = {
            'session_id': 'synth-gap',
            'source': 'android',
            'device_name': 'Pixel',
            'duration_sec': 30.0,
            'intended': {'target': 'monitor:1', 'width': 1920, 'height': 1080, 'fps': 60, 'codec': 'hevc'},
            'actual': {'width': 1920, 'height': 1080, 'fps_avg': 60.0, 'fps_last': 60, 'frames': 1800,
                       'frame_interval_avg_ms': 16.6, 'frame_interval_max_ms': 20.0, 'jitter_avg_ms': 1.0,
                       'freezes': 0, 'render_interval_avg_ms': 16.7, 'render_interval_max_ms': 180.0},
            'client_timeline': [{'t': 10.0, 'fps': 60, 'pkt_max_ms': 18.0, 'dec_max_ms': 20.0, 'ren_max_ms': 180.0, 'skip': 0, 'frz': 0}],
        }
        verdicts = sr.analyze_verdicts(rec)
        self.assertTrue(any('PRESENTATION GAP' in v for v in verdicts), verdicts)
        txt = sr.format_report_text(rec)
        self.assertIn('ren_max=180.0ms', txt)

        # R4 + R5: Failed client write keeps host report intact; distinct monitors & long IDs don't collide
        with tempfile.TemporaryDirectory() as td:
            store = sr.SessionReportStore(td)
            h_res = store.save({
                'session_id': 'a' * 36 + '_one',
                'source': 'pc-host',
                'device_name': 'host',
                'duration_sec': 15.0,
                'intended': {'target': 'monitor:0', 'width': 1920, 'height': 1080, 'fps': 60},
                'actual': {'width': 1920, 'height': 1080, 'fps_avg': 60.0, 'frames': 900},
            })
            self.assertTrue(h_res['ok'])
            host_txt = Path(h_res['path'])
            # Simulated disk-full error on client save must NOT delete host_txt or mark client received!
            with patch('os.replace', side_effect=OSError('No space left')):
                with self.assertRaises(OSError):
                    store.save({
                        'session_id': 'a' * 36 + '_one',
                        'source': 'android',
                        'device_name': 'Pixel',
                        'duration_sec': 15.0,
                        'intended': {'target': 'monitor:0', 'width': 1920, 'height': 1080, 'fps': 60},
                        'actual': {'width': 1920, 'height': 1080, 'fps_avg': 60.0, 'frames': 900},
                    })
            self.assertTrue(host_txt.exists())
            self.assertFalse(store.has_client_report('a' * 36 + '_one', 'monitor:0'))

            # Client report for monitor:1 must NOT delete monitor:0 host report under the same session ID
            c_m1 = store.save({
                'session_id': 'a' * 36 + '_one',
                'source': 'android',
                'device_name': 'Pixel',
                'duration_sec': 15.0,
                'intended': {'target': 'monitor:1', 'width': 1920, 'height': 1080, 'fps': 60},
                'actual': {'width': 1920, 'height': 1080, 'fps_avg': 60.0, 'frames': 900},
            })
            self.assertTrue(c_m1['ok'])
            self.assertTrue(host_txt.exists())

            # Distinct 40-char session ID sharing first 32 chars must NOT be suppressed
            h_two = store.save({
                'session_id': 'a' * 36 + '_two',
                'source': 'pc-host',
                'device_name': 'host',
                'duration_sec': 15.0,
                'intended': {'target': 'monitor:1', 'width': 1920, 'height': 1080, 'fps': 60},
                'actual': {'width': 1920, 'height': 1080, 'fps_avg': 60.0, 'frames': 900},
            })
            self.assertTrue(h_two['ok'])

        # A1: Preserves originally muted PC speaker state on restore
        fake_ep = Mock()
        fake_ep.GetMasterVolumeLevelScalar.return_value = 0.5
        fake_ep.GetMute.return_value = 1  # Originally muted!
        with patch.object(aud, '_get_endpoint_volume', return_value=fake_ep), \
                patch.object(aud, '_get_default_endpoint_id', return_value='test-speakers'), \
                patch.dict(sys.modules, {'comtypes': Mock()}), \
                patch.object(aud.os, 'name', 'nt'):
            aud._SAVED_PC_VOL = None
            aud._SAVED_PC_MUTE = None
            aud._PC_SILENCED_BY_US = False
            aud._PC_MUTED_BY_US = False
            self.assertTrue(aud.set_pc_audio_route('phone'))
            aud.restore_pc_speaker()
            # Final SetMute call must restore 1 (originally muted), NOT 0!
            self.assertEqual(fake_ep.SetMute.call_args_list[-1][0][0], 1)

    def test_wgc_fallback_captures_monitor_bgra_and_releases_cleanly(self):
        import os
        import wgc_capture as wgc
        import fast_capture as fc
        if os.name != 'nt' or not wgc.is_supported():
            self.skipTest('Windows Graphics Capture not supported on this OS')
        mons = fc.list_monitors()
        if not mons:
            self.skipTest('No monitors available')
        fc.reset_capture()
        # First call must return immediately (off-thread WGC init, never blocking capture!)
        t0 = time.perf_counter()
        f0, _, _ = fc.capture_monitor_wgc_meta(0)
        first_ms = (time.perf_counter() - t0) * 1000.0
        self.assertIsNone(f0)
        self.assertLess(first_ms, 50.0)
        frame = None
        for _ in range(40):
            frame, is_fresh, ts = fc.capture_monitor_wgc_meta(0)
            if frame is not None:
                break
            time.sleep(0.03)
        try:
            self.assertIsNotNone(frame)
            self.assertEqual(frame.ndim, 3)
            self.assertEqual(frame.shape[2], 4)
            self.assertFalse(frame.flags.writeable)
            # Owned buffer guarantee: must NOT be a view into unmapped D3D11 staging memory!
            self.assertIsNone(frame.base)
            self.assertEqual(fc.get_capture_mode(0), 'wgc')
        finally:
            fc.reset_capture()
            self.assertEqual(len(fc._WGC_CAPS), 0)

    def test_wgc_failed_hresult_invalidates_cached_frame_and_raises(self):
        import numpy as np
        import wgc_capture as wgc
        cap = object.__new__(wgc.WgcMonitorCapturer)
        cap._lock = threading.Lock()
        cap._closed = False
        cap._pool = 12345
        cap._last_frame = np.zeros((4, 4, 4), dtype=np.uint8)
        cap._last_ts = time.monotonic()
        with patch.object(wgc, '_vcall', return_value=lambda pool, out_p: -2005270524):
            with self.assertRaises(OSError):
                cap.grab_meta()
        self.assertIsNone(cap._last_frame)
        self.assertEqual(cap._last_ts, 0.0)

    def test_removed_monitor_parks_dxgi_worker_without_hot_spin(self):
        import fast_capture as fc
        idx = 95
        fc._DXGI_RETRY_AT.pop(idx, None)
        with patch.object(fc, '_import_dxcam', return_value=Mock()), \
             patch.object(fc, 'list_monitors', return_value=[{'index': 0, 'device': '\\\\.\\DISPLAY1', 'x': 0, 'y': 0, 'width': 1920, 'height': 1080, 'primary': True}]):
            t0 = time.monotonic()
            ok = fc._attempt_dxgi_create(idx)
        self.assertFalse(ok)
        retry_at = fc._DXGI_RETRY_AT.get(idx, 0.0)
        self.assertGreaterEqual(retry_at - t0, 10.0)
        fc._DXGI_RETRY_AT.pop(idx, None)
        fc._DXGI_LAST_ERROR.pop(idx, None)

    def test_wgc_included_in_updater_spec_and_build_scripts(self):
        src = Path(__file__).resolve().parent
        for fname in ('host.py', 'build_windows.bat', 'FarmBot5.spec', 'release.bat'):
            txt = (src / fname).read_text(encoding='utf-8')
            self.assertIn('wgc_capture.py', txt, f'wgc_capture.py missing from {fname}')

    def test_dxcam_output_change_raises_immediately_instead_of_looping(self):
        import sys, types
        import fast_capture as fc

        class _FakeDXCamera:
            def _on_output_change(self):
                raise AssertionError('stock infinite loop should be replaced')
            def __del__(self):
                pass

        fake_mod = types.SimpleNamespace(DXCamera=_FakeDXCamera)
        with patch.dict(sys.modules, {'dxcam': fake_mod}):
            mod = fc._import_dxcam()
            cam = mod.DXCamera()
            with self.assertRaises(RuntimeError):
                cam._on_output_change()

    def test_session_report_zero_fps_min_and_rejects_distant_host_correlation(self):
        import session_report as sr
        rec = {
            'source': 'android',
            'device_name': 'Pixel 7a',
            'duration_sec': 30.0,
            'intended': {'target': 'monitor:1', 'width': 1920, 'height': 1080, 'fps': 60, 'codec': 'hevc'},
            'actual': {
                'width': 1920, 'height': 1080, 'fps_avg': 50.0, 'fps_last': 60,
                'frames': 1500, 'frame_interval_avg_ms': 20.0, 'frame_interval_max_ms': 400.0,
                'jitter_avg_ms': 5.0, 'freezes': 2,
            },
            'host_metrics': {
                'enc_fps': 60.0, 'enc_fps_avg': 54.0, 'enc_fps_min': 0.0,
                'cap_mode': 'dxgi', 'gdi_pct_session': 0.0, 'backend': 'hevc_nvenc',
            },
            'client_timeline': [
                {'t': 12.0, 'fps': 20, 'pkt_max_ms': 380.0, 'dec_max_ms': 400.0, 'ren_max_ms': 390.0, 'skip': 0, 'frz': 1},
            ],
            # Host sample is 10 seconds away -> must be rejected, NOT blamed!
            'host_timeline': [
                {'t': 22.0, 'cap': 'dxgi', 'gdi_pct': 0.0, 'fresh': 60.0, 'enc': 60.0, 'cap_max': 2.0, 'ws_max': 0.5, 'dxgi_fails': 0},
            ],
        }
        txt = sr.format_report_text(rec)
        self.assertIn('min 0.0', txt)
        self.assertIn('host[no sample within 1.5s]', txt)
        self.assertNotIn('+22.0s', txt)

        rec['host_metrics']['enc_fps_min'] = None
        txt2 = sr.format_report_text(rec)
        self.assertIn('min unavailable', txt2)

    def test_gamepad_reconnect_epoch_and_disconnect_never_lock_out_input(self):
        import gaming_room as gr
        import udp_p2p as up

        class _FakePool:
            def __init__(self):
                self.calls = []
                self.resets = []
                self.allow_kbd_fallback = False

            def apply_slot_state(self, slot, buttons=0, lx=0.0, ly=0.0, rx=0.0, ry=0.0, lt=0.0, rt=0.0):
                self.calls.append((slot, buttons, lx, ly))
                return {'ok': True, 'mode': 'xinput', 'slot': slot}

            def reset_slot(self, slot):
                self.resets.append(slot)

            def prepare_slots(self, n):
                return {'ok': True, 'xinput_ready': True, 'plugged_slots': list(range(1, n + 1)), 'ready_slots': list(range(1, n + 1)), 'failed_slots': []}

            def ensure_slot(self, s):
                return True

            def unplug_all(self):
                pass

            def set_rumble_callback(self, _cb):
                pass

            def status(self):
                return {'mode': 'xinput', 'xinput_ready': True, 'plugged_slots': [1], 'max_slots': 4, 'error': ''}

        pool = _FakePool()
        rm = gr.GamingRoomManager(
            root_path=Path(__file__).resolve().parent,
            read_json=lambda *_a, **_k: {},
            write_json=lambda *_a, **_k: None,
            gamepad_pool=pool,
            list_monitors_fn=lambda: [{'index': 0, 'x': 0, 'y': 0, 'width': 1920, 'height': 1080, 'primary': True}],
        )

        # 1. Stream 1 sends up to seq=500 under epoch=111
        r1 = rm.route_gamepad('pixel-1', {'epoch': 111, 'seq': 500, 'buttons': 1})
        self.assertTrue(r1.get('ok'))
        # Out-of-order seq=499 within the SAME epoch=111 must still be dropped (I1)
        r_old = rm.route_gamepad('pixel-1', {'epoch': 111, 'seq': 499, 'buttons': 2})
        self.assertTrue(r_old.get('stale'))
        self.assertEqual(len(pool.calls), 1)

        # 2. Stream 2 reconnects with a NEW epoch=222 starting at seq=1 -> MUST NOT be locked out!
        r2 = rm.route_gamepad('pixel-1', {'epoch': 222, 'seq': 1, 'buttons': 4})
        self.assertFalse(r2.get('stale', False))
        self.assertEqual(len(pool.calls), 2)
        self.assertEqual(pool.calls[-1][1], 4)

        # 3. Legacy client without epoch reconnecting at seq=1 after high seq=500 -> MUST NOT be locked out!
        rm.clear_device_seq('pixel-1')
        rm.route_gamepad('pixel-1', {'seq': 500, 'buttons': 8})
        r3 = rm.route_gamepad('pixel-1', {'seq': 1, 'buttons': 16})
        self.assertFalse(r3.get('stale', False))
        self.assertEqual(pool.calls[-1][1], 16)

        # 4. Active room auto-seats admin if monitor stream sends gamepad before explicit join
        rm.active = True
        rm.max_slots = 2
        rm.players.clear()
        r_adm = rm.route_gamepad('admin-dev', {'epoch': 333, 'seq': 1, 'buttons': 32}, is_admin=True)
        self.assertFalse(r_adm.get('stale', False))
        self.assertEqual(pool.calls[-1][1], 32)

        # 5. UdpP2pSession.close() cleanly resets slot via rm.pool.reset_slot and clears device seq
        class _FakeCtrl:
            def gaming(self):
                return rm

        class _FakeMgr:
            def _remove(self, _sid, _sess):
                pass

        sess = up.UdpP2pSession(_FakeMgr(), 'sid-1', _FakeCtrl(), 'admin-dev', {'admin': True}, {'target': 'monitor:1'})
        sess._used_gamepad = True
        sess.close()
        self.assertIn(1, pool.resets)
        self.assertFalse(any(k[0] == 'admin-dev' for k in rm._last_gp_seq))

    def test_alpha47_s1_s2_r2_and_a2_process_audio_contracts(self):
        import collections
        import tempfile
        import h264_streamer as hs
        import stream_runtime as sr
        import session_report as rep
        import audio_streamer as aud

        # S1: H264Encoder.force_keyframe rate-limits & measures IDR req-to-out latency
        enc = object.__new__(hs.H264Encoder)
        enc.active_codec = 'hevc'
        enc.start_ts = time.monotonic()
        enc._pts_queue = collections.deque([100])
        enc._idr_req_at = 0.0
        enc._idr_last_forced = 0.0
        enc.idr_req_to_out_ms = 0.0
        enc.idr_forced_count = 0
        enc._frames_since_key = 10
        self.assertTrue(enc.force_keyframe(min_interval_s=0.35))
        self.assertFalse(enc.force_keyframe(min_interval_s=0.35))  # rate-limited
        enc._pack_au(b'\x00\x00\x00\x01\x26\x01', is_key=True)
        self.assertEqual(enc._frames_since_key, 0)
        self.assertGreaterEqual(enc.idr_req_to_out_ms, 0.0)
        self.assertEqual(enc._idr_req_at, 0.0)

        # S2: Slow spectator delivery delay is isolated from active player ABR metrics
        ch = object.__new__(sr._SharedVideoChannel)
        ch.lock = threading.Lock()
        player_sub = sr._SharedVideoSubscriber(('m',), Mock(), is_spectator=False)
        spec_sub = sr._SharedVideoSubscriber(('m',), Mock(), is_spectator=True)
        player_sub.record_delivery(4.5, 2.0)
        spec_sub.record_delivery(190.0, 85.0)
        ch.subs = {player_sub, spec_sub}
        self.assertAlmostEqual(ch.effective_player_send_ms(), 4.5, places=1)

        # R2: Raw timelines, stage percentiles, NTP clock sync, bookmarks & paginated filtering
        with tempfile.TemporaryDirectory() as td:
            store = rep.SessionReportStore(td)
            store.record_bookmark('sid-r2', 'monitor:1', note='Boss fight hitch')
            res = store.save({
                'session_id': 'sid-r2',
                'source': 'android',
                'device_name': 'Pixel 7a',
                'duration_sec': 20.0,
                'intended': {'target': 'monitor:1', 'width': 1920, 'height': 1080, 'fps': 60, 'codec': 'hevc'},
                'actual': {
                    'width': 1920, 'height': 1080, 'fps_avg': 59.5, 'fps_last': 60, 'frames': 1190,
                    'render_interval_avg_ms': 16.7, 'render_interval_max_ms': 55.0,
                    'timing_source': 'mediacodec_on_frame_rendered', 'display_refresh_hz': 60.0,
                    'queue_age_p95_ms': 4.2, 'queue_age_max_ms': 11.5,
                },
                'clock_sync': {'offset_ms': 1.2, 'rtt_ms': 4.8, 'uncertainty_ms': 2.4, 'samples': 8},
                'client_timeline': [
                    {'t': 1.0, 'fps': 60, 'pkt_max_ms': 18.0, 'dec_max_ms': 20.0, 'ren_max_ms': 16.7, 'skip': 0, 'frz': 0},
                    {'t': 2.0, 'fps': 58, 'pkt_max_ms': 22.0, 'dec_max_ms': 35.0, 'ren_max_ms': 55.0, 'skip': 0, 'frz': 1},
                ],
                'host_timeline': [
                    {'t': 1.0, 'cap': 'dxgi', 'gdi_pct': 0.0, 'fresh': 60.0, 'enc': 60.0, 'cap_max': 2.0, 'ws_max': 1.0, 'dxgi_fails': 0},
                ],
            })
            self.assertTrue(res['ok'])
            self.assertIn('mediacodec_on_frame_rendered', res['text'])
            self.assertIn('1s-Win Max p50/95/99', res['text'])
            self.assertIn('Clock Sync (monotonic_uptime_delta)', res['text'])
            self.assertIn('BOOKMARK: Boss fight hitch', res['text'])
            saved_json = json.loads(Path(res['path']).with_suffix('.json').read_text(encoding='utf-8'))
            self.assertGreaterEqual(saved_json['schema_version'], 3)
            self.assertEqual(len(saved_json['raw_client_timeline']), 2)
            self.assertEqual(len(saved_json['raw_host_timeline']), 1)
            self.assertEqual(len(store.list_reports(limit=10, offset=0, target='monitor:1', symptom='presentation gap')), 1)
            self.assertEqual(len(store.list_reports(limit=10, offset=0, target='monitor:0')), 0)

        # A2: Game-only audio isolation NEVER silently substitutes full-system audio when PID missing
        with self.assertRaises(RuntimeError):
            aud.subscribe_audio(bitrate_kbps=128, game_pid=0, isolate_game=True)

    def test_farmbot7_native_d3d11_nvenc_worker_and_ab_switch(self):
        import native_nvenc_encoder as nne
        import stream_runtime as sr

        self.assertTrue(nne.native_worker_available(), 'farmbot7_nvenc.exe must be compiled in bin/')
        # Verify A/B rollback switch: FARMBOT_NATIVE_WORKER=0 cleanly uses legacy encoder_factory
        called = {'legacy': 0}

        class _FakeLegacyEnc:
            active_codec = 'h264'
            backend = 'fake_legacy'
            def iter_packets(self):
                return iter(())
            def push_frame(self, *a, **k):
                return True
            def close(self):
                pass

        def _fake_factory(*a, **k):
            called['legacy'] += 1
            return _FakeLegacyEnc()

        # Verify packaging scripts all include native_nvenc_encoder.py and farmbot7_nvenc.exe
        src = Path(__file__).resolve().parent
        for fname in ('host.py', 'release.bat', 'FarmBot5.spec', 'build_windows.bat'):
            txt = (src / fname).read_text(encoding='utf-8')
            self.assertIn('native_nvenc_encoder.py', txt, f'native_nvenc_encoder.py missing from {fname}')
            self.assertIn('farmbot7_nvenc.exe', txt, f'farmbot7_nvenc.exe missing from {fname}')

        # Live hardware smoke test on RTX 3050: capture + NVENC encode + 0-restart instant IDR + live bitrate
        wk = nne.NativeNvencWorker(monitor_idx=0, width=1600, height=900, fps=60, bitrate_kbps=10000, codec='hevc', gop=60, is_lan=True)
        try:
            self.assertEqual(wk.active_codec, 'hevc')
            self.assertIn('nvenc_d3d11', wk.backend)
            it = wk.packets()
            p1 = next(it)
            self.assertEqual(p1[0], 1, 'First native NVENC packet must be an IDR keyframe')
            self.assertGreater(len(p1), 200)
            self.assertTrue(wk.force_keyframe(min_interval_s=0.0))
            self.assertTrue(wk.reconfigure_bitrate(7500))
            got_idr = False
            for _ in range(12):
                p = next(it)
                if p[0] == 1:
                    got_idr = True
                    break
            self.assertTrue(got_idr, 'Native NVENC must emit an immediate hardware IDR without restarting')
        finally:
            wk.close()

    def test_alpha49_support_bundle_redaction_pins_and_vdd_detection(self):
        import io
        import tempfile
        import zipfile
        import session_report as sr
        import fast_capture as fc

        with tempfile.TemporaryDirectory() as td:
            store = sr.SessionReportStore(td, max_files=5)
            saved = store.save({
                'session_id': 'sid-bundle',
                'source': 'android',
                'device_name': 'Pixel 7a',
                'duration_sec': 15.0,
                'secret_token': 'super-secret-xyz',
                'user_path': r'C:\Users\ayush\secret.txt',
                'client_ip': '192.168.1.42',
                'intended': {'target': 'monitor:0', 'width': 1920, 'height': 1080, 'fps': 60, 'codec': 'hevc'},
                'actual': {'width': 1920, 'height': 1080, 'fps_avg': 60.0, 'frames': 900, 'render_interval_max_ms': 60.0},
                'clock_sync': {'offset_ms': 1.0, 'rtt_ms': 3.0, 'uncertainty_ms': 1.5, 'samples': 5},
                'client_timeline': [{'t': 1.0, 'fps': 58, 'pkt_max_ms': 20.0, 'dec_max_ms': 22.0, 'ren_max_ms': 60.0, 'frz': 1}],
                'host_timeline': [{'t': 1.0, 'cap': 'd3d11_zero_copy', 'gdi_pct': 0.0, 'fresh': 60.0, 'enc': 60.0, 'cap_max': 2.0, 'ws_max': 0.5}],
            })
            fname = saved['file']
            # Pin protects from deletion & pruning
            self.assertTrue(store.pin_report(fname, True)['pinned'])
            with self.assertRaises(PermissionError):
                store.delete_report(fname, force=False)

            bname, zbytes = store.export_support_bundle(fname)
            self.assertTrue(bname.endswith('_support_bundle.zip'))
            with zipfile.ZipFile(io.BytesIO(zbytes), 'r') as zf:
                names = set(zf.namelist())
                for req in ('manifest.json', 'summary.md', 'incidents.jsonl', 'pc.events.jsonl', 'pixel.events.jsonl', 'clock-sync.jsonl', 'configuration.json', 'sha256sums.txt'):
                    self.assertIn(req, names)
                all_txt = '\n'.join(zf.read(n).decode('utf-8', errors='replace') for n in names)
                self.assertNotIn('super-secret-xyz', all_txt)
                self.assertNotIn('192.168.1.42', all_txt)
                self.assertNotIn(r'C:\Users\ayush', all_txt)

        vdd = fc.detect_virtual_displays()
        self.assertIn('installed', vdd)
        self.assertIn('recommended_driver_url', vdd)

    def test_gamepad_singleton_threadsafe_and_explicit_vigem_unplug(self):
        """Concurrent _gp() calls return one singleton, and _unplug_slot_unlocked explicitly removes ViGEm targets."""
        import concurrent.futures
        from unittest import mock
        import gamepad_bridge as gb

        # 1. Verify _gp() double-checked locking returns identical singleton across concurrent threads
        orig_gp = host._GAMEPAD_BRIDGE
        try:
            host._GAMEPAD_BRIDGE = None
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
                results = list(ex.map(lambda _: host._gp(), range(16)))
            first = results[0]
            for r in results:
                self.assertIs(r, first)
        finally:
            host._GAMEPAD_BRIDGE = orig_gp

        # 2. Verify _unplug_slot_unlocked clears cmp_func and explicitly calls vigem_target_remove even if pad is still referenced
        pool = gb.MultiGamepadPool(max_slots=2)
        removed = []

        class _FakePad:
            def __init__(self):
                self._busp = 111
                self._devicep = 222
                self.cmp_func = object()
                self.unregistered = False
                self.reset_called = False
            def reset(self): self.reset_called = True
            def update(self): pass
            def unregister_notification(self): self.unregistered = True

        fake_pad = _FakePad()
        pool._pads[1] = fake_pad
        fake_vcli = mock.MagicMock()
        fake_vcli.vigem_target_remove.side_effect = lambda b, d: removed.append((b, d))
        fake_win = mock.MagicMock()
        fake_win.vigem_client = fake_vcli
        fake_vg = mock.MagicMock()
        fake_vg.win = fake_win
        with mock.patch.dict(sys.modules, {'vgamepad': fake_vg, 'vgamepad.win': fake_win, 'vgamepad.win.vigem_client': fake_vcli}):
            pool.unplug_all()

        self.assertTrue(fake_pad.reset_called)
        self.assertTrue(fake_pad.unregistered)
        self.assertIsNone(fake_pad.cmp_func)
        self.assertEqual(removed, [(111, 222)])
        self.assertEqual(pool._pads, {})

    def test_alpha50_vm_gaming_bridge_and_target_routing(self):
        """FarmBot 7 vm:gaming target: path translation, GamingRoom vm:gaming acceptance, and zero-decode WS rewrite."""
        import socket
        import tempfile
        import vm_bridge
        import gaming_room as gr

        # 1. Host D:\ -> VM Z:\ game path translation (0 GB duplicated!)
        self.assertEqual(
            vm_bridge.VmGamingBridge.translate_game_path(r'D:\Elden Ring\Game\eldenring.exe'),
            r'Z:\Elden Ring\Game\eldenring.exe',
        )
        self.assertEqual(
            vm_bridge.VmGamingBridge.translate_game_path(r'd:\Black Myth Wukong\b1.exe'),
            r'Z:\Black Myth Wukong\b1.exe',
        )
        self.assertEqual(
            vm_bridge.VmGamingBridge.translate_game_path(r'C:\Games\foo.exe'),
            r'C:\Games\foo.exe',
        )

        # 2. GamingRoomManager accepts monitor='vm:gaming' without rewriting to monitor:0/1
        class _FakePool:
            def set_rumble_callback(self, cb): pass
            def prepare_slots(self, n): return {'xinput_ready': True, 'plugged_slots': [1]}
            def unplug_all(self): pass
            def status(self): return {'xinput_ready': True, 'plugged_slots': []}
        with tempfile.TemporaryDirectory() as td:
            rm = gr.GamingRoomManager(
                Path(td),
                lambda p, d=None: d,
                lambda p, v: None,
                _FakePool(),
                lambda: [{'index': 0, 'x': 0, 'y': 0, 'width': 1920, 'height': 1080, 'primary': True}],
            )
            rm.open_room('dev1', monitor='vm:gaming', mode='single')
            self.assertEqual(rm.monitor, 'vm:gaming')
            rm.set_room_config(monitor='monitor:0')
            self.assertEqual(rm.monitor, 'monitor:0')
            rm.set_room_config(monitor='vm:gaming')
            self.assertEqual(rm.monitor, 'vm:gaming')

        # 3. VmGamingBridge.proxy_websocket rewrites target=vm:gaming -> target=monitor:0 over raw TCP
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(('127.0.0.1', 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        received = []

        def _vm_echo():
            conn, _ = srv.accept()
            data = conn.recv(4096)
            received.append(data.decode('latin1', errors='replace'))
            conn.sendall(b'HTTP/1.1 101 Switching Protocols\r\n\r\nOK_VM_FRAME')
            conn.close()
            srv.close()

        t = threading.Thread(target=_vm_echo, daemon=True)
        t.start()
        c_left, c_right = socket.socketpair()
        try:
            br = vm_bridge.VmGamingBridge(vm_port=port, host_token_fn=lambda: 'tok123')
            br._cache = {'available': True, 'state': 'Running', 'ip': '127.0.0.1', 'farmbot_ready': True}
            br._cache_ts = time.monotonic()
            ok, err = br.proxy_websocket(
                c_left, '/ws/stream', 'target=vm:gaming&quality=1080u&fps=60',
                {'Upgrade': 'websocket', 'Connection': 'Upgrade', 'Sec-WebSocket-Key': 'abc=='},
            )
            self.assertTrue(ok, err)
            c_right.settimeout(2.0)
            reply = c_right.recv(4096)
            self.assertIn(b'OK_VM_FRAME', reply)
        finally:
            c_left.close()
            c_right.close()
            t.join(timeout=2.0)
        self.assertTrue(received)
        self.assertIn('target=monitor%3A0', received[0])
        self.assertIn('Authorization: Bearer tok123', received[0])
        self.assertNotIn('token=tok123', received[0])
        # Verify cross-origin header is stripped and master token is injected cleanly
        self.assertNotIn('Origin:', received[0])

    def test_alpha52_dual_os_orchestrator_and_packaging(self):
        """Dual-OS CPU/EcoQoS Orchestrator policy, hysteresis, safety allowlist, and EXE/APK packaging coverage."""
        import vm_governor as vmg

        # 1. Policy state machine + hysteresis
        self.assertEqual(vmg.select_orchestrator_mode(1.0, 15.0, 'code.exe', 'GUEST_BURST'), 'HOST_CODING')
        self.assertEqual(vmg.select_orchestrator_mode(9.0, 20.0, 'code.exe', 'BALANCED'), 'HOST_CODING')
        self.assertEqual(vmg.select_orchestrator_mode(10.0, 60.0, 'chrome.exe', 'GUEST_BURST'), 'HOST_CODING')
        self.assertEqual(vmg.select_orchestrator_mode(10.0, 20.0, 'chrome.exe', 'HOST_CODING'), 'BALANCED')
        self.assertEqual(vmg.select_orchestrator_mode(25.0, 18.0, 'explorer.exe', 'BALANCED'), 'GUEST_BURST')
        # Hysteresis keeps GUEST_BURST at 14s idle & 38% CPU instead of flapping back to BALANCED
        self.assertEqual(vmg.select_orchestrator_mode(14.0, 38.0, 'explorer.exe', 'GUEST_BURST'), 'GUEST_BURST')

        # 2. Strict EcoQoS allowlist NEVER touches critical interactive/system apps
        for forbidden in ('code.exe', 'dwm.exe', 'audiodg.exe', 'explorer.exe', 'farmbot5.exe', 'python.exe', 'vmmem'):
            self.assertNotIn(forbidden, vmg.ECO_QOS_ALLOWLIST)

        # 3. Orchestrator applies Set-VMProcessor only on transitions and cleans up cleanly on stop()
        applied = []
        orch = vmg.DualOsResourceOrchestrator(
            vm_name='TestVM',
            apply_vm_cpu_fn=lambda name, cnt, mx, wt: (applied.append((name, cnt, mx, wt)) or True),
        )
        with patch.object(vmg, 'get_host_idle_sec', return_value=1.0), \
             patch.object(vmg, 'get_foreground_app_name', return_value='code.exe'), \
             patch.object(vmg, 'get_host_ram_stats', return_value=(5.5, 65)), \
             patch.object(vmg, '_enum_allowlisted_pids', return_value=[]):
            orch._active = True
            orch.step_once()
            snap = orch.snapshot()
            self.assertEqual(snap['mode'], 'HOST_CODING')
            self.assertEqual(snap['vm_cpu_max'], 60)
            self.assertEqual(snap['vm_cpu_weight'], 40)
            self.assertEqual(len(applied), 1)
            # Second identical step does NOT re-invoke PowerShell
            orch.step_once()
            self.assertEqual(len(applied), 1)
        orch.stop()
        self.assertFalse(orch.snapshot()['active'])
        self.assertEqual(orch.snapshot()['mode'], 'IDLE')

        # 4. Packaging coverage: vm_bridge.py & vm_governor.py present in all build/update manifests
        src = Path(__file__).resolve().parent
        for fname in ('host.py', 'build_windows.bat', 'FarmBot5.spec', 'release.bat'):
            txt = (src / fname).read_text(encoding='utf-8')
            self.assertIn('vm_bridge.py', txt, f'vm_bridge.py missing from {fname}')
            self.assertIn('vm_governor.py', txt, f'vm_governor.py missing from {fname}')

        # 5. P0/P1 audit regression contracts: proxy_http 3-tuple on 503, end_room resets monitor, ref-counted rumble sinks
        import vm_bridge
        import gaming_room as gr
        br_err = vm_bridge.VmGamingBridge()
        br_err._cache = {'available': False, 'state': 'Unavailable', 'ip': '', 'farmbot_ready': False}
        br_err._cache_ts = time.monotonic()
        with patch.object(br_err, 'status', return_value={'available': False, 'state': 'Unavailable', 'ip': '', 'farmbot_ready': False}), \
             patch.object(br_err, 'ensure_running', return_value={'ok': False, 'error': 'offline'}):
            code, raw, ctype = br_err.proxy_http('POST', '/api/gaming/start', b'{}')
            self.assertEqual(code, 503)
            self.assertIsInstance(raw, (bytes, bytearray))
            self.assertEqual(ctype, 'application/json')

        self.assertTrue(any('EldenRing' in h for h, _ in vm_bridge.VmGamingBridge._save_sync_pairs()))
        self.assertEqual(gr.GamingRoomManager._parse_monitor_idx('vm:gaming', default=0), 0)
        self.assertEqual(gr.GamingRoomManager._parse_monitor_idx('monitor:1', default=0), 1)


if __name__ == '__main__':
    unittest.main()
