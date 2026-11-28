"""Add a single optional pause hook before deciding the next farming operation."""
import ast
from pathlib import Path
import shutil
from install_gui2 import patch_source as previous
MARKER='# GUI22 pause boundary'
def patch_source(source):
    source=previous(source)
    if MARKER not in source:
        old='            decision = decide(storage)\n'
        if source.count(old)!=1:raise ValueError('Unrecognized farming decision loop; no file changed')
        new='''            # GUI22 pause boundary: discard stale cached balances after manual control.
            hook = getattr(type(self), 'pause_boundary', None)
            if hook is not None:
                resumed = hook(self, storage)
                if resumed is not None:
                    storage = resumed
                    since_check = 0
                    potential_gold = potential_elixir = 0
            decision = decide(storage)
'''
        source=source.replace(old,new,1)
    ast.parse(source)
    return source
if __name__=='__main__':
    path=Path(__file__).resolve().with_name('astra_bot.py')
    old=path.read_text(encoding='utf-8-sig');new=patch_source(old)
    if new!=old:
        backup=path.with_name('astra_bot.pre_gui22.py.bak')
        if not backup.exists():shutil.copy2(path,backup)
        temp=path.with_suffix('.gui22.tmp');temp.write_text(new,encoding='utf-8');temp.replace(path)
    print('GUI 2.2 engine boundary installed; existing settings preserved.')
