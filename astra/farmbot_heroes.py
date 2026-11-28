"""Pet-independent portrait matching, with optional calibrated alternatives."""
from pathlib import Path

BUILTIN = {'Barbarian King':'farm_hero_king', 'Archer Queen':'farm_hero_queen',
           'Grand Warden':'farm_hero_warden','Dragon Duke':'farm_hero_fourth'}
BUILTIN_FACE = {'Royal Champion':'farm_hero_champion'}
LEGACY = {'Barbarian King':'king.png','Archer Queen':'queen.png','Grand Warden':'warden.png',
          'Dragon Duke':'duke.png','Royal Champion':'champion.png','Minion Prince':'minion.png'}

def pet_free_crop(image):
    # Reference portraits in v2.2 are 46x50; the badge occupies their upper-left corner.
    # Keep the lower 58% of the reference so a changed pet cannot affect the score.
    return image[int(image.shape[0]*.42):,:].copy()

def match_face(image, template, threshold=.89, box=(0,925,1920,1080)):
    import cv2, numpy as np
    x1,y1,x2,y2=box; patch=image[y1:y2,x1:x2]
    if template is None or min(template.shape[:2])<12 or template.shape[0]>patch.shape[0] or template.shape[1]>patch.shape[1]: return None
    if float(template.std())<8: return None
    scores=cv2.matchTemplate(patch,template,cv2.TM_CCOEFF_NORMED)
    _,score,_,(x,y)=cv2.minMaxLoc(scores)
    if not np.isfinite(score) or score<threshold: return None
    h,w=template.shape[:2]; actual=patch[y:y+h,x:x+w]
    if float(np.abs(actual.astype('float32')-template.astype('float32')).mean())>37: return None
    # Reject greyed-out cards. A verified color match must have visible chroma.
    sat=cv2.cvtColor(actual,cv2.COLOR_BGR2HSV)[:,:,1]
    if float(np.mean(sat))<35: return None
    return (x+x1+w//2,y+y1+h//2,float(score))

def references(root, serial, profile):
    import cv2
    root=Path(root); result=[]
    for hero,name in BUILTIN.items():
        path=root/'templates'/(name+'.png')
        if path.is_file():
            im=cv2.imread(str(path))
            if im is not None: result.append((hero,pet_free_crop(im),profile['hero_confidence'],name))
    for hero,name in BUILTIN_FACE.items():
        path=root/'templates'/(name+'.png')
        if path.is_file():
            im=cv2.imread(str(path))
            if im is not None:
                threshold=min(profile['hero_confidence'], .88)
                result.append((hero,im,threshold,name))
                for scale in (.94, 1.06):
                    crop=cv2.resize(im,None,fx=scale,fy=scale,interpolation=cv2.INTER_AREA if scale<1 else cv2.INTER_LINEAR)
                    if min(crop.shape[:2])>=16:
                        result.append((hero,crop,threshold,f'{name} {scale}'))
    # Legacy references may contain a pet icon, hero level or card border.
    # Keep the original reference and add a central face-only crop for alternate heroes.
    for hero,name in LEGACY.items():
        path=next((p for p in (root.parent/name,root/'templates'/name,root/name) if p.is_file()),None)
        if path is None: continue
        im=cv2.imread(str(path))
        if im is None: continue
        threshold=max(.85,profile['hero_confidence'])
        result.append((hero,im,threshold,name))
        if hero in ('Minion Prince','Royal Champion'):
            h,w=im.shape[:2]
            face=im[round(h*.34):round(h*.73),round(w*.18):round(w*.87)].copy()
            if min(face.shape[:2])>=16:
                for scale in (1.,.85,1.15,.70,1.30):
                    crop=cv2.resize(face,None,fx=scale,fy=scale,interpolation=cv2.INTER_AREA if scale<1 else cv2.INTER_LINEAR)
                    if min(crop.shape[:2])>=16:
                        result.append((hero,crop,threshold,name+' face '+str(scale)))
    for ref in profile['hero_refs']:
        path=root/'farmbot_profiles'/serial/'refs'/ref['file']
        im=cv2.imread(str(path)) if path.is_file() else None
        if im is not None: result.append((ref['hero'],im,profile['hero_confidence'],ref['file']))
    return result

def find_heroes(image, refs):
    hits=[]
    for hero,template,threshold,name in refs:
        found=match_face(image,template,threshold)
        if found: hits.append((hero,template,threshold,name,*found))
    hits.sort(key=lambda x:x[-1],reverse=True)
    result=[]
    for item in hits:
        if not any(item[0]==other[0] or abs(item[4]-other[4])<65 for other in result): result.append(item)
    return sorted(result,key=lambda h:h[4])
