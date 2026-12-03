"""Per-device credentials; only SHA-256 credential digests are persisted."""
import hashlib
import hmac
import secrets
import threading
import time


class AccessSessions:
    def __init__(self, path, read, write):
        self.path, self.write = path, write
        self.lock = threading.RLock()
        self.items = read(path, {})
        self.invite = ''
        self.invite_until = 0
        self._prune()

    def _prune(self):
        now = time.time()
        self.items = {k: v for k, v in self.items.items()
                      if isinstance(v, dict) and v.get('expires', 0) > now}

    def view_invitation(self):
        with self.lock:
            self.invite = secrets.token_urlsafe(32)
            self.invite_until = time.time() + 600
            return {'token': self.invite, 'expires_at': self.invite_until, 'role': 'view'}

    def pair(self, supplied, master, name):
        with self.lock:
            if not isinstance(supplied, str) or not supplied:
                raise ValueError('Invalid pairing key')
            role = 'control' if hmac.compare_digest(supplied, master) else ''
            if not role and self.invite and time.time() < self.invite_until and hmac.compare_digest(supplied, self.invite):
                role = 'view'
                self.invite = ''  # One use, ten minute invitation.
            if not role:
                raise ValueError('Invalid or expired pairing key')
            self._prune()
            if len(self.items) >= 100:
                raise ValueError('Device limit reached; revoke an unused device')
            credential = secrets.token_urlsafe(32)
            digest = hashlib.sha256(credential.encode()).hexdigest()
            now = time.time()
            self.items[digest] = {'id': digest[:16], 'name': str(name or 'Browser')[:100],
                                  'role': role, 'created': now, 'last_seen': now,
                                  'expires': now + 30 * 86400}
            self.write(self.path, self.items)
            return credential, role

    def authenticate(self, supplied, master):
        if not isinstance(supplied, str) or not supplied:
            return None
        if hmac.compare_digest(supplied, master):
            return {'id': 'owner-key', 'role': 'control'}
        digest = hashlib.sha256(supplied.encode()).hexdigest()
        with self.lock:
            item = self.items.get(digest)
            if not item or item['expires'] <= time.time():
                return None
            item['last_seen'] = time.time()
            return dict(item)

    def list_devices(self):
        with self.lock:
            self._prune()
            return list(self.items.values())

    def revoke(self, device_id=None):
        with self.lock:
            if device_id is None:
                self.items.clear()
                self.invite = ''
            else:
                self.items = {k: v for k, v in self.items.items() if v['id'] != device_id}
            self.write(self.path, self.items)
