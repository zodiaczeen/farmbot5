"""Batch wall planner and conservative UI recognition. No ADB side effects."""
import re
from pathlib import Path
import cv2
import numpy as np
import pytesseract
from policy import GuardFailure

ROOT = Path(__file__).resolve().parent

def affordable(balance, unit, reserve=0, limit=100):
    if any(type(v) is not int for v in (balance, unit, reserve, limit)) or unit <= 0 or min(balance,reserve,limit)<0:
        raise GuardFailure('Invalid batch budget')
    return min(limit, max(0, (balance-reserve)//unit))

class BatchTitleFailure(GuardFailure):
    """Pre-confirmation wall count could not be verified."""


def parse_title(text):
    # Only normalize a standalone S in the count field, never in level or price.
    match = re.fullmatch(r'Wall\s*\(\s*Level\s*(\d{1,2})\s*\)\s*[xX×]\s*(\d{1,3}|S)', text.strip(), re.I)
    if not match:
        raise BatchTitleFailure('Unrecognized filtered batch title: '+repr(text))
    return int(match[1]), 5 if match[2].upper() == 'S' else int(match[2])


def title_mask(vision, image, max_blue=196):
    crop = vision.crop(image, (600, 680, 1320, 745))
    mask = cv2.inRange(crop, (100, 240, 240), (max_blue, 255, 255))
    _, labels, stats, _ = cv2.connectedComponentsWithStats(mask)
    clean = np.zeros_like(mask)
    for i, (x,y,w,h,area) in enumerate(stats[1:], 1):
        if 18 <= h <= 49 and 85 <= area and w <= 55 and 690 <= y+680+h/2 <= 735:
            clean[labels == i] = 255
    if not np.any(clean):
        raise BatchTitleFailure('Missing multi-wall title glyphs')
    return clean


def title_level(clean):
    ys,xs = np.where(clean != 0)
    line = 255-clean[ys.min():ys.max()+1,xs.min():xs.max()+1]
    line = cv2.copyMakeBorder(line,12,12,12,12,cv2.BORDER_CONSTANT,value=255)
    levels=[]
    for scale in (2,3):
        text=pytesseract.image_to_string(cv2.resize(line,None,fx=scale,fy=scale),config='--psm 7',timeout=8).strip()
        # Verify the building and level independently of the count glyphs.
        m=re.fullmatch(r'Wall\s*\(\s*Level\s*(\d{1,2})\s*\)\s*[xX×]\s*(\S{1,3})', text, re.I)
        if not m:
            raise BatchTitleFailure('Unrecognized filtered batch title: '+repr(text))
        levels.append(int(m[1]))
    if levels[0]!=levels[1] or not 1<=levels[0]<=99:
        raise BatchTitleFailure('Batch wall level disagreement')
    return levels[0]


def glyph_level(clean, reader):
    """Verify Wall (Level N) visually, ending at a verified multiplication sign."""
    from selected_wall_digits import read_title, components, shape
    parts, labels = components(clean)
    with np.load(str(ROOT/'batch_x_glyphs.npz'),allow_pickle=False) as bank:
        samples=bank['samples']
    levels=[]
    for i,part in enumerate(parts):
        x,y,w,h,_=part
        base_y = y + h
        right_aligned = [
            q for q in parts[i + 1:]
            if q[0] > x and abs((q[1] + q[3]) - base_y) <= 8 and q[3] >= 20
        ]
        if not 1 <= len(right_aligned) <= 3:
            continue
        if float(np.min(np.mean(np.abs(samples-shape(labels,part)),axis=(1,2))))>.17:continue
        # Keep only components sharing the title baseline so background labels (e.g. Clan Castle name)
        # sitting above/below the wall title cannot interfere with prefix recognition.
        prefix=np.zeros((*clean.shape,3),np.uint8)
        for q in parts[:i]:
            if abs((q[1] + q[3]) - base_y) <= 8:
                prefix[labels == q[4]] = (160, 255, 255)
        try:level=read_title(prefix,reader,batch_prefix=True)
        except BatchTitleFailure:continue
        levels.append(level)
    if len(levels)!=1:
        raise BatchTitleFailure('Batch wall level glyphs missing or ambiguous')
    return levels[0]


def glyph_count(clean, digit_reader):
    # Isolate the multiplication sign by its shape, then read only the baseline-aligned
    # digits to its right using the existing game-font digit bank (no Tesseract count).
    _, labels, stats, _ = cv2.connectedComponentsWithStats(clean)
    parts=sorted((int(x),int(y),int(w),int(h),i) for i,(x,y,w,h,a) in enumerate(stats[1:],1) if a>=85)
    if len(parts)<5:
        raise BatchTitleFailure('Missing batch count components')
    with np.load(str(ROOT/'batch_x_glyphs.npz'),allow_pickle=False) as data:
        x_samples=data['samples']
    def shape(part):
        x,y,w,h,i=part
        return cv2.resize((labels[y:y+h,x:x+w]==i).astype(np.float32),(20,24))
    candidates=[]
    for idx, xpart in enumerate(parts):
        x, y, w, h, _ = xpart
        base_y = y + h
        right_aligned = [
            q for q in parts[idx + 1:]
            if q[0] > x and abs((q[1] + q[3]) - base_y) <= 8 and q[3] >= 20
        ]
        if not 1 <= len(right_aligned) <= 3:
            continue
        xscore=float(np.min(np.mean(np.abs(x_samples-shape(xpart)),axis=(1,2))))
        if xscore>.17:continue
        digits=[]
        for part in right_aligned:
            glyph=shape(part)
            scores=np.mean(np.abs(digit_reader.samples-glyph),axis=(1,2))
            ranked=sorted((float(scores[digit_reader.labels==d].min()),d) for d in range(10))
            if ranked[0][0]>.19 or ranked[1][0]-ranked[0][0]<.035:break
            digits.append(str(ranked[0][1]))
        if len(digits)==len(right_aligned) and digits[0]!='0' and 1<=int(''.join(digits))<=100:
            candidates.append(int(''.join(digits)))
    if len(candidates)!=1:
        raise BatchTitleFailure('Ambiguous isolated batch count: '+repr(candidates))
    return candidates[0]


def price_count(vision,image,resource,unit):
    if type(unit) is not int or unit<=0 or resource not in ('gold','elixir'):
        raise BatchTitleFailure('Missing verified unit cost for count fallback')
    try:
        price,_=offer(vision,image,resource)
    except GuardFailure as exc:
        raise BatchTitleFailure('Batch price fallback not verified: '+str(exc)) from exc
    if type(price) is not int or price%unit or not 1<=price//unit<=100:
        raise BatchTitleFailure('Batch price not an exact affordable-count multiple')
    return price//unit


def selection(vision, image, resource=None, unit=None):
    # Prefer strict pale-yellow mask (B<=196) which strips overlapping pale-white Clan Castle names
    # (B~203) before they can touch/merge with Wall (Level N)x C; fall back to B<=220 if needed.
    last_err = None
    for max_blue in (196, 220):
        try:
            clean = title_mask(vision, image, max_blue=max_blue)
            level = glyph_level(clean, vision.digits)
            try:
                count = glyph_count(clean, vision.digits)
            except BatchTitleFailure:
                if resource is None or unit is None:
                    raise
                count = price_count(vision, image, resource, unit)
            return level, count
        except BatchTitleFailure as exc:
            last_err = exc
    raise last_err


def read_selection(bot, frame, attempts=3, resource=None, unit=None):
    """Retry fresh recognition without repeating an Add Wall tap."""
    import time
    for attempt in range(attempts):
        try:
            if resource is None:
                level, count = selection(bot.vision, frame)
            else:
                level, count = selection(bot.vision, frame, resource=resource, unit=unit)
            return frame, level, count
        except BatchTitleFailure as exc:
            if attempt+1 >= attempts:raise
            bot.log.warning('Batch title retry %s/%s: %s',attempt+1,attempts,exc)
            time.sleep(.5)
            frame=bot.snapshot('batch_title_retry')


def edges(im):
    return cv2.Canny(cv2.cvtColor(im,cv2.COLOR_BGR2GRAY),65,140)


def find_upgrade_more(image, box=(600, 820, 1150, 965), threshold=0.85):
    """Locate the 'Upgrade More' button across all wall levels and 5/6-button bars.

    Matches only the bright white label pixels so differing wall-level artwork
    behind the text never causes false misses on Level 16+ or custom walls.
    """
    from collections import namedtuple
    Match = namedtuple('Match', 'name score x y width height')
    ref = cv2.imread(str(ROOT / 'templates' / 'batch_upgrade_more.png'))
    if ref is None:
        return None
    x1, y1, x2, y2 = box
    crop = image[y1:y2, x1:x2]
    if crop.shape[0] < ref.shape[0] or crop.shape[1] < ref.shape[1]:
        return None
    mask = lambda a: cv2.inRange(a, (210, 210, 210), (255, 255, 255))
    search = mask(crop)
    tpl = mask(ref)
    if not np.any(tpl):
        return None
    _, score, _, (x, y) = cv2.minMaxLoc(cv2.matchTemplate(search, tpl, cv2.TM_CCOEFF_NORMED))
    if not np.isfinite(score) or score < threshold:
        return None
    h, w = ref.shape[:2]
    return Match('batch_upgrade_more', float(score), int(x + x1 + w // 2), int(y + y1 + h // 2), int(w), int(h))

def _slot_edge_score(image, g, step, offset, name):
    cx = g.x - offset * step - 45
    x1, y1, x2, y2 = max(0, cx - 85), max(0, g.y - 10), min(image.shape[1], cx + 85), min(image.shape[0], g.y + 165)
    if x2 - x1 < 40 or y2 - y1 < 40:
        return 0.0, None
    ref = cv2.imread(str(ROOT / 'templates' / ('batch_' + name + '.png')))
    if ref is None:
        return 0.0, None
    search = edges(image[y1:y2, x1:x2])
    best = (0.0, None)
    for scale in np.arange(.88, 1.25, .035):
        t = edges(cv2.resize(ref, None, fx=float(scale), fy=float(scale)))
        if t.shape[0] > search.shape[0] or t.shape[1] > search.shape[1]:
            continue
        _, score, _, (x, y) = cv2.minMaxLoc(cv2.matchTemplate(search, t, cv2.TM_CCOEFF_NORMED))
        if np.isfinite(score) and score > best[0]:
            best = (float(score), (x + x1 + t.shape[1] // 2, y + y1 + t.shape[0] // 2))
    return best


def currency_pair(image):
    """Find neighboring gold/elixir icons in 4-, 5-, or 6-button batch layouts (with or without Wall Rings)."""
    x1,y1,x2,y2=(850,750,1510,835)
    area=image[y1:y2,x1:x2]
    if image.shape[:2]!=(1080,1920):
        raise BatchTitleFailure('Batch frame is not normalized')
    from collections import namedtuple
    Marker=namedtuple('Marker','x y width height')
    markers={}
    for resource in ('gold','elixir'):
        ref=cv2.imread(str(ROOT/'templates'/('wall_'+resource+'_currency.png')))
        if ref is None:raise BatchTitleFailure('Missing currency reference')
        h,w=ref.shape[:2]
        _,score,_,(x,y)=cv2.minMaxLoc(cv2.matchTemplate(area,ref,cv2.TM_CCOEFF_NORMED))
        if not np.isfinite(score) or score<.93:raise BatchTitleFailure('Missing batch currency marker: '+resource)
        markers[resource]=Marker(x+x1+w//2,y+y1+h//2,w,h)
    g,e=markers['gold'],markers['elixir']
    step=e.x-g.x
    if not 180<=step<=235 or abs(e.y-g.y)>8:
        raise BatchTitleFailure('Batch currency pair not verified')
    if not 880<=g.x<=1360:
        raise BatchTitleFailure('Unrecognized batch layout')
    # Determine whether +10 is present at slot 2 (handles 4/5/6-button bars with or without Wall Rings).
    if 1190<=g.x<=1360:
        layout=5
    else:
        p10_score,_=_slot_edge_score(image,g,step,2,'plus10')
        min_score,_=_slot_edge_score(image,g,step,2,'minus')
        layout=5 if (p10_score>=.36 and p10_score>min_score) else 4
    return markers,layout


def control(image, name):
    markers,layout=currency_pair(image)
    g=markers['gold'];step=markers['elixir'].x-g.x
    if name=='plus10' and layout==4:
        raise BatchTitleFailure('Add Wall +10 absent in four-button layout')
    # Icon-relative slots keep +1 and +10 separate and follow both layouts.
    offsets={'minus':(3 if layout==5 else 2),'plus10':2,'plus1':1}
    if name not in offsets:raise BatchTitleFailure('Unknown batch control')
    cx=g.x- offsets[name]*step-45
    x1,y1,x2,y2=cx-85,g.y-10,cx+85,g.y+165
    search=edges(image[y1:y2,x1:x2]); ref=cv2.imread(str(ROOT/'templates'/('batch_'+name+'.png')))
    if ref is None: raise BatchTitleFailure('Missing batch control reference')
    best=None
    for scale in np.arange(.88,1.25,.035):
        t=edges(cv2.resize(ref,None,fx=float(scale),fy=float(scale)))
        if t.shape[0]>search.shape[0] or t.shape[1]>search.shape[1]:continue
        _,score,_,(x,y)=cv2.minMaxLoc(cv2.matchTemplate(search,t,cv2.TM_CCOEFF_NORMED))
        if best is None or score>best[0]:best=(score,x+x1+t.shape[1]//2,y+y1+t.shape[0]//2)
    if best and best[0]>=.36:
        return best[1:]
    # Wall-artwork-independent fallback for enabled lime-green '+1' badge (works across all wall levels 1-19+).
    if name=='plus1':
        gref=cv2.imread(str(ROOT/'templates'/'batch_plus1_green.png'))
        if gref is not None:
            gmask=lambda a:cv2.inRange(cv2.cvtColor(a,cv2.COLOR_BGR2HSV),(30,120,140),(70,255,255))
            s_gm=gmask(image[y1:y2,x1:x2])
            if np.count_nonzero(s_gm)>=80:
                gbest=None
                for scale in np.arange(.88,1.25,.035):
                    t_gm=gmask(cv2.resize(gref,None,fx=float(scale),fy=float(scale)))
                    if t_gm.shape[0]>s_gm.shape[0] or t_gm.shape[1]>s_gm.shape[1] or not np.any(t_gm):continue
                    _,score,_,(x,y)=cv2.minMaxLoc(cv2.matchTemplate(s_gm,t_gm,cv2.TM_CCOEFF_NORMED))
                    if np.isfinite(score) and (gbest is None or score>gbest[0]):
                        gbest=(float(score),x+x1+t_gm.shape[1]//2,y+y1+t_gm.shape[0]//2)
                if gbest and gbest[0]>=.78:
                    return gbest[1:]
    raise BatchTitleFailure('Batch control not verified: '+name)

def dialog(image):
    """Return (currency, total, confirm point); reject unrelated/premium dialogs.

    The plural dialog has no target level. Caller must independently verify
    selection and price immediately before opening it, and balances afterwards.
    """
    h,w=image.shape[:2]
    mask=cv2.inRange(image,(180,180,180),(250,250,250))
    _,_,stats,_=cv2.connectedComponentsWithStats(mask)
    panels=sorted((s for s in stats[1:] if s[2]>=.35*w and s[3]>=.35*h and s[4]>=.38*s[2]*s[3]),key=lambda s:-s[4])
    for x,y,bw,bh,_ in panels[:2]:
        p=image[y:y+bh,x:x+bw]
        # Body starts below the title (which may have a transient red warning).
        body=p[int(.25*bh):int(.62*bh),int(.04*bw):int(.96*bw)]
        gray=cv2.cvtColor(body,cv2.COLOR_BGR2GRAY)
        _,otsu=cv2.threshold(gray,0,255,cv2.THRESH_BINARY+cv2.THRESH_OTSU)
        readings=[]
        for src,scale in ((gray,1.5),(otsu,2.0)):
            resized=cv2.resize(src,None,fx=scale,fy=scale,interpolation=cv2.INTER_CUBIC)
            text=pytesseract.image_to_string(resized,config='--psm 6',timeout=8)
            text=' '.join(text.split())
            m=re.fullmatch(r'Do you really want to upgrade the selected Walls [Ff]or ([\d ,]+) (Gold|Elixir)\?',text,re.I)
            if not m:break
            readings.append((m[2].lower(),int(re.sub(r'\D','',m[1]))))
        if len(readings)!=2 or readings[0]!=readings[1]:continue
        hsv=cv2.cvtColor(p,cv2.COLOR_BGR2HSV)
        def buttons(lo,hi):
            m=cv2.inRange(hsv,lo,hi);m[:int(.58*bh)]=0
            _,_,st,_=cv2.connectedComponentsWithStats(m)
            return [s for s in st[1:] if .25*bw<=s[2]<=.50*bw and .13*bh<=s[3]<=.40*bh and s[4]>=.55*s[2]*s[3]]
        for gx,gy,gw,gh,_ in buttons((35,75,100),(85,255,255)):
            for ox,oy,ow,oh,_ in buttons((5,80,120),(28,255,255)):
                if ox+ow>=gx or abs(gy-oy)>.06*bh or not .75<gw/ow<1.25:continue
                # OCR the green and orange labels too, not merely their colours.
                def label(b):
                    a,c,d,e=b; im=p[c:c+e,a:a+d]; im=255-cv2.inRange(im,(210,210,210),(255,255,255)); return pytesseract.image_to_string(cv2.resize(im,None,fx=2,fy=2),config='--psm 7',timeout=8).strip(' _.-\n\r').lower()
                if not re.search(r'\bokay\b',label((gx,gy,gw,gh))) or not re.search(r'\bcancel\b',label((ox,oy,ow,oh))):continue
                return (*readings[0],(int(x+gx+gw//2),int(y+gy+gh//2)))
    raise GuardFailure('Unrecognized plural wall confirmation; no purchase')

def _offer(vision, image, resource):
    """Read only the intended currency, independent of an unaffordable other offer."""
    if resource not in ('gold','elixir'): raise GuardFailure('Unknown batch currency')
    markers,layout=currency_pair(image)
    marker=markers[resource]
    left=marker.x-marker.width//2;top=marker.y-marker.height//2
    # The four-button screenshot has extra bright pixels just below the
    # price row. Preserve the previously verified crop for five buttons.
    box=(left-155,top-2,left-2,top+26) if layout==4 else (left-155,top-4,left-2,top+34)
    from wall_price_digits import read_price
    cost=None
    try:
        cost=read_price(vision.crop(image,box))
    except GuardFailure:
        cost=None
    if cost is None:
        try:
            cost=vision.number(image,box,100000000,price=True)
        except GuardFailure:
            # The unaffordable price may be red. Isolate its fill and require both
            # OCR scales to agree. Affordability is separately checked by policy.
            c=vision.crop(image,box); m=255-cv2.inRange(c,(65,65,215),(185,185,255))
            vals=[]
            for scale in (2,3):
                t=pytesseract.image_to_string(cv2.resize(m,None,fx=scale,fy=scale),config='--psm 7 -c tessedit_char_whitelist=0123456789',timeout=8)
                t=re.sub(r'\s+','',t)
                if not re.fullmatch(r'\d{1,9}',t):raise GuardFailure('Unreadable batch price')
                vals.append(int(t))
            if vals[0]!=vals[1]:raise GuardFailure('Batch price OCR disagreement')
            cost=vals[0]
    # Verify Upgrade label in lower half, using white text shape independently of backdrop.
    ref=cv2.imread(str(ROOT/'templates'/'batch_upgrade_label.png'))
    if ref is None: raise GuardFailure('Missing batch Upgrade reference')
    mask=lambda a:cv2.inRange(a,(210,210,210),(255,255,255))
    x1,y1,x2,y2=marker.x-190,marker.y+75,marker.x+20,marker.y+165
    area=image[y1:y2,x1:x2]; search=mask(area)
    best=None
    for scale in np.arange(.88,1.25,.025):
        t=mask(cv2.resize(ref,None,fx=float(scale),fy=float(scale)))
        if t.shape[0]>search.shape[0] or t.shape[1]>search.shape[1]:continue
        _,score,_,(x,y)=cv2.minMaxLoc(cv2.matchTemplate(search,t,cv2.TM_CCOEFF_NORMED))
        if best is None or score>best[0]:best=(score,x+x1,y+y1,t.shape[1],t.shape[0])
    if best is None or best[0]<.65:raise GuardFailure('Batch Upgrade label not recognized')
    _,x,y,w,h=best
    return cost,(x,y,x+w,y+h)


def offer(vision, image, resource):
    """Pre-purchase recognition failures use existing bounded wall recovery."""
    try:
        return _offer(vision,image,resource)
    except BatchTitleFailure:
        raise
    except GuardFailure as exc:
        raise BatchTitleFailure(str(exc)) from exc
