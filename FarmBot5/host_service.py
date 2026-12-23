"""Standalone lightweight Windows background supervisor for FarmBot Host (decoupled from FarmBot5.exe).

Runs quietly under pythonw.exe (~20 MB RAM, zero Qt/Chromium overhead) so your Android APK
stays connected 24/7 even when the desktop GUI window is completely closed.
Automatically restarts host.py if it exits unexpectedly, and writes a PID file for clean shutdown.
"""
import argparse
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def _is_pid_alive(pid: int) -> bool:
    """Return True if a Windows/POSIX process with this PID is currently running."""
    if not pid or pid <= 0 or pid == os.getpid():
        return False
    if os.name == 'nt':
        try:
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            h = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not h:
                return False
            try:
                code = ctypes.c_ulong(0)
                if ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code)):
                    return code.value == STILL_ACTIVE
                return True
            finally:
                ctypes.windll.kernel32.CloseHandle(h)
        except Exception:
            return False
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def _other_supervisor_alive(pid_file: Path) -> bool:
    try:
        if pid_file.is_file():
            raw = pid_file.read_text(encoding='utf-8').strip()
            if raw.isdigit():
                return _is_pid_alive(int(raw))
    except OSError:
        pass
    return False


def _is_farmbot_running_on_port(port: int) -> bool:
    """Return True ONLY if a genuine FarmBot Host is answering /api/health on this port."""
    try:
        req = urllib.request.Request(f'http://127.0.0.1:{int(port)}/api/health', method='GET')
        with urllib.request.urlopen(req, timeout=1.0) as resp:
            if resp.status != 200:
                return False
            data = json.loads(resp.read().decode('utf-8', errors='replace'))
            return isinstance(data, dict) and bool(data.get('ok')) and bool(data.get('host_id') or data.get('version'))
    except Exception:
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


def _record_supervisor_event(root: Path, event_code: str, severity: str = 'info', outcome: str = '', details=None):
    """Append a structured v3 supervisor event (working dir, data root, child exits, bind conflicts)."""
    try:
        if str(HERE) not in sys.path:
            sys.path.insert(0, str(HERE))
        import telemetry_journal as tj
        j = tj.TelemetryJournal(root / 'session_reports' / 'journals', component='host_service')
        j.record_event(
            run_id='supervisor',
            operation='service',
            event_code=event_code,
            severity=severity,
            outcome=outcome,
            details=details or {},
            sync_fsync=True,
        )
    except Exception:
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

    # Flag divergent requested vs launcher-configured root in supervisor journal
    try:
        l_cfg = Path(os.environ.get('LOCALAPPDATA', '')) / 'FarmBot5' / 'launcher.json'
        cfg_root = ''
        if l_cfg.is_file():
            cfg_root = str(json.loads(l_cfg.read_text(encoding='utf-8')).get('engine_root') or '')
        divergent = bool(cfg_root and Path(cfg_root).resolve() != root)
        _record_supervisor_event(
            root,
            'service_start',
            severity='warn' if divergent else 'info',
            outcome='divergent_root' if divergent else 'ok',
            details={
                'service_mode': 'background_supervisor',
                'port': int(args.port),
                'divergent_root': divergent,
                'cwd_matches_root': Path.cwd().resolve() == root,
            },
        )
    except Exception:
        pass

    # Exit early ONLY if another live host_service.py supervisor is already active.
    # If FarmBot5.exe currently holds port 8765 without a supervisor, STAY ALIVE and monitor
    # so we automatically take over the instant the desktop window closes!
    if _other_supervisor_alive(pid_file):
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
            # If port is busy (either FarmBot5.exe desktop host or another app), keep monitoring
            # instead of exiting permanently!
            try:
                with socket.socket() as _s:
                    _s.settimeout(0.4)
                    busy = (_s.connect_ex(('127.0.0.1', int(args.port))) == 0)
            except OSError:
                busy = False
            if busy:
                if _is_farmbot_running_on_port(args.port):
                    time.sleep(10.0)
                    continue
                try:
                    with open(log_path, 'a', encoding='utf-8') as log_fh:
                        log_fh.write(f'[{time.strftime("%Y-%m-%d %H:%M:%S")}] Port {args.port} occupied by non-FarmBot process; retrying in 5s...\n')
                except OSError:
                    pass
                time.sleep(5.0)
                continue
            _rotate_log(log_path)
            with open(log_path, 'a', encoding='utf-8') as log_fh:
                log_fh.write(f'\n--- FarmBot Background Host Service starting ({time.strftime("%Y-%m-%d %H:%M:%S")}) ---\n')
                log_fh.flush()
                proc = subprocess.Popen(
                    [py_exe, '-u', str(host_script), '--root', str(root), '--python', py_exe,
                     '--port', str(args.port), '--supervised'],
                    cwd=str(root),
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                    creationflags=CREATE_NO_WINDOW,
                )
                # The host observes the same stop flag and waits for its workers.
                rc = proc.wait()
                _record_supervisor_event(
                    root,
                    'child_exit',
                    severity='info' if (rc == 0 or stop_flag.exists()) else 'error',
                    outcome='clean_stop' if stop_flag.exists() else f'exit_code_{rc}',
                    details={'exit_code': int(rc), 'port': int(args.port), 'restart_scheduled': not stop_flag.exists()},
                )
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
