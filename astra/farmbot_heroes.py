"""Pet-independent portrait matching, with optional calibrated alternatives."""
from pathlib import Path

BUILTIN = {'Barbarian King':'farm_hero_king', 'Archer Queen':'farm_hero_queen',
           'Grand Warden':'farm_hero_warden','Dragon Duke':'farm_hero_fourth'}
BUILTIN_FACE = {'Royal Champion':'farm_hero_champion'}
LEGACY = {'Barbarian King':'king.png','Archer Queen':'queen.png','Grand Warden':'warden.png',
          'Dragon Duke':'duke.png','Royal Champion':'champion.png','Minion Prince':'minion.png'}

def pet_free_crop(image):
    # Reference portraits in v2.2 are 46x50; the badge occupies their upper-left corner.
    # Keep the lower 58% of the reference so a changed pet cannot affect the score.
    return image[int(image.shape[0]*.42):,:].copy()

def match_face(image, template, threshold=.89, box=(0,925,1920,1080)):
    import cv2, numpy as np
    x1,y1,x2,y2=box; patch=image[y1:y2,x1:x2]
    if template is None or min(template.shape[:2])<12 or template.shape[0]>patch.shape[0] or template.shape[1]>patch.shape[1]: return None
    if float(template.std())<8: return None
    scores=cv2.matchTemplate(patch,template,cv2.TM_CCOEFF_NORMED)
    _,score,_,(x,y)=cv2.minMaxLoc(scores)
    if not np.isfinite(score) or score<threshold: return None
    h,w=template.shape[:2]; actual=patch[y:y+h,x:x+w]
    if float(np.abs(actual.astype('float32')-template.astype('float32')).mean())>37: return None
    # Reject greyed-out cards. A verified color match must have visible chroma.
    sat=cv2.cvtColor(actual,cv2.COLOR_BGR2HSV)[:,:,1]
    if float(np.mean(sat))<35: return None
    return (x+x1+w//2,y+y1+h//2,float(score))

def references(root, serial, profile):
    import cv2
    root=Path(root); result=[]
    for hero,name in BUILTIN.items():
        path=root/'templates'/(name+'.png')
        if path.is_file():
            im=cv2.imread(str(path))
            if im is not None: result.append((hero,pet_free_crop(im),profile['hero_confidence'],name))
    for hero,name in BUILTIN_FACE.items():
        path=root/'templates'/(name+'.png')
        if path.is_file():
            im=cv2.imread(str(path))
            if im is not None:
                threshold=min(profile['hero_confidence'], .88)
                result.append((hero,im,threshold,name))
                for scale in (.94, 1.06):
                    crop=cv2.resize(im,None,fx=scale,fy=scale,interpolation=cv2.INTER_AREA if scale<1 else cv2.INTER_LINEAR)
                    if min(crop.shape[:2])>=16:
                        result.append((hero,crop,threshold,f'{name} {scale}'))
    # Legacy references may contain a pet icon, hero level or card border.
    # Keep the original reference and add a central face-only crop for alternate heroes.
    for hero,name in LEGACY.items():
        path=next((p for p in (root.parent/name,root/'templates'/name,root/name) if p.is_file()),None)
        if path is None: continue
        im=cv2.imread(str(path))
        if im is None: continue
        threshold=max(.85,profile['hero_confidence'])
        result.append((hero,im,threshold,name))
        if hero in ('Minion Prince','Royal Champion'):
            h,w=im.shape[:2]
            face=im[round(h*.34):round(h*.73),round(w*.18):round(w*.87)].copy()
            if min(face.shape[:2])>=16:
                for scale in (1.,.85,1.15,.70,1.30):
                    crop=cv2.resize(face,None,fx=scale,fy=scale,interpolation=cv2.INTER_AREA if scale<1 else cv2.INTER_LINEAR)
                    if min(crop.shape[:2])>=16:
                        result.append((hero,crop,threshold,name+' face '+str(scale)))
    for ref in profile['hero_refs']:
        path=root/'farmbot_profiles'/serial/'refs'/ref['file']
        im=cv2.imread(str(path)) if path.is_file() else None
        if im is not None: result.append((ref['hero'],im,profile['hero_confidence'],ref['file']))
    return result

def find_heroes(image, refs):
    hits=[]
    for hero,template,threshold,name in refs:
        found=match_face(image,template,threshold)
        if found: hits.append((hero,template,threshold,name,*found))
    hits.sort(key=lambda x:x[-1],reverse=True)
    result=[]
    for item in hits:
        if not any(item[0]==other[0] or abs(item[4]-other[4])<65 for other in result): result.append(item)
    return sorted(result,key=lambda h:h[4])


def find_siege_card(image, box=(0, 880, 1920, 1080)):
    """Detect ANY active Clash of Clans Siege Machine / Clan Castle card (Troop Launcher,
    Log Launcher, Siege Barracks, Battle Blimp, Stone Slammer, Wall Wrecker, Flame Flinger,
    Battle Drill) by its unique cyan/turquoise card frame — works with or without CC troops
    and automatically ignores greyed-out deployed cards, heroes, troops, and spells."""
    import cv2, numpy as np
    if image is None or image.size == 0:
        return None
    h_img, w_img = image.shape[:2]
    x1, y1, x2, y2 = box
    x1, y1 = max(0, int(x1)), max(0, int(y1))
    x2, y2 = min(w_img, int(x2)), min(h_img, int(y2))
    patch = image[y1:y2, x1:x2]
    if patch.size == 0:
        return None
    hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
    # Active Siege/CC cards uniquely use bright cyan/turquoise (H 86-103, S>=120, V>=130).
    # Greyed-out deployed cards have S<40 and are automatically rejected.
    mask = cv2.inRange(hsv, np.array([86, 120, 130]), np.array([103, 255, 255]))
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (7, 7))
    closed = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)
    num, _, stats, _ = cv2.connectedComponentsWithStats(closed)
    scale = w_img / 1920.0
    min_w = max(35, int(65 * scale))
    max_w = int(175 * scale)
    min_h = max(45, int(95 * scale))
    min_area = max(900, int(2800 * (scale ** 2)))
    best = None
    for i in range(1, num):
        bx, by, bw, bh, area = (int(stats[i, k]) for k in (
            cv2.CC_STAT_LEFT, cv2.CC_STAT_TOP, cv2.CC_STAT_WIDTH, cv2.CC_STAT_HEIGHT, cv2.CC_STAT_AREA))
        if bw < min_w or bw > max_w or bh < min_h or area < min_area:
            continue
        # Confirm top 28% of the card is cyan and NOT purple (rules out Freeze/Ice spells & heroes)
        top_h = max(4, int(bh * 0.28))
        top_cyan = float(np.count_nonzero(mask[by:by + top_h, bx:bx + bw])) / max(1, top_h * bw)
        raw_cyan = float(np.count_nonzero(mask[by:by + bh, bx:bx + bw])) / max(1, bw * bh)
        top_hsv = hsv[by:by + max(4, int(bh * 0.22)), bx:bx + bw]
        purple = cv2.inRange(top_hsv, np.array([115, 70, 60]), np.array([165, 255, 255]))
        purple_pct = float(np.count_nonzero(purple)) / max(1, purple.size)
        if top_cyan < 0.28 or raw_cyan < 0.22 or purple_pct > 0.25:
            continue
        score = top_cyan * 0.6 + raw_cyan * 0.4
        cx = x1 + bx + bw // 2
        # Tap upper-center of the card so we select the siege without hitting the bottom-right switch arrow
        cy = min(y1 + by + int(bh * 0.42), int(980 * (h_img / 1080.0)))
        if best is None or score > best[2]:
            best = (cx, cy, float(score))
    return best
