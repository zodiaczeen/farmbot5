"""Fixed-resolution numeric UI glyph reader; refuses ambiguous or clipped glyphs."""
from pathlib import Path
import cv2
import numpy as np
from policy import GuardFailure


def glyphs(crop, threshold):
    mask = cv2.inRange(crop, threshold, (255,255,255))
    _, labels, stats, _ = cv2.connectedComponentsWithStats(mask)
    items = []
    for i, (x,y,w,h,area) in enumerate(stats[1:],1):
        if area < 40 or h < 16:
            continue
        if not (16 <= h <= 27 and 6 <= w <= 24 and y > 0 and y+h < crop.shape[0]):
            raise GuardFailure('Unexpected or clipped numeric glyph')
        img = (labels[y:y+h,x:x+w] == i).astype(np.uint8)
        items.append((x,y,w,h,cv2.resize(img.astype(np.float32),(20,24))))
    items.sort(key=lambda v:v[0])
    if not items or len(items)>10 or max(a[1] for a in items)-min(a[1] for a in items)>4:
        raise GuardFailure('Invalid numeric text alignment')
    return items


class DigitReader:
    def __init__(self):
        with np.load(str(Path(__file__).with_name('digits.npz')), allow_pickle=False) as data:
            self.samples=data['samples']; self.labels=data['labels']; self.widths=data['widths']

    def read(self, crop, maximum=1000000000):
        results=[]
        for threshold in ((170,190,210),(190,205,220)):
            text=''
            for x,y,w,h,glyph in glyphs(crop,threshold):
                scores=np.mean(np.abs(self.samples-glyph),axis=(1,2))+0.008*np.abs(self.widths-w)
                best=sorted((float(scores[self.labels==d].min()),d) for d in range(10))
                if best[0][0]>0.19 or best[1][0]-best[0][0]<0.035:
                    raise GuardFailure('Ambiguous numeric glyph: '+str(best[:2]))
                text+=str(best[0][1])
            results.append(text)
        if results[0]!=results[1] or int(results[0])>maximum:
            raise GuardFailure('Numeric masks disagree or value exceeds limit')
        return int(results[0])
