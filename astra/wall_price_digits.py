"""Independent glyph recognition for currency-anchored wall prices."""
import cv2
from policy import GuardFailure
from result_digits import read_mask


def read_price(crop):
    groups = [
        [cv2.inRange(crop,(t,t,t),(255,255,255)) for t in (200,210,220,230)],
        [cv2.inRange(crop,(t,t,215),(185,185,255)) for t in (65,80,95)],
    ]
    found=[]
    for masks in groups:
        values=[]
        for mask in masks:
            try:
                value=read_mask(mask,bonus=True)
            except ValueError:
                continue
            if not 0 < value <= 100000000:
                raise GuardFailure('Wall price outside supported range')
            values.append(value)
        if len(set(values))>1:
            raise GuardFailure('Wall price glyph masks disagree')
        if len(values)>=2:
            found.append(values[0])
    if len(set(found))>1:
        raise GuardFailure('Wall price colors disagree')
    return found[0] if found else None
