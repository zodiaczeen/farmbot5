import json
import time
import unittest
from unittest.mock import Mock, patch

import cloudflare_tunnel as tunnel


class PhoneRecoveryTests(unittest.TestCase):
    def test_no_announcement_until_public_health_matches_pc(self):
        publish = Mock(return_value=True)
        m = tunnel.CloudflareTunnelManager(on_url=publish)
        m._mode = 'quick'
        m._url = 'https://example.trycloudflare.com'
        m._quick_pending = True
        m._started_at = time.time() - 110
        m._exe = 'test'
        m._proc = Mock()
        m._proc.poll.return_value = None
        with patch.object(m, '_matches_local_host', side_effect=[False, True]), patch.object(m, '_spawn_unlocked') as spawn:
            for ready in (False, True):
                m._last_publish_attempt_at = 0
                m._check_watchdog_once()
                for _ in range(100):
                    if not m._publish_inflight:
                        break
                    time.sleep(.01)
                self.assertEqual(bool(m.status()['url']), ready)
                self.assertEqual(publish.called, ready)
            spawn.assert_not_called()
        m._proc = None

    def test_different_pc_rejected(self):
        mgr = tunnel.CloudflareTunnelManager()
        responses = []
        for host in ('local', 'different'):
            from io import BytesIO
            responses.append(BytesIO(json.dumps(dict(ok=True, service='farmbot', host_id=host)).encode()))
        with patch.object(tunnel.urllib.request,'urlopen',side_effect=responses):
            self.assertFalse(mgr._matches_local_host('https://example.trycloudflare.com'))
