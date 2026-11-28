"""Narrow recovery update for the v2.1 Astra runtime; preserves local configuration."""
import ast
from pathlib import Path
import shutil

MARKER = '# v2.2: independent recoverable farming errors'
OLD = 'except (GuardFailure, subprocess.SubprocessError, OSError, RuntimeError) as exc:'


def patch_source(source):
    if MARKER in source:
        return source
    if 'from wall_budget import exhausted, load_wall_limits' not in source:
        raise ValueError('Expected installed v2.1. No files changed.')
    # v1.8-based v2.1 lacks the v1.9 observation wrapper. Add it without
    # replacing the user's chosen menu-dismissal implementation.
    if '    def _home_storage_once(' not in source:
        signature = '    def home_storage(self, live_capacities=True):\n'
        if source.count(signature) != 1:
            raise ValueError('Unexpected storage implementation; no files changed.')
        wrapper = """    def home_storage(self, live_capacities=True):
        if self.mode != 'run' or self.wall_session:
            return self._home_storage_once(live_capacities)
        attempt = 0
        while True:
            try:
                return self._home_storage_once(live_capacities)
            except (GuardFailure, subprocess.SubprocessError, OSError, RuntimeError) as exc:
                attempt += 1
                self.log.warning('Storage recovery attempt %s: %s', attempt, exc, exc_info=True)
                time.sleep(15 if attempt % 3 == 0 else 3)

    def _home_storage_once(self, live_capacities=True):
"""
        source = source.replace(signature, wrapper, 1)
    for method, following in [('home_storage', '_home_storage_once'), ('recover_battle', 'run'), ('run', None)]:
        start = source.index('    def '+method+'(')
        end = source.index('    def '+following+'(', start+1) if following else source.index('\ndef worker(', start+1)
        chunk = source[start:end]
        if chunk.count(OLD) != 1:
            raise ValueError('Unexpected recovery code in '+method+'; no files changed.')
        # Only in observation / battle recovery, never inside the wall transaction.
        if method == 'home_storage':
            replacement = 'except Exception as exc:\n                if self.mode != \'run\' and not isinstance(exc, (GuardFailure, subprocess.SubprocessError, OSError, RuntimeError)):\n                    raise'
        else:
            replacement = 'except Exception as exc:'
        chunk = chunk.replace(OLD, replacement, 1)
        if method == 'run':
            old = '        self.exclusive()\n        self.device.connected()\n'
            new = '''        self.exclusive()
        # v2.2: independent recoverable farming errors
        if self.mode == 'run':
            while True:
                try:
                    self.device.connected()
                    break
                except Exception as exc:
                    self.log.warning('Startup ADB recovery: %s', exc, exc_info=True)
                    time.sleep(5)
        else:
            self.device.connected()
'''
            if chunk.count(old)!=1: raise ValueError('Unexpected startup code; no files changed.')
            chunk = chunk.replace(old,new,1)
            chunk = chunk.replace("self.log.warning('Recoverable battle error in %s: %s',phase,exc)", "self.log.warning('Recoverable battle error in %s: %s',phase,exc,exc_info=True)")
        elif method == 'recover_battle':
            chunk = chunk.replace("self.log.warning('Battle recovery attempt rejected: %s',exc)", "self.log.warning('Battle recovery attempt rejected: %s',exc,exc_info=True)")
        source = source[:start]+chunk+source[end:]
    ast.parse(source)
    return source


def main():
    root = Path(__file__).resolve().parent
    path = root/'astra_bot.py'
    original = path.read_text(encoding='utf-8-sig')
    updated = patch_source(original)
    if original == updated:
        print('v2.2 already installed')
        return
    backup = root/'astra_bot.pre_v22.py.bak'
    if not backup.exists(): shutil.copy2(str(path),str(backup))
    tmp = root/'astra_bot.v22.tmp'
    tmp.write_text(updated,encoding='utf-8')
    tmp.replace(path)
    print('Installed v2.2; backup:',backup)

if __name__=='__main__': main()
