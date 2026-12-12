"""Per-device credentials with Admin vs Restricted Guest permissions; only SHA-256 digests are persisted."""
import hashlib
import hmac
import secrets
import threading
import time

ADMIN_PERMS = {'pc_control': True, 'bot_control': True, 'files': True, 'gaming_buddy': True, 'admin': True}
VIEW_ONLY_PERMS = {'pc_control': False, 'bot_control': False, 'files': False, 'gaming_buddy': False, 'admin': False}
GAMING_BUDDY_PERMS = {'pc_control': False, 'bot_control': False, 'files': False, 'gaming_buddy': True, 'admin': False}


def normalize_guest_perms(raw):
    src = raw if isinstance(raw, dict) else {}
    return {
        'pc_control': bool(src.get('pc_control', False)),
        'bot_control': bool(src.get('bot_control', False)),
        'files': bool(src.get('files', False)),
        'gaming_buddy': bool(src.get('gaming_buddy', False)),
        'admin': False,  # Guests can never escalate to admin
    }


def perms_for_item(item):
    role = (item or {}).get('role', 'view')
    if role == 'control':
        return dict(ADMIN_PERMS)
    if isinstance((item or {}).get('perms'), dict):
        return normalize_guest_perms(item['perms'])
    return dict(VIEW_ONLY_PERMS)


class AccessSessions:
    def __init__(self, path, read, write):
        self.path, self.write = path, write
        self.read = read
        self.blocked_path = path.parent / 'blocked_devices.json'
        self.lock = threading.RLock()
        self.items = read(path, {})
        raw_blocked = read(self.blocked_path, {})
        self.blocked = raw_blocked if isinstance(raw_blocked, dict) else {}
        self.invites = {}  # token -> {'expires_at', 'role', 'label', 'perms', 'session_ttl'}
        self.requests = {}  # req_id -> {'id', 'name', 'ua', 'device_id', 'ip', 'created', 'status', 'claim_secret', 'credential', 'role', 'perms'}
        self.invite = ''
        self.invite_until = 0
        self._prune()

    def _prune(self):
        now = time.time()
        self.items = {k: v for k, v in self.items.items()
                      if isinstance(v, dict) and v.get('expires', 0) > now}
        self.invites = {k: v for k, v in self.invites.items()
                        if isinstance(v, dict) and v.get('expires_at', 0) > now}
        self.requests = {k: v for k, v in self.requests.items()
                         if isinstance(v, dict) and now - v.get('created', 0) < 900}

    @staticmethod
    def _ttl_seconds(session_minutes=None, session_hours=None):
        """Convert duration (1 min, 10 min, 1 hr, ..., or <=0 for Unlimited) into seconds."""
        if session_minutes is not None:
            m = float(session_minutes)
            if m <= 0:
                return 10 * 365 * 86400  # Unlimited (~10 years)
            return max(60, min(10 * 365 * 86400, int(round(m * 60))))
        if session_hours is not None:
            h = float(session_hours)
            if h <= 0:
                return 10 * 365 * 86400
            return max(60, min(10 * 365 * 86400, int(round(h * 3600))))
        return 30 * 86400

    def create_invite(self, label='Guest', perms=None, session_hours=None, session_minutes=None):
        """Create a one-use 15-minute guest invite with exact admin-selected permissions & duration."""
        with self.lock:
            self._prune()
            clean_perms = normalize_guest_perms(perms)
            has_any_ctrl = clean_perms['pc_control'] or clean_perms['bot_control'] or clean_perms['files']
            if clean_perms['gaming_buddy'] and not has_any_ctrl:
                role = 'gaming_buddy'
            else:
                role = 'guest' if has_any_ctrl else 'view'
            token = secrets.token_urlsafe(32)
            expires_at = time.time() + 900  # 15 min to redeem once
            ttl_sec = self._ttl_seconds(session_minutes=session_minutes, session_hours=session_hours)
            clean_label = str(label or 'Guest').strip()[:60] or 'Guest'
            self.invites[token] = {
                'expires_at': expires_at,
                'role': role,
                'label': clean_label,
                'perms': clean_perms,
                'session_ttl': ttl_sec,
            }
            self.invite = token
            self.invite_until = expires_at
            return {
                'token': token,
                'expires_at': expires_at,
                'role': role,
                'label': clean_label,
                'perms': clean_perms,
                'session_minutes': 0 if ttl_sec >= 365 * 86400 else round(ttl_sec / 60.0, 2),
            }

    def is_blocked(self, device_id='', ip=''):
        with self.lock:
            did = str(device_id or '').strip()
            cip = str(ip or '').strip()
            for entry in self.blocked.values():
                if not isinstance(entry, dict):
                    continue
                if did and entry.get('device_id') and entry['device_id'] == did:
                    return True
                if cip and entry.get('ip') and entry['ip'] == cip:
                    return True
            return False

    def submit_request(self, name='Guest', ua='', device_id='', ip=''):
        """Guest device requests access after logout/expiry or from sidebar PC list; notifies Main Admin."""
        with self.lock:
            self._prune()
            did = str(device_id or '').strip()[:80]
            cip = str(ip or '').strip()[:64]
            if self.is_blocked(device_id=did, ip=cip):
                raise ValueError('Access blocked by PC Admin')
            if len(self.requests) >= 20:
                # Drop oldest completed/pending request
                oldest = sorted(self.requests.values(), key=lambda r: r['created'])[0]['id']
                self.requests.pop(oldest, None)
            req_id = secrets.token_urlsafe(12)
            claim_secret = secrets.token_urlsafe(24)
            clean_name = str(name or 'Guest Phone').strip()[:60] or 'Guest Phone'
            entry = {
                'id': req_id,
                'name': clean_name,
                'ua': str(ua or '')[:120],
                'device_id': did,
                'ip': cip,
                'created': time.time(),
                'status': 'pending',
                'claim_secret': claim_secret,
                'credential': '',
                'role': '',
                'perms': dict(VIEW_ONLY_PERMS),
            }
            self.requests[req_id] = entry
            return {'req_id': req_id, 'claim_secret': claim_secret, 'name': clean_name, 'status': 'pending'}

    def list_requests(self):
        with self.lock:
            self._prune()
            return [
                {'id': r['id'], 'name': r['name'], 'ua': r['ua'], 'created': r['created'], 'status': r['status']}
                for r in sorted(self.requests.values(), key=lambda x: x['created'], reverse=True)
                if r['status'] == 'pending'
            ]

    def approve_request(self, req_id, perms=None, session_minutes=60):
        with self.lock:
            self._prune()
            req = self.requests.get(req_id)
            if not req or req['status'] != 'pending':
                raise ValueError('Access request not found or already handled')
            if len(self.items) >= 100:
                raise ValueError('Device limit reached; revoke an unused device')
            clean_perms = normalize_guest_perms(perms)
            has_any = clean_perms['pc_control'] or clean_perms['bot_control'] or clean_perms['files']
            if clean_perms['gaming_buddy'] and not has_any:
                role = 'gaming_buddy'
            else:
                role = 'guest' if has_any else 'view'
            ttl_sec = self._ttl_seconds(session_minutes=session_minutes)
            credential = secrets.token_urlsafe(32)
            digest = hashlib.sha256(credential.encode()).hexdigest()
            now = time.time()
            updated = dict(self.items)
            updated[digest] = {
                'id': digest[:16],
                'name': req['name'][:100],
                'role': role,
                'perms': clean_perms,
                'created': now,
                'last_seen': now,
                'expires': now + ttl_sec,
            }
            self.write(self.path, updated)
            self.items = updated
            req['status'] = 'approved'
            req['credential'] = credential
            req['role'] = role
            req['perms'] = clean_perms
            return {'ok': True, 'id': digest[:16], 'name': req['name'], 'role': role, 'perms': clean_perms}

    def deny_request(self, req_id):
        with self.lock:
            self._prune()
            req = self.requests.get(req_id)
            if not req:
                return {'ok': True}
            req['status'] = 'denied'
            req['credential'] = ''
            return {'ok': True}

    def block_request(self, req_id):
        """Deny and permanently block the requesting device/IP until Main Admin unblocks it."""
        with self.lock:
            self._prune()
            req = self.requests.get(req_id)
            if not req:
                raise ValueError('Access request not found')
            req['status'] = 'blocked'
            req['credential'] = ''
            bid = secrets.token_hex(8)
            self.blocked[bid] = {
                'id': bid,
                'name': req.get('name', 'Blocked Device')[:60],
                'device_id': req.get('device_id', ''),
                'ip': req.get('ip', ''),
                'blocked_at': time.time(),
            }
            self.write(self.blocked_path, self.blocked)
            return {'ok': True, 'blocked': self.blocked[bid]}

    def list_blocked(self):
        with self.lock:
            return sorted(
                [dict(v) for v in self.blocked.values() if isinstance(v, dict)],
                key=lambda x: x.get('blocked_at', 0),
                reverse=True,
            )

    def unblock_device(self, block_id):
        with self.lock:
            self.blocked.pop(str(block_id or ''), None)
            self.write(self.blocked_path, self.blocked)
            return {'ok': True}

    def claim_request(self, req_id, claim_secret):
        with self.lock:
            self._prune()
            req = self.requests.get(req_id)
            if not req or not hmac.compare_digest(str(claim_secret or ''), req['claim_secret']):
                return {'status': 'expired'}
            st = req['status']
            if st == 'approved' and req.get('credential'):
                cred = req['credential']
                role = req['role']
                perms = dict(req['perms'])
                self.requests.pop(req_id, None)  # Claimable strictly once!
                return {'status': 'approved', 'credential': cred, 'role': role, 'perms': perms}
            if st in ('denied', 'blocked'):
                self.requests.pop(req_id, None)
                return {'status': st}
            return {'status': 'pending'}

    def view_invitation(self):
        return self.create_invite(label='Viewer', perms=VIEW_ONLY_PERMS, session_hours=720)

    def pair(self, supplied, master, name):
        with self.lock:
            if not isinstance(supplied, str) or not supplied:
                raise ValueError('Invalid pairing key')
            self._prune()
            role = ''
            perms = dict(ADMIN_PERMS)
            session_ttl = 30 * 86400
            label_override = ''
            matched_tok = None
            if hmac.compare_digest(supplied, master):
                role = 'control'
            else:
                for tok, inv in list(self.invites.items()):
                    if hmac.compare_digest(supplied, tok) and time.time() < inv['expires_at']:
                        matched_tok = tok
                        role = inv['role']
                        perms = dict(inv['perms'])
                        session_ttl = inv['session_ttl']
                        label_override = inv.get('label', '')
                        break
            if not role:
                raise ValueError('Invalid or expired pairing key')
            if len(self.items) >= 100:
                raise ValueError('Device limit reached; revoke an unused device')
            credential = secrets.token_urlsafe(32)
            digest = hashlib.sha256(credential.encode()).hexdigest()
            now = time.time()
            dev_name = label_override or str(name or 'Browser')
            updated = dict(self.items)
            updated[digest] = {
                'id': digest[:16],
                'name': dev_name[:100],
                'role': role,
                'perms': perms,
                'created': now,
                'last_seen': now,
                'expires': now + session_ttl,
            }
            self.write(self.path, updated)
            self.items = updated
            if matched_tok is not None:
                self.invites.pop(matched_tok)
                if self.invite == matched_tok:
                    self.invite = ''
            return credential, role

    def authenticate(self, supplied, master):
        if not isinstance(supplied, str) or not supplied:
            return None
        if hmac.compare_digest(supplied, master):
            return {'id': 'owner-key', 'role': 'control', 'perms': dict(ADMIN_PERMS)}
        digest = hashlib.sha256(supplied.encode()).hexdigest()
        with self.lock:
            item = self.items.get(digest)
            if not item or item['expires'] <= time.time():
                return None
            item['last_seen'] = time.time()
            out = dict(item)
            out['perms'] = perms_for_item(item)
            return out

    def update_permissions(self, device_id, perms):
        with self.lock:
            for item in self.items.values():
                if item.get('id') == device_id:
                    if item.get('role') == 'control':
                        raise ValueError('Cannot restrict Main Admin device; revoke it instead')
                    clean = normalize_guest_perms(perms)
                    item['perms'] = clean
                    item['role'] = 'guest' if (clean['pc_control'] or clean['bot_control'] or clean['files']) else 'view'
                    self.write(self.path, self.items)
                    out = dict(item)
                    out['perms'] = clean
                    return out
            raise ValueError('Device not found')

    def list_devices(self):
        with self.lock:
            self._prune()
            out = []
            for item in self.items.values():
                d = dict(item)
                d['perms'] = perms_for_item(item)
                out.append(d)
            return out

    def revoke(self, device_id=None):
        with self.lock:
            if device_id is None:
                self.items.clear()
                self.invites.clear()
                self.invite = ''
            else:
                self.items = {k: v for k, v in self.items.items() if v['id'] != device_id}
            self.write(self.path, self.items)
