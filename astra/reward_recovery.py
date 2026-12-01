"""Recognize the free Claim control and the observed reward chest scene.
No generic green-button or blind screen tapping fallback.
"""
from functools import lru_cache
from pathlib import Path
import cv2
import numpy as np
ROOT=Path(__file__).resolve().parent

@lru_cache(maxsize=1)
def refs():
    names=('reward_claim','reward_pancakes','reward_bowl','reward_pin','reward_continue','reward_delivered','reward_chest_face','reward_pin_last','reward_tap_prompt','reward_chest_two_star')
    images=[cv2.imread(str(ROOT/'templates'/(n+'.png'))) for n in names]
    if any(im is None for im in images):raise ValueError('Reward recognition templates missing')
    return images

def match(image,template,scales,box,minimum):
    h,w=image.shape[:2]; x1,y1,x2,y2=[round(a*b) for a,b in zip(box,(w,h,w,h))]
    region=image[y1:y2,x1:x2];best=(minimum,None)
    for scale in scales:
        q=cv2.resize(template,None,fx=scale,fy=scale,interpolation=cv2.INTER_AREA if scale<1 else cv2.INTER_LINEAR)
        if q.shape[0]>region.shape[0] or q.shape[1]>region.shape[1]:continue
        _,score,_,(x,y)=cv2.minMaxLoc(cv2.matchTemplate(region,q,cv2.TM_CCOEFF_NORMED))
        if np.isfinite(score) and score>best[0]:best=(score,(x+x1+q.shape[1]//2,y+y1+q.shape[0]//2))
    return best[1]

@lru_cache(maxsize=1)
def items_delivered_refs():
    items = tuple(
        cv2.imread(str(ROOT / 'templates' / (n + '.png')))
        for n in ('reward_items_delivered_title', 'reward_items_okay')
    )
    return items if all(im is not None for im in items) else None


def _items_delivered_okay(frame, im, hsv):
    """Detect Supercell Store 'Items Delivered' modal with verified blue OKAY button."""
    pair = items_delivered_refs()
    if pair is None:
        return None
    title_tpl, okay_tpl = pair
    h, w = frame.shape[:2]
    ih, iw = im.shape[:2]
    # Fast white-card header gate: Supercell Store 'Items Delivered' modal has a pure-white header band.
    header_hsv = hsv[round(ih * 0.22):round(ih * 0.30), round(iw * 0.28):round(iw * 0.72)]
    white_ratio = float(np.mean((header_hsv[:, :, 1] <= 24) & (header_hsv[:, :, 2] >= 228)))
    if white_ratio < 0.55:
        return None
    title_scales = [round(0.45 + i * 0.03, 2) for i in range(21)]
    if not match(im, title_tpl, title_scales, (0.28, 0.19, 0.72, 0.35), 0.72):
        return None
    # Locate the bright Supercell blue OKAY button in the lower half of the modal.
    blue = cv2.inRange(hsv, (100, 115, 155), (125, 255, 255))
    _, _, components, _ = cv2.connectedComponentsWithStats(blue)
    for x, y, bw, bh, area in components[1:]:
        if not (55 <= bw <= 260 and 22 <= bh <= 100 and 1.8 <= bw / bh <= 3.4 and area >= 0.55 * bw * bh):
            continue
        cx_n = (x + bw / 2) / iw
        cy_n = (y + bh / 2) / ih
        if not (0.34 <= cx_n <= 0.66 and 0.55 <= cy_n <= 0.88):
            continue
        pad = 8
        rx, ry = max(0, x - pad), max(0, y - pad)
        region = im[ry:min(ih, y + bh + pad), rx:min(iw, x + bw + pad)]
        base_s = bw / okay_tpl.shape[1]
        pos = match(region, okay_tpl, [base_s * f for f in (0.94, 0.98, 1.0, 1.04, 1.08)], (0, 0, 1, 1), 0.82)
        if pos:
            return 'items_okay', (round((pos[0] + rx) * w / iw), round((pos[1] + ry) * h / ih))
    # Multi-item Supercell Store carousel: blue 'NEXT' link in lower-center white area.
    nx1, ny1, nx2, ny2 = round(iw * 0.40), round(ih * 0.64), round(iw * 0.60), round(ih * 0.78)
    next_blue = cv2.inRange(hsv[ny1:ny2, nx1:nx2], (98, 95, 120), (128, 255, 255))
    ys, xs = np.where(next_blue > 0)
    if len(xs) >= 30:
        bx1, bx2 = int(xs.min()), int(xs.max())
        by1, by2 = int(ys.min()), int(ys.max())
        bw, bh = bx2 - bx1 + 1, by2 - by1 + 1
        if 14 <= bw <= 160 and 7 <= bh <= 48 and bw / max(1, bh) >= 1.4:
            try:
                import re as _re
                import pytesseract as _pt
                pad = 8
                crop = next_blue[max(0, by1 - pad):min(next_blue.shape[0], by2 + pad + 1),
                                 max(0, bx1 - pad):min(next_blue.shape[1], bx2 + pad + 1)]
                ocr_im = cv2.resize(255 - crop, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
                txt = _pt.image_to_string(ocr_im, config='--psm 7', timeout=10).strip()
                if _re.search(r'next', txt, _re.I):
                    cx = round((nx1 + (bx1 + bx2) / 2) * w / iw)
                    cy = round((ny1 + (by1 + by2) / 2) * h / ih)
                    return 'items_next', (cx, cy)
            except Exception:
                pass
    # Fallback inside verified 'Items Delivered' white modal: top-right dark close 'x' button.
    xx1, xy1, xx2, xy2 = round(iw * 0.69), round(ih * 0.235), round(iw * 0.745), round(ih * 0.305)
    x_roi = im[xy1:xy2, xx1:xx2]
    x_gray = cv2.cvtColor(x_roi, cv2.COLOR_BGR2GRAY)
    white_bg = float(np.mean(x_gray >= 215))
    if white_bg >= 0.60:
        dark = (x_gray < 120).astype(np.uint8) * 255
        _, _, xcomps, _ = cv2.connectedComponentsWithStats(dark)
        for cx0, cy0, cw, ch, carea in xcomps[1:]:
            if 6 <= cw <= 34 and 6 <= ch <= 34 and 0.65 <= cw / max(1, ch) <= 1.5 and carea >= 14:
                cx = round((xx1 + cx0 + cw / 2) * w / iw)
                cy = round((xy1 + cy0 + ch / 2) * h / ih)
                return 'items_next', (cx, cy)
    return None


def _ldplayer_promo_close(frame, im, hsv):
    """Detect LDPlayer 'Top-Up [ Clash of Clans ] via LDPlayer' ad overlay and return its top-right X."""
    h, w = frame.shape[:2]
    ih, iw = im.shape[:2]
    # Fast yellow/white header + white modal body gate (0ms on normal gameplay frames).
    hdr = hsv[round(ih * 0.15):round(ih * 0.25), round(iw * 0.26):round(iw * 0.76)]
    hdr_yw = float(np.mean((hdr[:, :, 2] >= 215) & ((hdr[:, :, 1] <= 38) | ((hdr[:, :, 0] >= 16) & (hdr[:, :, 0] <= 40)))))
    if hdr_yw < 0.65:
        return None
    body = hsv[round(ih * 0.27):round(ih * 0.73), round(iw * 0.23):round(iw * 0.77)]
    white_body = float(np.mean((body[:, :, 1] <= 32) & (body[:, :, 2] >= 225)))
    if white_body < 0.30:
        return None
    try:
        import re as _re
        import pytesseract as _pt
        crop = frame[round(h * 0.15):round(h * 0.25), round(w * 0.33):round(w * 0.68)]
        txt = _pt.image_to_string(crop, config='--psm 6', timeout=10)
        if not _re.search(r'ldplayer|top[\s-]*up', txt, _re.I):
            return None
    except Exception:
        return None
    # Locate the dark close 'x' in the top-right corner of the yellow promo header.
    x1, y1, x2, y2 = round(w * 0.74), round(h * 0.155), round(w * 0.785), round(h * 0.215)
    xroi = cv2.cvtColor(frame[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
    ys, xs = np.where(xroi < 145)
    if len(xs) >= 15:
        cx = int(x1 + (xs.min() + xs.max()) / 2)
        cy = int(y1 + (ys.min() + ys.max()) / 2)
        return 'ldplayer_promo', (cx, cy)
    return 'ldplayer_promo', (round(w * 0.76), round(h * 0.184))


def reward_action(frame):
    h,w=frame.shape[:2]
    # Normalize width, preserving aspect. Reference crops use their original pixel sizes.
    im=cv2.resize(frame,(960,round(h*960/w)),interpolation=cv2.INTER_AREA)
    claim,pancakes,bowl,pin,cont,delivered,chest,last_pin,tap_prompt,two_star=refs()
    s=960/1409
    scales=[s*f for f in (.80,.90,1,1.10,1.20,1.30)]
    # Continue requires both its button and the delivered-item label.
    # Use the green button's observed dimensions rather than scanning dozens of scales.
    hsv=cv2.cvtColor(im,cv2.COLOR_BGR2HSV)
    promo_hit = _ldplayer_promo_close(frame, im, hsv)
    if promo_hit:
        return promo_hit
    items_hit = _items_delivered_okay(frame, im, hsv)
    if items_hit:
        return items_hit
    mask=cv2.inRange(hsv,(32,55,95),(90,255,255))
    _,_,components,_=cv2.connectedComponentsWithStats(mask)
    for x,y,bw,bh,area in components[1:]:
        if not (65<=bw<=280 and 20<=bh<=95 and 2.4<=bw/bh<=4.2 and area>=.5*bw*bh):continue
        if not (.24*960<=x+bw/2<=.76*960 and .55*im.shape[0]<=y+bh/2<=.96*im.shape[0]):continue
        pad=10;rx=max(0,x-pad);ry=max(0,y-pad)
        region=im[ry:y+bh+pad,rx:x+bw+pad]
        for scale in [bw/cont.shape[1]*f for f in (.98,1,1.02,1.04,1.06,1.08,1.12)]:
            pos=match(region,cont,[scale],(0,0,1,1),.88)
            if pos and match(im,delivered,[round(scale,2)+i*.005 for i in range(-8,9)],(.10,.43,.90,.83),.83):
                return 'continue',(round((pos[0]+rx)*w/960),round((pos[1]+ry)*h/im.shape[0]))
    # Two static props plus a remaining golden pin distinguish the chest from normal battle UI.
    left=match(im,pancakes,scales,(0,.30,.30,.86),.82)
    if left:
        right=match(im,bowl,scales,(.65,.12,1,.65),.82)
        if right and (
            match(im,pin,scales,(.32,.60,.68,.98),.79)
            or match(im,chest,[.50*f for f in (.85,.95,1,1.1,1.2,1.3)],(.32,.24,.68,.73),.84)
            or match(im,last_pin,scales,(.32,.60,.68,.98),.84)
            or match(im,two_star,scales,(.32,.24,.68,.73),.87)
            or match(im,tap_prompt,scales,(.35,.08,.65,.38),.88)
        ):
            return 'chest',(round(w*.49),round(h*.43))
    # The supplied Claim crop contains the chest icon AND label, not just a generic green button.
    for x,y,bw,bh,area in components[1:]:
        if not (65<=bw<=220 and 20<=bh<=85 and 2.4<=bw/bh<=3.4 and area>=.55*bw*bh):continue
        # Candidate button's actual width supplies the scale; search only nearby.
        pad=8;region=im[max(0,y-pad):y+bh+pad,max(0,x-pad):x+bw+pad]
        scale=bw/claim.shape[1]
        p=match(region,claim,[scale*f for f in (.96,1,1.04,1.08)],(0,0,1,1),.91)
        if p:
            return 'claim',(round((p[0]+max(0,x-pad))*w/960),round((p[1]+max(0,y-pad))*h/im.shape[0]))
    return None
