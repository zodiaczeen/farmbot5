"""Recognize connection dialogs by independently matching their text controls."""
from functools import lru_cache
from pathlib import Path
import cv2
import numpy as np

ROOT = Path(__file__).resolve().parent


def text_mask(im):
    hsv = cv2.cvtColor(im, cv2.COLOR_BGR2HSV)
    return cv2.inRange(hsv, (0, 0, 155), (179, 70, 255))


def cyan_mask(im):
    hsv = cv2.cvtColor(im, cv2.COLOR_BGR2HSV)
    return cv2.inRange(hsv, (75, 35, 120), (105, 255, 255))


def _load_masked(fn, name):
    im = cv2.imread(str(ROOT / 'templates' / name))
    if im is None:
        return None
    return fn(im)


@lru_cache(maxsize=1)
def refs():
    items = tuple(_load_masked(text_mask, name) for name in ('connection_lost_title.png', 'connection_try_again.png'))
    return items if all(x is not None for x in items) else None


@lru_cache(maxsize=1)
def cyan_action_refs():
    """All verified cyan Material dialog action buttons (RELOAD, RELOAD GAME, TRY AGAIN)."""
    specs = (
        ('try_again', 'connection_error_try_again.png'),
        ('reload', 'other_device_reload.png'),
        ('reload_game', 'inactivity_reload.png'),
    )
    loaded = []
    for label, name in specs:
        m = _load_masked(cyan_mask, name)
        if m is not None:
            loaded.append((label, m))
    return tuple(loaded)


@lru_cache(maxsize=1)
def inactivity_refs():
    items = tuple(
        _load_masked(text_mask, name)
        for name in ('inactivity_title.png', 'inactivity_body.png')
    )
    return items if all(x is not None for x in items) else None


@lru_cache(maxsize=1)
def other_device_refs():
    items = tuple(
        _load_masked(text_mask, name)
        for name in ('other_device_title.png', 'other_device_body.png')
    )
    return items if all(x is not None for x in items) else None


@lru_cache(maxsize=1)
def connection_error_refs():
    items = tuple(
        _load_masked(text_mask, name)
        for name in ('connection_error_title.png', 'connection_error_body.png')
    )
    return items if all(x is not None for x in items) else None


def _match(mask, t, box, scales):
    x, y, x2, y2 = box
    reg = mask[y:y2, x:x2]
    best = (0.0, None)
    for s in scales:
        q = cv2.resize(t, None, fx=s, fy=s, interpolation=cv2.INTER_NEAREST)
        if q.shape[0] > reg.shape[0] or q.shape[1] > reg.shape[1]:
            continue
        _, v, _, (a, b) = cv2.minMaxLoc(cv2.matchTemplate(reg, q, cv2.TM_CCOEFF_NORMED))
        if np.isfinite(v) and v > best[0]:
            best = (float(v), (a + x + q.shape[1] // 2, b + y + q.shape[0] // 2))
    return best


def _match_any_cyan_action(cmask, box, scales):
    """Match any verified cyan dialog button (TRY AGAIN / RELOAD / RELOAD GAME)."""
    best = (0.0, None, '')
    for label, tmpl in cyan_action_refs():
        s, p = _match(cmask, tmpl, box, scales)
        if s > best[0]:
            best = (s, p, label)
    return best


def connection_dialog(image):
    h, w = image.shape[:2]
    im = cv2.resize(image, (1536, 691))
    mask = text_mask(im)

    def point(p):
        return round(p[0] * w / 1536), round(p[1] * h / 691)

    # Fast check for Android Material dark-gray dialogs (Other Device, Connection Error, Inactivity).
    gray = im[265:435, 620:1070]
    flat = np.max(gray, axis=2) - np.min(gray, axis=2)
    gray_ratio = float(np.mean((flat <= 4) & (gray[:, :, 0] >= 53) & (gray[:, :, 0] <= 82)))
    if gray_ratio > 0.50:
        cmask = cyan_mask(im)
        scales = (0.8, 0.85, 0.9, 0.95, 1.0, 1.05, 1.1, 1.15, 1.2)
        action_box = (290, 340, 880, 560)
        s3, p3, action_label = _match_any_cyan_action(cmask, action_box, scales)

        # 1. "Another device is connecting to this Village." / RELOAD
        od = other_device_refs()
        if od is not None and s3 >= 0.76 and p3:
            ot, ob = od
            s1, p1 = _match(mask, ot, (290, 225, 850, 365), scales)
            s2, p2 = _match(mask, ob, (290, 280, 1150, 425), scales)
            if (s1 >= 0.76 and s2 >= 0.68 and p1 and p2
                    and 15 < p2[1] - p1[1] < 75 and 30 < p3[1] - p2[1] < 130
                    and abs(p1[0] - p3[0]) < 140):
                return 'other_device', point(p3)

        # 2. "Connection error / Unable to connect with the server..." / TRY AGAIN
        ce = connection_error_refs()
        if ce is not None and s3 >= 0.76 and p3:
            ct, cb = ce
            s1, p1 = _match(mask, ct, (290, 225, 850, 365), scales)
            s2, p2 = _match(mask, cb, (290, 280, 1180, 425), scales)
            if (s1 >= 0.76 and s2 >= 0.64 and p1 and p2
                    and 15 < p2[1] - p1[1] < 80 and 30 < p3[1] - p2[1] < 140
                    and abs(p1[0] - p3[0]) < 140):
                return 'connection_error', point(p3)

        # 3. Inactivity ("Anyone there?" / "You have been disconnected due to inactivity.")
        #    Supports RELOAD, RELOAD GAME, or TRY AGAIN cyan action buttons.
        inact = inactivity_refs()
        if inact is not None and s3 >= 0.76 and p3:
            t, b = inact
            s1, p1 = _match(mask, t, (290, 225, 850, 365), scales)
            s2, p2 = _match(mask, b, (290, 280, 1150, 425), scales)
            if (s1 >= 0.76 and s2 >= 0.64 and p1 and p2
                    and 15 < p2[1] - p1[1] < 80 and 30 < p3[1] - p2[1] < 140
                    and abs(p1[0] - p3[0]) < 140):
                return 'inactivity', point(p3)

        # 4. Strict Material dark-gray dialog fallback for wording variants
        #    (e.g., "Connection lost / TRY AGAIN" or updated inactivity copy).
        if gray_ratio > 0.75 and s3 >= 0.84 and p3 and 330 <= p3[0] <= 660 and 355 <= p3[1] <= 520:
            title_band = mask[245:330, 340:860]
            title_white = float(np.mean(title_band > 0))
            if 0.008 <= title_white <= 0.25:
                kind = 'connection_error' if action_label == 'try_again' else 'inactivity'
                return kind, point(p3)

    # 5. Classic Clash "Connection lost" / "Try again" dialog
    lost = refs()
    if lost is not None:
        title, action = lost
        scales = (0.85, 0.9, 0.95, 1.0, 1.05, 1.1, 1.15)
        s1, p1 = _match(mask, title, (270, 175, 850, 365), scales)
        s2, p2 = _match(mask, action, (270, 360, 800, 550), scales)
        if s1 >= 0.76 and s2 >= 0.76 and p1 and p2 and abs((p1[0] - p2[0]) - 75) < 100 and p2[1] > p1[1] + 80:
            return 'connection_lost', point(p2)
    return None


def connection_action(image):
    dialog = connection_dialog(image)
    if not dialog:
        return None
    return dialog[1]
