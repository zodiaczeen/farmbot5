"""Clash of Clans in-battle 'Pick a Reward!' event popup detector & selector.

Pops up at 30%, 75%, and 100% destruction during seasonal events.
Rule:
  - Always pick a card marked with the Thumbs Up icon in its top-right corner.
  - If more than one card has a Thumbs Up icon, pick randomly among them.
  - If no Thumbs Up icon is found after settle retry, pick randomly among the 3 cards.
"""
from pathlib import Path
import random
import cv2
import numpy as np

ASSETS_DIR = Path(__file__).resolve().parent / 'assets'
THUMBS_ASSET = ASSETS_DIR / 'event_thumbs_up.png'

_THUMBS_CACHE = None


def _load_thumbs_template():
    global _THUMBS_CACHE
    if _THUMBS_CACHE is None and THUMBS_ASSET.is_file():
        img = cv2.imread(str(THUMBS_ASSET))
        if img is not None and img.size > 0:
            _THUMBS_CACHE = img
    return _THUMBS_CACHE


def _to_1080p(image):
    h, w = image.shape[:2]
    if (w, h) == (1920, 1080):
        return image, 1.0, 1.0
    return cv2.resize(image, (1920, 1080)), w / 1920.0, h / 1080.0


def detect_reward_banner(image):
    """Return (banner_cx, y_top, y_bot) in 1080p coords if the red 'Pick a Reward!' banner is visible."""
    if image is None or getattr(image, 'size', 0) == 0:
        return None
    r, _, _ = _to_1080p(image)
    hsv = cv2.cvtColor(r, cv2.COLOR_BGR2HSV)
    red = cv2.bitwise_or(
        cv2.inRange(hsv, (0, 115, 80), (9, 255, 255)),
        cv2.inRange(hsv, (171, 115, 80), (180, 255, 255)),
    )
    white = cv2.inRange(hsv, (0, 0, 200), (180, 55, 255))
    best_min_seg = 0.0
    best_band = None
    for y in range(60, 215, 4):
        band_r = red[y:y + 52, 650:1320]
        r_frac = float((band_r > 0).mean())
        if r_frac < 0.48:
            continue
        segs = [float((band_r[:, i * 95:(i + 1) * 95] > 0).mean()) for i in range(7)]
        min_seg = min(segs)
        if min_seg < 0.24:
            continue
        band_w = white[y:y + 52, 740:1240]
        w_frac = float((band_w > 0).mean())
        if not (0.05 <= w_frac <= 0.45):
            continue
        if min_seg > best_min_seg:
            best_min_seg = min_seg
            best_band = (y, y + 52)
    if best_band is None:
        return None
    y_top, y_bot = best_band
    col_red = (red[y_top:y_bot, 500:1480] > 0).mean(axis=0)
    xs = np.where(col_red > 0.30)[0]
    if len(xs) < 400:
        return None
    bx1 = int(xs.min()) + 500
    bx2 = int(xs.max()) + 500
    bx_center = (bx1 + bx2) // 2
    return (bx_center, y_top, y_bot)


def _card_thumbs_score(r1080, roi_box, tmpl):
    """Return (match_score, peach_fill) for a card's top-right thumbs-up search region."""
    x1, y1, x2, y2 = roi_box
    roi = r1080[y1:y2, x1:x2]
    if roi.size == 0:
        return 0.0, 0.0
    if tmpl is not None:
        best_s = -1.0
        best_p = 0.0
        th0, tw0 = tmpl.shape[:2]
        for sc in (0.82, 0.90, 1.0, 1.08, 1.16, 1.25):
            tw = max(12, int(round(tw0 * sc)))
            th = max(12, int(round(th0 * sc)))
            if th >= roi.shape[0] or tw >= roi.shape[1]:
                continue
            t = cv2.resize(tmpl, (tw, th))
            res = cv2.matchTemplate(roi, t, cv2.TM_CCOEFF_NORMED)
            _, mv, _, ml = cv2.minMaxLoc(res)
            if mv > best_s:
                best_s = float(mv)
                patch = roi[ml[1]:ml[1] + th, ml[0]:ml[0] + tw]
                phsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
                best_p = float((cv2.inRange(phsv, (7, 45, 155), (25, 185, 255)) > 0).mean())
        return best_s, best_p
    # Color-only fallback if template PNG is missing
    rhsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    peach = float((cv2.inRange(rhsv, (8, 55, 165), (24, 175, 255)) > 0).mean())
    return (0.75 if peach >= 0.08 else 0.0), peach


def detect_event_reward(image, rng=None):
    """Detect the 3-card 'Pick a Reward!' popup and choose a Thumbs Up card.

    Returns None when the popup is not present, or a dict with:
      - banner: (bx_center, y_top, y_bot) in 1080p coords
      - cards: [(cx, cy), ...] for cards 0, 1, 2 in original image coords
      - thumbs_up: list of 0-based card indices with a verified Thumbs Up badge
      - scores: list of (template_score, peach_fill) per card
      - has_thumbs_up: bool
      - chosen_index: 0-based index (always from thumbs_up if non-empty, random tie-break)
      - chosen_point: (x, y) tap coordinate in original image coords
    """
    banner = detect_reward_banner(image)
    if banner is None:
        return None
    r1080, sx, sy = _to_1080p(image)
    bx, by_top, by_bot = banner
    tmpl = _load_thumbs_template()
    pitch = 372
    card_centers_1080 = [
        (max(240, min(1680, bx - pitch)), min(800, by_bot + 345)),
        (max(240, min(1680, bx)), min(800, by_bot + 345)),
        (max(240, min(1680, bx + pitch)), min(800, by_bot + 345)),
    ]
    thumbs_up = []
    scores = []
    for idx, (cx, _) in enumerate(card_centers_1080):
        rx1 = max(0, cx + 25)
        rx2 = min(1920, cx + 205)
        ry1 = max(0, by_bot + 50)
        ry2 = min(1080, by_bot + 265)
        sc, peach = _card_thumbs_score(r1080, (rx1, ry1, rx2, ry2), tmpl)
        scores.append((round(sc, 3), round(peach, 3)))
        if sc >= 0.65 and peach >= 0.18:
            thumbs_up.append(idx)
    chooser = rng if rng is not None else random
    pool = thumbs_up if thumbs_up else [0, 1, 2]
    chosen_idx = chooser.choice(pool)
    cards_orig = [(int(round(cx * sx)), int(round(cy * sy))) for cx, cy in card_centers_1080]
    return {
        'banner': banner,
        'cards': cards_orig,
        'thumbs_up': thumbs_up,
        'scores': scores,
        'has_thumbs_up': bool(thumbs_up),
        'chosen_index': chosen_idx,
        'chosen_point': cards_orig[chosen_idx],
    }
