"""Guarded installer: fall back to the existing single-wall path before spending."""
import ast
import shutil
from pathlib import Path
MARKER = '# GUI246 verified single-wall fallback'
OLD = '''            if target_count > 1:
                return self.upgrade_wall_batch(storage, selected, level, resource, unit, target_count)
            upgrade = offers[resource][1]'''
NEW = '''            # GUI246 verified single-wall fallback
            if target_count > 1:
                more = self.vision.match(selected, 'batch_upgrade_more', (830, 840, 1090, 945), .90)
                if more:
                    return self.upgrade_wall_batch(storage, selected, level, resource, unit, target_count)
                # The cheapest group may have only one remaining wall, or the
                # batch control may be unavailable. Never tap an unverified button.
                # Refresh the single-wall selection and offers before falling back.
                selected = self.snapshot('single_wall_fallback')
                self.vision.require_home(selected)
                if self.vision.wall_level(selected) != level:
                    raise GuardFailure('Wall selection changed before single-wall fallback')
                fresh_offers = self.vision.wall_offers(selected)
                if resource not in fresh_offers or fresh_offers[resource][0] != unit:
                    raise GuardFailure('Single-wall offer changed before fallback')
                offers = fresh_offers
                self.log.info('Upgrade More unavailable; verifying one %s wall at %s', resource, unit)
            upgrade = offers[resource][1]'''
def patch_source(source):
    if MARKER in source:
        return source
    if '# GUI245 isolated glyph and price count fallback' not in source:
        raise ValueError('GUI 2.4.5 must be installed first')
    if source.count(OLD) != 1:
        raise ValueError('Unexpected wall selection code; no changes made')
    a=source.index('    def _upgrade_wall_once('); b=source.index('    def upgrade_wall_batch(',a)
    part=source[a:b]
    for guard in ('self.vision.builders(selected) < 1', 'Resource balances changed before wall preview', 'check_wall_purchase(', 'self.vision.wall_dialog(current, resource)', "self.status('confirm_wall'", 'values[resource] != getattr(storage, resource) - cost', 'self.vision.wall_level(after) != target'):
        if guard not in part:
            raise ValueError('Existing purchase safety checks missing; no changes made')
    updated=source.replace(OLD,NEW,1);ast.parse(updated);return updated
if __name__=='__main__':
    p=Path(__file__).resolve().with_name('astra_bot.py');s=p.read_text(encoding='utf-8-sig');new=patch_source(s)
    if new!=s:
        backup=p.with_name('astra_bot.pre_gui246.py.bak')
        if not backup.exists():shutil.copy2(p,backup)
        tmp=p.with_suffix('.gui246.tmp');tmp.write_text(new,encoding='utf-8');tmp.replace(p)
    print('GUI 2.4.6 single-wall fallback installed; purchase verification retained.')
