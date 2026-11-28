"""Apply a narrow, source-checked patch to v1.8 or v1.9 + v2.0."""
from pathlib import Path
import ast
import shutil

ROOT = Path(__file__).resolve().parent


def patch_source(source):
    if 'from wall_budget import exhausted, load_wall_limits' in source:
        return source
    def replace(old, new):
        nonlocal source
        if source.count(old) != 1:
            raise ValueError('Unexpected version: cannot uniquely locate ' + repr(old[:100]))
        source = source.replace(old, new, 1)
    replace('from input_regions import match_region, sample_region\n',
            'from input_regions import match_region, sample_region\nfrom wall_budget import exhausted, load_wall_limits\n')
    replace("                    self.wall_batch_limit = limit - completed\n", "                    if exhausted(storage, self.instance, self.config):\n                        reason = 'below_configured_wall_minimums'\n                        break\n                    self.wall_batch_limit = limit - completed\n")
    replace("                        upgraded = self.upgrade_wall(storage)\n                        if not upgraded:\n                            break\n", "                        if exhausted(storage, self.instance, self.config):\n                            self.status('wall_resources_exhausted', storage=asdict(storage))\n                            break\n                        upgraded = self.upgrade_wall(storage)\n                        if not upgraded:\n                            self.status('wall_candidate_blocked', reason='Selected wall unaffordable but exhaustion not verified', storage=asdict(storage))\n                            if self.config.get('wall_minimums', {}).get(self.instance['serial']):\n                                raise GuardFailure('Wall candidate unaffordable; configured minimums not exhausted. Check other wall groups or update minimums.')\n                            break\n")
    replace("    return config\n\n\ndef main():", "    config['wall_minimums'] = load_wall_limits(ROOT / 'wall_limits.json', serials)\n    return config\n\n\ndef main():")
    ast.parse(source)
    return source


def main():
    path = ROOT / 'astra_bot.py'
    source = path.read_text(encoding='utf-8-sig')
    updated = patch_source(source)
    if updated == source:
        print('v2.1 wall-budget patch already installed')
        return
    backup = ROOT / 'astra_bot.pre_v21.py.bak'
    if not backup.exists():
        shutil.copy2(str(path), str(backup))
    temporary = path.with_suffix('.v21.tmp')
    temporary.write_text(updated, encoding='utf-8')
    temporary.replace(path)
    print('Installed v2.1. Backup:', backup)

if __name__ == '__main__':
    main()
