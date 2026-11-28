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


MAX_CAPTURES_PER_DEVICE = 30


def prune_capture_dir(directory, max_files=MAX_CAPTURES_PER_DEVICE):
    """Keep only the newest `max_files` generated PNG captures in `directory`."""
    directory = Path(directory)
    if not directory.is_dir() or directory.is_symlink() or max_files <= 0:
        return 0
    matched = []
    for path in directory.iterdir():
        if path.is_symlink() or not path.is_file():
            continue
        if STANDARD.fullmatch(path.name) or LEGACY.fullmatch(path.name):
            try:
                matched.append((path.stat().st_mtime, path))
            except OSError:
                continue
    if len(matched) <= max_files:
        return 0
    matched.sort(key=lambda item: item[0], reverse=True)
    removed = 0
    for _, old_path in matched[max_files:]:
        try:
            old_path.unlink()
            removed += 1
        except OSError:
            pass
    return removed


def save_error_frame(bot, frame, label):
    """Best effort; missing disk space must not block game navigation."""
    try:
        import cv2
        path = bot.capture_dir / (datetime.now().strftime('%Y%m%d_%H%M%S_%f') + '_' + label + '.png')
        if cv2.imwrite(str(path), frame):
            bot.log.info('CAPTURE %s', path)
            prune_capture_dir(bot.capture_dir)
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
