"""Read-only ADB capture utility; never sends touch input."""
import argparse
import hashlib
import json
import subprocess
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--serial', default='emulator-5554')
    parser.add_argument('--adb', default=r'C:\adb\adb.exe')
    parser.add_argument('--label', default='screen')
    parser.add_argument('--manifest', action='store_true')
    args = parser.parse_args()
    if args.manifest:
        files = [ROOT.parent / 'twobot.py'] + list(ROOT.parent.glob('*.png'))
        hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
        destination = ROOT / 'original_assets.sha256.json'
        if destination.exists():
            raise SystemExit('Baseline already exists; refusing to overwrite it.')
        destination.write_text(json.dumps(hashes, indent=2), encoding='utf-8')
        print('Recorded {} original-file hashes'.format(len(hashes)))
        return
    result = subprocess.run([args.adb, '-s', args.serial, 'exec-out', 'screencap', '-p'],
                            capture_output=True, timeout=30, check=True)
    if not result.stdout.startswith(b'\x89PNG\r\n\x1a\n'):
        raise SystemExit('ADB did not return a PNG')
    from PIL import Image
    directory = ROOT / 'captures'
    directory.mkdir(exist_ok=True)
    safe_label = ''.join(c for c in args.label if c.isalnum() or c in '-_')
    safe_serial = ''.join(c for c in args.serial if c.isalnum() or c in '-_')
    destination = directory / '{}_{}_{}.png'.format(
        safe_serial, safe_label, datetime.now().strftime('%Y%m%d_%H%M%S_%f'))
    destination.write_bytes(result.stdout)
    with Image.open(str(destination)) as screenshot:
        screenshot.verify()
    print(destination)


if __name__ == '__main__':
    main()
