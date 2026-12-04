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
        next_tick = time.monotonic()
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
                    next_tick = time.monotonic()
                    continue
            # Drift-free precision 60 Hz pacing via 1ms Windows timer wait (ZERO GIL busy-spin!)
            next_tick += self.interval
            now = time.monotonic()
            rem = next_tick - now
            if rem < -self.interval * 2.0:
                next_tick = now
            elif rem > 0.0005:
                self.stop.wait(rem)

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
                '720': (1280, 720, 2400 if is_hevc else 3400),
                '1080': (1920, 1080, 4200 if is_hevc else 5800),
                '1080u': (1920, 1080, 6000 if is_hevc else 8000),
            }
        w, h, kbps = presets.get(quality, (1920, 1080, 4200 if is_hevc else 5800))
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
