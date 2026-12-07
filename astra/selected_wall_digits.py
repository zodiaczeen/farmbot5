"""Verify the selected wall title by game-font shapes, not general OCR."""
from pathlib import Path
import cv2
import numpy as np
from batch_wall import BatchTitleFailure

ROOT=Path(__file__).resolve().parent


def components(mask):
    _,labels,stats,_=cv2.connectedComponentsWithStats(mask)
    parts=sorted((int(x),int(y),int(w),int(h),i) for i,(x,y,w,h,a) in enumerate(stats[1:],1)
                 if 18<=h<=49 and a>=85 and w<=60)
    return parts,labels


def shape(labels,p):
    x,y,w,h,i=p
    return cv2.resize((labels[y:y+h,x:x+w]==i).astype(np.float32),(20,24))


def _read_title_with_blue(crop, reader, max_blue, batch_prefix=False):
    """Recognize the complete fixed title, including its parentheses."""
    with np.load(str(ROOT/'selected_wall_glyphs.npz'),allow_pickle=False) as bank:
        prefix,closing=bank['prefix'],bank['closing']
        reference=bank['geometry']
    mask=cv2.inRange(crop,(100,240,240),(max_blue,255,255))
    parts,labels=components(mask)
    results=[]
    for first in parts:
        aligned=[p for p in parts if p[0]>=first[0] and -6<=p[1]-first[1]<=12 and abs(p[1]+p[3]-(first[1]+first[3]))<=8]
        if batch_prefix and len(aligned)>=10:
            # Numeric level and closing parenthesis are full-height glyphs.
            # Ignore small disconnected scenery components between them.
            aligned=aligned[:10]+[p for p in aligned[10:]
                 if p[3]>=first[3]-4 and abs(p[1]-first[1])<=5]
        for n in (1,2):
            run=aligned[:11+n]
            if len(run)!=11+n:continue
            # Verify the literal ten-glyph prefix and closing parenthesis.
            distances=[float(np.mean(abs(shape(labels,p)-ref))) for p,ref in zip(run[:10],prefix)]
            if max(distances)>.20 or np.mean(distances)>.105:continue
            if np.mean(abs(shape(labels,run[-1])-closing))>.17:continue
            heights=np.array([p[3] for p in run]);scale=float(np.median(heights[:10]/reference[:,3]))
            if not .7<=scale<=1.4:continue
            # Validate letter positions and alignment as well as individual shapes.
            xscale=(run[9][0]-run[0][0])/(reference[9,0]-reference[0,0])
            if not .7<=xscale<=1.4:continue
            for a,b in zip(run[:10],reference):
                if abs((a[0]-run[0][0])-(b[0]-reference[0,0])*xscale)>8 or abs((a[1]-run[0][1])-(b[1]-reference[0,1])*scale)>7:break
            else:
                if any(abs(p[1]-run[0][1])>6 or abs(p[3]-run[0][3])>7 for p in run[10:]):continue
                if any(not 0<=q[0]-(p[0]+p[2])<=26*scale for p,q in zip(run[9:],run[10:])):continue
                # A batch suffix or another connected glyph on the same line is not a single selection.
                if len(run)<len(aligned):
                    q=aligned[len(run)];last=run[-1]
                    if q[0]-(last[0]+last[2])<18*scale and abs(q[1]-last[1])<16:continue
                digits=[]
                for p in run[10:-1]:
                    scores=np.mean(abs(reader.samples-shape(labels,p)),axis=(1,2))
                    ranked=sorted((float(scores[reader.labels==d].min()),d) for d in range(10))
                    if ranked[0][0]>.19 or ranked[1][0]-ranked[0][0]<.035:break
                    digits.append(str(ranked[0][1]))
                if len(digits)==n and digits[0]!='0':results.append(int(''.join(digits)))
    if len(results)!=1:raise BatchTitleFailure('Selected wall title glyphs missing or ambiguous')
    return results[0]


def read_title(crop, reader, batch_prefix=False):
    last_err = None
    for max_blue in (196, 220):
        try:
            return _read_title_with_blue(crop, reader, max_blue, batch_prefix=batch_prefix)
        except BatchTitleFailure as exc:
            last_err = exc
    raise last_err


def selected_level(vision,image):
    # Separate the builder-list and closed-list UI layouts. Supercell shifted the
    # builder-open Wall (Level N) title down to y=680..755 while keeping legacy y=585..655.
    if vision.builder_list(image):
        boxes=((480,680,935,755),(480,585,935,655))
        found=[]
        last_err=None
        for box in boxes:
            try:
                found.append(read_title(vision.crop(image,box),vision.digits))
            except BatchTitleFailure as exc:
                last_err=exc
        unique=set(found)
        if len(unique)==1:
            return next(iter(unique))
        if len(unique)>1:
            raise BatchTitleFailure('Selected wall title glyphs ambiguous across builder-open layouts')
        raise last_err or BatchTitleFailure('Selected wall title glyphs missing or ambiguous')
    return read_title(vision.crop(image,(740,680,1180,755)),vision.digits)


def read_selected(bot,frame,attempts=3):
    import time
    for i in range(attempts):
        try:return frame,bot.vision.wall_level(frame)
        except BatchTitleFailure as exc:
            if i+1==attempts:raise
            bot.log.warning('Selected wall recognition retry %s/%s: %s',i+1,attempts,exc)
            time.sleep(.5)
            frame=bot.snapshot('selected_wall_retry')
