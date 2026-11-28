"""Verify a battle-ending prompt from its text and paired controls."""
import re
import cv2
import pytesseract

def confirmation_point(image):
    h,w=image.shape[:2]
    crop=image[int(h*.23):int(h*.84),int(w*.28):int(w*.84)]
    gray=cv2.cvtColor(crop,cv2.COLOR_BGR2GRAY)
    _,bw=cv2.threshold(gray,150,255,cv2.THRESH_BINARY)
    text=pytesseract.image_to_string(bw,config='--psm 11',timeout=8).lower()
    text=re.sub(r'[^a-z]+',' ',text)
    if any(word in text for word in ('gems','upgrade','builder','purchase','buy')):
        return None
    retreat=('order to retreat' in text and 'army will be defeated' in text)
    end=('end the battle' in text or 'end this battle' in text or 'end battle' in text or 'end the fight now' in text)
    if not (retreat or (end and ('are you sure' in text or 'chief' in text))):
        return None
    hsv=cv2.cvtColor(image,cv2.COLOR_BGR2HSV)
    def boxes(lo,hi):
        mask=cv2.inRange(hsv,lo,hi)
        mask[:int(h*.48)]=0;mask[int(h*.85):]=0
        mask[:,:int(w*.28)]=0;mask[:,int(w*.83):]=0
        _,_,stats,_=cv2.connectedComponentsWithStats(mask)
        return [(x,y,bw,bh) for x,y,bw,bh,a in stats[1:] if .10*w<=bw<=.25*w and .06*h<=bh<=.20*h and a>=.60*bw*bh]
    greens=boxes((35,75,100),(85,255,255)); oranges=boxes((5,80,120),(28,255,255))
    for gx,gy,gw,gh in greens:
        for ox,oy,ow,oh in oranges:
            if ox+ow<gx and abs(gy-oy)<.03*h and .75<gw/ow<1.25 and .75<gh/oh<1.25:
                return (int(gx+gw/2),int(gy+gh/2))
    return None
