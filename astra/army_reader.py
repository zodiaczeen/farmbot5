"""Visible non-purple troop badges and known hero portrait references."""
import cv2
import numpy as np
from pathlib import Path
from policy import GuardFailure

ROOT = Path(__file__).resolve().parent

def troop_badges(image):
    reference = cv2.imread(str(ROOT/'count_x.png'), 0)
    if reference is None:
        raise GuardFailure('Missing shared count badge template')
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    result = []
    for threshold in (195, 170):
        mask = cv2.inRange(image[910:975], (threshold,)*3, (255,)*3)
        scores = cv2.matchTemplate(mask, reference, cv2.TM_CCOEFF_NORMED)
        for _ in range(50):
            _, score, _, (x,y) = cv2.minMaxLoc(scores)
            if score < .66:
                break
            scores[max(0,y-13):y+14,max(0,x-21):x+22] = -1
            y += 910
            if x < 25 or x+45 >= image.shape[1]:
                continue
            # Require a visible number next to x and colored active header.
            digit = mask[y-910-2:y-910+22,x+15:x+43] if y>=912 else mask[:22,x+15:x+43]
            if np.count_nonzero(digit) < 35:
                continue
            patch=hsv[y:y+15,x-25:x-8]
            hue,sat,val=np.median(patch,axis=(0,1))
            if (112 <= hue <= 145 and sat > 85) or sat < 45:
                continue
            # The original UI may put a donated icon immediately left of x.
            if not any(abs(x+7-p[0])<30 for p in result):
                result.append((int(x+7),943))
    return sorted(result)

def hero_slots(vision, image):
    """Locate the four observed hero portraits, independently of slot position."""
    found=[]
    for name in ('farm_hero_king','farm_hero_queen','farm_hero_warden','farm_hero_fourth'):
        hit=vision.match(image,name,(0,925,1920,1080),.88)
        if hit:
            found.append((name,hit))
    return sorted(found,key=lambda v:v[1].x)

def has_health_bar(image,x):
    hsv=cv2.cvtColor(image[885:922,max(0,x-54):min(1920,x+54)],cv2.COLOR_BGR2HSV)
    # Match green (high HP), yellow/orange (mid HP), and red (low HP) health bars (V can be ~124 on active/dimmed bars).
    green=cv2.inRange(hsv,(35,175,95),(95,255,255))
    orange=cv2.inRange(hsv,(8,185,95),(30,255,255))
    red1=cv2.inRange(hsv,(0,185,95),(7,255,255))
    red2=cv2.inRange(hsv,(170,185,95),(180,255,255))
    mask=cv2.bitwise_or(cv2.bitwise_or(green,orange),cv2.bitwise_or(red1,red2))
    _,_,stats,_=cv2.connectedComponentsWithStats(mask)
    return any(w>=14 and 4<=h<=15 and a>=48 and w>=h*1.5 for _,_,w,h,a in stats[1:])
