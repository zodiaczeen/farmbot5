"""Ultra-low-latency Direct P2P UDP video + unordered gamepad tunnel with STUN & XOR-FEC.

Zero external dependencies (stdlib only).
Bypasses Cloudflare Tunnel whenever NAT permits direct UDP hole-punching (cutting College->Home RTT
from ~130-190ms down to ~35-65ms and eliminating TCP Head-of-Line freezes!).
Falls back seamlessly to Dual-Socket Cloudflare WebSocket when campus firewalls block UDP.
"""
import base64
import hmac
import json
import secrets
import socket
import struct
import threading
import time
import urllib.parse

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


def encode_video_frame_packets(token_prefix, frame_id, is_key, ts_ms, payload_bytes, fec_group_size=FEC_GROUP_SIZE):
    """Split an Annex-B frame into MTU-safe UDP chunks + adaptive XOR parity FEC packets."""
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

    # Adaptive XOR parity FEC (0=off on lossless LAN, 2..8 chunks per parity group)
    eff_fec = int(fec_group_size)
    if eff_fec > 0 and chunk_cnt >= 2:
        gsize = 3 if (is_key and chunk_cnt >= 4 and eff_fec > 3) else eff_fec
        for g_start in range(0, chunk_cnt, gsize):
            group = chunks[g_start:g_start + gsize]
            g_len = len(group)
            if g_len < 2:
                continue
            max_len = max(len(c) for c in group)
            # XOR chunks in bulk. Little endian implicitly pads the tail
            # of the shorter last chunk with zeros, preserving the wire format.
            parity = 0
            len_xor = 0
            for c in group:
                len_xor ^= len(c)
                parity ^= int.from_bytes(c, 'little')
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
            out.append(build_packet(PKT_FEC_PARITY, token_prefix, fhdr + parity.to_bytes(max_len, 'little')))
    return out


def decode_xor_fec_recovery(chunks_map, group_start, group_len, len_xor, parity_data):
    """If exactly 1 chunk in [group_start, group_start + group_len) is missing, recover it via bulk XOR."""
    missing_idx = -1
    for i in range(group_start, group_start + group_len):
        if i not in chunks_map:
            if missing_idx >= 0:
                return None  # 2+ chunks missing in this group -> cannot recover
            missing_idx = i
    if missing_idx < 0:
        return None  # Already complete
    rec_int = int.from_bytes(parity_data, 'little')
    max_len = len(parity_data)
    rec_len = int(len_xor)
    for i in range(group_start, group_start + group_len):
        if i == missing_idx:
            continue
        c = chunks_map[i]
        rec_len ^= len(c)
        if len(c) > max_len:
            max_len = len(c)
        rec_int ^= int.from_bytes(c, 'little')
    if rec_len < 0 or rec_len > max_len:
        return None
    return missing_idx, rec_int.to_bytes(max_len, 'little')[:rec_len]


def _is_virtual_vswitch_ip(ip_str):
    s = str(ip_str or '').strip()
    if s.startswith('10.77.0.') or s.startswith('169.254.'):
        return True
    if s.startswith('172.') and s.endswith('.1'):
        try:
            b = int(s.split('.')[1])
            if 16 <= b <= 31:
                return True
        except Exception:
            pass
    return False


def _get_local_ipv4s():
    ips = []
    primary = ''
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('8.8.8.8', 80))
        primary = s.getsockname()[0]
        s.close()
        if primary and not primary.startswith('127.') and not _is_virtual_vswitch_ip(primary):
            ips.append(primary)
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith('127.') and not _is_virtual_vswitch_ip(ip) and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    return ips


class _VmWsClient:
    """Minimal zero-dependency RFC 6455 WebSocket client for Host->VM in-memory vSwitch bridging."""

    def __init__(self, host, port, path_and_query, auth_token='', is_lan=True, timeout=5.0):
        self.sock = socket.create_connection((host, int(port)), timeout=timeout)
        try:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        self._send_lock = threading.Lock()
        self._rx_buf = bytearray()
        self.closed = False
        ws_key = base64.b64encode(secrets.token_bytes(16)).decode('ascii')
        lines = [
            f'GET {path_and_query} HTTP/1.1',
            f'Host: {host}:{port}',
            'Upgrade: websocket',
            'Connection: Upgrade',
            f'Sec-WebSocket-Key: {ws_key}',
            'Sec-WebSocket-Version: 13',
            f'X-FarmBot-Client-Link: {"lan" if is_lan else "wan"}',
        ]
        if auth_token:
            lines.append(f'Authorization: Bearer {auth_token}')
        req = ('\r\n'.join(lines) + '\r\n\r\n').encode('latin1')
        self.sock.sendall(req)
        self.sock.settimeout(timeout)
        hdr_buf = bytearray()
        while b'\r\n\r\n' not in hdr_buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                self.close()
                raise OSError('VM WebSocket closed during handshake')
            hdr_buf.extend(chunk)
            if len(hdr_buf) > 16384:
                self.close()
                raise OSError('VM WebSocket handshake headers too large')
        sep = hdr_buf.index(b'\r\n\r\n')
        status_line = hdr_buf[:sep].split(b'\r\n', 1)[0].decode('latin1', errors='replace')
        if ' 101 ' not in status_line:
            self.close()
            raise OSError(f'VM WebSocket upgrade rejected: {status_line}')
        self._rx_buf.extend(hdr_buf[sep + 4:])
        self.sock.settimeout(0.25)

    def _read_exact(self, n):
        while len(self._rx_buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self._rx_buf)))
            if not chunk:
                return None
            self._rx_buf.extend(chunk)
        out = bytes(self._rx_buf[:n])
        del self._rx_buf[:n]
        return out

    def recv_frame(self):
        """Read next RFC 6455 frame; returns (opcode, payload) or (None, b'') on timeout, (0, b'') on close."""
        if self.closed:
            return 0, b''
        try:
            b2 = self._read_exact(2)
        except socket.timeout:
            return None, b''
        except OSError:
            return 0, b''
        if b2 is None:
            return 0, b''
        opcode = b2[0] & 0x0F
        masked = (b2[1] & 0x80) != 0
        plen = b2[1] & 0x7F
        try:
            if plen == 126:
                ext = self._read_exact(2)
                if ext is None:
                    return 0, b''
                plen = struct.unpack('>H', ext)[0]
            elif plen == 127:
                ext = self._read_exact(8)
                if ext is None:
                    return 0, b''
                plen = struct.unpack('>Q', ext)[0]
            mask_key = self._read_exact(4) if masked else b''
            if masked and mask_key is None:
                return 0, b''
            if plen > 16 * 1024 * 1024:
                return 0, b''
            payload = self._read_exact(plen) if plen > 0 else b''
            if payload is None:
                return 0, b''
        except (socket.timeout, OSError):
            return 0, b''
        if masked and mask_key:
            arr = bytearray(payload)
            for i in range(len(arr)):
                arr[i] ^= mask_key[i & 3]
            payload = bytes(arr)
        if opcode == 0x8:
            return 0, b''
        if opcode == 0x9:
            self._send_frame(0xA, payload)
            return None, b''
        return opcode, payload

    def _send_frame(self, opcode, payload):
        if self.closed:
            return False
        data = payload if isinstance(payload, (bytes, bytearray)) else str(payload).encode('utf-8')
        mask = secrets.token_bytes(4)
        plen = len(data)
        hdr = bytearray([0x80 | (opcode & 0x0F)])
        if plen < 126:
            hdr.append(0x80 | plen)
        elif plen < 65536:
            hdr.append(0x80 | 126)
            hdr.extend(struct.pack('>H', plen))
        else:
            hdr.append(0x80 | 127)
            hdr.extend(struct.pack('>Q', plen))
        hdr.extend(mask)
        masked = bytearray(plen)
        for i in range(plen):
            masked[i] = data[i] ^ mask[i & 3]
        try:
            with self._send_lock:
                self.sock.sendall(bytes(hdr) + bytes(masked))
            return True
        except OSError:
            return False

    def send_text(self, text):
        return self._send_frame(0x1, text.encode('utf-8') if isinstance(text, str) else text)

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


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
        self._vm_ws = None
        self._vm_ctrl_ws = None
        self._stream_info = ''
        self.run_id = str(cfg.get('run_id') or '').strip()
        self.prefer_lan = bool(cfg.get('prefer_lan') or cfg.get('client_is_lan', False))

        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(('0.0.0.0', 0))
        try:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1024 * 1024)
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 512 * 1024)
            self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0x88)  # DSCP AF41 (WMM AC_VI Video) for 60 FPS video bursts
        except OSError:
            pass
        self.local_port = self.sock.getsockname()[1]
        if self.prefer_lan:
            # Skip 550ms public STUN round-trip on LAN so direct Wi-Fi UDP P2P attaches in <15ms!
            self.public_ip, self.public_port = '', 0
        else:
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
                vm_ws = self._vm_ws
                if vm_ws is not None:
                    try:
                        vm_ws.send_text('{"type":"req_kf"}')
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
                if mtype == 'rx_feedback':
                    try:
                        if msg.get('rtt_ms') and msg.get('rtt_fresh', True) is not False and hasattr(self.ctrl, 'turn_manager'):
                            self.ctrl.turn_manager().record_e2e_rtt(
                                msg.get('rtt_ms'),
                                transport=str(msg.get('transport') or 'udp-p2p'),
                                link='lan' if self.prefer_lan else 'wan',
                                target=self.target,
                            )
                    except Exception:
                        pass
                    if self.target == 'vm:gaming' and self._vm_ctrl_ws is not None:
                        try:
                            self._vm_ctrl_ws.send_text(json.dumps(msg))
                        except Exception:
                            pass
                    else:
                        try:
                            import stream_runtime as _sr
                            _sr.record_rx_feedback_for_target(self.target, msg)
                        except Exception:
                            pass
                    continue
                if mtype == 'room_ping':
                    # Bug fix: on vm:gaming, forward room_ping all the way to the VM so reported RTT
                    # measures the TRUE end-to-end Phone <-> Host <-> VM round-trip!
                    if self.target == 'vm:gaming' and self._vm_ctrl_ws is not None:
                        try:
                            self._vm_ctrl_ws.send_text(json.dumps(msg))
                            continue
                        except Exception:
                            pass
                    t1_ms = int(time.monotonic() * 1000.0)
                    t2_ms = int(time.monotonic() * 1000.0)
                    self._send_control_reply({'type': 'room_pong', 't': msg.get('t', 0), 't1': t1_ms, 't2': t2_ms})
                    continue
                if self.target == 'vm:gaming':
                    vm_ctrl = self._vm_ctrl_ws
                    if vm_ctrl is not None:
                        if mtype == 'gamepad' and 'seq' not in msg:
                            msg['seq'] = ctrl_seq
                        try:
                            vm_ctrl.send_text(json.dumps(msg))
                        except Exception:
                            pass
                    continue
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

    def _emit_encoded_packet(self, pkt, is_lan, on_oversize_kf=None):
        """Split one framed [is_key(1B)][ts_ms(4B)][Annex-B AU] into XOR-FEC UDP datagrams with byte pacing."""
        if not pkt or len(pkt) < 6:
            return None
        is_key = (pkt[0] == 1)
        ts_ms = struct.unpack_from('>I', pkt, 1)[0]
        au = pkt[5:]
        self._frame_id = (self._frame_id + 1) & 0xFFFFFFFF
        dgrams = encode_video_frame_packets(self.token_prefix, self._frame_id, is_key, ts_ms, au)
        if not dgrams and au:
            self._send_control_reply({'type': 'udp_oversize', 'frame_id': self._frame_id, 'bytes': len(au)})
            if callable(on_oversize_kf):
                try:
                    on_oversize_kf()
                except Exception:
                    pass
            return 'oversize'
        t_send0 = time.perf_counter()
        bytes_paced = 0
        target_bps = 45_000_000.0 if is_lan else 14_000_000.0
        bytes_per_sec = target_bps / 8.0
        for dg in dgrams:
            self._send_raw(dg)
            bytes_paced += len(dg)
            if len(dgrams) > 6:
                want_elapsed = bytes_paced / bytes_per_sec
                actual_elapsed = time.perf_counter() - t_send0
                if want_elapsed - actual_elapsed >= 0.00025:
                    time.sleep(min(0.002, want_elapsed - actual_elapsed))
        return (time.perf_counter() - t_send0) * 1000.0

    def _video_loop_vm(self, is_lan):
        """FarmBot v7 zero-reencode VM -> Direct UDP P2P + XOR-FEC bridge over in-memory Hyper-V vSwitch."""
        vm = self.ctrl.vm()
        st = vm.status()
        ip = st.get('ip') or ''
        if not st.get('farmbot_ready') or not ip:
            return
        tok = vm._auth_token()
        qs = urllib.parse.urlencode({
            'target': 'monitor:0',
            'quality': self.quality,
            'fps': self.fps,
            'codec': self.codec,
            'gaming': '1' if self.gaming else '0',
            'run_id': self.run_id or self.session_id,
        })
        ctrl_qs = urllib.parse.urlencode({
            'target': 'monitor:0',
            'mode': 'control',
            'gaming': '1' if self.gaming else '0',
        })
        vm_ws = None
        vm_ctrl = None
        try:
            vm_ws = _VmWsClient(ip, vm.vm_port, f'/ws/stream?{qs}', auth_token=tok, is_lan=is_lan, timeout=5.0)
            self._vm_ws = vm_ws
            try:
                vm_ctrl = _VmWsClient(ip, vm.vm_port, f'/ws/stream?{ctrl_qs}', auth_token=tok, is_lan=is_lan, timeout=3.0)
                self._vm_ctrl_ws = vm_ctrl
                def _vm_ctrl_rx():
                    while not self.closed.is_set() and not vm_ctrl.closed:
                        cop, cpay = vm_ctrl.recv_frame()
                        if cop == 0:
                            break
                        if cop == 0x1 and cpay:
                            try:
                                cobj = json.loads(cpay.decode('utf-8', errors='replace'))
                                if isinstance(cobj, dict) and cobj.get('type') in ('room_pong', 'rumble'):
                                    self._send_control_reply(cobj)
                            except ValueError:
                                pass
                threading.Thread(target=_vm_ctrl_rx, daemon=True, name='UdpVmCtrlRx').start()
            except OSError:
                vm_ctrl = None
            drop_until_key = False
            while not self.closed.is_set():
                op, payload = vm_ws.recv_frame()
                if op == 0:
                    break
                if op is None:
                    continue
                if op == 0x1:
                    txt = payload.decode('utf-8', errors='replace')
                    try:
                        obj = json.loads(txt)
                    except ValueError:
                        continue
                    otype = obj.get('type')
                    if otype == 'stream_info':
                        self._stream_info = txt
                        ack_body = self.token + txt.encode('utf-8')
                        self._send_raw(build_packet(PKT_HELLO_ACK, self.token_prefix, ack_body))
                    elif otype == 'stream_status':
                        obj['target'] = 'vm:gaming'
                        try:
                            self.ctrl.record_stream_status(obj)
                        except Exception:
                            pass
                elif op == 0x2 and len(payload) >= 6:
                    is_key = (payload[0] == 1)
                    if drop_until_key and not is_key:
                        continue
                    res = self._emit_encoded_packet(
                        payload, is_lan,
                        on_oversize_kf=lambda: vm_ws.send_text('{"type":"req_kf"}'),
                    )
                    drop_until_key = (res == 'oversize')
        except OSError:
            pass
        finally:
            self._vm_ws = None
            self._vm_ctrl_ws = None
            if vm_ws is not None:
                vm_ws.close()
            if vm_ctrl is not None:
                vm_ctrl.close()

    def _video_loop(self):
        import h264_streamer as _h264
        import stream_runtime as _sr
        # Detect whether peer_addr is LAN or WAN
        peer_ip = self.peer_addr[0] if self.peer_addr else ''
        is_lan = peer_ip.startswith(('192.168.', '10.', '127.')) or (
            peer_ip.startswith('172.') and len(peer_ip.split('.')) == 4
            and peer_ip.split('.')[1].isdigit() and 16 <= int(peer_ip.split('.')[1]) <= 31
        )
        if self.target == 'vm:gaming':
            self._video_loop_vm(is_lan)
            return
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
                res = self._emit_encoded_packet(pkt, is_lan, on_oversize_kf=ch.request_keyframe)
                if res == 'oversize':
                    drop_until_key = True
                    continue
                drop_until_key = False
                if isinstance(res, float):
                    try:
                        sub.record_delivery(res, sub.last_queue_age_ms)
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
        for ws in (self._vm_ws, self._vm_ctrl_ws):
            if ws is not None:
                try:
                    ws.close()
                except Exception:
                    pass
        self._vm_ws = None
        self._vm_ctrl_ws = None
        try:
            self.sock.close()
        except OSError:
            pass
        self.manager._remove(self.session_id, self)


class NativeCppUdpSession:
    """Zero-Python video delivery session owned directly by farmbot7_nvenc.exe (Winsock2 UDP + 64-bit XOR-FEC)."""

    def __init__(self, manager, session_id, ctrl, dev_key, perms, cfg, worker, channel):
        self.manager = manager
        self.session_id = session_id
        self.ctrl = ctrl
        self.dev_key = str(dev_key or 'client')
        self.perms = dict(perms or {})
        self.target = str(cfg.get('target') or 'monitor:0')
        self.gaming = bool(cfg.get('gaming', False))
        self.is_buddy_only = (
            bool(self.perms.get('gaming_buddy'))
            and not bool(self.perms.get('pc_control'))
            and not bool(self.perms.get('admin'))
        )
        self.worker = worker
        self.channel = channel
        self.token = secrets.token_bytes(16)
        self.token_hex = self.token.hex()
        self.closed = threading.Event()
        self._used_gamepad = False
        self.prefer_lan = bool(cfg.get('prefer_lan') or cfg.get('client_is_lan', False))
        self.bind_port = int(cfg.get('bind_port') or 0)
        self.bind_ip = str(cfg.get('bind_ip') or '').strip()
        self.lan_ips = _get_local_ipv4s()
        self.local_port = 0
        self.public_ip = ''
        self.public_port = 0
        self.relay_ip = ''
        self.relay_port = 0
        self.stun_public_ip = ''
        self.stun_public_port = 0
        self.turn_source = str((cfg.get('turn_udp') or {}).get('source') or '') if isinstance(cfg.get('turn_udp'), dict) else ''
        self.turn_rtt_ms = (cfg.get('turn_udp') or {}).get('rtt_ms') if isinstance(cfg.get('turn_udp'), dict) else None

        punch_targets = []
        perm_ips = []
        for ip_k, port_k in (('client_public_ip', 'client_public_port'), ('client_local_ip', 'client_local_port')):
            cip = str(cfg.get(ip_k) or '').strip()
            try:
                cport = int(cfg.get(port_k) or 0)
            except (TypeError, ValueError):
                cport = 0
            if cip and 1 <= cport <= 65535 and (cip, cport) not in punch_targets:
                punch_targets.append((cip, cport))
            if ip_k == 'client_public_ip' and cip and cip not in perm_ips:
                perm_ips.append(cip)
        http_ip = str(cfg.get('client_http_ip') or '').strip()
        if http_ip and http_ip not in perm_ips:
            perm_ips.append(http_ip)
        turn_udp = cfg.get('turn_udp') if (not self.prefer_lan and isinstance(cfg.get('turn_udp'), dict)) else None

        start_kwargs = dict(
            token_hex=self.token_hex,
            punch_targets=punch_targets,
            port=self.bind_port,
            is_lan=self.prefer_lan,
            stream_info=getattr(channel, 'info_json', '') or '',
            on_control=self._on_control,
            on_closed=self._on_udp_closed,
            timeout=3.5 if turn_udp else 2.5,
            bind_ip=self.bind_ip,
            owner_id=self.session_id,
        )
        if turn_udp:
            start_kwargs['turn_udp'] = turn_udp
            start_kwargs['perm_ips'] = perm_ips
        try:
            res = self.worker.start_native_udp(**start_kwargs)
        except TypeError:
            start_kwargs.pop('turn_udp', None)
            start_kwargs.pop('perm_ips', None)
            res = self.worker.start_native_udp(**start_kwargs)
        if not res.get('ok'):
            raise RuntimeError(res.get('error') or 'native_udp_start_failed')
        self.local_port = int(res.get('port') or 0)
        self.stun_public_ip = str(res.get('public_ip') or '')
        self.stun_public_port = int(res.get('public_port') or 0)
        self.relay_ip = str(res.get('relay_ip') or '')
        self.relay_port = int(res.get('relay_port') or 0)
        # When Cloudflare TURN UDP relay is allocated on WAN, advertise the guaranteed-reachable TURN relay IP:port
        # as host_public_ip/host_public_port so existing Android APK punches through Symmetric 5G CG-NAT automatically!
        if self.relay_ip and self.relay_port > 0:
            self.public_ip = self.relay_ip
            self.public_port = self.relay_port
        else:
            self.public_ip = self.stun_public_ip
            self.public_port = self.stun_public_port
        try:
            run_id = str(cfg.get('run_id') or cfg.get('session_id') or '').strip()
            if run_id and hasattr(channel, 'bind_udp_telemetry'):
                channel.bind_udp_telemetry(run_id)
        except Exception:
            pass
        try:
            self.ctrl.gaming().register_rumble_sink(self.dev_key, self._on_rumble)
        except Exception:
            pass

    def _on_rumble(self, large_m, small_m):
        try:
            self.worker.send_udp_reply({'type': 'rumble', 'large': large_m, 'small': small_m})
        except Exception:
            pass

    def _on_udp_closed(self, _reason):
        self.close()

    def _on_control(self, ctrl_seq, msg):
        if self.closed.is_set() or not isinstance(msg, dict):
            return
        mtype = msg.get('type')
        if mtype == 'rx_feedback':
            try:
                if msg.get('rtt_ms') and msg.get('rtt_fresh', True) is not False and hasattr(self.ctrl, 'turn_manager'):
                    self.ctrl.turn_manager().record_e2e_rtt(
                        msg.get('rtt_ms'),
                        transport=str(msg.get('transport') or ('udp-azure-turn' if self.turn_source == 'custom_turn' else ('udp-cf-turn' if self.turn_source else 'udp-lan'))),
                        link='lan' if self.prefer_lan else 'wan',
                        target=self.target,
                    )
            except Exception:
                pass
            try:
                import stream_runtime as _sr
                _sr.record_rx_feedback_for_target(self.target, msg)
            except Exception:
                pass
            return
        rm = self.ctrl.gaming()
        if mtype == 'gamepad':
            if self.perms.get('gaming_buddy') or self.perms.get('pc_control') or self.perms.get('admin'):
                self._used_gamepad = True
                if 'seq' not in msg:
                    msg['seq'] = ctrl_seq
                try:
                    rm.route_gamepad(self.dev_key, msg, is_admin=bool(self.perms.get('admin')))
                except Exception:
                    pass
        elif not self.is_buddy_only:
            if self.gaming and rm.active and rm.locked_no_touch:
                if mtype != 'audio_route' or not (self.perms.get('admin') or self.perms.get('pc_control')):
                    return
            if self.target.startswith('monitor:') and not self.perms.get('pc_control'):
                return
            try:
                with self.ctrl.input_lock:
                    self.ctrl.session_stream_input(self, self.target, msg)
            except Exception:
                pass

    def close(self):
        if self.closed.is_set():
            return
        self.closed.set()
        try:
            self.worker.stop_native_udp(owner_id=self.session_id)
        except TypeError:
            try:
                self.worker.stop_native_udp()
            except Exception:
                pass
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
        self.manager._remove(self.session_id, self)


class RawUdpVmRelaySession:
    """Zero-decode raw UDP datagram forwarder for unconfigured Default Switch LAN -> VM C++ UDP socket."""

    def __init__(self, manager, session_id, vm_ip, vm_port, token_hex):
        self.manager = manager
        self.session_id = session_id
        self.vm_addr = (str(vm_ip), int(vm_port))
        self.token_hex = str(token_hex)
        self.closed = threading.Event()
        self.lan_ips = _get_local_ipv4s()
        self.public_ip = ''
        self.public_port = 0
        self._peer_addr = None
        self._last_rx = time.monotonic()

        self.sock_ext = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock_ext.bind(('0.0.0.0', 0))
        self.sock_vm = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock_vm.bind(('0.0.0.0', 0))
        for s in (self.sock_ext, self.sock_vm):
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 2 * 1024 * 1024)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2 * 1024 * 1024)
                s.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0x88)  # DSCP AF41 (WMM AC_VI Video) for 60 FPS video bursts
                s.settimeout(0.25)
            except OSError:
                pass
        self.local_port = self.sock_ext.getsockname()[1]
        self._t_ext = threading.Thread(target=self._pump_ext_to_vm, daemon=True)
        self._t_vm = threading.Thread(target=self._pump_vm_to_ext, daemon=True)
        self._t_ext.start()
        self._t_vm.start()

    def _pump_ext_to_vm(self):
        while not self.closed.is_set():
            if time.monotonic() - self._last_rx > 14.0:
                break
            try:
                data, addr = self.sock_ext.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            self._last_rx = time.monotonic()
            self._peer_addr = addr
            try:
                self.sock_vm.sendto(data, self.vm_addr)
            except OSError:
                break
        self.close()

    def _pump_vm_to_ext(self):
        while not self.closed.is_set():
            try:
                data, _ = self.sock_vm.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            peer = self._peer_addr
            if peer is not None:
                try:
                    self.sock_ext.sendto(data, peer)
                except OSError:
                    break
        self.close()

    def close(self):
        if self.closed.is_set():
            return
        self.closed.set()
        for s in (self.sock_ext, self.sock_vm):
            try:
                s.close()
            except OSError:
                pass
        self.manager._remove(self.session_id, self)


class UdpP2pManager:
    """Tracks active Direct P2P UDP sessions on the PC host (prefers Native C++ Winsock2 engine)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._sessions = {}

    def _register_session(self, sid, sess):
        with self._lock:
            if len(self._sessions) >= 4:
                old_id = next(iter(self._sessions))
                old = self._sessions.pop(old_id, None)
                if old:
                    threading.Thread(target=old.close, daemon=True).start()
            self._sessions[sid] = sess

    def create_raw_vm_relay(self, vm_ip, vm_port, token_hex):
        sid = secrets.token_hex(6)
        sess = RawUdpVmRelaySession(self, sid, vm_ip, vm_port, token_hex)
        self._register_session(sid, sess)
        return {
            'ok': True,
            'session_id': sid,
            'token': sess.token_hex,
            'host_public_ip': '',
            'host_public_port': 0,
            'host_lan_ips': sess.lan_ips,
            'host_port': sess.local_port,
            'transport_engine': 'native_cpp_udp_raw_relay',
        }

    def create_offer(self, ctrl, dev_key, perms, cfg):
        sid = secrets.token_hex(6)
        target = str(cfg.get('target') or 'monitor:0')
        sess = None
        engine = 'python_udp'
        # Complete Native C++ Network Delivery: attach directly to live farmbot7_nvenc.exe when running!
        if target.startswith(('monitor:', 'hwnd:')):
            try:
                import stream_runtime as _sr
                wk, ch = _sr.find_active_native_worker(
                    target,
                    quality=cfg.get('quality'),
                    fps=cfg.get('fps'),
                    codec=cfg.get('codec'),
                )
                if wk is not None and ch is not None:
                    sess = NativeCppUdpSession(self, sid, ctrl, dev_key, perms, cfg, wk, ch)
                    engine = 'native_cpp_udp'
            except Exception:
                sess = None
        if sess is None:
            sess = UdpP2pSession(self, sid, ctrl, dev_key, perms, cfg)
        self._register_session(sid, sess)
        out = {
            'ok': True,
            'session_id': sid,
            'token': sess.token_hex,
            'host_public_ip': sess.public_ip,
            'host_public_port': sess.public_port,
            'host_lan_ips': sess.lan_ips,
            'host_port': sess.local_port,
            'transport_engine': engine,
        }
        if getattr(sess, 'relay_ip', '') and int(getattr(sess, 'relay_port', 0) or 0) > 0:
            out['turn_relay'] = True
            out['host_relay_ip'] = sess.relay_ip
            out['host_relay_port'] = int(sess.relay_port)
            out['host_stun_ip'] = getattr(sess, 'stun_public_ip', '')
            out['host_stun_port'] = int(getattr(sess, 'stun_public_port', 0) or 0)
            out['stun_public_ip'] = out['host_stun_ip']
            out['stun_public_port'] = out['host_stun_port']
            if getattr(sess, 'turn_source', ''):
                out['turn_source'] = sess.turn_source
            if getattr(sess, 'turn_rtt_ms', None) is not None:
                out['turn_rtt_ms'] = sess.turn_rtt_ms
        return out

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
