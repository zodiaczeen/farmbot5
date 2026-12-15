"""Manages the local go2rtc WebRTC media sidecar for true 60 FPS hardware-decoded video.

Security model:
  - go2rtc HTTP API binds strictly to 127.0.0.1:1984 (loopback only).
  - Browsers and Pixel 7a APK NEVER talk to port 1984 directly; FarmBot5 host.py
    authenticates every SDP offer on POST /api/webrtc/offer and proxies it locally.
  - WebRTC media packets travel directly over UDP (port 8555) via Tailscale/LAN/localhost
    encrypted end-to-end with DTLS-SRTP (plus Tailscale WireGuard).
  - Streams are lazy on-demand (`exec:`), so 0% CPU/GPU is used when no screen is open.
"""
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
GO2RTC_API_PORT = 1984
GO2RTC_WEBRTC_PORT = 8555


def _detect_local_ips():
    """Return ordered list of IPv4 addresses for WebRTC ICE candidates (Tailscale, LAN, loopback)."""
    ips = []

    def add(ip):
        ip = (ip or '').strip()
        if ip and re.fullmatch(r'\d+\.\d+\.\d+\.\d+', ip) and ip not in ips and not ip.startswith('169.254.'):
            ips.append(ip)

    # 1. Tailscale IPv4 (100.x.y.z) for direct Pixel 7a <-> PC UDP streaming
    for ts in (r'C:\Program Files\Tailscale\tailscale.exe', 'tailscale'):
        try:
            r = subprocess.run(
                [ts, 'ip', '-4'],
                capture_output=True, text=True, timeout=2.5,
                creationflags=CREATE_NO_WINDOW,
            )
            if r.returncode == 0:
                for line in r.stdout.splitlines():
                    add(line)
                break
        except Exception:
            continue

    # 2. Primary LAN IPv4
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('8.8.8.8', 80))
        add(s.getsockname()[0])
        s.close()
    except Exception:
        pass

    # 3. Any additional host interface IPv4s
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            add(info[4][0])
    except Exception:
        pass

    # 4. Loopback always included for local laptop/desktop UI
    add('127.0.0.1')
    return ips


WEBRTC_PROFILES = {
    'ultra': {'tier': 'ultra', 'width': 1920, 'height': 1080, 'fps': 60, 'bitrate_kbps': 10000},
    'hd': {'tier': 'hd', 'width': 1920, 'height': 1080, 'fps': 60, 'bitrate_kbps': 4800},
    'md': {'tier': 'md', 'width': 1280, 'height': 720, 'fps': 60, 'bitrate_kbps': 2800},
    'sd': {'tier': 'sd', 'width': 640, 'height': 360, 'fps': 30, 'bitrate_kbps': 750},
}


def preset_profile(quality='hd'):
    """Resolve UI or WebRTC quality string ('1080u'|'1080'|'720'|'360'|'ultra'|'hd'|'md'|'sd') to exact video profile."""
    ql = str(quality or 'hd').strip().lower()
    if ql in ('1080u', 'ultra'):
        return dict(WEBRTC_PROFILES['ultra'])
    if ql in ('1080', 'hd', 'high', 'auto'):
        return dict(WEBRTC_PROFILES['hd'])
    if ql in ('720', 'md', 'medium'):
        return dict(WEBRTC_PROFILES['md'])
    if ql in ('360', 'sd', 'quad', 'low'):
        return dict(WEBRTC_PROFILES['sd'])
    return dict(WEBRTC_PROFILES['hd'])


def stream_key_for(target, quality='hd'):
    """Convert ('emu:emulator-5554', '1080u'|'ultra'|'hd'|'md'|'sd') -> 'emu_emulator-5554_<tier>'."""
    q = preset_profile(quality)['tier']
    clean = re.sub(r'[^a-zA-Z0-9_-]+', '_', str(target)).strip('_')
    return f'{clean}_{q}'


class WebRTCMediaManager:
    """Lifecycle & signaling manager for FarmBot5's go2rtc WebRTC server."""

    def __init__(self, data_dir, worker_python, serials=('emulator-5554', 'emulator-5556'), logger=None, engine_root=None, ice_provider=None):
        self.data_dir = Path(data_dir)
        self.worker_python = str(worker_python or sys.executable)
        self.serials = tuple(serials)
        self.engine_root = str(engine_root or HERE.parent / 'astra')
        self.log = logger
        self.ice_provider = ice_provider
        self.bin_dir = HERE / 'bin'
        self.go2rtc_exe = self.bin_dir / 'go2rtc.exe'
        self.source_script = HERE / 'webrtc_source.py'
        self.config_path = self.data_dir / 'go2rtc.yaml'
        self.api_port = GO2RTC_API_PORT
        self.webrtc_port = GO2RTC_WEBRTC_PORT
        self._lock = threading.Lock()
        self._proc = None
        self._candidates = []
        self._encoder_mode = 'auto'
        self._last_error = ''
        self._ice_signature = ''
        self._turn_enabled = False

    def available(self):
        return self.go2rtc_exe.is_file() and self.source_script.is_file()

    def _detect_encoder_once(self):
        if self._encoder_mode != 'auto':
            return self._encoder_mode
        ff = self.bin_dir / 'ffmpeg.exe'
        if ff.is_file():
            try:
                r = subprocess.run(
                    [
                        str(ff), '-hide_banner', '-loglevel', 'error',
                        '-f', 'lavfi', '-i', 'color=c=black:s=256x256:r=30:d=0.1',
                        '-pix_fmt', 'nv12', '-c:v', 'h264_qsv', '-preset', 'veryfast',
                        '-low_power', '1', '-f', 'null', '-',
                    ],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=5, creationflags=CREATE_NO_WINDOW,
                )
                self._encoder_mode = 'qsv' if r.returncode == 0 else 'x264'
                return self._encoder_mode
            except Exception:
                pass
        self._encoder_mode = 'x264'
        return self._encoder_mode

    def _resolve_ice_servers(self):
        servers = []
        if callable(self.ice_provider):
            try:
                raw = self.ice_provider()
                if isinstance(raw, dict):
                    raw = raw.get('iceServers') or []
                if isinstance(raw, list):
                    servers = raw
            except Exception:
                servers = []
        if not servers:
            servers = [{'urls': ['stun:stun.cloudflare.com:3478', 'stun:stun.l.google.com:19302']}]
        norm = []
        has_turn = False
        for entry in servers:
            if not isinstance(entry, dict):
                continue
            urls = entry.get('urls')
            if isinstance(urls, str) and urls.strip():
                urls = [urls.strip()]
            elif isinstance(urls, list):
                urls = [str(u).strip() for u in urls if str(u or '').strip()]
            else:
                continue
            if not urls:
                continue
            item = {'urls': urls}
            if entry.get('username'):
                item['username'] = str(entry['username']).strip()
            if entry.get('credential'):
                item['credential'] = str(entry['credential']).strip()
            if item.get('username') and item.get('credential') and any(u.lower().startswith(('turn:', 'turns:')) for u in urls):
                has_turn = True
            norm.append(item)
        return norm, has_turn

    def _build_yaml(self, ice_servers=None, has_turn=False):
        self._candidates = [f'{ip}:{self.webrtc_port}' for ip in _detect_local_ips()]
        if f'stun:{self.webrtc_port}' not in self._candidates:
            self._candidates.append(f'stun:{self.webrtc_port}')
        if ice_servers is None:
            ice_servers, has_turn = self._resolve_ice_servers()
        self._turn_enabled = bool(has_turn)
        enc = self._detect_encoder_once()
        py = self.worker_python.replace('\\', '/')
        script = str(self.source_script).replace('\\', '/')
        prefix = subprocess.list2cmdline([py, script, '--root', self.engine_root])

        targets = ['monitor:0', 'monitor:1'] + [f'emu:{s}' for s in self.serials]
        lines = [
            'api:',
            f'  listen: "127.0.0.1:{self.api_port}"',
            'rtsp:',
            '  listen: "127.0.0.1:8554"',
            'webrtc:',
            f'  listen: ":{self.webrtc_port}"',
        ]
        if ice_servers:
            lines.append('  ice_servers:')
            for item in ice_servers:
                lines.append('    - urls:')
                for u in item['urls']:
                    lines.append(f'        - {json.dumps(u)}')
                if item.get('username'):
                    lines.append(f"      username: {json.dumps(item['username'])}")
                if item.get('credential'):
                    lines.append(f"      credential: {json.dumps(item['credential'])}")
        else:
            lines.append('  ice_servers: []')
        lines.append('  candidates:')
        for cand in self._candidates:
            lines.append(f'    - "{cand}"')
        lines.append('streams:')
        for tgt in targets:
            for tier_name, prof in WEBRTC_PROFILES.items():
                key = stream_key_for(tgt, tier_name)
                cmd = (
                    f"exec:{prefix} --target {tgt} --width {prof['width']} --height {prof['height']}"
                    f" --fps {prof['fps']} --bitrate {prof['bitrate_kbps']} --encoder {enc} --rtsp {{output}}"
                )
                lines.append(f'  {key}: {json.dumps(cmd)}')
        return '\n'.join(lines) + '\n'

    def _api_ready(self, timeout=0.6):
        try:
            with urllib.request.urlopen(f'http://127.0.0.1:{self.api_port}/api', timeout=timeout) as r:
                return r.status == 200
        except Exception:
            return False

    def ensure_started(self):
        if not self.available():
            self._last_error = 'go2rtc.exe or webrtc_source.py missing'
            return False
        ice_servers, has_turn = self._resolve_ice_servers()
        ice_sig = json.dumps(ice_servers, sort_keys=True)
        with self._lock:
            if (
                self._proc is not None
                and self._proc.poll() is None
                and self._api_ready(0.5)
                and self._ice_signature == ice_sig
            ):
                return True
            if self._proc is None and self._api_ready(0.4):
                self._last_error = 'Another go2rtc instance owns port 1984; close the previous host before starting this host.'
                return False
            self.stop_unlocked()
            self.data_dir.mkdir(parents=True, exist_ok=True)
            self.config_path.write_text(self._build_yaml(ice_servers=ice_servers, has_turn=has_turn), encoding='utf-8')
            self._ice_signature = ice_sig
            try:
                self._proc = subprocess.Popen(
                    [str(self.go2rtc_exe), '-c', str(self.config_path)],
                    cwd=str(HERE),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=CREATE_NO_WINDOW,
                )
            except OSError as exc:
                self._last_error = str(exc)
                return False
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if self._proc.poll() is not None:
                    self._last_error = f'go2rtc exited early ({self._proc.returncode})'
                    return False
                if self._api_ready(0.4):
                    self._last_error = ''
                    return True
                time.sleep(0.12)
            self._last_error = 'Timed out waiting for go2rtc API'
            return False

    def stop_unlocked(self):
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=2.0)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None

    def stop(self):
        with self._lock:
            self.stop_unlocked()

    def status(self):
        running = self._api_ready(0.4)
        streams = {}
        if running:
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{self.api_port}/api/streams', timeout=1.0) as r:
                    streams = json.loads(r.read().decode('utf-8'))
            except Exception:
                streams = {}
        return {
            'available': self.available(),
            'running': running,
            'encoder': self._encoder_mode,
            'webrtc_port': self.webrtc_port,
            'turn_enabled': bool(self._turn_enabled),
            'candidates': list(self._candidates),
            'streams': sorted(streams.keys()) if isinstance(streams, dict) else [],
            'error': self._last_error,
        }

    def exchange_sdp(self, target, quality, sdp_offer):
        """Proxy a WebRTC SDP offer to local go2rtc and return the SDP answer string."""
        if not sdp_offer or 'v=0' not in str(sdp_offer):
            raise ValueError('Invalid WebRTC SDP offer')
        if not self.ensure_started():
            raise RuntimeError(self._last_error or 'WebRTC media server unavailable')
        key = stream_key_for(target, quality)
        url = f'http://127.0.0.1:{self.api_port}/api/webrtc?src={urllib.parse.quote(key)}'
        req = urllib.request.Request(
            url,
            data=str(sdp_offer).encode('utf-8'),
            headers={'Content-Type': 'application/sdp'},
            method='POST',
        )
        try:
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                answer = resp.read().decode('utf-8')
                if 'v=0' not in answer:
                    raise RuntimeError('Unexpected SDP answer from go2rtc')
                return answer
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode('utf-8', 'replace')[:200]
            raise RuntimeError(f'go2rtc SDP error ({exc.code}): {detail}')
        except Exception as exc:
            raise RuntimeError(f'go2rtc signaling failed: {exc}')
