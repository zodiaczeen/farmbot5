"""Install error-only capture retention on GUI 2.4.6; preserve other code."""
import ast
import shutil
from pathlib import Path
from capture_policy import cleanup_captures

MARKER = '# GUI247 error-only captures'


def replace_once(source, old, new):
    if source.count(old) != 1:
        raise ValueError('Unexpected source; update rejected: ' + old[:70])
    return source.replace(old, new, 1)


def patch_engine(s):
    if MARKER in s:
        return s
    if '# GUI246 verified single-wall fallback' not in s:
        raise ValueError('Install GUI 2.4.6 first')
    s = replace_once(s, '''        if label:
            filename = '{}_{}.png'.format(datetime.now().strftime('%Y%m%d_%H%M%S_%f'), label)
            path = self.capture_dir / filename
            path.write_bytes(data)
            self.log.info('CAPTURE %s', path)
''', '''        # GUI247 error-only captures
        from capture_policy import keep_capture
        if keep_capture(label):
            filename = '{}_{}.png'.format(datetime.now().strftime('%Y%m%d_%H%M%S_%f'), label)
            path = self.capture_dir / filename
            try:
                path.write_bytes(data)
                self.log.info('CAPTURE %s', path)
            except OSError as exc:
                self.log.warning('Error capture not saved: %s', exc)
''')
    ast.parse(s)
    return s


def patch_worker(s):
    if MARKER in s:
        return s
    s = replace_once(s, '''        delta.update(combat_delta(loot,bonus,self.combat_duration()))
        self.stats_result_seen=self.record_stats(('battle',self.stats_battle),delta)
''', '''        delta.update(combat_delta(loot,bonus,self.combat_duration()))
        self.stats_result_seen=self.record_stats(('battle',self.stats_battle),delta)
        # GUI247 error-only captures
        if loot is None or bonus is None or not self.stats_result_seen:
            from capture_policy import save_error_frame
            save_error_frame(self,frame,'loot_results_unverified')
''')
    s = replace_once(s, '''            try:
                import cv2
                from datetime import datetime
                path=self.capture_dir/(datetime.now().strftime('%Y%m%d_%H%M%S_%f')+'_loot_results.png')
                if cv2.imwrite(str(path),frame):self.log.info('CAPTURE %s',path)
            except Exception as exc:self.log.warning('Result capture not saved: %s',exc)
            try:self.account_result(frame,found)
            except Exception as exc:self.log.warning('Result accounting failed; continuing recovery: %s',exc)
''', '''            try:self.account_result(frame,found)
            except Exception as exc:
                self.log.warning('Result accounting failed; continuing recovery: %s',exc)
                from capture_policy import save_error_frame
                save_error_frame(self,frame,'loot_results_accounting_error')
''')
    ast.parse(s)
    return s


def main():
    root=Path(__file__).resolve().parent
    changes=[]
    for name,patch in [('astra_bot.py',patch_engine),('farmbot_worker.py',patch_worker)]:
        p=root/name;old=p.read_text(encoding='utf-8-sig');new=patch(old)
        changes.append((p,old,new))
    # Validate both files before writing either.
    for p,old,new in changes:
        if old!=new:
            backup=p.with_suffix('.pre_gui247.bak')
            if not backup.exists():shutil.copy2(p,backup)
            tmp=p.with_suffix('.gui247.tmp');tmp.write_text(new,encoding='utf-8');tmp.replace(p)
    count,size,errors=cleanup_captures(root/'captures')
    print('GUI 2.4.7: removed {} routine captures ({:.1f} MiB). Error evidence retained.'.format(count,size/1048576))
    for error in errors:print('Cleanup warning:',error)


if __name__=='__main__':main()
