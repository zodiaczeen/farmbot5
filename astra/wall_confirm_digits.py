"""Read the isolated yellow target-level digits on verified wall dialogs."""
import re
import cv2
import numpy as np
from batch_wall import BatchTitleFailure


def target_glyphs(crop, reader):
    values=[]
    for low in ((0,140,200),(0,160,220)):
        mask=cv2.inRange(crop,low,(140,255,255))
        _,labels,stats,_=cv2.connectedComponentsWithStats(mask)
        parts=sorted((int(x),int(y),int(w),int(h),i) for i,(x,y,w,h,a) in enumerate(stats[1:],1) if h>=20 and a>=85)
        if len(parts)<2:
            raise BatchTitleFailure('Missing confirmation level glyphs')
        run=[parts[-1]]
        for p in reversed(parts[:-1]):
            if run[0][0]-(p[0]+p[2])>12:break
            run.insert(0,p)
        if not 1<=len(run)<=2 or len(run)==len(parts):
            raise BatchTitleFailure('Cannot isolate confirmation level')
        # Digits must end immediately before the verified question mark.
        if crop.shape[1]-(run[-1][0]+run[-1][2])>12:
            raise BatchTitleFailure('Confirmation digit position not verified')
        digits=[]
        for x,y,w,h,i in run:
            if not (8<=w<=40 and 25<=h<=45):
                raise BatchTitleFailure('Unexpected confirmation digit geometry')
            glyph=cv2.resize((labels[y:y+h,x:x+w]==i).astype(np.float32),(20,24))
            scores=np.mean(np.abs(reader.samples-glyph),axis=(1,2))
            ranked=sorted((float(scores[reader.labels==d].min()),d) for d in range(10))
            if ranked[0][0]>.19 or ranked[1][0]-ranked[0][0]<.035:
                raise BatchTitleFailure('Ambiguous confirmation level glyph')
            digits.append(str(ranked[0][1]))
        if digits[0]=='0':raise BatchTitleFailure('Invalid confirmation level')
        values.append(int(''.join(digits)))
    if values[0]!=values[1]:raise BatchTitleFailure('Confirmation digit masks disagree')
    return values[0]


def verified_level(text, check, crop, reader):
    pattern=r'Upgrade Wall to Level\s+([0-9A-Za-z&]{1,2})'
    matches=[re.fullmatch(pattern,t.strip(),re.I) for t in (text,check)]
    if not all(matches):raise BatchTitleFailure('Unexpected wall confirmation title: {!r} / {!r}'.format(text,check))
    numeric=[int(m[1]) for m in matches if m[1].isdigit()]
    if len(numeric)==2 and numeric[0]==numeric[1] and 1<=numeric[0]<=99:return numeric[0]
    # A disagreement between two valid numeric readings is not an ambiguity
    # we resolve by guessing. Require a numeric OCR reading AND glyph evidence.
    if len(numeric)!=1:raise BatchTitleFailure('Wall confirmation level OCR disagrees: {!r} / {!r}'.format(text,check))
    value=target_glyphs(crop,reader)
    if value!=numeric[0]:raise BatchTitleFailure('Wall confirmation glyph and OCR disagree')
    return value
