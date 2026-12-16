"""Regression tests for remote scrolling while Windows monitor order is tracked."""
import ctypes
import os
import threading
import unittest
from unittest import mock


@unittest.skipUnless(os.name == 'nt', 'Windows desktop input')
class MonitorScrollTests(unittest.TestCase):
    def check_scroll(self, smooth):
        import fast_capture as capture

        user32 = mock.Mock()
        rect = ctypes.wintypes.RECT(0, 0, 101, 201)
        user32.EnumDisplayMonitors.side_effect = lambda a, b, cb, c: cb(1, 0, ctypes.byref(rect), 0)
        errors = []

        def scroll():
            try:
                if smooth:
                    capture.mouse_scroll_smooth_monitor(0, 60, -30, .5, .25)
                else:
                    capture.mouse_scroll_monitor(0, 1, .5, .25)
            except Exception as exc:
                errors.append(exc)

        # Keep a failed test from leaving the process-wide input lock held.
        with mock.patch.object(capture, '_WIN32_LOCK', threading.Lock()), \
                mock.patch.object(capture, 'ensure_dpi_v2'), \
                mock.patch.object(ctypes.windll, 'user32', user32):
            worker = threading.Thread(target=scroll, daemon=True)
            worker.start()
            worker.join(1)
            self.assertFalse(worker.is_alive(), 'Scroll deadlocked during monitor lookup')
            self.assertFalse(errors, errors)
            user32.SetCursorPos.assert_called_once_with(50, 50)
            self.assertEqual([call.args[3].value for call in user32.mouse_event.call_args_list],
                             [60, -30] if smooth else [120])

    def test_positioned_wheel(self):
        self.check_scroll(False)

    def test_positioned_smooth_scroll(self):
        self.check_scroll(True)
