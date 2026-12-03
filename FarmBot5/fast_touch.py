"""Sub-millisecond direct Linux kernel multitouch driver (/dev/input/event2) for LDPlayer.

Bypasses Android's slow `/system/bin/input` (which spawns an ART Java VM ~140ms per tap)
by streaming raw 24-byte `struct input_event` packets straight into LDPlayer's kernel
multitouch device (`0..1919 x 0..1079`). Supports true real-time down -> move -> up
(instant troop tap, hold-to-spam deploy, smooth village drag) in < 1 ms!
"""
import struct
import subprocess
import threading
import time

CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)

EV_SYN = 0x00
EV_KEY = 0x01
EV_ABS = 0x03

SYN_REPORT = 0x00
BTN_TOUCH = 0x14A

ABS_MT_SLOT = 0x2F
ABS_MT_POSITION_X = 0x35
ABS_MT_POSITION_Y = 0x36
ABS_MT_TRACKING_ID = 0x39
ABS_MT_PRESSURE = 0x3A


def _ev(etype, code, value):
    # x86_64 Linux `struct input_event`: tv_sec(8), tv_usec(8), type(2), code(2), value(4) = 24 bytes
    return struct.pack('<QQHHi', 0, 0, etype, code, int(value))


class KernelTouchDriver:
    """Persistent binary writer to LDPlayer's /dev/input/event* multitouch device."""

    def __init__(self, adb_path, serial, event_dev='/dev/input/event2'):
        self.adb = adb_path
        self.serial = serial
        self.event_dev = event_dev
        self.lock = threading.RLock()
        self.proc = None
        self.is_down = False
        self.tracking_id = 1

    def _ensure_pipe(self):
        if self.proc is not None and self.proc.poll() is None:
            return self.proc
        self.proc = subprocess.Popen(
            [self.adb, '-s', self.serial, 'shell', f'cat > {self.event_dev}'],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            creationflags=CREATE_NO_WINDOW,
        )
        return self.proc

    def _write(self, raw_bytes):
        with self.lock:
            for attempt in range(2):
                proc = self._ensure_pipe()
                try:
                    proc.stdin.write(raw_bytes)
                    proc.stdin.flush()
                    return
                except OSError:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    self.proc = None
                    if attempt == 1:
                        raise

    @staticmethod
    def _to_px(x_norm, y_norm):
        px = max(0, min(1919, int(round(float(x_norm) * 1919))))
        py = max(0, min(1079, int(round(float(y_norm) * 1079))))
        return px, py

    def down(self, x_norm, y_norm):
        px, py = self._to_px(x_norm, y_norm)
        self.tracking_id = (self.tracking_id % 60000) + 1
        pkt = (
            _ev(EV_ABS, ABS_MT_SLOT, 0)
            + _ev(EV_ABS, ABS_MT_TRACKING_ID, self.tracking_id)
            + _ev(EV_ABS, ABS_MT_POSITION_X, px)
            + _ev(EV_ABS, ABS_MT_POSITION_Y, py)
            + _ev(EV_ABS, ABS_MT_PRESSURE, 1)
            + _ev(EV_KEY, BTN_TOUCH, 1)
            + _ev(EV_SYN, SYN_REPORT, 0)
        )
        self._write(pkt)
        self.is_down = True
        return px, py

    def move(self, x_norm, y_norm):
        if not self.is_down:
            return self.down(x_norm, y_norm)
        px, py = self._to_px(x_norm, y_norm)
        pkt = (
            _ev(EV_ABS, ABS_MT_SLOT, 0)
            + _ev(EV_ABS, ABS_MT_POSITION_X, px)
            + _ev(EV_ABS, ABS_MT_POSITION_Y, py)
            + _ev(EV_SYN, SYN_REPORT, 0)
        )
        self._write(pkt)
        return px, py

    def up(self):
        if not self.is_down:
            return
        pkt = (
            _ev(EV_ABS, ABS_MT_SLOT, 0)
            + _ev(EV_ABS, ABS_MT_TRACKING_ID, -1)
            + _ev(EV_KEY, BTN_TOUCH, 0)
            + _ev(EV_SYN, SYN_REPORT, 0)
        )
        self._write(pkt)
        self.is_down = False

    def tap(self, x_norm, y_norm, hold_s=0.025):
        px, py = self.down(x_norm, y_norm)
        time.sleep(hold_s)
        self.up()
        return px, py

    def swipe(self, x1, y1, x2, y2, duration_ms=180):
        steps = max(4, min(20, int(duration_ms // 16)))
        self.down(x1, y1)
        step_dt = max(0.008, (duration_ms / 1000.0) / steps)
        for i in range(1, steps + 1):
            t = i / float(steps)
            self.move(x1 + (x2 - x1) * t, y1 + (y2 - y1) * t)
            time.sleep(step_dt)
        self.up()

    def close(self):
        with self.lock:
            try:
                self.up()
            except OSError:
                pass
            if self.proc is not None:
                try:
                    self.proc.kill()
                except Exception:
                    pass
                self.proc = None
            self.is_down = False
