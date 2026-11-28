"""Verify fixed-layout building filters by glyph shapes, not OCR text."""
from functools import lru_cache
from pathlib import Path
import time
import cv2
import numpy as np
from policy import GuardFailure
from batch_wall import BatchTitleFailure

ROOT = Path(__file__).resolve().parent
LABELS = {
    'resource': (672,153,882,195), 'type': (672,323,790,367),
    'sorting': (672,596,848,646), 'max': (723,679,892,721),
    'min': (1000,679,1165,721), 'permanent': (1254,514,1455,555),
}
CLEAR = [(685,220,925,300), (960,220,1200,300), (1235,220,1475,300),
         (685,390,925,470), (960,390,1200,470), (1235,390,1475,470),
         (685,495,925,575), (960,495,1200,575)]
PERMANENT = (1235,495,1475,575)
COST_MAX = (685,660,925,740)
COST_MIN = (960,660,1200,740)

@lru_cache(maxsize=1)
def templates():
    with np.load(str(ROOT/'filter_labels.npz'), allow_pickle=False) as data:
        return {k: data[k].copy() for k in LABELS}

def mask(image):
    return cv2.inRange(image,(210,210,210),(255,255,255))

def verified_dialog(image):
    if not isinstance(image,np.ndarray) or image.shape != (1080,1920,3):
        return False
    for key,(x,y,X,Y) in LABELS.items():
        region=mask(image[y-8:Y+8,x-8:X+8])
        score=cv2.minMaxLoc(cv2.matchTemplate(region,templates()[key],cv2.TM_CCOEFF_NORMED))[1]
        if not np.isfinite(score) or score < .78:
            return False
    return True

def read_dialog(bot):
    for i in range(3):
        frame=bot.snapshot()
        if bot.vision.building_filters(frame): return frame
        if i<2: time.sleep(.35)
    raise BatchTitleFailure('Building filter dialog not verified')

def set_filter(bot, frame, box, desired, reason):
    for _ in range(3):
        if bot.vision.selected_filter(frame,box)==desired:
            return frame
        # Every tap follows a fresh verified modal frame, never an OCR guess.
        x,y,X,Y=box
        bot.device.tap((x+X)//2,(y+Y)//2,reason)
        frame=read_dialog(bot)
    if bot.vision.selected_filter(frame,box)!=desired:
        raise BatchTitleFailure('Filter did not change: '+reason)
    return frame

def configure_filters(bot):
    frame=read_dialog(bot)
    for box in CLEAR:
        frame=set_filter(bot,frame,box,False,'clear selected building filter')
    frame=set_filter(bot,frame,PERMANENT,True,'show permanent buildings only')
    frame=set_filter(bot,frame,COST_MIN,True,'sort upgrades by minimum cost')
    frame=read_dialog(bot)
    if (not bot.vision.selected_filter(frame,COST_MIN) or
        bot.vision.selected_filter(frame,COST_MAX) or
        not bot.vision.selected_filter(frame,PERMANENT) or
        any(bot.vision.selected_filter(frame,b) for b in CLEAR)):
        raise BatchTitleFailure('Unable to verify minimum-cost permanent filters')
    return frame

def dismiss_verified_filters(bot):
    # Dismiss only recognized navigation screens; no purchase actions here.
    frame=read_dialog(bot)
    bot.device.tap(1645,40,'dismiss verified building filters')
    return bot.wait_for(bot.vision.builder_list,'unfiltered building list')

def prepare_wall_filters(bot):
    try:
        configure_filters(bot)
        dismiss_verified_filters(bot)
    except BatchTitleFailure as exc:
        bot.snapshot('building_filter_error')
        # Unwind a verified modal/list before the existing bounded pre-confirm retry.
        frame=bot.snapshot()
        if bot.vision.building_filters(frame):
            frame=dismiss_verified_filters(bot)
        if bot.vision.builder_list(frame):
            bot.device.tap(1890,35,'close verified building list before retry')
            bot.wait_for(bot.vision.home,'home after filter recovery')
        elif not bot.vision.home(frame):
            raise GuardFailure('Unrecognized screen during filter recovery; no blind input') from exc
        raise
