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
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)

DEFAULT_STUN_SERVERS = [
    {'urls': ['stun:stun.cloudflare.com:3478', 'stun:stun.l.google.com:19302']},
]

CF_TURN_API_BASE = 'https://rtc.live.cloudflare.com/v1/turn/keys'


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

    def get_ice_servers(self, force=False):
        """Return {'ok': True, 'turn_enabled': bool, 'source': str, 'expires_in_sec': int, 'iceServers': [...]}."""
        now = time.monotonic()
        with self._lock:
            kid, tok, surl, ssec, curl, cusr, cpwd = self._effective_keys_unlocked()
            ttl = self._ttl_sec
            # Serve cached TURN creds while at least 1h remains (or 45s retry backoff on failure/STUN-only)
            if not force:
                if self._cached_turn_enabled and self._cached_ice and (self._cached_expires_at - now) > 3600.0:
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

        servers = []
        turn_enabled = False
        source = 'stun_only'
        err = ''

        if curl and cusr and cpwd:
            servers = self._build_custom_ice(curl, cusr, cpwd)
            if servers and extract_turn_udp_creds(servers):
                turn_enabled = True
                source = 'custom_turn'
        if not turn_enabled and kid and tok:
            servers, err = self._fetch_direct(kid, tok, ttl)
            if servers:
                turn_enabled = bool(extract_turn_udp_creds(servers))
                source = 'direct' if turn_enabled else 'stun_only'
        if not turn_enabled and surl and ssec:
            w_servers, w_enabled, w_err = self._fetch_worker(surl, ssec, ttl)
            if w_enabled and w_servers:
                servers = w_servers
                turn_enabled = True
                source = 'worker'
                err = ''
            else:
                if not servers and w_servers:
                    servers = w_servers
                if w_err and not err:
                    err = w_err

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
        """Return {'host', 'port', 'username', 'credential'} for RFC 5766 TURN UDP, or None if unavailable."""
        res = self.get_ice_servers(force=force)
        if not res.get('turn_enabled'):
            return None
        return extract_turn_udp_creds(res.get('iceServers'))

    def status(self):
        """Safe status summary for UI/diagnostics (never exposes API tokens or TURN credentials)."""
        now = time.monotonic()
        with self._lock:
            kid, tok, surl, ssec, curl, cusr, cpwd = self._effective_keys_unlocked()
            return {
                'custom_configured': bool(curl and cusr and cpwd),
                'custom_host': curl.split(',')[0].strip() if curl else '',
                'direct_configured': bool(kid and tok),
                'worker_configured': bool(surl and ssec),
                'turn_enabled': bool(self._cached_turn_enabled),
                'source': self._cached_source,
                'expires_in_sec': max(0, int(self._cached_expires_at - now)) if self._cached_turn_enabled else 0,
                'error': self._last_error,
            }
