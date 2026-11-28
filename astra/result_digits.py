"""Read outlined game digits, using the existing independent glyph reference bank."""
from functools import lru_cache
import cv2
import numpy as np
from digit_reader import DigitReader
from loot_color import yellow

@lru_cache(maxsize=1)
def bank():
    return DigitReader()

def read_mask(mask, bonus=False):
    height,width=mask.shape
    _,labels,stats,_=cv2.connectedComponentsWithStats(mask)
    items=[]
    for i,(x,y,w,h,area) in enumerate(stats[1:],1):
        if h < height*(.34 if bonus else .39) or area < height*height*.025:continue
        if not (h <= height*.76 and .20*h <= w <= 1.10*h and y>0 and y+h<height and x>0 and x+w<width):
            raise ValueError('Unexpected or clipped result glyph')
        g=cv2.resize((labels[y:y+h,x:x+w]==i).astype(np.float32),(20,24))
        items.append((int(x),int(y),int(w),int(h),g))
    items.sort(key=lambda v:v[0])
    if not 1<=len(items)<=9:raise ValueError('Invalid result digit count')
    typical=float(np.median([v[3] for v in items]))
    if max(v[1] for v in items)-min(v[1] for v in items)>typical*.20:raise ValueError('Unaligned result digits')
    if width-(items[-1][0]+items[-1][2])>typical*.8:raise ValueError('Result number does not reach its right-hand anchor')
    if any(b[0]-(a[0]+a[2])>typical*.85 for a,b in zip(items,items[1:])):raise ValueError('Unexpected gap in result digits')
    d=bank();text=''
    for x,y,w,h,g in items:
        scores=np.mean(np.abs(d.samples-g),axis=(1,2))
        best=sorted((float(scores[d.labels==k].min()),k) for k in range(10))
        if best[0][0]>.19 or best[1][0]-best[0][0]<.045:raise ValueError('Ambiguous result digit: '+str(best[:2]))
        text+=str(best[0][1])
    if len(text)>1 and text[0]=='0':raise ValueError('Unexpected leading zero')
    return int(text)

def read_number(crop, bonus=False):
    """Require agreement between two masks, and reject conflicting colors."""
    found=[]
    masks_by_color=[[cv2.inRange(crop,(t,t,t),(255,255,255)) for t in ((200,210,220,230) if bonus else (210,220,235,245))]]
    if not bonus:masks_by_color.append([yellow(crop,i) for i in (0,1)])
    for masks in masks_by_color:
        votes=[]
        for mask in masks:
            try:votes.append(read_mask(mask,bonus))
            except ValueError:continue
        if len(set(votes))>1:raise ValueError('Result masks disagree')
        if len(votes)>=2:found.append(votes[0])
    if not found or len(set(found))!=1:raise ValueError('Result digits not verified')
    return found[0]
