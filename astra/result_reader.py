"""Recognize the battle result button without depending on the original home.png."""
from functools import lru_cache
from pathlib import Path
import re
import cv2
import numpy as np
import pytesseract
from vision import Match

ROOT = Path(__file__).resolve().parent

def label_mask(bgr):
    im = cv2.resize(bgr, (240, 100))
    hsv = cv2.cvtColor(im, cv2.COLOR_BGR2HSV)
    return cv2.inRange(hsv, (0, 0, 210), (179, 65, 255))

@lru_cache(maxsize=1)
def reference():
    image = cv2.imread(str(ROOT / 'templates' / 'result_return_label.png'))
    if image is None:
        raise RuntimeError('Missing result_return_label.png')
    return label_mask(image)[10:80, 45:195]

@lru_cache(maxsize=2)
def context_reference(name):
    return cv2.imread(str(ROOT / 'templates' / ('result_'+name+'_mask.png')), cv2.IMREAD_GRAYSCALE)

def visual_context(image,x,y,bw,bh):
    """Use two independent result-specific labels, not loot OCR or the battle background."""
    h,w=image.shape[:2]; cx=x+bw/2; cy=y+bh/2
    for name,lo,hi,dy,threshold in (
        ('got',(0,0,160),(179,100,255),(-5.5,-3.7),.64),
        ('expended',(5,90,140),(35,255,255),(-2.7,-1.4),.74)):
        ref=context_reference(name)
        if ref is None:return False
        roi=image[max(0,int(cy+dy[0]*bh)):min(h,int(cy+dy[1]*bh)),
                  max(0,int(cx-.9*bw)):min(w,int(cx+.9*bw))]
        if not roi.size:return False
        mask=cv2.inRange(cv2.cvtColor(roi,cv2.COLOR_BGR2HSV),lo,hi)
        scores=[]
        for factor in (.85,.95,1.,1.05,1.15):
            sx=factor*bw/225; sy=factor*bh/93
            t=cv2.resize(ref,(max(1,round(ref.shape[1]*sx)),max(1,round(ref.shape[0]*sy))),interpolation=cv2.INTER_NEAREST)
            if t.shape[0]<=mask.shape[0] and t.shape[1]<=mask.shape[1]:
                scores.append(float(cv2.matchTemplate(mask,t,cv2.TM_CCOEFF_NORMED).max()))
        if max(scores,default=0)<threshold:return False
    return True

def result_control(image):
    h,w = image.shape[:2]
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, (35,75,100), (85,255,255))
    mask[:int(h*.56)] = 0
    mask[int(h*.98):] = 0
    mask[:,:int(w*.27)] = 0
    mask[:,int(w*.73):] = 0
    _,_,stats,_ = cv2.connectedComponentsWithStats(mask)
    for x,y,bw,bh,a in stats[1:]:
        if not (.10*w<=bw<=.24*w and .06*h<=bh<=.20*h and 1.7<=bw/bh<=3.6 and a>=.60*bw*bh):
            continue
        button = label_mask(image[y:y+bh,x:x+bw])
        score = float(cv2.matchTemplate(button,reference(),cv2.TM_CCOEFF_NORMED).max())
        if not np.isfinite(score) or score<.70:
            continue
        # Require battle-specific context, not merely a similarly coloured button.
        contexts = [image[max(0,y-int(4.6*bh)):y-int(.6*bh),
                          max(0,x-int(.4*bw)):min(w,x+int(1.4*bw))],
                    image[int(h*.15):y, int(w*.15):int(w*.85)]]
        verified = visual_context(image,x,y,bw,bh)
        if verified:
            return Match(int(x+bw//2),int(y+bh//2),score,int(bw),int(bh))
        for context in contexts:
            gray = cv2.cvtColor(context, cv2.COLOR_BGR2GRAY)
            if gray.shape[0]>450:
                gray=cv2.resize(gray,None,fx=.8,fy=.8)
            try:
                text = pytesseract.image_to_string(gray,config='--psm 11',timeout=6).lower()
            except RuntimeError:
                continue
            text = re.sub(r'[^a-z]+',' ',text)
            if ('troops expended' in text or 'you got' in text or
                ('expended' in text and 'bonus' in text and 'got' in text)):
                verified = True
                break
        if not verified:
            continue
        return Match(int(x+bw//2),int(y+bh//2),score,int(bw),int(bh))
    return None
