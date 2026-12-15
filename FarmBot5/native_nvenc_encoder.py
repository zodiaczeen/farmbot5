"""FarmBot 7 Native C++ D3D11 + NVENC Worker Bridge (Zero Python Pixel Copies).

Supervises `bin/farmbot7_nvenc.exe` behind an A/B switch:
- Same-adapter monitors (RTX HDMI Monitor 2): 100% GPU-to-GPU zero-copy DXGI -> NVENC.
- Cross-adapter Optimus monitors (Intel UHD Laptop Screen): Direct DXGI staging -> RTX NVENC.
- True 0-restart instant on-demand IDR keyframes via stdin JSON {"cmd":"idr"}.
- Live bitrate reconfiguration via stdin JSON {"cmd":"bitrate","kbps":N}.
- Emits the exact 5-byte [!BI key_flag, ts_ms] + Annex-B packet format expected by VideoBroadcastHub & Android APK.
"""
import base64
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
        self.nvenc_async = False
        self.native_udp = False
        self.udp_active = False
        self._udp_owner = None
        self.udp_port = 0
        self.udp_public_ip = ''
        self.udp_public_port = 0
        self.udp_relay_ip = ''
        self.udp_relay_port = 0
        self.udp_error = ''
        self.last_error = ''
        self.idr_req_to_out_ms = 0.0
        self.closed = False
        self._lock = threading.Lock()
        self._ready_ev = threading.Event()
        self._udp_ready_ev = threading.Event()
        self._on_udp_ctrl = None
        self._on_udp_closed = None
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
                        self.nvenc_async = bool(msg.get('nvenc_async', False))
                        self.native_udp = bool(msg.get('native_udp', False))
                    self._ready_ev.set()
                elif mtype == 'stats':
                    with self._lock:
                        self._latest_stats = msg
                        self.idr_req_to_out_ms = float(msg.get('idr_req_to_out_ms') or self.idr_req_to_out_ms)
                        self.udp_active = bool(msg.get('udp_active', False))
                elif mtype == 'udp_ready':
                    with self._lock:
                        self.udp_port = int(msg.get('port') or 0)
                        self.udp_public_ip = str(msg.get('public_ip') or '')
                        self.udp_public_port = int(msg.get('public_port') or 0)
                        self.udp_relay_ip = str(msg.get('relay_ip') or '')
                        self.udp_relay_port = int(msg.get('relay_port') or 0)
                        self.udp_error = ''
                    self._udp_ready_ev.set()
                elif mtype == 'udp_error':
                    with self._lock:
                        self.udp_error = str(msg.get('error') or 'native_udp_error')
                    self._udp_ready_ev.set()
                elif mtype == 'udp_peer':
                    with self._lock:
                        self.udp_active = True
                elif mtype == 'udp_closed':
                    cb = None
                    with self._lock:
                        self.udp_active = False
                        cb = self._on_udp_closed
                    if callable(cb):
                        try:
                            cb(str(msg.get('reason') or 'closed'))
                        except Exception:
                            pass
                elif mtype == 'udp_ctrl':
                    cb = self._on_udp_ctrl
                    if callable(cb):
                        try:
                            raw_b = base64.b64decode(str(msg.get('b64') or ''))
                            parsed = json.loads(raw_b.decode('utf-8', errors='replace'))
                            cb(int(msg.get('seq') or 0), parsed)
                        except Exception:
                            pass
                elif mtype == 'error':
                    with self._lock:
                        self.last_error = str(msg.get('error') or 'Native worker error')
                    self._ready_ev.set()
                    self._udp_ready_ev.set()
        except Exception:
            pass
        finally:
            self._ready_ev.set()
            self._udp_ready_ev.set()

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

    def reconfigure_fec(self, group_size):
        """Live Adaptive FEC redundancy control (0=off on lossless LAN, 2..8 chunks per parity packet)."""
        g = int(group_size)
        if g != 0:
            g = max(2, min(8, g))
        return self._send_cmd({'cmd': 'fec', 'group': g})

    def set_udp_pacing(self, pace_kbps):
        """Live token-bucket UDP packet pacing rate (kbps) to prevent keyframe micro-bursts on Wi-Fi."""
        pk = int(pace_kbps or 0)
        if pk != 0:
            pk = max(1500, min(60000, pk))
        return self._send_cmd({'cmd': 'pace', 'pace_kbps': pk})

    def has_native_udp_owner(self):
        with self._lock:
            return bool(self.udp_active or self._udp_owner is not None)

    def start_native_udp(self, token_hex, punch_targets=None, port=0, is_lan=True,
                         stream_info='', on_control=None, on_closed=None, timeout=2.5, bind_ip='',
                         owner_id=None, turn_udp=None, perm_ips=None):
        """Activate Complete Native C++ Winsock2 UDP + 64-bit XOR-FEC video delivery (0 Python video frames!)."""
        if self.closed or not self.native_udp:
            return {'ok': False, 'error': 'native_udp_unavailable'}
        claim_id = str(owner_id) if owner_id is not None else f'anon:{id(on_control)}'
        with self._lock:
            if self.udp_active or (self._udp_owner is not None and self._udp_owner != claim_id):
                return {'ok': False, 'error': 'native_udp_busy'}
            self._udp_owner = claim_id
            self._udp_ready_ev.clear()
            self.udp_port = 0
            self.udp_public_ip = ''
            self.udp_public_port = 0
            self.udp_relay_ip = ''
            self.udp_relay_port = 0
            self.udp_error = ''
            self._on_udp_ctrl = on_control
            self._on_udp_closed = on_closed
        peers_csv = ','.join(f'{ip}:{int(p)}' for ip, p in (punch_targets or []) if ip and int(p or 0) > 0)
        info_b64 = base64.b64encode((stream_info or '').encode('utf-8')).decode('ascii') if stream_info else ''
        cmd_obj = {
            'cmd': 'udp_start',
            'token': str(token_hex or ''),
            'port': int(port or 0),
            'lan': 1 if is_lan else 0,
            'peers': peers_csv,
            'info_b64': info_b64,
        }
        if bind_ip:
            cmd_obj['bind_ip'] = str(bind_ip).strip()
        if isinstance(turn_udp, dict) and turn_udp.get('host') and turn_udp.get('username') and turn_udp.get('credential'):
            cmd_obj['turn_host'] = str(turn_udp['host']).strip()
            cmd_obj['turn_port'] = int(turn_udp.get('port') or 3478)
            cmd_obj['turn_user'] = str(turn_udp['username']).strip()
            cmd_obj['turn_pass'] = str(turn_udp['credential']).strip()
            timeout = max(float(timeout), 3.5)
        if perm_ips:
            cmd_obj['perm_ips'] = ','.join(str(ip).strip() for ip in perm_ips if str(ip or '').strip())
        ok_cmd = self._send_cmd(cmd_obj)
        if not ok_cmd or not self._udp_ready_ev.wait(timeout=float(timeout)):
            with self._lock:
                if self._udp_owner == claim_id:
                    self._udp_owner = None
                    self._on_udp_ctrl = None
                    self._on_udp_closed = None
            return {'ok': False, 'error': self.udp_error or 'native_udp_timeout'}
        with self._lock:
            if self.udp_error or self.udp_port <= 0:
                if self._udp_owner == claim_id:
                    self._udp_owner = None
                    self._on_udp_ctrl = None
                    self._on_udp_closed = None
                return {'ok': False, 'error': self.udp_error or 'native_udp_bind_failed'}
            return {
                'ok': True,
                'port': self.udp_port,
                'public_ip': self.udp_public_ip,
                'public_port': self.udp_public_port,
                'relay_ip': self.udp_relay_ip,
                'relay_port': self.udp_relay_port,
            }

    def stop_native_udp(self, owner_id=None):
        with self._lock:
            if owner_id is not None and self._udp_owner is not None and str(owner_id) != self._udp_owner:
                return False
            self.udp_active = False
            self._udp_owner = None
            self._on_udp_ctrl = None
            self._on_udp_closed = None
        return self._send_cmd({'cmd': 'udp_stop'})

    def send_udp_reply(self, obj):
        if self.closed or not self.udp_active:
            return False
        try:
            raw = json.dumps(obj).encode('utf-8')
            return self._send_cmd({'cmd': 'udp_reply', 'b64': base64.b64encode(raw).decode('ascii')})
        except Exception:
            return False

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
