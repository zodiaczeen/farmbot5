"""Guarded, idempotent engine patch for pre-purchase wall title recovery."""
import ast
import shutil
from pathlib import Path
MARKER='# GUI244 verified batch title retries'

def patch_source(source):
    if MARKER in source:
        return source
    start=source.index('    def upgrade_wall_batch(')
    end=source.index('\n    def scout(',start)
    region=source[start:end]
    replacements={
        'from batch_wall import selection, control, dialog, offer':'from batch_wall import selection, control, dialog, offer, read_selection',
        'observed_level, count = selection(self.vision, frame)':'frame, observed_level, count = read_selection(self, frame)',
        'new_level, new_count = selection(self.vision, frame)':'frame, new_level, new_count = read_selection(self, frame)',
        'new_level,new_count=selection(self.vision,frame)':'frame,new_level,new_count=read_selection(self,frame)',
    }
    for old,new in replacements.items():
        expected=2 if old.startswith('observed_level') else 1
        if region.count(old)!=expected:raise ValueError('Unexpected batch implementation; engine unchanged: '+old)
        region=region.replace(old,new)
    if 'shown_cost != cost' not in region or "self.status('confirm_wall_batch'" not in region or 'values!=expected' not in region:
        raise ValueError('Expected purchase safety checks missing; engine unchanged')
    updated=source[:start]+region+source[end:]
    old='    def upgrade_wall(self, storage):\n'
    if updated.count(old)!=1:raise ValueError('Unknown wall entry point; engine unchanged')
    wrapper='''    def upgrade_wall(self, storage):
        # GUI244 verified batch title retries: only pre-confirm title errors.
        from batch_wall import BatchTitleFailure
        for attempt in range(3):
            try:
                return self._upgrade_wall_once(storage)
            except BatchTitleFailure as exc:
                if (attempt == 2 or getattr(self, 'transaction_pending', False)
                        or not getattr(self, 'profile', {}).get('recovery', True)):
                    raise
                self.log.warning('Recovering pre-confirm wall selection %s/3: %s', attempt+1, exc)
                self.deselect()
                fresh = self.home_storage(live_capacities=False)
                if fresh != storage:
                    raise GuardFailure('Wall recovery balances/builders changed; inspect before retry')
        raise GuardFailure('Wall selection recovery exhausted')

    def _upgrade_wall_once(self, storage):
'''
    updated=updated.replace(old,wrapper,1)
    ast.parse(updated)
    return updated

if __name__=='__main__':
    path=Path(__file__).resolve().with_name('astra_bot.py')
    old=path.read_text(encoding='utf-8-sig');new=patch_source(old)
    if new!=old:
        backup=path.with_name('astra_bot.pre_gui244.py.bak')
        if not backup.exists():shutil.copy2(path,backup)
        tmp=path.with_suffix('.gui244.tmp');tmp.write_text(new,encoding='utf-8');tmp.replace(path)
    print('Verified batch title recovery installed; purchase safety checks retained.')
