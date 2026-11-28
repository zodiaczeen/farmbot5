"""Install the single-wall confirmation OCR fix on GUI 2.4.7."""
import ast
import shutil
from pathlib import Path
OLD = "        title = re.fullmatch(r'Upgrade Wall to Level\\s+(\\d{1,2})', text, re.I)\n        if not title:\n            raise GuardFailure('Unexpected confirmation title: {!r}'.format(text))\n        crop = cv2.cvtColor(self.crop(image, (header[0], header[1], right, header[3])), cv2.COLOR_BGR2GRAY)\n        check = pytesseract.image_to_string(cv2.resize(crop, None, fx=3, fy=3),\n                                             config='--psm 7', timeout=8).strip()\n        other = re.fullmatch(r'Upgrade Wall to Level\\s+(\\d{1,2})', check, re.I)\n        if not other or other[1] != title[1]:\n            raise GuardFailure('Wall confirmation level OCR disagrees: {!r} / {!r}'.format(text, check))\n"
NEW = "        from wall_confirm_digits import verified_level\n        color = self.crop(image, (header[0], header[1], right, header[3]))\n        crop = cv2.cvtColor(color, cv2.COLOR_BGR2GRAY)\n        check = pytesseract.image_to_string(cv2.resize(crop, None, fx=3, fy=3),\n                                             config='--psm 7', timeout=8).strip()\n        target = verified_level(text, check, color, self.digits)\n"
def patch_vision(s):
    if NEW in s and 'return target, cost' in s:return s
    if s.count(OLD)!=1 or s.count('return int(title[1]), cost')!=1:raise ValueError('Unknown vision.py; update rejected')
    s=s.replace(OLD,NEW,1).replace('return int(title[1]), cost','return target, cost',1)
    ast.parse(s)
    return s

def patch_engine(s):
    marker='# GUI248 retain failed single-wall confirmation'
    if marker in s:return s
    old="            except Exception:\n                self.close_wall_dialog()\n                raise\n"
    new="            except Exception:\n                # GUI248 retain failed single-wall confirmation\n                from capture_policy import save_error_frame\n                if 'preview' in locals():\n                    save_error_frame(self, current if 'current' in locals() else preview, 'wall_confirmation_error')\n                self.close_wall_dialog()\n                raise\n"
    if '# GUI247 error-only captures' not in s or s.count(old)!=1:raise ValueError('Unknown engine; install GUI 2.4.7 first')
    s=s.replace(old,new,1);ast.parse(s);return s

def main():
    root=Path(__file__).resolve().parent
    changes=[]
    for name,patcher in [('vision.py',patch_vision),('astra_bot.py',patch_engine)]:
        p=root/name;old=p.read_text(encoding='utf-8-sig');new=patcher(old);changes.append((p,old,new))
    for p,old,new in changes:
        if old!=new:
            backup=p.with_suffix('.pre_gui248.bak')
            if not backup.exists():shutil.copy2(p,backup)
            temp=p.with_suffix('.gui248.tmp');temp.write_text(new,encoding='utf-8');temp.replace(p)
    print('GUI 2.4.8: verified wall confirmation digit fallback installed')
if __name__=='__main__':main()
