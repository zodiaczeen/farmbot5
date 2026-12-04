"""Bounded capture/encoding lifecycle shared by the authenticated stream handler."""
import ctypes
import json
import os
import threading
import time


def _enable_1ms_timer():
    """Lock Windows scheduler granularity to 1ms so 60 FPS (16.67ms) frame pacing has zero OS tick jitter."""
    if os.name != 'nt':
        return
    try:
        ctypes.windll.winmm.timeBeginPeriod(1)
    except Exception:
        pass


class CaptureSlot:
    def __init__(self, capture, stop, interval):
        self.capture, self.stop, self.interval = capture, stop, interval
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.frame = None
        self.at = 0.0
        self.seq = 0
        self.error = ''

    def _store_frame(self, frame):
        # Capture owns its buffer. Immutable DXGI frames (writeable=False) pass zero-copy safely;
        # mutable/reused GDI buffers are copied so the encoder never reads a mutated buffer.
        safe = frame if (hasattr(frame, 'flags') and not frame.flags.writeable) else frame.copy()
        now = time.monotonic()
        with self.cond:
            self.frame, self.at, self.error = safe, now, ''
            self.seq += 1
            self.cond.notify_all()

    def run(self):
        _enable_1ms_timer()
        next_tick = time.perf_counter()
        while not self.stop.is_set():
            try:
                frame = self.capture()
                if frame is None:
                    raise ValueError('Capture returned no frame')
                self._store_frame(frame)
            except Exception as exc:
                # Retry once immediately on transient MPO/DXGI glitches before dropping frame
                recovered = False
                if not self.stop.is_set():
                    try:
                        frame = self.capture()
                        if frame is not None:
                            self._store_frame(frame)
                            recovered = True
                    except Exception:
                        pass
                if not recovered:
                    with self.cond:
                        self.frame, self.error = None, str(exc)
                        self.seq += 1
                        self.cond.notify_all()
                    # Back off longer for offline emulators so we don't hammer adb.exe + ffmpeg
                    backoff = 3.0 if ('not found' in str(exc).lower() or 'offline' in str(exc).lower()) else 0.8
                    self.stop.wait(backoff)
                    next_tick = time.perf_counter()
                    continue
            # Sub-millisecond drift-free 60.000 Hz pacing: coarse OS wait until 1.8ms before tick,
            # then cooperative yield for exact 16.667ms cadence (eliminates Windows sleep wake jitter!).
            next_tick += self.interval
            now = time.perf_counter()
            rem = next_tick - now
            if rem < -self.interval * 2.0:
                next_tick = now
            elif rem > 0.0:
                if rem > 0.0022:
                    self.stop.wait(rem - 0.0018)
                while not self.stop.is_set():
                    if time.perf_counter() >= next_tick:
                        break
                    time.sleep(0)

    def wake(self):
        with self.cond:
            self.cond.notify_all()

    def wait_next(self, last_seq, timeout=0.25, max_age=2.0):
        """Event-driven wait for the exact next captured frame (eliminates dual-timer beat judder)."""
        with self.cond:
            if self.seq == last_seq and not self.stop.is_set():
                self.cond.wait(timeout=timeout)
            age = time.monotonic() - self.at if self.at else None
            frame = self.frame if age is not None and age <= max_age else None
            err = self.error or ('' if frame is not None else 'Waiting for a fresh capture')
            return frame, self.at, self.seq, age, err

    def snapshot(self, max_age=2.0):
        with self.lock:
            age = time.monotonic() - self.at if self.at else None
            frame = self.frame if age is not None and age <= max_age else None
            return frame, age, self.error or ('' if frame is not None else 'Waiting for a fresh capture')


def run_video(ctrl, state, closed, send, encoder_factory, on_status=None, disconnect=None):
    """Return False to use JPEG after bounded encoder failures; never overlap captures."""
    _enable_1ms_timer()
    failures = 0
    while not closed.is_set():
        if state['codec'] == 'jpeg':
            return False
        gen = state['gen']
        target = state['target']
        fps = state['fps']
        quality = state['quality']
        is_hevc = (state['codec'] == 'hevc')
        is_lan = bool(state.get('is_lan', False))
        # Direct Wi-Fi 6 LAN has zero Cloudflare hop -> Blu-ray 14 Mbps HEVC clarity!
        # WAN/Cloudflare uses smooth intra-refresh NVENC bitrate to prevent TCP HoL movie stop-motion!
        if is_lan:
            presets = {
                '360': (640, 360, 600 if is_hevc else 800),
                '720': (1280, 720, 4500 if is_hevc else 6000),
                '1080': (1920, 1080, 9000 if is_hevc else 12000),
                '1080u': (1920, 1080, 14000 if is_hevc else 18000),
            }
        else:
            presets = {
                '360': (640, 360, 450 if is_hevc else 550),
                '720': (1280, 720, 1800 if is_hevc else 2500),
                '1080': (1920, 1080, 3200 if is_hevc else 4200),
                '1080u': (1920, 1080, 4500 if is_hevc else 5500),
            }
        w, h, kbps = presets.get(quality, (1920, 1080, 3200 if is_hevc else 4200))
        stop = threading.Event()
        enc = None
        threads = []
        activity = {
            'output': time.monotonic(), 'sending': None, 'failed': '',
            'pkts': 0, 'last_send_ms': 0.0, 'max_send_ms': 0.0,
        }
        slot = CaptureSlot(lambda: ctrl.fast_stream_bgra(target), stop, 1.0 / fps)
        try:
            try:
                enc = encoder_factory(w, h, fps=fps, bitrate_kbps=kbps,
                                      codec=state['codec'], force_software=failures > 0, is_lan=is_lan)
            except TypeError:
                enc = encoder_factory(w, h, fps=fps, bitrate_kbps=kbps,
                                      codec=state['codec'], force_software=failures > 0)
            send(json.dumps({'type': 'stream_info', 'codec': enc.active_codec,
                             'codec_string': 'avc1.64002a' if enc.active_codec == 'h264' else '',
                             'backend': enc.backend, 'width': w, 'height': h,
                             'fps': fps, 'quality': quality, 'bitrate_kbps': kbps,
                             'link': 'lan' if is_lan else 'wan'}), opcode=1)

            def output(encoder=enc):
                try:
                    for packet in encoder.iter_packets():
                        if stop.is_set() or closed.is_set():
                            break
                        t_s = time.monotonic()
                        activity['sending'] = t_s
                        send(packet, opcode=2)
                        dt_ms = (time.monotonic() - t_s) * 1000.0
                        activity['sending'] = None
                        activity['output'] = time.monotonic()
                        activity['pkts'] += 1
                        activity['last_send_ms'] = dt_ms
                        if dt_ms > activity['max_send_ms']:
                            activity['max_send_ms'] = dt_ms
                    if not stop.is_set():
                        activity['failed'] = 'Encoder stopped producing video'
                        slot.wake()
                except (OSError, ValueError):
                    closed.set()
                    slot.wake()

            def watchdog(encoder=enc):
                while not stop.wait(0.5):
                    sending = activity['sending']
                    if sending is not None and time.monotonic() - sending > 8:
                        closed.set()
                        slot.wake()
                        if disconnect:
                            disconnect()
                        encoder.close()
                        return
                    frame, age, error = slot.snapshot()
                    if closed.is_set() or state['gen'] != gen:
                        slot.wake()
                        encoder.close()
                        return
                    if frame is not None and time.monotonic() - activity['output'] > 8:
                        activity['failed'] = 'Encoder stalled; recovering with a fallback'
                        slot.wake()
                        encoder.close()  # Also unblocks a stalled stdin writer.
                        return

            threads = [threading.Thread(target=slot.run, daemon=True),
                       threading.Thread(target=output, daemon=True),
                       threading.Thread(target=watchdog, daemon=True)]
            for thread in threads:
                thread.start()
            last_status = time.monotonic()
            last_pkts = 0
            last_seq = 0
            supports_cap_ts = bool(getattr(enc, 'supports_cap_ts', False))
            while not closed.is_set() and state['gen'] == gen:
                # Frame-driven wake: pushes each unique captured frame exactly once with zero beat judder!
                frame, cap_ts, seq, age, error = slot.wait_next(last_seq, timeout=0.2)
                now = time.monotonic()
                dt_st = now - last_status
                if dt_st >= 1.0:
                    cur_pkts = activity['pkts']
                    enc_fps = round((cur_pkts - last_pkts) / max(0.01, dt_st), 1)
                    last_pkts = cur_pkts
                    max_s_ms = round(activity['max_send_ms'], 1)
                    activity['max_send_ms'] = 0.0
                    status = {'type': 'stream_status', 'target': target,
                              'frame_age': age, 'error': error if frame is None else '',
                              'backend': enc.backend, 'codec': enc.active_codec,
                              'quality': quality, 'retries': failures,
                              'enc_fps': enc_fps, 'max_send_ms': max_s_ms,
                              'link': 'lan' if is_lan else 'wan'}
                    if on_status:
                        on_status(status)
                    send(json.dumps(status), opcode=1)
                    last_status = now
                if activity['failed']:
                    raise RuntimeError(activity['failed'])
                if seq == last_seq:
                    continue
                last_seq = seq
                if frame is not None:
                    ok = enc.push_frame(frame, cap_ts=cap_ts) if supports_cap_ts else enc.push_frame(frame)
                    if not ok:
                        raise RuntimeError('Encoder rejected a frame')
        except (OSError, RuntimeError, ValueError) as exc:
            if not closed.is_set():
                failures += 1
                try:
                    send(json.dumps({'type': 'error', 'error': str(exc), 'recovering': True}), opcode=1)
                except OSError:
                    closed.set()
        finally:
            stop.set()
            slot.wake()
            if enc is not None:
                enc.close()
            for thread in threads:
                thread.join(timeout=9.0 if thread is threads[0] else 1.0)
            if any(t.is_alive() for t in threads):
                # Do not create another producer on top of a blocked one.
                closed.set()
        if failures >= 2:
            return False
        if failures and not closed.is_set():
            closed.wait(min(failures, 2))
    return True


class _SharedVideoSubscriber:
    """Non-blocking per-client queue subscribed to a single shared NVENC broadcast hub."""

    def __init__(self, hub_key, hub):
        self.hub_key = hub_key
        self._hub = hub
        import queue as _q
        self._q = _q.Queue(maxsize=6)
        self._closed = False
        self.info_payload = None

    def push_packet(self, packet, is_key=False):
        if self._closed:
            return
        try:
            self._q.put_nowait(packet)
        except Exception:
            # Slow subscriber on 4G: drop oldest queued packet ONLY for this client (never stalls other players!)
            try:
                self._q.get_nowait()
                self._q.put_nowait(packet)
            except Exception:
                pass

    def get_packet(self, timeout=0.25):
        try:
            return self._q.get(timeout=timeout)
        except Exception:
            return None

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self._q.put_nowait(None)
        except Exception:
            pass
        self._hub.unsubscribe(self.hub_key, self)


class _SharedVideoChannel:
    """One DXGI capture thread + one NVENC hardware encoder fanning out to 1..N players simultaneously."""

    def __init__(self, key, ctrl, encoder_factory, on_status=None):
        self.key = key  # (target, quality, fps, codec, is_lan)
        self.ctrl = ctrl
        self.encoder_factory = encoder_factory
        self.on_status = on_status
        self.lock = threading.Lock()
        self.subs = set()
        self.stop = threading.Event()
        self.info_json = ''
        self.last_status = {}
        self.last_key_packet = None
        self.delta_since_key = []
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def add_subscriber(self, sub):
        with self.lock:
            self.subs.add(sub)
            info = self.info_json
            # Seed new joiner with the cached GOP (last keyframe + deltas) for instant video (<100ms)!
            seed = []
            if self.last_key_packet is not None and len(self.delta_since_key) <= 45:
                seed.append(self.last_key_packet)
                seed.extend(self.delta_since_key)
        for pkt in seed:
            sub.push_packet(pkt)
        return info

    def remove_subscriber(self, sub):
        with self.lock:
            self.subs.discard(sub)
            empty = (len(self.subs) == 0)
        if empty:
            self.stop.set()
        return empty

    def _broadcast_packet(self, packet):
        is_key = bool(packet and (packet[0] == 1))
        with self.lock:
            if is_key:
                self.last_key_packet = packet
                self.delta_since_key = []
            elif self.last_key_packet is not None and len(self.delta_since_key) < 180:
                self.delta_since_key.append(packet)
            targets = list(self.subs)
        for sub in targets:
            sub.push_packet(packet, is_key=is_key)

    def _run(self):
        target, quality, fps, codec, is_lan = self.key
        state = {
            'target': target,
            'quality': quality,
            'fps': fps,
            'codec': codec,
            'is_lan': is_lan,
            'gen': 0,
        }

        def _hub_send(payload, opcode=2):
            if opcode == 2:
                self._broadcast_packet(payload)
            elif opcode == 1:
                try:
                    msg = json.loads(payload)
                    if msg.get('type') == 'stream_info':
                        with self.lock:
                            self.info_json = payload
                            targets = list(self.subs)
                        for sub in targets:
                            sub.info_payload = payload
                    elif msg.get('type') == 'stream_status':
                        with self.lock:
                            self.last_status = msg
                except Exception:
                    pass

        try:
            run_video(self.ctrl, state, self.stop, _hub_send, self.encoder_factory, on_status=self.on_status)
        finally:
            self.stop.set()
            with self.lock:
                targets = list(self.subs)
            for sub in targets:
                sub.push_packet(None)


class VideoBroadcastHub:
    """1-to-N shared NVENC encoder hub: 3-4 players in a Gaming Room share ONE 0.78ms RTX 3050 encode!"""

    def __init__(self):
        self._lock = threading.Lock()
        self._channels = {}

    def subscribe(self, ctrl, key, encoder_factory, on_status=None):
        with self._lock:
            ch = self._channels.get(key)
            if ch is None or ch.stop.is_set():
                ch = _SharedVideoChannel(key, ctrl, encoder_factory, on_status=on_status)
                self._channels[key] = ch
            sub = _SharedVideoSubscriber(key, self)
            info = ch.add_subscriber(sub)
            if info:
                sub.info_payload = info
            return sub, ch

    def unsubscribe(self, key, sub):
        with self._lock:
            ch = self._channels.get(key)
            if ch is not None and ch.remove_subscriber(sub):
                self._channels.pop(key, None)


_VIDEO_HUB = VideoBroadcastHub()


def run_shared_video(ctrl, state, closed, send, encoder_factory, on_status=None):
    """Serve a client WebSocket from the 1-to-N VideoBroadcastHub (1 NVENC encode -> N players at 60 FPS!)."""
    while not closed.is_set():
        if state['codec'] == 'jpeg':
            return False
        gen = state['gen']
        key = (
            state['target'],
            state['quality'],
            int(state['fps']),
            state['codec'],
            bool(state.get('is_lan', False)),
        )
        sub, ch = _VIDEO_HUB.subscribe(ctrl, key, encoder_factory, on_status=on_status)
        sent_info = ''
        last_st = 0.0
        try:
            while not closed.is_set() and state['gen'] == gen and not ch.stop.is_set():
                if sub.info_payload and sub.info_payload != sent_info:
                    send(sub.info_payload, opcode=1)
                    sent_info = sub.info_payload
                pkt = sub.get_packet(timeout=0.15)
                if pkt is None:
                    now = time.monotonic()
                    if now - last_st >= 1.5 and ch.last_status:
                        send(json.dumps(ch.last_status), opcode=1)
                        last_st = now
                    continue
                if sub.info_payload and sub.info_payload != sent_info:
                    send(sub.info_payload, opcode=1)
                    sent_info = sub.info_payload
                send(pkt, opcode=2)
                now = time.monotonic()
                if now - last_st >= 1.5 and ch.last_status:
                    send(json.dumps(ch.last_status), opcode=1)
                    last_st = now
        except (OSError, ValueError):
            closed.set()
        finally:
            sub.close()
        if ch.stop.is_set() and not closed.is_set() and state['gen'] == gen:
            closed.wait(0.4)
    return True
