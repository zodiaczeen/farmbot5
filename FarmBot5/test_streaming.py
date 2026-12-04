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
            fake_pool.apply_slot_state.assert_called_with(2, buttons=4096, lx=0.5, ly=0.0, rx=0.0, ry=0.0, lt=0.0, rt=0.0)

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


if __name__ == '__main__':
    unittest.main()
