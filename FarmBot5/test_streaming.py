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
