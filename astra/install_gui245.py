"""Install price-derived fallback only on the known GUI 2.4.4 batch engine."""
import ast, shutil
from pathlib import Path
MARKER='# GUI245 isolated glyph and price count fallback'
def patch_source(s):
    if MARKER in s:return s
    if '# GUI244 verified batch title retries' not in s:raise ValueError('GUI 2.4.4 must be installed first')
    a=s.index('    def upgrade_wall_batch(');b=s.index('\n    def scout(',a)
    part=s[a:b]
    if part.count('read_selection(self, frame)')!=3 or part.count('read_selection(self,frame)')!=1:
        raise ValueError('Unexpected batch count call sites; no change')
    if 'shown_cost != cost' not in part or 'values!=expected' not in part or 'dialog(self.snapshot())' not in part:
        raise ValueError('Purchase verification missing; no change')
    part=part.replace('read_selection(self, frame)','read_selection(self, frame, resource=resource, unit=unit)').replace('read_selection(self,frame)','read_selection(self,frame, resource=resource, unit=unit)')
    part=part.replace('        from batch_wall import selection, control, dialog, offer, read_selection','        '+MARKER+'\n        from batch_wall import selection, control, dialog, offer, read_selection',1)
    updated=s[:a]+part+s[b:];ast.parse(updated);return updated
if __name__=='__main__':
    p=Path(__file__).resolve().with_name('astra_bot.py');s=p.read_text(encoding='utf-8-sig');new=patch_source(s)
    if new!=s:
        backup=p.with_name('astra_bot.pre_gui245.py.bak')
        if not backup.exists():shutil.copy2(p,backup)
        tmp=p.with_suffix('.gui245.tmp');tmp.write_text(new,encoding='utf-8');tmp.replace(p)
    print('GUI 2.4.5 batch count recognition installed; final purchase checks retained.')
