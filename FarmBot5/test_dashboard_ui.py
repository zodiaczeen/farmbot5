"""Optional Playwright checks for the packaged dashboard. All endpoints are local fixtures."""
import os
from pathlib import Path
import unittest
from urllib.parse import urlsplit

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None


WEB = Path(__file__).resolve().parent / 'web'


@unittest.skipUnless(sync_playwright, 'Playwright is optional')
class DashboardBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.api = sync_playwright().start()
        binary = os.getenv('CHROMIUM')
        options = {'executable_path': binary} if binary else (
            {'channel': 'chrome'} if os.name == 'nt' else {})
        try:
            cls.browser = cls.api.chromium.launch(headless=True, **options)
        except Exception:
            cls.api.stop()
            raise

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.api.stop()

    def setUp(self):
        self.room = dict(active=True, monitor='vm:gaming', my_seat=1, room_id='first',
                         state='lobby', game_name='Sample game', game_path='sample.exe', players=[])
        self.starts = 0
        self.status_mode = 'normal'
        self.stalled = None
        self.start_mode = 'success'
        self.errors = []
        self.page = self.browser.new_page(viewport={'width': 360, 'height': 800},
                                          is_mobile=True, has_touch=True)
        self.addCleanup(self.page.close)
        self.page.set_default_timeout(5000)
        self.page.on('pageerror', lambda exc: self.errors.append(str(exc)))
        self.page.add_init_script("""
            window.opens = [];
            window.states = [];
            window.FarmBotNative = {
              openGamingConsole(...args) { window.opens.push(args); },
              dashboardState(status) { window.states.push(status); }
            };
        """)
        self.page.route('**/*', self.route)
        self.page.goto('http://farmbot.invalid/')
        self.page.locator('#v8HeroPlayBtn', has_text='Launch Game').wait_for()

    def route(self, route):
        path = urlsplit(route.request.url).path
        if path in ('/', '/style.css', '/app.js', '/stream_client.js'):
            return route.fulfill(path=str(WEB / (path[1:] or 'index.html')))
        if path == '/api/status':
            if self.status_mode == 'stall':
                self.stalled = route
                self.status_mode = 'normal'
                return
            if self.status_mode == 'unauthorized':
                return route.fulfill(status=401, json={'error': 'Pair with PC'})
            return route.fulfill(json={'access_role': 'control', 'accounts': [],
                                       'periods': ['Current reset period'], 'live': {
                                           'devices': 1, 'streams': [{
                                               'target': 'vm:gaming', 'enc_fps': 60,
                                               'receiver': {'ren_fps': 58, 'rtt_ms': 4.5}
                                           }]
                                       }})
        if path == '/api/session-reports':
            report = dict(file='session_demo.txt', summary='OK: demo', history_id='same',
                          fps=55.1, fps_tail=[55, 56], rtt_ms=12)
            return route.fulfill(json={'reports': [report, dict(report, file='retry.txt')]})
        if path == '/api/gaming/room':
            return route.fulfill(json=self.room)
        if path == '/api/gaming/start':
            self.starts += 1
            if self.start_mode == 'failure':
                return route.fulfill(json={'ok': False, 'error': 'Launch failed'})
            self.room['state'] = 'playing'
            reply = dict(self.room)
            if self.start_mode == 'changed':
                reply['room_id'] = 'different'
            return route.fulfill(json={'ok': True, 'room': reply})
        return route.fulfill(json={'ok': True})

    def test_launch_confirmation_and_double_taps(self):
        for count, mode in enumerate(('failure', 'changed', 'success'), 1):
            self.start_mode = mode
            self.room['state'] = 'lobby'
            self.page.evaluate("""() => {
                gamingRoomState.state = 'lobby';
                document.getElementById('v8HeroPlayBtn').click();
                ensureGameStartedAndEnter();
                launchGameAndEnter({});
            }""")
            self.page.locator('#v8HeroPlayBtn:enabled').wait_for()
            self.assertEqual(self.starts, count)
            self.assertEqual(self.page.evaluate('opens.length'), int(mode == 'success'))
        self.assertEqual(self.page.evaluate('opens[0][0]'), 'vm:gaming')
        self.assertFalse(self.errors)

    def test_live_values_reports_and_connection(self):
        p = self.page
        p.locator('#v8HealthFps', has_text='55.1 FPS').wait_for()
        self.assertIn('58 FPS decoded', p.inner_text('#heroTiming'))
        self.assertIn(1, p.evaluate('states'))
        self.assertFalse(p.is_visible('.v8-topbar'))
        p.click('#nav [data-page="more"]')
        p.click('#more [data-connection]')
        p.locator('#linkReading').wait_for()
        p.locator('#linkCheck:enabled').wait_for()
        p.evaluate("linkSamples.splice(0, linkSamples.length, 200, 210);renderLink()")
        self.assertEqual(p.inner_text('#linkState'), 'Variable link')
        p.click('#modalCancel')
        for width in (320, 360, 1280):
            p.set_viewport_size({'width': width, 'height': 800})
            self.assertTrue(p.evaluate('document.documentElement.scrollWidth <= innerWidth'))
        self.assertFalse(self.errors)

    def test_stream_settings_and_sidebar(self):
        p = self.page
        p.set_viewport_size({'width': 1280, 'height': 800})
        p.click('#railToggle')
        self.assertLess(p.locator('#v8Rail').bounding_box()['width'], 100)
        p.click('#v8Rail [data-page="settingsHub"]')
        p.wait_for_selector('#historyGraphs circle', state='attached')
        self.assertEqual(p.locator('#historyGraphs circle').count(), 2)
        p.click('[data-history=live]')
        p.evaluate("recordHistory('vm:gaming', {at:1, ren_fps:55, rtt_ms:2, jitter_ms:3})")
        self.assertEqual(p.locator('#historyGraphs circle').count(), 3)
        p.evaluate('liveHistory[0].received -= 6000; drawHistory()')
        self.assertEqual(p.locator('#historyGraphs strong').first.inner_text(), '—')
        for key, q in [('sharp','1080u'), ('balanced','1080'), ('fast','720')]:
            p.click('[data-profile=' + key + ']')
            self.assertEqual(p.input_value('#desktopQuality'), q)
            self.assertEqual(p.input_value('#desktopMode'), '60')
        p.reload()
        p.locator('#v8HeroPlayBtn', has_text='Launch Game').wait_for()
        self.assertLess(p.locator('#v8Rail').bounding_box()['width'], 100)
        self.assertEqual(p.input_value('#desktopQuality'), '720')
        p.set_viewport_size({'width': 320, 'height': 800})
        self.assertTrue(p.is_visible('#nav [data-page=more] span'))
        p.click('#nav [data-page=more]')
        p.click('#more [data-page=settingsHub]')
        self.assertTrue(p.evaluate('document.documentElement.scrollWidth <= innerWidth'))
        self.assertFalse(self.errors)

    def test_resource_view_does_not_launch_or_join(self):
        self.room['vm'] = dict(available=True,state='Off',memory=dict(
            available_gb=8, reserve_gb=2.6, can_boot=True, manager='advanced',
            required_gb=5.6, planned_mb=5120, remaining_gb=3))
        p = self.page
        p.click('#nav [data-page=more]')
        p.click('#more [data-page=resources]')
        p.wait_for_selector('#memoryBar:visible')
        self.assertEqual(p.inner_text('#resVm'), '5 GiB')
        self.assertIn('2.6 GiB', p.inner_text('#legendHost'))
        self.room['vm']['memory'].update(available_gb=3.1, can_boot=False, planned_mb=0)
        p.click('#resourceRefresh')
        p.wait_for_selector('#resourceHeadline[data-low=true]')
        self.assertFalse(p.is_visible('#memoryBar'))
        self.assertIn('5.6 GiB', p.inner_text('#resourceNote'))
        self.assertEqual(self.starts, 0)
        self.assertFalse(p.evaluate('gamingJoinedRoom'))
        self.assertFalse(self.errors)

    def test_recent_game_order_and_launch(self):
        p = self.page
        self.room['library'] = [
            dict(id='one', path='old.exe', name='Old', last_played=2, play_seconds=15),
            dict(id='two', path='new.exe', name='New', last_played=3, play_seconds=3720)]
        p.reload()
        p.locator('#recentTrack button').first.wait_for()
        self.assertIn('1h 2m played', p.locator('#recentTrack button').first.inner_text())
        self.assertEqual(p.locator('#recentTrack strong').first.inner_text(), 'New')
        p.locator('#recentTrack button').first.click()
        p.wait_for_function('opens.length === 1')
        self.assertEqual(self.starts, 1)
        self.assertFalse(self.errors)

    def test_frozen_status_recovers_without_pairing(self):
        self.status_mode = 'stall'
        self.page.reload(wait_until='domcontentloaded')
        self.page.locator('#pcWait').wait_for()
        self.page.locator('#app').wait_for(timeout=13000)
        self.assertIsNotNone(self.stalled)
        self.assertFalse(self.page.is_visible('#pair'))
        self.assertFalse(self.page.is_visible('#pcWait'))
        self.assertFalse(self.errors)

    def test_missing_credentials_show_pair_form(self):
        self.status_mode = 'unauthorized'
        self.page.reload(wait_until='domcontentloaded')
        self.page.locator('#pair').wait_for()
        self.assertFalse(self.page.is_visible('#pcWait'))
        self.assertFalse(self.page.is_visible('#app'))
        self.assertFalse(self.errors)
