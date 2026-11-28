"""Read the boosted golden scouting HUD without interpreting the multiplier as loot."""
from pathlib import Path
from functools import lru_cache
import cv2
from policy import GuardFailure

ROOT=Path(__file__).resolve().parent

def yellow(image, variant=0):
    hsv=cv2.cvtColor(image,cv2.COLOR_BGR2HSV)
    return cv2.inRange(hsv, ((18,120,190),(20,100,180))[variant], (40,255,255))

@lru_cache(maxsize=1)
def reference():
    im=cv2.imread(str(ROOT/'templates'/'golden_loot_title.png'))
    if im is None:raise GuardFailure('Golden loot title reference missing')
    return yellow(im)[:, :149]  # Loot Available prefix; no event multiplier

def anchor(image):
    # Search only the upper-left HUD. Template is text-only, not scenery.
    region=image[:min(280,image.shape[0]),:min(560,image.shape[1])]
    mask=yellow(region)
    ref=reference();best=(0,None)
    for scale in tuple(i/100 for i in range(70,151,5)):
        t=cv2.resize(ref,None,fx=scale,fy=scale,interpolation=cv2.INTER_NEAREST)
        if t.shape[0]>mask.shape[0] or t.shape[1]>mask.shape[1]:continue
        _,score,_,(x,y)=cv2.minMaxLoc(cv2.matchTemplate(mask,t,cv2.TM_CCOEFF_NORMED))
        if score>best[0]:best=(score,(x,y,scale))
    return best[1] if best[0]>=.69 else None

def read_golden(image,reader,location=None):
    loc=location or anchor(image)
    if loc is None:raise GuardFailure('Golden loot HUD not verified')
    x,y,s=loc
    # Relative to the title crop (79,40). Cake and multiplier badge are outside the numeric
    # run; stop at a large gap or a non-numeric component. Refuse clipped rows.
    values=[]
    for dy in (31,88,144):
        x1=max(0,round(x-3*s)); x2=min(image.shape[1],round(x+205*s))
        y1=round(y+dy*s);y2=round(y+(dy+40)*s)
        if y1<0 or y2>image.shape[0]:raise GuardFailure('Golden loot row clipped')
        crop=image[y1:y2,x1:x2]
        votes=[]
        for variant in (0,1):
            m=yellow(crop,variant)
            # Exclude cake badge / trailing multiplier. A legitimate number has
            # aligned glyphs separated only by small intra-number gaps.
            n,labels,stats,_=cv2.connectedComponentsWithStats(m)
            items=sorted((int(a),int(b),int(w),int(h),i) for i,(a,b,w,h,area) in enumerate(stats[1:],1) if area>=30*s*s and 16*s<=h<=27*s and 5*s<=w<=24*s and b>0 and b+h<m.shape[0])
            run=[]
            for a,b,w,h,i in items:
                if not run:
                    if a>15*s:continue
                elif a-(run[-1][0]+run[-1][2])>15*s or abs(b-run[0][1])>4*s:break
                run.append((a,b,w,h,i))
            if not run:raise GuardFailure('Golden loot digit run missing')
            clean=m.copy();clean[:]=0
            for *_,i in run:clean[labels==i]=255
            clean=cv2.resize(clean,None,fx=1/s,fy=1/s,interpolation=cv2.INTER_NEAREST)
            votes.append(reader.read(cv2.cvtColor(clean,cv2.COLOR_GRAY2BGR),100000000))
        if votes[0]!=votes[1]:raise GuardFailure('Golden loot masks disagree')
        values.append(votes[0])
    return tuple(values)
