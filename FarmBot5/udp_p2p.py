"""Ultra-low-latency Direct P2P UDP video + unordered gamepad tunnel with STUN & XOR-FEC.

Zero external dependencies (stdlib only).
Bypasses Cloudflare Tunnel whenever NAT permits direct UDP hole-punching (cutting College->Home RTT
from ~130-190ms down to ~35-65ms and eliminating TCP Head-of-Line freezes!).
Falls back seamlessly to Dual-Socket Cloudflare WebSocket when campus firewalls block UDP.
"""
import hmac
import json
import secrets
import socket
import struct
import threading
import time

MAGIC = b'FB6U'
PKT_HELLO = 1
PKT_HELLO_ACK = 2
PKT_VIDEO_CHUNK = 3
PKT_CONTROL = 4
PKT_CONTROL_REPLY = 5
PKT_NACK_KF = 6
PKT_BYE = 7
PKT_FEC_PARITY = 8

HEADER_LEN = 13  # MAGIC(4) + pkt_type(1) + token_prefix(8)
MAX_CHUNK_DATA = 1152
FEC_GROUP_SIZE = 4

STUN_MAGIC_COOKIE = 0x2112A442
DEFAULT_STUN_SERVERS = (
    ('stun.l.google.com', 19302),
    ('stun.cloudflare.com', 3478),
)


def stun_discover(sock, servers=DEFAULT_STUN_SERVERS, timeout=0.6):
    """RFC 5389 STUN Binding Request on an existing bound UDP socket -> (public_ip, public_port)."""
    orig_timeout = sock.gettimeout()
    try:
        sock.settimeout(timeout)
        for host, port in servers:
            tx_id = secrets.token_bytes(12)
            req = struct.pack('>HHI12s', 0x0001, 0, STUN_MAGIC_COOKIE, tx_id)
            try:
                sock.sendto(req, (host, port))
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    try:
                        data, _ = sock.recvfrom(1024)
                    except socket.timeout:
                        break
                    if len(data) < 20:
                        continue
                    mtype, mlen, cookie, rtx = struct.unpack_from('>HHI12s', data, 0)
                    if mtype != 0x0101 or cookie != STUN_MAGIC_COOKIE or rtx != tx_id:
                        continue
                    pos = 20
                    end = min(len(data), 20 + mlen)
                    while pos + 4 <= end:
                        atype, alen = struct.unpack_from('>HH', data, pos)
                        pos += 4
                        if pos + alen > end:
                            break
                        val = data[pos:pos + alen]
                        pos += (alen + 3) & ~3
                        if atype == 0x0020 and alen >= 8 and val[1] == 0x01:
                            # XOR-MAPPED-ADDRESS (IPv4)
                            xport = struct.unpack_from('>H', val, 2)[0] ^ (STUN_MAGIC_COOKIE >> 16)
                            xip_int = struct.unpack_from('>I', val, 4)[0] ^ STUN_MAGIC_COOKIE
                            ip_str = socket.inet_ntoa(struct.pack('>I', xip_int))
                            return ip_str, xport
                        if atype == 0x0001 and alen >= 8 and val[1] == 0x01:
                            # MAPPED-ADDRESS (IPv4)
                            mport = struct.unpack_from('>H', val, 2)[0]
                            ip_str = socket.inet_ntoa(val[4:8])
                            return ip_str, mport
            except OSError:
                continue
    finally:
        try:
            sock.settimeout(orig_timeout)
        except OSError:
            pass
    return '', 0


def build_packet(pkt_type, token_prefix, body=b''):
    return MAGIC + bytes([pkt_type & 0xFF]) + token_prefix[:8] + body


def parse_packet(raw, expected_token_prefix):
    """Validate magic & constant-time 8-byte token prefix; return (pkt_type, body) or (0, b'')."""
    if not raw or len(raw) < HEADER_LEN or raw[:4] != MAGIC:
        return 0, b''
    if not hmac.compare_digest(raw[5:13], expected_token_prefix[:8]):
        return 0, b''
    return raw[4], raw[HEADER_LEN:]


def encode_video_frame_packets(token_prefix, frame_id, is_key, ts_ms, payload_bytes):
    """Split an Annex-B frame into MTU-safe UDP chunks + 1 XOR parity FEC packet per 6-chunk group."""
    if not payload_bytes:
        return []
    total = len(payload_bytes)
    chunk_cnt = (total + MAX_CHUNK_DATA - 1) // MAX_CHUNK_DATA
    if chunk_cnt > 250:
        # Guard against pathological frames exceeding 1-byte chunk_cnt
        return []
    flags = 1 if is_key else 0
    out = []
    chunks = []
    for idx in range(chunk_cnt):
        start = idx * MAX_CHUNK_DATA
        part = payload_bytes[start:start + MAX_CHUNK_DATA]
        chunks.append(part)
        # Body: frame_id(4B) + chunk_idx(1B) + chunk_cnt(1B) + flags(1B) + ts_ms(4B) + part
        hdr = struct.pack('>IBBBI', frame_id & 0xFFFFFFFF, idx, chunk_cnt, flags, ts_ms & 0xFFFFFFFF)
        out.append(build_packet(PKT_VIDEO_CHUNK, token_prefix, hdr + part))

    # Emit lightweight XOR parity FEC packet for every group (3 chunks on keyframes, 4 chunks on P-frames!)
    if chunk_cnt >= 2:
        gsize = 3 if (is_key and chunk_cnt >= 4) else FEC_GROUP_SIZE
        for g_start in range(0, chunk_cnt, gsize):
            group = chunks[g_start:g_start + gsize]
            g_len = len(group)
            if g_len < 2:
                continue
            max_len = max(len(c) for c in group)
            parity = bytearray(max_len)
            len_xor = 0
            for c in group:
                len_xor ^= len(c)
                for i, b in enumerate(c):
                    parity[i] ^= b
            # Body: frame_id(4B) + group_start(1B) + group_len(1B) + flags(1B) + ts_ms(4B) + len_xor(2B) + chunk_cnt(1B) + parity
            fhdr = struct.pack(
                '>IBBBIHB',
                frame_id & 0xFFFFFFFF,
                g_start,
                g_len,
                flags,
                ts_ms & 0xFFFFFFFF,
                len_xor & 0xFFFF,
                chunk_cnt,
            )
            out.append(build_packet(PKT_FEC_PARITY, token_prefix, fhdr + bytes(parity)))
    return out


def decode_xor_fec_recovery(chunks_map, group_start, group_len, len_xor, parity_data):
    """If exactly 1 chunk in [group_start, group_start + group_len) is missing, recover it via XOR."""
    missing_idx = -1
    for i in range(group_start, group_start + group_len):
        if i not in chunks_map:
            if missing_idx >= 0:
                return None  # 2+ chunks missing in this group -> cannot recover
            missing_idx = i
    if missing_idx < 0:
        return None  # Already complete
    rec = bytearray(parity_data)
    rec_len = int(len_xor)
    for i in range(group_start, group_start + group_len):
        if i == missing_idx:
            continue
        c = chunks_map[i]
        rec_len ^= len(c)
        if len(c) > len(rec):
            rec.extend(b'\x00' * (len(c) - len(rec)))
        for j, b in enumerate(c):
            rec[j] ^= b
    if rec_len < 0 or rec_len > len(rec):
        return None
    return missing_idx, bytes(rec[:rec_len])


def _get_local_ipv4s():
    ips = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith('127.') and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('8.8.8.8', 80))
        ip = s.getsockname()[0]
        s.close()
        if ip and not ip.startswith('127.') and ip not in ips:
            ips.insert(0, ip)
    except OSError:
        pass
    return ips


class UdpP2pSession:
    """One authenticated Direct UDP P2P streaming + unordered gamepad session."""

    def __init__(self, manager, session_id, ctrl, dev_key, perms, cfg):
        self.manager = manager
        self.session_id = session_id
        self.ctrl = ctrl
        self.dev_key = str(dev_key or 'client')
        self.perms = dict(perms or {})
        self.target = str(cfg.get('target') or 'monitor:0')
        self.quality = str(cfg.get('quality') or '900')
        if self.quality not in ('360', '720', '900', '1080', '1080u'):
            self.quality = '900'
        self.fps = max(15, min(90, int(cfg.get('fps') or 60)))
        self.codec = 'hevc' if str(cfg.get('codec') or 'hevc').lower() in ('hevc', 'h265') else 'h264'
        self.gaming = bool(cfg.get('gaming', False))
        self.is_buddy_only = (
            bool(self.perms.get('gaming_buddy'))
            and not bool(self.perms.get('pc_control'))
            and not bool(self.perms.get('admin'))
        )

        self.token = secrets.token_bytes(16)
        self.token_hex = self.token.hex()
        self.token_prefix = self.token[:8]
        self.closed = threading.Event()
        self.peer_ready = threading.Event()
        self._lock = threading.Lock()
        self.peer_addr = None
        self.last_rx = time.monotonic()
        self.created_at = time.monotonic()
        self._used_gamepad = False
        self._frame_id = 0
        self._ctrl_seq = 0
        self._sub = None
        self._ch = None
        self._stream_info = ''

        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(('0.0.0.0', 0))
        try:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1024 * 1024)
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 512 * 1024)
        except OSError:
            pass
        self.local_port = self.sock.getsockname()[1]
        self.public_ip, self.public_port = stun_discover(self.sock, timeout=0.55)
        self.lan_ips = _get_local_ipv4s()

        # Candidate client endpoints to punch toward
        self._punch_targets = []
        for ip_k, port_k in (('client_public_ip', 'client_public_port'), ('client_local_ip', 'client_local_port')):
            cip = str(cfg.get(ip_k) or '').strip()
            try:
                cport = int(cfg.get(port_k) or 0)
            except (TypeError, ValueError):
                cport = 0
            if cip and 1 <= cport <= 65535 and (cip, cport) not in self._punch_targets:
                self._punch_targets.append((cip, cport))

        self.sock.settimeout(0.25)
        self._rx_thread = threading.Thread(target=self._recv_loop, daemon=True)
        self._punch_thread = threading.Thread(target=self._punch_loop, daemon=True)
        self._vid_thread = None
        self._rx_thread.start()
        self._punch_thread.start()

    def _send_raw(self, raw, addr=None):
        dst = addr or self.peer_addr
        if not dst or self.closed.is_set():
            return
        try:
            self.sock.sendto(raw, dst)
        except OSError:
            pass

    def _send_control_reply(self, obj):
        with self._lock:
            self._ctrl_seq = (self._ctrl_seq + 1) & 0xFFFFFFFF
            seq = self._ctrl_seq
        body = struct.pack('>I', seq) + json.dumps(obj).encode('utf-8')
        self._send_raw(build_packet(PKT_CONTROL_REPLY, self.token_prefix, body))

    def _punch_loop(self):
        hello = build_packet(PKT_HELLO, self.token_prefix, self.token)
        deadline = time.monotonic() + 3.5
        while not self.closed.is_set() and not self.peer_ready.is_set() and time.monotonic() < deadline:
            for addr in self._punch_targets:
                self._send_raw(hello, addr=addr)
            self.closed.wait(0.12)

    def _on_peer_connected(self, addr):
        start_vid = False
        with self._lock:
            self.peer_addr = addr
            if not self.peer_ready.is_set():
                self.peer_ready.set()
                start_vid = True
        ack_body = self.token + (self._stream_info.encode('utf-8') if self._stream_info else b'')
        self._send_raw(build_packet(PKT_HELLO_ACK, self.token_prefix, ack_body), addr=addr)
        if start_vid:
            rm = self.ctrl.gaming()
            rm.register_rumble_sink(self.dev_key, self._on_rumble)
            self._vid_thread = threading.Thread(target=self._video_loop, daemon=True)
            self._vid_thread.start()

    def _on_rumble(self, large_m, small_m):
        self._send_control_reply({'type': 'rumble', 'large': large_m, 'small': small_m})

    def _recv_loop(self):
        rm = self.ctrl.gaming()
        while not self.closed.is_set():
            if time.monotonic() - self.last_rx > 12.0:
                break
            try:
                raw, addr = self.sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            ptype, body = parse_packet(raw, self.token_prefix)
            if not ptype:
                continue
            self.last_rx = time.monotonic()
            if ptype == PKT_HELLO:
                if len(body) >= 16 and hmac.compare_digest(body[:16], self.token):
                    self._on_peer_connected(addr)
            elif ptype == PKT_BYE:
                break
            elif ptype == PKT_NACK_KF:
                ch = self._ch
                if ch is not None:
                    try:
                        ch.request_keyframe()
                    except Exception:
                        pass
            elif ptype == PKT_CONTROL and len(body) >= 5:
                with self._lock:
                    self.peer_addr = addr
                ctrl_seq = struct.unpack_from('>I', body, 0)[0]
                try:
                    msg = json.loads(body[4:].decode('utf-8', errors='replace'))
                except ValueError:
                    continue
                mtype = msg.get('type')
                if mtype == 'gamepad':
                    if self.perms.get('gaming_buddy') or self.perms.get('pc_control') or self.perms.get('admin'):
                        self._used_gamepad = True
                        # I1: Pass UDP control sequence into GamingRoomManager so stale out-of-order presses never override releases!
                        if 'seq' not in msg:
                            msg['seq'] = ctrl_seq
                        try:
                            rm.route_gamepad(self.dev_key, msg, is_admin=bool(self.perms.get('admin')))
                        except Exception:
                            pass
                elif mtype == 'room_ping':
                    t1_ms = int(time.monotonic() * 1000.0)
                    t2_ms = int(time.monotonic() * 1000.0)
                    self._send_control_reply({'type': 'room_pong', 't': msg.get('t', 0), 't1': t1_ms, 't2': t2_ms})
                elif not self.is_buddy_only:
                    if self.gaming and rm.active and rm.locked_no_touch:
                        if mtype != 'audio_route' or not (self.perms.get('admin') or self.perms.get('pc_control')):
                            continue
                    if self.target.startswith('monitor:') and not self.perms.get('pc_control'):
                        continue
                    try:
                        with self.ctrl.input_lock:
                            self.ctrl.session_stream_input(self, self.target, msg)
                    except Exception:
                        pass
        self.close()

    def _video_loop(self):
        import h264_streamer as _h264
        import stream_runtime as _sr
        # Detect whether peer_addr is LAN or WAN
        peer_ip = self.peer_addr[0] if self.peer_addr else ''
        is_lan = peer_ip.startswith(('192.168.', '10.', '127.')) or (
            peer_ip.startswith('172.') and len(peer_ip.split('.')) == 4
            and peer_ip.split('.')[1].isdigit() and 16 <= int(peer_ip.split('.')[1]) <= 31
        )
        sub, ch = _sr.subscribe_shared_channel(
            self.ctrl,
            self.target,
            self.quality,
            self.fps,
            self.codec,
            is_lan=is_lan,
            gaming=self.gaming,
            encoder_factory=_h264.H264Encoder,
            on_status=self.ctrl.record_stream_status,
        )
        self._sub = sub
        self._ch = ch
        sent_info = ''
        drop_until_key = False
        try:
            while not self.closed.is_set() and not ch.stop.is_set():
                if sub.info_payload and sub.info_payload != sent_info:
                    sent_info = sub.info_payload
                    self._stream_info = sent_info
                    ack_body = self.token + sent_info.encode('utf-8')
                    self._send_raw(build_packet(PKT_HELLO_ACK, self.token_prefix, ack_body))
                pkt = sub.get_packet(timeout=0.15)
                if pkt is None or len(pkt) < 6:
                    continue
                is_key = (pkt[0] == 1)
                if drop_until_key and not is_key:
                    continue
                ts_ms = struct.unpack_from('>I', pkt, 1)[0]
                au = pkt[5:]
                self._frame_id = (self._frame_id + 1) & 0xFFFFFFFF
                dgrams = encode_video_frame_packets(self.token_prefix, self._frame_id, is_key, ts_ms, au)
                if not dgrams and au:
                    # N1: Oversize frame (>250 chunks): notify client, skip dependent P-frames, request fresh IDR!
                    drop_until_key = True
                    self._send_control_reply({'type': 'udp_oversize', 'frame_id': self._frame_id, 'bytes': len(au)})
                    try:
                        ch.request_keyframe()
                    except Exception:
                        pass
                    continue
                drop_until_key = False
                # N5: Byte-paced UDP burst smoothing (scales to bitrate instead of hardcoded 4-packet sleep!)
                t_send0 = time.perf_counter()
                bytes_paced = 0
                target_bps = 45_000_000.0 if is_lan else 14_000_000.0  # bits/sec pacing ceiling
                bytes_per_sec = target_bps / 8.0
                for dg in dgrams:
                    self._send_raw(dg)
                    bytes_paced += len(dg)
                    if len(dgrams) > 6:
                        want_elapsed = bytes_paced / bytes_per_sec
                        actual_elapsed = time.perf_counter() - t_send0
                        if want_elapsed - actual_elapsed >= 0.00025:
                            time.sleep(min(0.002, want_elapsed - actual_elapsed))
                dt_udp_ms = (time.perf_counter() - t_send0) * 1000.0
                try:
                    sub.record_delivery(dt_udp_ms, sub.last_queue_age_ms)
                except Exception:
                    pass
        finally:
            try:
                sub.close()
            except Exception:
                pass
            self._sub = None
            self._ch = None

    def close(self):
        if self.closed.is_set():
            return
        self.closed.set()
        try:
            self._send_raw(build_packet(PKT_BYE, self.token_prefix))
        except Exception:
            pass
        try:
            self.ctrl.gaming().unregister_rumble_sink(self.dev_key, self._on_rumble)
        except Exception:
            pass
        try:
            self.ctrl.release_stream_input(self, release_mods=True)
        except Exception:
            pass
        if self._used_gamepad:
            try:
                rm = self.ctrl.gaming()
                rm.clear_device_seq(self.dev_key)
                my_slot = rm.seat_for_device(self.dev_key)
                if my_slot > 0 and getattr(rm, 'pool', None) is not None:
                    rm.pool.reset_slot(my_slot)
            except Exception:
                pass
        try:
            self.sock.close()
        except OSError:
            pass
        self.manager._remove(self.session_id, self)


class UdpP2pManager:
    """Tracks active Direct P2P UDP sessions on the PC host."""

    def __init__(self):
        self._lock = threading.Lock()
        self._sessions = {}

    def create_offer(self, ctrl, dev_key, perms, cfg):
        sid = secrets.token_hex(6)
        sess = UdpP2pSession(self, sid, ctrl, dev_key, perms, cfg)
        with self._lock:
            # Keep at most 4 concurrent P2P sessions (close oldest if exceeded)
            if len(self._sessions) >= 4:
                old_id = next(iter(self._sessions))
                old = self._sessions.pop(old_id, None)
                if old:
                    threading.Thread(target=old.close, daemon=True).start()
            self._sessions[sid] = sess
        return {
            'ok': True,
            'session_id': sid,
            'token': sess.token_hex,
            'host_public_ip': sess.public_ip,
            'host_public_port': sess.public_port,
            'host_lan_ips': sess.lan_ips,
            'host_port': sess.local_port,
        }

    def close_session(self, session_id):
        with self._lock:
            sess = self._sessions.pop(str(session_id or ''), None)
        if sess:
            sess.close()
            return {'ok': True, 'closed': True}
        return {'ok': True, 'closed': False}

    def close_all(self):
        with self._lock:
            all_s = list(self._sessions.values())
            self._sessions.clear()
        for s in all_s:
            try:
                s.close()
            except Exception:
                pass

    def _remove(self, sid, sess):
        with self._lock:
            if self._sessions.get(sid) is sess:
                self._sessions.pop(sid, None)
