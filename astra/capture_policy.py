"""Keep error evidence, not the routine PNG capture history."""
import re
from datetime import datetime
from pathlib import Path

ERROR_LABELS = frozenset(('failure', 'error', 'timeout', 'battle_recovery',
    'batch_title_retry', 'wall_search_limit', 'wall_search_bottom',
    'loot_results_unverified', 'loot_results_accounting_error'))


def keep_capture(label):
    if not label:
        return False
    label = str(label).lower()
    return label in ERROR_LABELS or bool(re.search(r'(?:^|_)(?:error|failed|failure|timeout|unverified|retry)(?:_|$)', label))


def save_error_frame(bot, frame, label):
    """Best effort; missing disk space must not block game navigation."""
    try:
        import cv2
        path = bot.capture_dir / (datetime.now().strftime('%Y%m%d_%H%M%S_%f') + '_' + label + '.png')
        if cv2.imwrite(str(path), frame):
            bot.log.info('CAPTURE %s', path)
        else:
            bot.log.warning('Error capture not saved: %s', path)
    except Exception as exc:
        bot.log.warning('Error capture not saved: %s', exc)


STANDARD = re.compile(r'^\d{8}_\d{6}_\d{6}_(?P<label>[a-zA-Z0-9_-]+)\.png$', re.I)
LEGACY = re.compile(r'^emulator-\d+_(?P<label>[a-zA-Z0-9_-]+)_\d{8}_\d{6}_\d{6}\.png$', re.I)


def cleanup_captures(root):
    """Only delete generated routine PNGs inside captures; never traverse symlinks."""
    root = Path(root)
    if not root.is_dir() or root.is_symlink():
        return 0, 0, []
    count = size = 0
    errors = []
    dirs = [root] + [p for p in root.iterdir() if p.is_dir() and not p.is_symlink() and re.fullmatch(r'emulator-\d+', p.name)]
    for directory in dirs:
        for path in directory.iterdir():
            if path.is_symlink() or not path.is_file():
                continue
            m = STANDARD.fullmatch(path.name) or LEGACY.fullmatch(path.name)
            if not m or keep_capture(m.group('label')):
                continue
            try:
                n = path.stat().st_size
                path.unlink()
                count += 1
                size += n
            except OSError as exc:
                errors.append(str(exc))
    return count, size, errors
