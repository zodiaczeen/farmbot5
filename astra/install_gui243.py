"""Install the adaptive storage schedule without replacing the engine."""
import ast
import shutil
from pathlib import Path

MARKER = '# GUI243 adaptive storage checks'
OLD = '            refreshed = since_check >= interval or near_full or bool(cycles and completed >= cycles)\n'
NEW = '''            # GUI243 adaptive storage checks: keep the existing early-refresh guards.
            from storage_schedule import storage_interval_for
            adaptive_interval = storage_interval_for(storage, interval)
            refreshed = since_check >= adaptive_interval or near_full or bool(cycles and completed >= cycles)
'''

def patch_source(source):
    if MARKER in source:
        return source
    if source.count(OLD) != 1:
        raise ValueError('Unknown storage schedule; engine unchanged.')
    if 'near_full = ' not in source or 'potential_gold += loot[0]' not in source:
        raise ValueError('Expected previous storage safety checks; engine unchanged.')
    updated = source.replace(OLD, NEW, 1)
    ast.parse(updated)
    return updated

if __name__ == '__main__':
    path = Path(__file__).resolve().with_name('astra_bot.py')
    old = path.read_text(encoding='utf-8-sig')
    new = patch_source(old)
    if old != new:
        backup = path.with_name('astra_bot.pre_gui243.py.bak')
        if not backup.exists():
            shutil.copy2(path, backup)
        tmp = path.with_suffix('.gui243.tmp')
        tmp.write_text(new, encoding='utf-8')
        tmp.replace(path)
    print('Adaptive storage checks installed; profiles and statistics unchanged.')
