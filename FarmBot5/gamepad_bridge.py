"""Virtual Xbox 360 Controller (XInput via ViGEmBus/vgamepad) for Cloud Gaming (Cosmic Byte Stellaris -> PC).

Supports full 360-degree analog sticks, analog L2/R2 triggers, and all 15 XInput buttons.
Automatically releases all buttons/axes on stream disconnect so games never get stuck.
"""
import os
import threading
import time
from pathlib import Path

# Standard XInput button bitmask matching Android NativeConsoleActivity
BTN_DPAD_UP = 1 << 0
BTN_DPAD_DOWN = 1 << 1
BTN_DPAD_LEFT = 1 << 2
BTN_DPAD_RIGHT = 1 << 3
BTN_START = 1 << 4
BTN_BACK = 1 << 5
BTN_L3 = 1 << 6
BTN_R3 = 1 << 7
BTN_LB = 1 << 8
BTN_RB = 1 << 9
BTN_GUIDE = 1 << 10
BTN_A = 1 << 12
BTN_B = 1 << 13
BTN_X = 1 << 14
BTN_Y = 1 << 15


def find_vigembus_installer():
    """Locate bundled ViGEmBusSetup_x64.msi inside the vgamepad package for 1-click driver install."""
    try:
        import vgamepad
        root = Path(vgamepad.__file__).resolve().parent
        for cand in root.rglob('*ViGEmBus*x64*.msi'):
            return str(cand)
        for cand in root.rglob('*ViGEmBus*.exe'):
            return str(cand)
    except Exception:
        pass
    return ''


class VirtualGamepadBridge:
    """Thread-safe virtual Xbox 360 controller bridge with automatic keyboard/mouse fallback."""

    def __init__(self):
        self.lock = threading.Lock()
        self.pad = None
        self.mode = 'idle'  # 'xinput', 'kbd_fallback', or 'idle'
        self.error = ''
        self._vg = None
        self._last_btns = 0
        self._held_keys = set()
        self._last_active = 0.0

    def status(self):
        with self.lock:
            return {
                'mode': self.mode,
                'xinput_ready': self.pad is not None,
                'error': self.error,
                'driver_installer': find_vigembus_installer(),
            }

    def _ensure_pad(self):
        if self.pad is not None:
            return True
        if self.mode == 'kbd_fallback':
            return False
        try:
            import vgamepad as vg
            self._vg = vg
            self.pad = vg.VX360Gamepad()
            self.mode = 'xinput'
            self.error = ''
            return True
        except Exception as exc:
            self.mode = 'kbd_fallback'
            self.error = f'ViGEmBus driver not installed yet ({exc}) — using WASD/Mouse fallback until driver is installed'
            return False

    def apply_state(self, buttons=0, lx=0.0, ly=0.0, rx=0.0, ry=0.0, lt=0.0, rt=0.0):
        with self.lock:
            self._last_active = time.monotonic()
            b = int(buttons or 0)
            lx = max(-1.0, min(1.0, float(lx or 0.0)))
            ly = max(-1.0, min(1.0, float(ly or 0.0)))
            rx = max(-1.0, min(1.0, float(rx or 0.0)))
            ry = max(-1.0, min(1.0, float(ry or 0.0)))
            lt = max(0.0, min(1.0, float(lt or 0.0)))
            rt = max(0.0, min(1.0, float(rt or 0.0)))

            if self._ensure_pad():
                vg = self._vg
                # Android Y axis is +down; XInput thumbstick Y is +up -> invert Y!
                self.pad.left_joystick_float(x_value_float=lx, y_value_float=-ly)
                self.pad.right_joystick_float(x_value_float=rx, y_value_float=-ry)
                self.pad.left_trigger_float(value_float=lt)
                self.pad.right_trigger_float(value_float=rt)
                mapping = (
                    (BTN_DPAD_UP, vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_UP),
                    (BTN_DPAD_DOWN, vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_DOWN),
                    (BTN_DPAD_LEFT, vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_LEFT),
                    (BTN_DPAD_RIGHT, vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT),
                    (BTN_START, vg.XUSB_BUTTON.XUSB_GAMEPAD_START),
                    (BTN_BACK, vg.XUSB_BUTTON.XUSB_GAMEPAD_BACK),
                    (BTN_L3, vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_THUMB),
                    (BTN_R3, vg.XUSB_BUTTON.XUSB_GAMEPAD_RIGHT_THUMB),
                    (BTN_LB, vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_SHOULDER),
                    (BTN_RB, vg.XUSB_BUTTON.XUSB_GAMEPAD_RIGHT_SHOULDER),
                    (BTN_GUIDE, vg.XUSB_BUTTON.XUSB_GAMEPAD_GUIDE),
                    (BTN_A, vg.XUSB_BUTTON.XUSB_GAMEPAD_A),
                    (BTN_B, vg.XUSB_BUTTON.XUSB_GAMEPAD_B),
                    (BTN_X, vg.XUSB_BUTTON.XUSB_GAMEPAD_X),
                    (BTN_Y, vg.XUSB_BUTTON.XUSB_GAMEPAD_Y),
                )
                for bit, xbtn in mapping:
                    if b & bit:
                        self.pad.press_button(button=xbtn)
                    else:
                        self.pad.release_button(button=xbtn)
                self.pad.update()
                self._last_btns = b
                return {'mode': 'xinput'}

            # Lightweight WASD + Mouse Camera fallback when ViGEmBus isn't installed yet
            self._apply_kbd_fallback(b, lx, ly, rx, ry, lt, rt)
            return {'mode': 'kbd_fallback', 'error': self.error}

    def _apply_kbd_fallback(self, b, lx, ly, rx, ry, lt, rt):
        if os.name != 'nt':
            return
        try:
            import ctypes
            import pyautogui as pg
            desired = set()
            if ly < -0.35: desired.add('w')
            if ly > 0.35: desired.add('s')
            if lx < -0.35: desired.add('a')
            if lx > 0.35: desired.add('d')
            if b & BTN_A: desired.add('space')
            if b & BTN_B: desired.add('shift')
            if b & BTN_X: desired.add('r')
            if b & BTN_Y: desired.add('e')
            if b & BTN_START: desired.add('esc')
            if b & BTN_R3: desired.add('q')
            for k in list(self._held_keys - desired):
                pg.keyUp(k)
                self._held_keys.discard(k)
            for k in list(desired - self._held_keys):
                pg.keyDown(k)
                self._held_keys.add(k)
            if abs(rx) > 0.15 or abs(ry) > 0.15:
                ctypes.windll.user32.mouse_event(0x0001, int(rx * 18), int(ry * 18), 0, 0)
        except Exception:
            pass

    def reset(self):
        """Release all buttons/axes cleanly on disconnect."""
        with self.lock:
            if self.pad is not None:
                try:
                    self.pad.reset()
                    self.pad.update()
                except Exception:
                    pass
            if self._held_keys:
                try:
                    import pyautogui as pg
                    for k in list(self._held_keys):
                        pg.keyUp(k)
                except Exception:
                    pass
                self._held_keys.clear()
            self._last_btns = 0
