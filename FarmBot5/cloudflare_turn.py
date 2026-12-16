"""Cloudflare Realtime TURN (1 TB/mo free) credential manager for FarmBot 7/8.

Zero external dependencies (stdlib + Windows curl.exe TLS fallback for Python 3.8).
Supports two seamless credential sources:
  1. Direct Cloudflare Realtime TURN keys (cf_turn_key_id + cf_turn_api_token in host settings or
     env CF_TURN_KEY_ID / CF_TURN_API_TOKEN).
  2. FarmBot's Cloudflare Sync Worker (`GET {cf_sync_url}/turn` with `Authorization: Bearer {cf_sync_secret}`),
     so TURN secrets only need to be stored once in Cloudflare Workers.

Degrades cleanly to STUN-only (`stun.cloudflare.com:3478`, `stun.l.google.com:19302`) when TURN
credentials are not configured yet.
"""
import json
import os
import re
import secrets
import socket
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
STUN_MAGIC_COOKIE = 0x2112A442

DEFAULT_STUN_SERVERS = [
    {'urls': ['stun:stun.cloudflare.com:3478', 'stun:stun.l.google.com:19302']},
]

CF_TURN_API_BASE = 'https://rtc.live.cloudflare.com/v1/turn/keys'


def probe_udp_stun_rtt(host, port=3478, timeout=1.2):
    """Measure real UDP RTT in milliseconds to a STUN/TURN server using a 20-byte RFC 5389 Binding Request."""
    host_s = str(host or '').strip()
    if not host_s or int(port or 0) <= 0:
        return None
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.settimeout(float(timeout))
        tx_id = secrets.token_bytes(12)
        req = struct.pack('>HHI12s', 0x0001, 0, STUN_MAGIC_COOKIE, tx_id)
        addr = (socket.gethostbyname(host_s), int(port))
        t0 = time.perf_counter()
        s.sendto(req, addr)
        deadline = time.monotonic() + float(timeout)
        while time.monotonic() < deadline:
            try:
                data, _ = s.recvfrom(512)
            except socket.timeout:
                return None
            if len(data) >= 20:
                mtype, _mlen, cookie, rtx = struct.unpack_from('>HHI12s', data, 0)
                if mtype == 0x0101 and cookie == STUN_MAGIC_COOKIE and rtx == tx_id:
                    return round((time.perf_counter() - t0) * 1000.0, 1)
    except OSError:
        return None
    finally:
        try:
            s.close()
        except OSError:
            pass
    return None


def probe_http_rtt(url, timeout=2.5):
    """Measure HTTPS/HTTP round-trip latency (e.g. Cloudflare Quick Tunnel /api/health) in milliseconds."""
    u = str(url or '').strip().rstrip('/')
    if not u:
        return None
    target = u if u.endswith('/api/health') else (u + '/api/health')
    t0 = time.perf_counter()
    code, _data = _http_json('GET', target, timeout=timeout)
    if 200 <= int(code or 0) < 400:
        return round((time.perf_counter() - t0) * 1000.0, 1)
    return None


def _parse_host_port(raw_url, default_port=3478):
    s = str(raw_url or '').strip()
    if not s:
        return '', 0
    first = s.split(',')[0].strip()
    first = re.sub(r'^turns?:', '', first, flags=re.IGNORECASE)
    first = first.split('?', 1)[0].strip()
    if ':' in first:
        h, p = first.rsplit(':', 1)
        if p.isdigit():
            return h.strip(), int(p)
    return first, int(default_port)


def _normalize_ice_servers(raw):
    """Normalize Cloudflare's iceServers payload (dict or list of dicts) into standard RTCIceServer list."""
    if not raw:
        return []
    items = [raw] if isinstance(raw, dict) else (list(raw) if isinstance(raw, list) else [])
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        urls = item.get('urls')
        if isinstance(urls, str) and urls.strip():
            urls = [urls.strip()]
        elif isinstance(urls, list):
            urls = [str(u).strip() for u in urls if str(u or '').strip()]
        else:
            continue
        if not urls:
            continue
        entry = {'urls': urls}
        user = str(item.get('username') or '').strip()
        cred = str(item.get('credential') or '').strip()
        if user:
            entry['username'] = user
        if cred:
            entry['credential'] = cred
        out.append(entry)
    return out


def extract_turn_udp_creds(ice_servers):
    """Extract the best UDP TURN endpoint {host, port, username, credential} for native C++ RFC 5766 TURN."""
    best_fallback = None
    for entry in _normalize_ice_servers(ice_servers):
        user = entry.get('username', '')
        cred = entry.get('credential', '')
        if not user or not cred:
            continue
        for u in entry.get('urls', []):
            ul = u.lower()
            if not ul.startswith('turn:'):
                continue
            if 'transport=tcp' in ul:
                continue
            # Match turn:host:port(?transport=udp)?
            m = re.match(r'^turn:([^:?/]+)(?::(\d+))?(?:\?(.*))?$', u, re.IGNORECASE)
            if not m:
                continue
            host = m.group(1).strip()
            port = int(m.group(2) or 3478)
            query = (m.group(3) or '').lower()
            cand = {'host': host, 'port': port, 'username': user, 'credential': cred}
            if 'transport=udp' in query and port == 3478:
                return cand
            if best_fallback is None:
                best_fallback = cand
    return best_fallback


def format_go2rtc_ice_servers(ice_servers):
    """Convert standard RTCIceServer list into go2rtc YAML `webrtc.ice_servers` entries."""
    out = []
    for entry in _normalize_ice_servers(ice_servers):
        urls = list(entry.get('urls') or [])
        if not urls:
            continue
        item = {'urls': urls}
        if entry.get('username'):
            item['username'] = entry['username']
        if entry.get('credential'):
            item['credential'] = entry['credential']
        out.append(item)
    return out


def _http_json(method, url, headers=None, payload=None, timeout=6.0):
    """Perform an HTTPS JSON request with automatic Windows curl.exe fallback (Python 3.8 TLS resilience)."""
    hdrs = {'Accept': 'application/json', 'User-Agent': 'FarmBot7-TURN/1.0'}
    if headers:
        hdrs.update(headers)
    body_bytes = None
    if payload is not None:
        body_bytes = json.dumps(payload).encode('utf-8')
        hdrs.setdefault('Content-Type', 'application/json')

    req = urllib.request.Request(url, data=body_bytes, headers=hdrs, method=method.upper())
    urllib_err = ''
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode('utf-8', errors='replace')
            return resp.status, json.loads(raw)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode('utf-8', errors='replace')
        try:
            return exc.code, json.loads(raw)
        except Exception:
            return exc.code, {'error': raw[:200]}
    except Exception as exc:
        urllib_err = str(exc)

    # Fallback to Windows built-in curl.exe (uses Schannel OS cert store, avoids Python 3.8 cert issues)
    if os.name == 'nt':
        cmd = [
            'curl.exe', '-sS', '-X', method.upper(),
            '--connect-timeout', str(max(2, int(timeout))),
            '--max-time', str(max(3, int(timeout) + 2)),
            '-w', '\n%{http_code}',
        ]
        for k, v in hdrs.items():
            cmd.extend(['-H', f'{k}: {v}'])
        if body_bytes is not None:
            cmd.extend(['--data-raw', body_bytes.decode('utf-8')])
        cmd.append(url)
        try:
            r = subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout + 4.0,
                creationflags=CREATE_NO_WINDOW,
            )
            if r.returncode == 0 and r.stdout:
                lines = r.stdout.rsplit('\n', 1)
                body_txt = lines[0] if len(lines) == 2 else r.stdout
                code = int(lines[1].strip()) if len(lines) == 2 and lines[1].strip().isdigit() else 200
                try:
                    return code, json.loads(body_txt)
                except Exception:
                    return code, {'error': body_txt[:200]}
            return 0, {'error': (r.stderr or urllib_err or 'curl failed')[:200]}
        except Exception as exc:
            return 0, {'error': f'{urllib_err}; curl: {exc}'[:200]}

    return 0, {'error': urllib_err or 'http_failed'}


class CloudflareTurnManager:
    """Thread-safe TURN credential fetcher & cache (supports Custom/Azure coturn, Cloudflare TURN, or Worker /turn)."""

    def __init__(self, key_id='', api_token='', sync_url='', sync_secret='',
                 custom_url='', custom_user='', custom_pass='', ttl_sec=43200):
        self._lock = threading.Lock()
        self._key_id = str(key_id or '').strip()
        self._api_token = str(api_token or '').strip()
        self._sync_url = str(sync_url or '').strip().rstrip('/')
        self._sync_secret = str(sync_secret or '').strip()
        self._custom_url = str(custom_url or '').strip()
        self._custom_user = str(custom_user or '').strip()
        self._custom_pass = str(custom_pass or '').strip()
        self._ttl_sec = max(600, min(86400, int(ttl_sec or 43200)))

        self._cached_ice = []
        self._cached_turn_enabled = False
        self._cached_source = 'stun_only'
        self._cached_expires_at = 0.0
        self._last_attempt_at = 0.0
        self._last_error = ''
        self._cf_cached_ice = []
        self._cf_cached_source = ''
        self._cf_cached_expires_at = 0.0
        self._latency_stats = {}
        self._last_probe_at = 0.0
        self._best_wan_path = 'direct_stun'
        self._best_relay_source = ''
        self._monitor_thread = None
        self._monitor_stop = threading.Event()
        self._tunnel_url_fn = None
        self._e2e = {}

    def configure(self, key_id=None, api_token=None, sync_url=None, sync_secret=None,
                  custom_url=None, custom_user=None, custom_pass=None):
        changed = False
        with self._lock:
            if key_id is not None:
                v = str(key_id).strip()
                if v != self._key_id:
                    self._key_id = v
                    changed = True
            if api_token is not None:
                v = str(api_token).strip()
                if v != self._api_token:
                    self._api_token = v
                    changed = True
            if sync_url is not None:
                v = str(sync_url).strip().rstrip('/')
                if v != self._sync_url:
                    self._sync_url = v
                    changed = True
            if sync_secret is not None:
                v = str(sync_secret).strip()
                if v != self._sync_secret:
                    self._sync_secret = v
                    changed = True
            if custom_url is not None:
                v = str(custom_url).strip()
                if v != self._custom_url:
                    self._custom_url = v
                    changed = True
            if custom_user is not None:
                v = str(custom_user).strip()
                if v != self._custom_user:
                    self._custom_user = v
                    changed = True
            if custom_pass is not None:
                v = str(custom_pass).strip()
                if v != self._custom_pass:
                    self._custom_pass = v
                    changed = True
            if changed:
                self._cached_expires_at = 0.0
                self._cf_cached_expires_at = 0.0
                self._last_attempt_at = 0.0
        return changed

    def _effective_keys_unlocked(self):
        kid = self._key_id or str(os.environ.get('CF_TURN_KEY_ID') or '').strip()
        tok = self._api_token or str(os.environ.get('CF_TURN_API_TOKEN') or '').strip()
        surl = self._sync_url
        ssec = self._sync_secret
        curl = self._custom_url or str(os.environ.get('FARMBOT_TURN_URL') or '').strip()
        cusr = self._custom_user or str(os.environ.get('FARMBOT_TURN_USER') or '').strip()
        cpwd = self._custom_pass or str(os.environ.get('FARMBOT_TURN_PASS') or '').strip()
        return kid, tok, surl, ssec, curl, cusr, cpwd

    @staticmethod
    def _build_custom_ice(custom_url, custom_user, custom_pass):
        """Build standard RTCIceServer list from a self-hosted coturn host/IP or turn: URL."""
        raw = str(custom_url or '').strip()
        if not raw or not custom_user or not custom_pass:
            return []
        # Accept '1.2.3.4', '1.2.3.4:3478', 'turn:1.2.3.4:3478', or comma-separated list
        urls = []
        for part in raw.split(','):
            p = part.strip()
            if not p:
                continue
            if p.lower().startswith(('turn:', 'turns:')):
                urls.append(p)
                if '?transport=' not in p.lower() and p.lower().startswith('turn:'):
                    urls.append(f'{p}?transport=udp')
                    urls.append(f'{p}?transport=tcp')
            else:
                host_port = p if ':' in p else f'{p}:3478'
                urls.append(f'turn:{host_port}?transport=udp')
                urls.append(f'turn:{host_port}?transport=tcp')
        # Deduplicate while preserving order
        seen = []
        for u in urls:
            if u not in seen:
                seen.append(u)
        if not seen:
            return []
        return [
            {'urls': ['stun:stun.cloudflare.com:3478', 'stun:stun.l.google.com:19302']},
            {'urls': seen, 'username': custom_user, 'credential': custom_pass},
        ]

    def _fetch_direct(self, key_id, api_token, ttl):
        url = f'{CF_TURN_API_BASE}/{urllib.parse.quote(key_id, safe="")}/credentials/generate-ice-servers'
        code, data = _http_json(
            'POST', url,
            headers={'Authorization': f'Bearer {api_token}'},
            payload={'ttl': int(ttl)},
            timeout=6.0,
        )
        if code == 200 and isinstance(data, dict):
            servers = _normalize_ice_servers(data.get('iceServers'))
            if servers:
                return servers, ''
            return [], 'Cloudflare TURN returned empty iceServers'
        err = data.get('error') if isinstance(data, dict) else str(data)
        return [], f'Cloudflare TURN HTTP {code}: {err}'

    def _fetch_worker(self, sync_url, sync_secret, ttl):
        url = f'{sync_url}/turn?ttl={int(ttl)}'
        code, data = _http_json(
            'GET', url,
            headers={'Authorization': f'Bearer {sync_secret}'},
            timeout=6.0,
        )
        if code == 200 and isinstance(data, dict):
            servers = _normalize_ice_servers(data.get('iceServers'))
            if data.get('turn_enabled') and servers:
                return servers, True, ''
            return servers, False, str(data.get('error') or data.get('note') or '')
        err = data.get('error') if isinstance(data, dict) else str(data)
        return [], False, f'Worker /turn HTTP {code}: {err}'

    def _record_probe(self, key, rtt_ms, host_label=''):
        now = time.monotonic()
        with self._lock:
            prev = self._latency_stats.get(key) or {}
            if rtt_ms is not None:
                prev_ewma = prev.get('ewma_ms')
                ewma = float(rtt_ms) if prev_ewma is None else (0.65 * float(prev_ewma) + 0.35 * float(rtt_ms))
                self._latency_stats[key] = {
                    'host': host_label or prev.get('host', ''),
                    'ok': True,
                    'last_ms': round(float(rtt_ms), 1),
                    'ewma_ms': round(ewma, 1),
                    'failures': 0,
                    'checked_at': now,
                }
            else:
                self._latency_stats[key] = {
                    'host': host_label or prev.get('host', ''),
                    'ok': False,
                    'last_ms': None,
                    'ewma_ms': prev.get('ewma_ms'),
                    'failures': int(prev.get('failures') or 0) + 1,
                    'checked_at': now,
                }

    def probe_paths(self, cf_tunnel_url='', force=False):
        """Measure live UDP RTT to Azure/Custom TURN, Cloudflare TURN/STUN, and Cloudflare Tunnel WS in parallel."""
        now = time.monotonic()
        with self._lock:
            if not force and self._last_probe_at > 0 and (now - self._last_probe_at) < 10.0:
                return self.latency_snapshot()
            kid, tok, surl, ssec, curl, cusr, cpwd = self._effective_keys_unlocked()
            t_url = str(cf_tunnel_url or '').strip()
            if not t_url and callable(self._tunnel_url_fn):
                try:
                    t_url = str(self._tunnel_url_fn() or '').strip()
                except Exception:
                    t_url = ''

        jobs = []
        if curl and cusr and cpwd:
            ch, cp = _parse_host_port(curl, 3478)
            if ch:
                jobs.append(('azure_turn', 'udp', ch, cp, f'{ch}:{cp}'))
        jobs.append(('cloudflare_turn', 'udp', 'turn.cloudflare.com', 3478, 'turn.cloudflare.com:3478'))
        jobs.append(('direct_stun', 'udp', 'stun.l.google.com', 19302, 'stun.l.google.com:19302'))
        if t_url:
            jobs.append(('cloudflare_ws', 'http', t_url, 443, t_url))

        threads = []
        def _worker(key, kind, target, port, label):
            if kind == 'udp':
                rtt = probe_udp_stun_rtt(target, port, timeout=1.2)
            else:
                rtt = probe_http_rtt(target, timeout=2.5)
            self._record_probe(key, rtt, host_label=label)

        for j in jobs:
            th = threading.Thread(target=_worker, args=j, daemon=True)
            th.start()
            threads.append(th)
        for th in threads:
            th.join(timeout=3.0)

        with self._lock:
            self._last_probe_at = time.monotonic()
            # Choose lowest-latency healthy TURN relay when multiple are configured (8ms hysteresis prevents flapping)
            custom_ready = bool(curl and cusr and cpwd)
            cf_ready = bool((kid and tok) or (self._cf_cached_ice and self._cf_cached_source in ('direct', 'worker')))
            az = self._latency_stats.get('azure_turn') or {}
            cf = self._latency_stats.get('cloudflare_turn') or {}
            ws = self._latency_stats.get('cloudflare_ws') or {}
            az_ok = custom_ready and bool(az.get('ok'))
            cf_ok = cf_ready and bool(cf.get('ok'))
            prev_best = self._best_relay_source
            if az_ok and cf_ok:
                az_ms = float(az.get('ewma_ms') or az.get('last_ms') or 9999.0)
                cf_ms = float(cf.get('ewma_ms') or cf.get('last_ms') or 9999.0)
                if prev_best == 'custom_turn' and az_ms <= cf_ms + 8.0:
                    chosen = 'custom_turn'
                elif prev_best in ('direct', 'worker') and cf_ms <= az_ms + 8.0:
                    chosen = prev_best
                else:
                    chosen = 'custom_turn' if az_ms <= cf_ms else (self._cf_cached_source or 'direct')
            elif az_ok:
                chosen = 'custom_turn'
            elif cf_ok:
                chosen = self._cf_cached_source or 'direct'
            elif custom_ready:
                chosen = 'custom_turn'
            elif cf_ready:
                chosen = self._cf_cached_source or 'direct'
            else:
                chosen = ''
            if chosen and chosen != self._best_relay_source:
                self._best_relay_source = chosen
                self._cached_expires_at = 0.0  # Trigger immediate switch on next ice_servers() / offer!

            # Rank overall best WAN path for telemetry
            ranked = []
            if az_ok and az.get('ewma_ms') is not None:
                ranked.append(('azure_turn_udp', float(az['ewma_ms'])))
            if cf_ok and cf.get('ewma_ms') is not None:
                ranked.append(('cloudflare_turn_udp', float(cf['ewma_ms'])))
            if ws.get('ok') and ws.get('ewma_ms') is not None:
                ranked.append(('cloudflare_ws', float(ws['ewma_ms'])))
            ranked.sort(key=lambda kv: kv[1])
            self._best_wan_path = ranked[0][0] if ranked else ('azure_turn_udp' if custom_ready else 'cloudflare_ws')
            need_warm = (not self._cached_turn_enabled) and bool(chosen)
        if need_warm:
            try:
                self.get_ice_servers()
            except Exception:
                pass
        return self.latency_snapshot()

    def start_latency_monitor(self, interval_sec=45.0, tunnel_url_fn=None):
        """Start background daemon thread that continuously compares UDP TURN (Azure/Cloudflare) & WS latency."""
        with self._lock:
            if tunnel_url_fn is not None:
                self._tunnel_url_fn = tunnel_url_fn
            if self._monitor_thread is not None and self._monitor_thread.is_alive():
                return False
            self._monitor_stop.clear()
            iv = max(15.0, float(interval_sec or 45.0))
            def _loop():
                # Initial warm probe after 2s so host startup is never delayed
                if not self._monitor_stop.wait(2.0):
                    try:
                        self.probe_paths(force=True)
                    except Exception:
                        pass
                while not self._monitor_stop.wait(iv):
                    try:
                        self.probe_paths(force=True)
                    except Exception:
                        pass
            self._monitor_thread = threading.Thread(target=_loop, daemon=True, name='TurnLatencyMonitor')
            self._monitor_thread.start()
            return True

    def stop_latency_monitor(self):
        self._monitor_stop.set()

    def record_e2e_rtt(self, rtt_ms, transport='', link='', target=''):
        """Record real Phone-to-Game end-to-end RTT from live receiver feedback or room_ping."""
        try:
            val = float(rtt_ms)
        except (TypeError, ValueError):
            return
        if val <= 0.1 or val >= 5000.0:
            return
        now = time.monotonic()
        with self._lock:
            prev = self._e2e or {}
            prev_ewma = prev.get('ewma_ms')
            ewma = val if prev_ewma is None else (0.7 * float(prev_ewma) + 0.3 * val)
            self._e2e = {
                'last_ms': round(val, 1),
                'ewma_ms': round(ewma, 1),
                'transport': str(transport or prev.get('transport') or ''),
                'link': str(link or prev.get('link') or ''),
                'target': str(target or prev.get('target') or ''),
                'updated_at': now,
            }

    def latency_snapshot(self):
        now = time.monotonic()
        with self._lock:
            paths = {}
            for k, v in self._latency_stats.items():
                paths[k] = {
                    'host': v.get('host', ''),
                    'ok': bool(v.get('ok', False)),
                    'last_ms': v.get('last_ms'),
                    'ewma_ms': v.get('ewma_ms'),
                    'failures': int(v.get('failures') or 0),
                    'age_sec': round(max(0.0, now - float(v.get('checked_at') or now)), 1),
                }
            e2e_out = None
            if self._e2e and (now - float(self._e2e.get('updated_at') or 0.0)) <= 60.0:
                e2e_out = {
                    'last_ms': self._e2e.get('last_ms'),
                    'ewma_ms': self._e2e.get('ewma_ms'),
                    'transport': self._e2e.get('transport', ''),
                    'link': self._e2e.get('link', ''),
                    'target': self._e2e.get('target', ''),
                    'age_sec': round(max(0.0, now - float(self._e2e.get('updated_at') or now)), 1),
                }
            return {
                'best_wan_path': self._best_wan_path,
                'best_relay_source': self._best_relay_source or self._cached_source,
                'active_source': self._cached_source,
                'last_probe_age_sec': round(max(0.0, now - self._last_probe_at), 1) if self._last_probe_at > 0 else None,
                'e2e': e2e_out,
                'paths': paths,
            }

    def get_ice_servers(self, force=False):
        """Return {'ok': True, 'turn_enabled': bool, 'source': str, 'expires_in_sec': int, 'iceServers': [...]}."""
        now = time.monotonic()
        with self._lock:
            kid, tok, surl, ssec, curl, cusr, cpwd = self._effective_keys_unlocked()
            ttl = self._ttl_sec
            preferred_src = self._best_relay_source
            az_stat = self._latency_stats.get('azure_turn') or {}
            cf_stat = self._latency_stats.get('cloudflare_turn') or {}
            # Serve cached TURN creds while at least 1h remains (or 45s retry backoff on failure/STUN-only)
            if not force:
                if (
                    self._cached_turn_enabled
                    and self._cached_ice
                    and (self._cached_expires_at - now) > 3600.0
                    and (not preferred_src or preferred_src == self._cached_source)
                ):
                    return {
                        'ok': True,
                        'turn_enabled': True,
                        'source': self._cached_source,
                        'expires_in_sec': max(0, int(self._cached_expires_at - now)),
                        'iceServers': [dict(s, urls=list(s['urls'])) for s in self._cached_ice],
                    }
                if (not self._cached_turn_enabled) and self._last_attempt_at > 0 and (now - self._last_attempt_at) < 45.0:
                    servers = self._cached_ice or DEFAULT_STUN_SERVERS
                    return {
                        'ok': True,
                        'turn_enabled': False,
                        'source': self._cached_source,
                        'expires_in_sec': 0,
                        'iceServers': [dict(s, urls=list(s['urls'])) for s in servers],
                        'error': self._last_error,
                    }

        custom_ice = self._build_custom_ice(curl, cusr, cpwd) if (curl and cusr and cpwd) else []
        custom_ok = bool(custom_ice and extract_turn_udp_creds(custom_ice))

        cf_ice = []
        cf_src = ''
        err = ''
        want_cf = bool((kid and tok) or (surl and ssec and not custom_ok) or preferred_src in ('direct', 'worker'))
        if want_cf:
            if not force and self._cf_cached_ice and (self._cf_cached_expires_at - now) > 3600.0:
                cf_ice = [dict(s, urls=list(s['urls'])) for s in self._cf_cached_ice]
                cf_src = self._cf_cached_source
            else:
                if kid and tok:
                    fetched, err = self._fetch_direct(kid, tok, ttl)
                    if fetched and extract_turn_udp_creds(fetched):
                        cf_ice, cf_src = fetched, 'direct'
                if not cf_ice and surl and ssec:
                    w_servers, w_enabled, w_err = self._fetch_worker(surl, ssec, ttl)
                    if w_enabled and w_servers:
                        cf_ice, cf_src, err = w_servers, 'worker', ''
                    elif w_err and not err:
                        err = w_err
                if cf_ice:
                    with self._lock:
                        self._cf_cached_ice = cf_ice
                        self._cf_cached_source = cf_src
                        self._cf_cached_expires_at = time.monotonic() + float(ttl)

        # Pick fastest healthy relay when both Azure/Custom and Cloudflare TURN are available!
        servers = []
        turn_enabled = False
        source = 'stun_only'
        if custom_ok and cf_ice:
            az_failed = (az_stat.get('ok') is False and int(az_stat.get('failures') or 0) >= 2)
            cf_failed = (cf_stat.get('ok') is False and int(cf_stat.get('failures') or 0) >= 2)
            if az_failed and not cf_failed:
                servers, source, turn_enabled = cf_ice, cf_src, True
            elif cf_failed and not az_failed:
                servers, source, turn_enabled = custom_ice, 'custom_turn', True
            elif preferred_src in ('direct', 'worker'):
                servers, source, turn_enabled = cf_ice, cf_src, True
            else:
                servers, source, turn_enabled = custom_ice, 'custom_turn', True
        elif custom_ok:
            servers, source, turn_enabled = custom_ice, 'custom_turn', True
        elif cf_ice:
            servers, source, turn_enabled = cf_ice, cf_src, True

        if not servers:
            servers = [dict(s, urls=list(s['urls'])) for s in DEFAULT_STUN_SERVERS]

        now2 = time.monotonic()
        with self._lock:
            self._cached_ice = servers
            self._cached_turn_enabled = turn_enabled
            self._cached_source = source
            self._cached_expires_at = (now2 + float(ttl)) if turn_enabled else 0.0
            self._last_attempt_at = now2
            self._last_error = '' if turn_enabled else err

        return {
            'ok': True,
            'turn_enabled': turn_enabled,
            'source': source,
            'expires_in_sec': int(ttl) if turn_enabled else 0,
            'iceServers': [dict(s, urls=list(s['urls'])) for s in servers],
            **({'error': err} if (err and not turn_enabled) else {}),
        }

    def get_turn_udp_creds(self, force=False):
        """Return {'host', 'port', 'username', 'credential', 'source', 'rtt_ms'} for RFC 5766 TURN UDP, or None."""
        res = self.get_ice_servers(force=force)
        if not res.get('turn_enabled'):
            return None
        creds = extract_turn_udp_creds(res.get('iceServers'))
        if not creds:
            return None
        src = str(res.get('source') or '')
        stat_key = 'azure_turn' if src == 'custom_turn' else 'cloudflare_turn'
        with self._lock:
            st = self._latency_stats.get(stat_key) or {}
            rtt = st.get('ewma_ms') if st.get('ewma_ms') is not None else st.get('last_ms')
        creds['source'] = src
        if rtt is not None:
            creds['rtt_ms'] = rtt
        return creds

    def status(self):
        """Safe status summary for UI/diagnostics (never exposes API tokens or TURN credentials)."""
        now = time.monotonic()
        lat = self.latency_snapshot()
        with self._lock:
            kid, tok, surl, ssec, curl, cusr, cpwd = self._effective_keys_unlocked()
            return {
                'custom_configured': bool(curl and cusr and cpwd),
                'custom_host': curl.split(',')[0].strip() if curl else '',
                'direct_configured': bool(kid and tok),
                'worker_configured': bool(surl and ssec),
                'turn_enabled': bool(self._cached_turn_enabled),
                'source': self._cached_source,
                'best_wan_path': lat['best_wan_path'],
                'best_relay_source': lat['best_relay_source'],
                'latency': lat['paths'],
                'expires_in_sec': max(0, int(self._cached_expires_at - now)) if self._cached_turn_enabled else 0,
                'error': self._last_error,
            }
