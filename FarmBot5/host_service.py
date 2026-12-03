"""Standalone lightweight Windows background supervisor for FarmBot Host (decoupled from FarmBot5.exe).

Runs quietly under pythonw.exe (~20 MB RAM, zero Qt/Chromium overhead) so your Android APK
stays connected 24/7 even when the desktop GUI window is completely closed.
Automatically restarts host.py if it exits unexpectedly, and writes a PID file for clean shutdown.
"""
import argparse
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def _port_open(port: int) -> bool:
    try:
        with socket.socket() as sock:
            sock.settimeout(0.4)
            return sock.connect_ex(('127.0.0.1', int(port))) == 0
    except OSError:
        return False


def _rotate_log(path: Path, max_bytes: int = 5 * 1024 * 1024):
    try:
        if path.is_file() and path.stat().st_size > max_bytes:
            prev = path.with_suffix(path.suffix + '.1')
            if prev.exists():
                prev.unlink()
            path.replace(prev)
    except OSError:
        pass


def main():
    p = argparse.ArgumentParser(description='FarmBot 6 Standalone Background Host Supervisor')
    p.add_argument('--root', default=str(HERE.parent / 'astra'))
    p.add_argument('--python', default=sys.executable)
    p.add_argument('--port', type=int, default=8765)
    args = p.parse_args()

    root = Path(args.root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    host_script = HERE / 'host.py'
    log_path = root / 'farmbot5_host.log'
    stop_flag = root / 'farmbot_service_stop'
    pid_file = root / 'farmbot_service.pid'

    # If a host is already healthy on this port, do not spawn a duplicate instance.
    if _port_open(args.port):
        return 0

    try:
        stop_flag.unlink()
    except OSError:
        pass
    try:
        pid_file.write_text(str(os.getpid()), encoding='utf-8')
    except OSError:
        pass

    py_exe = args.python
    # Use console python.exe (not pythonw.exe) for the child host.py so stdout/stderr pipe cleanly to log_path
    if py_exe.lower().endswith('pythonw.exe'):
        cand = str(Path(py_exe).with_name('python.exe'))
        if Path(cand).is_file():
            py_exe = cand

    try:
        while not stop_flag.exists():
            _rotate_log(log_path)
            with open(log_path, 'a', encoding='utf-8') as log_fh:
                log_fh.write(f'\n--- FarmBot Background Host Service starting ({time.strftime("%Y-%m-%d %H:%M:%S")}) ---\n')
                log_fh.flush()
                proc = subprocess.Popen(
                    [py_exe, '-u', str(host_script), '--root', str(root), '--python', py_exe, '--port', str(args.port)],
                    cwd=str(root),
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                    creationflags=CREATE_NO_WINDOW,
                )
                while proc.poll() is None:
                    if stop_flag.exists():
                        try:
                            proc.terminate()
                            proc.wait(timeout=5)
                        except Exception:
                            try:
                                proc.kill()
                            except Exception:
                                pass
                        break
                    time.sleep(1.0)
            if stop_flag.exists():
                break
            time.sleep(2.5)
    finally:
        try:
            pid_file.unlink()
        except OSError:
            pass
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
