"""FarmBot 7 Native C++ D3D11 + NVENC Worker Bridge (Zero Python Pixel Copies).

Supervises `bin/farmbot7_nvenc.exe` behind an A/B switch:
- Same-adapter monitors (RTX HDMI Monitor 2): 100% GPU-to-GPU zero-copy DXGI -> NVENC.
- Cross-adapter Optimus monitors (Intel UHD Laptop Screen): Direct DXGI staging -> RTX NVENC.
- True 0-restart instant on-demand IDR keyframes via stdin JSON {"cmd":"idr"}.
- Live bitrate reconfiguration via stdin JSON {"cmd":"bitrate","kbps":N}.
- Emits the exact 5-byte [!BI key_flag, ts_ms] + Annex-B packet format expected by VideoBroadcastHub & Android APK.
"""
import json
import os
import struct
import subprocess
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
ABOVE_NORMAL_PRIORITY_CLASS = 0x00008000


def find_native_worker_exe():
    """Locate compiled farmbot7_nvenc.exe in repo or packaged install."""
    candidates = [
        HERE / 'bin' / 'farmbot7_nvenc.exe',
        HERE.parent / 'bin' / 'farmbot7_nvenc.exe',
    ]
    for p in candidates:
        if p.is_file():
            return str(p)
    return ''


def native_worker_available():
    return os.name == 'nt' and bool(find_native_worker_exe())


class NativeNvencWorker:
    """Thread-safe controller for one running farmbot7_nvenc.exe GPU worker process."""

    def __init__(self, monitor_idx, width, height, fps=60, bitrate_kbps=14000,
                 codec='hevc', gop=60, is_lan=True, device_name='', hwnd=0):
        exe = find_native_worker_exe()
        if not exe:
            raise RuntimeError('farmbot7_nvenc.exe not found')
        self.exe = exe
        self.monitor_idx = int(monitor_idx)
        self.hwnd = int(hwnd or 0)
        self.device_name = str(device_name or '').strip()
        if not self.hwnd and not self.device_name:
            try:
                import fast_capture as _fc
                mons = _fc.list_monitors()
                if 0 <= self.monitor_idx < len(mons):
                    self.device_name = str(mons[self.monitor_idx].get('device') or '')
            except Exception:
                pass
        self.width = int(width)
        self.height = int(height)
        self.fps = max(15, min(120, int(fps)))
        self.bitrate_kbps = max(400, min(60000, int(bitrate_kbps)))
        self.active_codec = 'hevc' if str(codec).lower() in ('hevc', 'h265') else 'h264'
        self.gop = max(15, int(gop))
        self.is_lan = bool(is_lan)

        self.backend = f'nvenc_d3d11_{self.active_codec}'
        self.adapter = ''
        self.cap_adapter = ''
        self.zero_copy = False
        self.last_error = ''
        self.idr_req_to_out_ms = 0.0
        self.closed = False
        self._lock = threading.Lock()
        self._ready_ev = threading.Event()
        self._last_idr_at = 0.0
        self._latest_stats = {}

        cmd = [
            exe,
            '--monitor', str(self.monitor_idx),
            '--width', str(self.width),
            '--height', str(self.height),
            '--fps', str(self.fps),
            '--bitrate', str(self.bitrate_kbps),
            '--gop', str(self.gop),
            '--codec', self.active_codec,
            '--lan', '1' if self.is_lan else '0',
        ]
        if self.hwnd > 0:
            cmd.extend(['--hwnd', str(self.hwnd)])
        elif self.device_name:
            cmd.extend(['--device', self.device_name])
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            creationflags=CREATE_NO_WINDOW | ABOVE_NORMAL_PRIORITY_CLASS,
        )
        self._stderr_thread = threading.Thread(target=self._read_stderr, daemon=True)
        self._stderr_thread.start()

        if not self._ready_ev.wait(timeout=3.5):
            err = self.last_error or 'Timed out waiting for farmbot7_nvenc.exe ready handshake'
            self.close()
            raise RuntimeError(err)
        if self.last_error and not self.adapter:
            err = self.last_error
            self.close()
            raise RuntimeError(err)

    def _read_stderr(self):
        try:
            for raw in self.proc.stderr:
                line = raw.decode('utf-8', errors='replace').strip()
                if not line or not line.startswith('{'):
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                mtype = msg.get('type')
                if mtype == 'ready':
                    with self._lock:
                        self.backend = str(msg.get('backend') or self.backend)
                        self.active_codec = str(msg.get('codec') or self.active_codec)
                        self.adapter = str(msg.get('adapter') or '')
                        self.cap_adapter = str(msg.get('cap_adapter') or '')
                        self.zero_copy = bool(msg.get('zero_copy', False))
                    self._ready_ev.set()
                elif mtype == 'stats':
                    with self._lock:
                        self._latest_stats = msg
                        self.idr_req_to_out_ms = float(msg.get('idr_req_to_out_ms') or self.idr_req_to_out_ms)
                elif mtype == 'error':
                    with self._lock:
                        self.last_error = str(msg.get('error') or 'Native worker error')
                    self._ready_ev.set()
        except Exception:
            pass
        finally:
            self._ready_ev.set()

    def latest_stats(self):
        with self._lock:
            return dict(self._latest_stats)

    def _send_cmd(self, obj):
        if self.closed or self.proc.poll() is not None:
            return False
        try:
            payload = (json.dumps(obj) + '\n').encode('utf-8')
            with self._lock:
                if self.proc.stdin:
                    self.proc.stdin.write(payload)
                    self.proc.stdin.flush()
                    return True
        except OSError:
            pass
        return False

    def force_keyframe(self, min_interval_s=0.35):
        """S1: Request a TRUE 0-restart instant hardware IDR keyframe from NVENC."""
        now = time.monotonic()
        with self._lock:
            if now - self._last_idr_at < float(min_interval_s):
                return False
            self._last_idr_at = now
        return self._send_cmd({'cmd': 'idr'})

    def reconfigure_bitrate(self, kbps):
        """Live NVENC bitrate update without restarting the encoder."""
        kbps = max(400, min(60000, int(kbps)))
        self.bitrate_kbps = kbps
        return self._send_cmd({'cmd': 'bitrate', 'kbps': kbps})

    def _read_exact(self, n):
        buf = bytearray()
        stream = self.proc.stdout
        while len(buf) < n and not self.closed:
            chunk = stream.read(n - len(buf))
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf) if len(buf) == n else None

    def packets(self):
        """Yield [!BI key_flag, ts_ms] + Annex-B bitstream packets (matching H264Encoder contract)."""
        while not self.closed:
            hdr = self._read_exact(13)
            if hdr is None:
                break
            au_len, flags, pts_ms, cap_10us, enc_10us = struct.unpack('>IBIHH', hdr)
            if au_len == 0 or au_len > 16 * 1024 * 1024:
                continue
            payload = self._read_exact(au_len)
            if payload is None:
                break
            key_flag = 1 if (flags & 1) else 0
            yield struct.pack('!BI', key_flag, pts_ms & 0xFFFFFFFF) + payload

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self._send_cmd({'cmd': 'stop'})
        except Exception:
            pass
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=1.0)
        except Exception:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=0.6)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
        for s in (self.proc.stdout, self.proc.stderr):
            try:
                if s:
                    s.close()
            except Exception:
                pass
