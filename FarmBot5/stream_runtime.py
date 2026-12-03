"""Bounded capture/encoding lifecycle shared by the authenticated stream handler."""
import json
import threading
import time


class CaptureSlot:
    def __init__(self, capture, stop, interval):
        self.capture, self.stop, self.interval = capture, stop, interval
        self.lock = threading.Lock()
        self.frame = None
        self.at = 0.0
        self.error = ''

    def run(self):
        while not self.stop.is_set():
            started = time.monotonic()
            try:
                # Capture owns its buffer. Never reuse a buffer the encoder reads.
                frame = self.capture()
                if frame is None:
                    raise ValueError('Capture returned no frame')
                with self.lock:
                    self.frame, self.at, self.error = frame.copy(), time.monotonic(), ''
            except Exception as exc:
                # Retry once immediately on transient MPO/DXGI glitches before dropping frame
                recovered = False
                if not self.stop.is_set():
                    try:
                        frame = self.capture()
                        if frame is not None:
                            with self.lock:
                                self.frame, self.at, self.error = frame.copy(), time.monotonic(), ''
                            recovered = True
                    except Exception:
                        pass
                if not recovered:
                    with self.lock:
                        self.frame, self.error = None, str(exc)
                    self.stop.wait(0.8)
            self.stop.wait(max(0.0, self.interval - (time.monotonic() - started)))

    def snapshot(self, max_age=2.0):
        with self.lock:
            age = time.monotonic() - self.at if self.at else None
            frame = self.frame if age is not None and age <= max_age else None
            return frame, age, self.error or ('' if frame is not None else 'Waiting for a fresh capture')


def run_video(ctrl, state, closed, send, encoder_factory, on_status=None, disconnect=None):
    """Return False to use JPEG after bounded encoder failures; never overlap captures."""
    failures = 0
    while not closed.is_set():
        if state['codec'] == 'jpeg':
            return False
        gen = state['gen']
        target = state['target']
        fps = state['fps']
        quality = state['quality']
        is_hevc = (state['codec'] == 'hevc')
        presets = {
            '360': (640, 360, 450 if is_hevc else 550),
            '720': (1280, 720, 2800 if is_hevc else 3800),
            '1080': (1920, 1080, 6500 if is_hevc else 8500),
            '1080u': (1920, 1080, 10000 if is_hevc else 14000),
        }
        w, h, kbps = presets.get(quality, (1920, 1080, 6500 if is_hevc else 8500))
        stop = threading.Event()
        enc = None
        threads = []
        activity = {'output': time.monotonic(), 'sending': None, 'failed': ''}
        slot = CaptureSlot(lambda: ctrl.fast_stream_bgra(target), stop, 1.0 / fps)
        try:
            enc = encoder_factory(w, h, fps=fps, bitrate_kbps=kbps,
                                  codec=state['codec'], force_software=failures > 0)
            send(json.dumps({'type': 'stream_info', 'codec': enc.active_codec,
                             'codec_string': 'avc1.64002a' if enc.active_codec == 'h264' else '',
                             'backend': enc.backend, 'width': w, 'height': h,
                             'fps': fps, 'quality': quality, 'bitrate_kbps': kbps}), opcode=1)

            def output(encoder=enc):
                try:
                    for packet in encoder.iter_packets():
                        if stop.is_set() or closed.is_set():
                            break
                        activity['sending'] = time.monotonic()
                        send(packet, opcode=2)
                        activity['sending'] = None
                        activity['output'] = time.monotonic()
                    if not stop.is_set():
                        activity['failed'] = 'Encoder stopped producing video'
                except (OSError, ValueError):
                    closed.set()

            def watchdog(encoder=enc):
                while not stop.wait(0.5):
                    sending = activity['sending']
                    if sending is not None and time.monotonic() - sending > 8:
                        closed.set()
                        if disconnect:
                            disconnect()
                        encoder.close()
                        return
                    frame, age, error = slot.snapshot()
                    if closed.is_set() or state['gen'] != gen:
                        encoder.close()
                        return
                    if frame is not None and time.monotonic() - activity['output'] > 8:
                        activity['failed'] = 'Encoder stalled; recovering with a fallback'
                        encoder.close()  # Also unblocks a stalled stdin writer.
                        return

            threads = [threading.Thread(target=slot.run, daemon=True),
                       threading.Thread(target=output, daemon=True),
                       threading.Thread(target=watchdog, daemon=True)]
            for thread in threads:
                thread.start()
            last_status = 0.0
            next_tick = time.monotonic()
            while not closed.is_set() and state['gen'] == gen:
                frame, age, error = slot.snapshot()
                now = time.monotonic()
                if now - last_status >= 1.0:
                    status = {'type': 'stream_status', 'target': target,
                              'frame_age': age, 'error': error if frame is None else '',
                              'backend': enc.backend, 'codec': enc.active_codec,
                              'quality': quality, 'retries': failures}
                    if on_status:
                        on_status(status)
                    send(json.dumps(status), opcode=1)
                    last_status = now
                if activity['failed']:
                    raise RuntimeError(activity['failed'])
                if frame is not None and not enc.push_frame(frame):
                    raise RuntimeError('Encoder rejected a frame')
                next_tick = max(next_tick + 1.0 / fps, time.monotonic())
                stop.wait(max(0.001, next_tick - time.monotonic()))
        except (OSError, RuntimeError, ValueError) as exc:
            if not closed.is_set():
                failures += 1
                try:
                    send(json.dumps({'type': 'error', 'error': str(exc), 'recovering': True}), opcode=1)
                except OSError:
                    closed.set()
        finally:
            stop.set()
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
