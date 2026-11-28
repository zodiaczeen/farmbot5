"""Install source-checked engine updates, preserving local configuration."""
from pathlib import Path
import ast
import shutil
from install_v21 import patch_source as v21
from install_v22 import patch_source as v22

def patch_source(source):
    source=v22(v21(source))
    if '# GUI2 golden loot' not in source:
        old='        # The two lines immediately below Available Loot; DE is never included.\n'
        if source.count(old)!=1:raise ValueError('Unrecognized loot reader; engine unchanged')
        source=source.replace(old,'''        # GUI2 golden loot: the displayed total already includes the 2x multiplier.
        from loot_color import anchor, read_golden
        location = anchor(image)
        if location is not None:
            gold, elixir, _ = read_golden(image, self.vision.digits, location)
            return gold, elixir
'''+old,1)
    ast.parse(source)
    return source

if __name__=='__main__':
    path=Path(__file__).resolve().with_name('astra_bot.py')
    old=path.read_text(encoding='utf-8-sig'); new=patch_source(old)
    if old!=new:
        backup=path.with_name('astra_bot.pre_gui2.py.bak')
        if not backup.exists():shutil.copy2(path,backup)
        tmp=path.with_suffix('.gui2.tmp');tmp.write_text(new,encoding='utf-8');tmp.replace(path)
    print('Engine updated: v2.1 budgets, v2.2 recovery, golden loot recognition. Settings unchanged.')
