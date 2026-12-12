"""Bounded capture/encoding lifecycle shared by the authenticated stream handler."""
import collections
import ctypes
import json
import os
import threading
import time


_TIMER_RES_LOCK = threading.Lock()
_TIMER_RES_REFS = 0


def _acquire_1ms_timer():
    """Ref-counted Windows 1ms scheduler timer resolution (only active while streaming!)."""
    global _TIMER_RES_REFS
    if os.name != 'nt':
        return
    with _TIMER_RES_LOCK:
        if _TIMER_RES_REFS == 0:
            try:
                ctypes.windll.winmm.timeBeginPeriod(1)
            except Exception:
                return
        _TIMER_RES_REFS += 1


def _release_1ms_timer():
    """Release Windows 1ms timer resolution when the last active stream finishes."""
    global _TIMER_RES_REFS
    if os.name != 'nt':
        return
    with _TIMER_RES_LOCK:
        if _TIMER_RES_REFS <= 0:
            return
        _TIMER_RES_REFS -= 1
        if _TIMER_RES_REFS == 0:
            try:
                ctypes.windll.winmm.timeEndPeriod(1)
            except Exception:
                pass


class _TimerResolutionGuard:
    def __enter__(self):
        _acquire_1ms_timer()
        return self

    def __exit__(self, exc_type, exc, tb):
        _release_1ms_timer()
        return False


def _enable_1ms_timer():
    """Backwards-compatible alias that acquires a scoped 1ms timer ref."""
    _acquire_1ms_timer()


class _OwnedBuf:
    """Ref-counted wrapper for pooled GDI buffers with explicit release ownership."""

    def __init__(self, frame, release_fn):
        self.frame = frame
        self._release_fn = release_fn
        self._lock = threading.Lock()
        self._refs = 1

    def acquire(self):
        with self._lock:
            if self._refs <= 0:
                return False
            self._refs += 1
            return True

    def release(self):
        fn = None
        with self._lock:
            if self._refs <= 0:
                return
            self._refs -= 1
            if self._refs == 0:
                fn = self._release_fn
                self._release_fn = None
        if fn is not None:
            try:
                fn()
            except Exception:
                pass


class CaptureSlot:
    def __init__(self, capture, stop, interval):
        self.capture, self.stop, self.interval = capture, stop, interval
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.frame = None
        self._owned = None
        self.at = 0.0
        self.health_at = 0.0
        self.seq = 0
        self.error = ''
        self._fresh_count = 0
        self._repeat_count = 0
        self._gdi_count = 0
        self._dxgi_count = 0
        self._cap_ms_sum = 0.0
        self._cap_ms_count = 0
        self._cap_ms_max = 0.0
        self._last_mode = ''

    def _store_frame(self, raw, cap_ms=0.0):
        meta = None
        if isinstance(raw, tuple) and len(raw) == 2 and isinstance(raw[1], dict):
            frame, meta = raw
        else:
            frame = raw
        mode = str(meta.get('mode', '')) if meta else ''
        is_fresh = bool(meta.get('fresh', True)) if meta else True
        cap_ts = float(meta.get('captured_at') or 0.0) if meta else 0.0
        if cap_ts <= 0.0:
            cap_ts = time.monotonic()
        rel_fn = meta.get('release') if meta else None

        owned = None
        if callable(rel_fn):
            owned = _OwnedBuf(frame, rel_fn)
            safe = frame
        else:
            # Immutable DXGI frames (writeable=False) pass zero-copy safely;
            # mutable/reused GDI buffers without explicit ownership are copied.
            safe = frame if (hasattr(frame, 'flags') and not frame.flags.writeable) else frame.copy()

        old_owned = None
        poll_now = time.monotonic()
        with self.cond:
            old_owned = self._owned
            self._owned = owned
            self.frame, self.at, self.health_at, self.error = safe, cap_ts, poll_now, ''
            self.seq += 1
            if is_fresh:
                self._fresh_count += 1
            else:
                self._repeat_count += 1
            if mode == 'gdi':
                self._gdi_count += 1
            elif mode in ('dxgi', 'wgc'):
                self._dxgi_count += 1
            if mode:
                self._last_mode = mode
            if cap_ms > 0.0:
                self._cap_ms_sum += cap_ms
                self._cap_ms_count += 1
                if cap_ms > self._cap_ms_max:
                    self._cap_ms_max = cap_ms
            self.cond.notify_all()
        if old_owned is not None:
            old_owned.release()

    def drain_stats(self):
        """Return and reset per-interval capture stage counters."""
        with self.lock:
            fresh = self._fresh_count
            repeat = self._repeat_count
            gdi = self._gdi_count
            dxgi = self._dxgi_count
            c_cnt = self._cap_ms_count
            c_avg = round(self._cap_ms_sum / c_cnt, 2) if c_cnt > 0 else 0.0
            c_max = round(self._cap_ms_max, 2)
            mode = self._last_mode
            self._fresh_count = 0
            self._repeat_count = 0
            self._gdi_count = 0
            self._dxgi_count = 0
            self._cap_ms_sum = 0.0
            self._cap_ms_count = 0
            self._cap_ms_max = 0.0
            return {
                'fresh': fresh,
                'repeat': repeat,
                'gdi': gdi,
                'dxgi': dxgi,
                'cap_ms_avg': c_avg,
                'cap_ms_max': c_max,
                'mode': mode,
            }

    def close(self):
        old_owned = None
        with self.cond:
            old_owned = self._owned
            self._owned = None
            self.frame = None
            self.cond.notify_all()
        if old_owned is not None:
            old_owned.release()

    def run(self):
        with _TimerResolutionGuard():
            self._run_loop()

    def _run_loop(self):
        next_tick = time.perf_counter()
        while not self.stop.is_set():
            try:
                t0 = time.perf_counter()
                frame = self.capture()
                cap_ms = (time.perf_counter() - t0) * 1000.0
                if frame is None or (isinstance(frame, tuple) and frame[0] is None):
                    raise ValueError('Capture returned no frame')
                self._store_frame(frame, cap_ms=cap_ms)
            except Exception as exc:
                # Retry once immediately on transient MPO/DXGI glitches before dropping frame
                recovered = False
                if not self.stop.is_set():
                    try:
                        t0 = time.perf_counter()
                        frame = self.capture()
                        cap_ms = (time.perf_counter() - t0) * 1000.0
                        if frame is not None and not (isinstance(frame, tuple) and frame[0] is None):
                            self._store_frame(frame, cap_ms=cap_ms)
                            recovered = True
                    except Exception:
                        pass
                if not recovered:
                    old_owned = None
                    with self.cond:
                        old_owned = self._owned
                        self._owned = None
                        self.frame, self.error = None, str(exc)
                        self.seq += 1
                        self.cond.notify_all()
                    if old_owned is not None:
                        old_owned.release()
                    # S5: Keep 3.0s backoff for offline emulators, but fast retry (~0.05-0.15s) for transient monitor glitches!
                    err_low = str(exc).lower()
                    backoff = 3.0 if ('not found' in err_low or 'offline' in err_low) else min(0.15, max(self.interval * 2.0, 0.05))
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

    def wait_next_owned(self, last_seq, timeout=0.25, max_age=2.0):
        """Event-driven wait returning (frame, cap_ts, seq, age, err, release_fn) with explicit ownership."""
        with self.cond:
            if self.seq == last_seq and not self.stop.is_set():
                self.cond.wait(timeout=timeout)
            # Check capture health (last successful poll), NOT last pixel change, so static menus never starve!
            health_ref = self.health_at or self.at
            age = time.monotonic() - health_ref if health_ref else None
            frame = self.frame if age is not None and age <= max_age else None
            rel_fn = None
            if frame is not None and self._owned is not None and self._owned.acquire():
                rel_fn = self._owned.release
            err = self.error or ('' if frame is not None else 'Waiting for a fresh capture')
            return frame, self.at, self.seq, age, err, rel_fn

    def wait_next(self, last_seq, timeout=0.25, max_age=2.0):
        """Backwards-compatible event-driven wait returning (frame, cap_ts, seq, age, err)."""
        frame, cap_ts, seq, age, err, rel_fn = self.wait_next_owned(last_seq, timeout=timeout, max_age=max_age)
        if rel_fn is not None and frame is not None:
            frame = frame.copy()
            rel_fn()
        return frame, cap_ts, seq, age, err

    def snapshot(self, max_age=2.0):
        with self.lock:
            health_ref = self.health_at or self.at
            age = time.monotonic() - health_ref if health_ref else None
            frame = self.frame if age is not None and age <= max_age else None
            return frame, age, self.error or ('' if frame is not None else 'Waiting for a fresh capture')


def _adaptive_wan_bitrate(base_kbps, scale):
    """Scale WAN bitrate smoothly during cellular congestion without dropping below crisp readability."""
    return max(400, int(round(float(base_kbps) * max(0.35, min(1.0, float(scale))))))


def _run_native_monitor_segment(ctrl, state, closed, send, w, h, fps, kbps, is_lan, is_gaming, on_status=None):
    """FarmBot 7 Native C++ D3D11 + NVENC worker path (0 Python pixel copy, 0-restart IDR, live bitrate)."""
    import native_nvenc_encoder as _nne
    target = str(state.get('target') or '')
    if not (target.startswith('monitor:') or target.startswith('hwnd:')) or not _nne.native_worker_available():
        return False
    hwnd_val = 0
    mon_idx = 0
    try:
        if target.startswith('hwnd:'):
            hwnd_val = int(target.split(':', 1)[1], 0)
        else:
            mon_idx = int(target.split(':', 1)[1])
    except (ValueError, IndexError):
        return False
    gen = state['gen']
    quality = state['quality']
    gop = max(15, int(fps)) if is_lan else max(20, int(fps))
    wk = None
    try:
        wk = _nne.NativeNvencWorker(
            monitor_idx=mon_idx, width=w, height=h, fps=fps,
            bitrate_kbps=kbps, codec=state['codec'], gop=gop, is_lan=is_lan,
            hwnd=hwnd_val,
        )
    except Exception:
        return False

    on_enc = state.get('_on_encoder')
    if callable(on_enc):
        try:
            on_enc(wk)
        except Exception:
            pass

    send(json.dumps({
        'type': 'stream_info',
        'codec': wk.active_codec,
        'codec_string': 'avc1.64002a' if wk.active_codec == 'h264' else '',
        'backend': wk.backend,
        'adapter': wk.adapter,
        'cap_adapter': wk.cap_adapter,
        'zero_copy': wk.zero_copy,
        'width': w,
        'height': h,
        'fps': fps,
        'quality': quality,
        'bitrate_kbps': kbps,
        'session_id': state.get('session_id', ''),
        'link': 'lan' if is_lan else 'wan',
    }), opcode=1)

    stop_local = threading.Event()

    def _watch_stop():
        while not stop_local.is_set():
            if closed.is_set() or state['gen'] != gen:
                wk.close()
                return
            stop_local.wait(0.05)

    wt = threading.Thread(target=_watch_stop, daemon=True)
    wt.start()

    last_st = time.monotonic()
    pkts_out = 0
    max_send_ms = 0.0
    wan_scale = 1.0
    wan_high = 0
    wan_clean = 0
    cur_kbps = kbps
    cap_mode = 'd3d11_zero_copy' if wk.zero_copy else 'd3d11_cross_adapter'
    ran_ok = False
    try:
        for packet in wk.packets():
            if closed.is_set() or state['gen'] != gen:
                break
            ran_ok = True
            t_s = time.perf_counter()
            send(packet, opcode=2)
            dt_ms = (time.perf_counter() - t_s) * 1000.0
            pkts_out += 1
            if dt_ms > max_send_ms:
                max_send_ms = dt_ms
            now = time.monotonic()
            if now - last_st >= 1.0:
                st = wk.latest_stats()
                get_v_ms = state.get('_get_player_send_ms')
                eff_ms = max_send_ms
                if callable(get_v_ms):
                    try:
                        v_ms = float(get_v_ms() or 0.0)
                        if v_ms > eff_ms:
                            eff_ms = round(v_ms, 2)
                    except Exception:
                        pass
                status = {
                    'type': 'stream_status',
                    'target': target,
                    'codec': wk.active_codec,
                    'backend': wk.backend,
                    'quality': quality,
                    'fps': fps,
                    'enc_fps': round(float(st.get('enc_fps') or pkts_out), 1),
                    'enc_in_fps': round(float(st.get('enc_fps') or pkts_out), 1),
                    'fresh_cap_fps': round(float(st.get('fresh_fps') or 0.0), 1),
                    'repeat_fps': round(float(st.get('rep_fps') or 0.0), 1),
                    'gdi_pct': 0.0,
                    'cap_ms_avg': round(float(st.get('cap_ms_max') or 0.0), 2),
                    'cap_ms_max': round(float(st.get('cap_ms_max') or 0.0), 2),
                    'enc_ms_max': round(float(st.get('enc_ms_max') or 0.0), 2),
                    'max_send_ms': round(max_send_ms, 2),
                    'hub_send_ms_max': round(max_send_ms, 2),
                    'effective_player_send_ms': round(eff_ms, 2),
                    'idr_req_to_out_ms': round(float(st.get('idr_req_to_out_ms') or wk.idr_req_to_out_ms), 2),
                    'cap_mode': cap_mode,
                    'zero_copy': wk.zero_copy,
                    'dxgi_err': '',
                    'dxgi_fails': 0,
                    'retries': 0,
                    'link': 'lan' if is_lan else 'wan',
                    'bitrate_kbps': cur_kbps,
                    'wan_scale': round(wan_scale, 2),
                }
                if on_status:
                    on_status(status)
                send(json.dumps(status), opcode=1)
                last_st = now
                pkts_out = 0
                max_send_ms = 0.0
                # Live WAN bitrate adaptation via NVENC nvEncReconfigureEncoder (0 restarts!)
                if not is_lan and quality != '360':
                    if eff_ms >= 65.0:
                        wan_high += 1
                        wan_clean = 0
                        if wan_high >= 2 and wan_scale > 0.40:
                            wan_scale = max(0.38, round(wan_scale - 0.18, 2))
                            new_kbps = _adaptive_wan_bitrate(kbps, wan_scale)
                            if new_kbps != cur_kbps and wk.reconfigure_bitrate(new_kbps):
                                cur_kbps = new_kbps
                            wan_high = 0
                    elif eff_ms < 25.0:
                        wan_high = 0
                        if wan_scale < 1.0:
                            wan_clean += 1
                            if wan_clean >= 6:
                                wan_scale = min(1.0, round(wan_scale + 0.15, 2))
                                new_kbps = _adaptive_wan_bitrate(kbps, wan_scale)
                                if new_kbps != cur_kbps and wk.reconfigure_bitrate(new_kbps):
                                    cur_kbps = new_kbps
                                wan_clean = 0
    except (OSError, ValueError):
        closed.set()
    finally:
        stop_local.set()
        wk.close()
        wt.join(timeout=0.3)
    return ran_ok


def run_video(ctrl, state, closed, send, encoder_factory, on_status=None, disconnect=None):
    """Return False to use JPEG after bounded encoder failures; never overlap captures."""
    with _TimerResolutionGuard():
        return _run_video_inner(ctrl, state, closed, send, encoder_factory, on_status=on_status, disconnect=disconnect)


def _run_video_inner(ctrl, state, closed, send, encoder_factory, on_status=None, disconnect=None):
    failures = 0
    wan_scale = 1.0
    wan_high_ticks = 0
    wan_clean_ticks = 0
    while not closed.is_set():
        if state['codec'] == 'jpeg':
            return False
        gen = state['gen']
        target = state['target']
        fps = state['fps']
        quality = state['quality']
        is_hevc = (state['codec'] == 'hevc')
        is_lan = bool(state.get('is_lan', False))
        is_gaming = bool(state.get('gaming', False))
        # Direct Wi-Fi 6 LAN has zero Cloudflare hop -> Blu-ray 14 Mbps HEVC clarity!
        # WAN/Cloudflare uses smooth intra-refresh NVENC bitrate to prevent TCP HoL movie stop-motion!
        if is_lan:
            presets = {
                '360': (640, 360, 600 if is_hevc else 800),
                '720': (1280, 720, 4500 if is_hevc else 6000),
                '900': (1600, 900, 8500 if is_gaming else (11000 if is_hevc else 14000)),
                '1080': (1920, 1080, 8000 if is_gaming else (9000 if is_hevc else 12000)),
                '1080u': (1920, 1080, (12000 if is_hevc else 15000) if is_gaming else (14000 if is_hevc else 18000)),
            }
            wan_scale = 1.0
        else:
            presets = {
                '360': (640, 360, 450 if is_hevc else 550),
                '720': (1280, 720, 1800 if is_hevc else 2500),
                '900': (1600, 900, 2800 if is_hevc else 3600),
                '1080': (1920, 1080, 3200 if is_hevc else 4200),
                '1080u': (1920, 1080, 3800 if is_hevc else 4800),
            }
        w, h, base_kbps = presets.get(quality, (1920, 1080, 3200 if is_hevc else 4200))
        kbps = base_kbps if is_lan else _adaptive_wan_bitrate(base_kbps, wan_scale)
        # FarmBot 7 A/B Native C++ D3D11 + NVENC worker (0 Python pixel copies, instant hardware IDR!)
        env_nw = os.environ.get('FARMBOT_NATIVE_WORKER', '').strip().lower()
        use_native = (
            (target.startswith('monitor:') or target.startswith('hwnd:'))
            and quality != '360'
            and failures == 0
            and env_nw not in ('0', 'false', 'off', 'no')
            and (
                state.get('native_worker') is True
                or (state.get('native_worker') is None and getattr(encoder_factory, '__name__', '') == 'H264Encoder')
            )
        )
        if use_native:
            if _run_native_monitor_segment(ctrl, state, closed, send, w, h, fps, kbps, is_lan, is_gaming, on_status=on_status):
                if closed.is_set() or state['gen'] != gen:
                    continue
            # Native worker unavailable or exited -> fall back cleanly to proven v6 Python/FFmpeg path!
        stop = threading.Event()
        enc = None
        threads = []
        activity = {
            'output': time.monotonic(), 'sending': None, 'failed': '',
            'pkts': 0, 'last_send_ms': 0.0, 'max_send_ms': 0.0,
        }
        cap_fn = (
            (lambda: ctrl.fast_stream_bgra_meta(target))
            if hasattr(ctrl, 'fast_stream_bgra_meta')
            else (lambda: ctrl.fast_stream_bgra(target))
        )
        slot = CaptureSlot(cap_fn, stop, 1.0 / fps)
        try:
            try:
                enc = encoder_factory(w, h, fps=fps, bitrate_kbps=kbps,
                                      codec=state['codec'], force_software=failures > 0,
                                      is_lan=is_lan, gaming=is_gaming)
            except TypeError:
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
                             'session_id': state.get('session_id', ''),
                             'link': 'lan' if is_lan else 'wan'}), opcode=1)

            def output(encoder=enc):
                try:
                    for packet in encoder.iter_packets():
                        if stop.is_set() or closed.is_set():
                            break
                        t_s = time.perf_counter()
                        activity['sending'] = time.monotonic()
                        send(packet, opcode=2)
                        dt_ms = (time.perf_counter() - t_s) * 1000.0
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
            enc_in_count = 0
            last_seq = 0
            last_dxgi_fails = None
            supports_cap_ts = bool(getattr(enc, 'supports_cap_ts', False))
            while not closed.is_set() and state['gen'] == gen:
                # Frame-driven wake: pushes each unique captured frame exactly once with zero beat judder!
                frame, cap_ts, seq, age, error, rel_fn = slot.wait_next_owned(last_seq, timeout=0.2)
                now = time.monotonic()
                dt_st = now - last_status
                if dt_st >= 1.0:
                    cur_pkts = activity['pkts']
                    enc_fps = round((cur_pkts - last_pkts) / max(0.01, dt_st), 1)
                    enc_in_fps = round(enc_in_count / max(0.01, dt_st), 1)
                    enc_in_count = 0
                    last_pkts = cur_pkts
                    max_s_ms = round(activity['max_send_ms'], 1)
                    activity['max_send_ms'] = 0.0
                    cs = slot.drain_stats()
                    fresh_cap_fps = round(cs['fresh'] / max(0.01, dt_st), 1)
                    repeat_fps = round(cs['repeat'] / max(0.01, dt_st), 1)
                    tot_mode = cs['gdi'] + cs['dxgi']
                    gdi_pct = round(100.0 * cs['gdi'] / tot_mode, 1) if tot_mode > 0 else 0.0
                    cap_mode = cs['mode'] or ''
                    dxgi_err = ''
                    dxgi_fails_delta = 0
                    if str(target).startswith('monitor:'):
                        try:
                            import fast_capture as _fc
                            midx = int(str(target).split(':', 1)[1])
                            if not cap_mode:
                                cap_mode = _fc.get_capture_mode(midx)
                            if hasattr(_fc, 'get_last_dxgi_error'):
                                dxgi_err = _fc.get_last_dxgi_error(midx)
                            if hasattr(_fc, 'get_dxgi_fail_count'):
                                cur_df = int(_fc.get_dxgi_fail_count(midx))
                                if last_dxgi_fails is None:
                                    last_dxgi_fails = cur_df
                                dxgi_fails_delta = max(0, cur_df - last_dxgi_fails)
                                last_dxgi_fails = cur_df
                        except Exception:
                            pass
                    status = {'type': 'stream_status', 'target': target,
                              'frame_age': age, 'error': error if frame is None else '',
                              'backend': enc.backend, 'codec': enc.active_codec,
                              'quality': quality, 'retries': failures,
                              'enc_fps': enc_fps, 'enc_in_fps': enc_in_fps,
                              'fresh_cap_fps': fresh_cap_fps, 'repeat_fps': repeat_fps,
                              'gdi_pct': gdi_pct,
                              'cap_ms_avg': cs['cap_ms_avg'], 'cap_ms_max': cs['cap_ms_max'],
                              'max_send_ms': max_s_ms, 'hub_send_ms_max': max_s_ms,
                              'cap_mode': cap_mode, 'dxgi_err': dxgi_err,
                              'dxgi_fails': dxgi_fails_delta,
                              'link': 'lan' if is_lan else 'wan'}
                    # S2: Use real per-viewer network send delay (excluding slow spectators) when running inside VideoBroadcastHub!
                    get_viewer_ms = state.get('_get_player_send_ms')
                    eff_send_ms = max_s_ms
                    if callable(get_viewer_ms):
                        try:
                            v_ms = float(get_viewer_ms() or 0.0)
                            if v_ms > eff_send_ms:
                                eff_send_ms = round(v_ms, 2)
                        except Exception:
                            pass
                    status['effective_player_send_ms'] = eff_send_ms
                    status['idr_req_to_out_ms'] = round(float(getattr(enc, 'idr_req_to_out_ms', 0.0) or 0.0), 2)
                    if on_status:
                        on_status(status)
                    send(json.dumps(status), opcode=1)
                    last_status = now
                    # Adaptive WAN Bitrate Controller: smoothly step down on real player congestion & recover when clear!
                    if not is_lan and quality != '360' and cur_pkts > 0:
                        if eff_send_ms >= 65.0:
                            wan_high_ticks += 1
                            wan_clean_ticks = 0
                            if wan_high_ticks >= 2 and wan_scale > 0.40:
                                wan_scale = 0.62 if wan_scale > 0.70 else 0.38
                                wan_high_ticks = 0
                                state['gen'] += 1
                                if rel_fn is not None:
                                    rel_fn()
                                break
                        elif max_s_ms < 20.0 and enc_fps >= fps * 0.85:
                            wan_high_ticks = 0
                            if wan_scale < 0.99:
                                wan_clean_ticks += 1
                                if wan_clean_ticks >= 10:
                                    wan_scale = 0.62 if wan_scale < 0.50 else 1.0
                                    wan_clean_ticks = 0
                                    state['gen'] += 1
                                    if rel_fn is not None:
                                        rel_fn()
                                    break
                        else:
                            wan_high_ticks = 0
                            wan_clean_ticks = 0
                if activity['failed']:
                    if rel_fn is not None:
                        rel_fn()
                    raise RuntimeError(activity['failed'])
                if seq == last_seq:
                    if rel_fn is not None:
                        rel_fn()
                    continue
                last_seq = seq
                if frame is not None:
                    try:
                        ok = enc.push_frame(frame, cap_ts=cap_ts) if supports_cap_ts else enc.push_frame(frame)
                        if ok is True:
                            enc_in_count += 1
                    finally:
                        if rel_fn is not None:
                            rel_fn()
                    if ok == 'skipped':
                        continue
                    if not ok:
                        raise RuntimeError('Encoder rejected a frame')
                elif rel_fn is not None:
                    rel_fn()
        except (OSError, RuntimeError, ValueError, MemoryError, SystemError) as exc:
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
            slot.close()
            if any(t.is_alive() for t in threads):
                # Do not create another producer on top of a blocked one.
                closed.set()
        if failures >= 2:
            return False
        if failures and not closed.is_set():
            closed.wait(min(failures, 2))
    return True


class _SharedVideoSubscriber:
    """Keyframe-safe per-client queue subscribed to a single shared NVENC broadcast hub."""

    def __init__(self, hub_key, hub, on_need_keyframe=None, max_live=6, is_spectator=False):
        self.hub_key = hub_key
        self._hub = hub
        self._on_need_keyframe = on_need_keyframe
        self._max_live = max(2, int(max_live))
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._q = collections.deque()
        self._q_ts = collections.deque()
        self._needs_key = True
        self._seeded_cap = self._max_live
        self._closed = False
        self.info_payload = None
        self.dropped_to_key = 0
        self.is_spectator = bool(is_spectator)
        self.last_send_ms = 0.0
        self.win_send_max_ms = 0.0
        self.last_queue_age_ms = 0.0
        self.win_queue_age_max_ms = 0.0

    def record_delivery(self, send_ms, queue_age_ms=0.0):
        """S2: Record real per-viewer socket/UDP send latency & queue age."""
        s = max(0.0, float(send_ms or 0.0))
        q = max(0.0, float(queue_age_ms or 0.0))
        with self._lock:
            self.last_send_ms = s
            if s > self.win_send_max_ms:
                self.win_send_max_ms = s
            self.last_queue_age_ms = q
            if q > self.win_queue_age_max_ms:
                self.win_queue_age_max_ms = q

    def drain_delivery_window(self):
        with self._lock:
            s_max = self.win_send_max_ms
            q_max = self.win_queue_age_max_ms
            self.win_send_max_ms = 0.0
            self.win_queue_age_max_ms = 0.0
        return s_max, q_max

    def seed_gop(self, key_packet, deltas):
        """Atomically seed a fresh viewer with [keyframe, *deltas] without ever evicting the keyframe."""
        if not key_packet:
            return False
        now = time.monotonic()
        with self._cond:
            if self._closed:
                return False
            self._q.clear()
            self._q_ts.clear()
            self._q.append(key_packet)
            self._q_ts.append(now)
            for pkt in deltas:
                self._q.append(pkt)
                self._q_ts.append(now)
            # Allow the initial seed burst to drain before applying the live max_live cap
            self._seeded_cap = max(self._max_live, len(self._q) + self._max_live)
            self._needs_key = False
            self._cond.notify_all()
        return True

    def push_packet(self, packet, is_key=False):
        need_kf = False
        now = time.monotonic()
        with self._cond:
            if self._closed:
                return
            if packet is None:
                self._q.append(None)
                self._q_ts.append(now)
                self._cond.notify_all()
                return
            if self._needs_key:
                if not is_key:
                    return
                self._q.clear()
                self._q_ts.clear()
                self._q.append(packet)
                self._q_ts.append(now)
                self._needs_key = False
                self._seeded_cap = self._max_live
                self._cond.notify_all()
                return
            # F2: Keep initial burst allowance (_seeded_cap) until consumer drains queue <= _max_live!
            cap = max(self._max_live, self._seeded_cap)
            if len(self._q) >= cap:
                if is_key:
                    self._q.clear()
                    self._q_ts.clear()
                    self._q.append(packet)
                    self._q_ts.append(now)
                    self._seeded_cap = self._max_live
                else:
                    # Slow viewer fell behind: clear broken sequence and resume cleanly on a fresh keyframe!
                    self._q.clear()
                    self._q_ts.clear()
                    self._needs_key = True
                    self._seeded_cap = self._max_live
                    self.dropped_to_key += 1
                    need_kf = True
                self._cond.notify_all()
            else:
                self._q.append(packet)
                self._q_ts.append(now)
                self._cond.notify_all()
        if need_kf and self._on_need_keyframe:
            try:
                self._on_need_keyframe()
            except Exception:
                pass

    def get_packet(self, timeout=0.25):
        with self._cond:
            if not self._q and not self._closed:
                self._cond.wait(timeout=timeout)
            if not self._q:
                return None
            pkt = self._q.popleft()
            enq_at = self._q_ts.popleft() if self._q_ts else time.monotonic()
            if pkt is not None:
                age_ms = max(0.0, (time.monotonic() - enq_at) * 1000.0)
                self.last_queue_age_ms = age_ms
                if age_ms > self.win_queue_age_max_ms:
                    self.win_queue_age_max_ms = age_ms
            if len(self._q) <= self._max_live:
                self._seeded_cap = self._max_live
            return pkt

    def close(self):
        with self._cond:
            if self._closed:
                return
            self._closed = True
            self._q.append(None)
            self._cond.notify_all()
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
        self._state = None
        self._last_kf_req = 0.0
        self.enc_gen = 0
        self.fallback_requested = False
        self.last_error = ''
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def effective_player_send_ms(self):
        """S2: Aggregate real per-viewer network send latency for active players only (slow spectators isolated!)."""
        with self.lock:
            subs = list(self.subs)
        players = [s for s in subs if not getattr(s, 'is_spectator', False)]
        pool = players if players else subs
        worst = 0.0
        for s in pool:
            s_max, _ = s.drain_delivery_window()
            if s_max > worst:
                worst = s_max
        return worst

    def request_keyframe(self):
        """S1: Request an in-band keyframe (rate-limited), NEVER restarting the shared encoder for other viewers."""
        with self.lock:
            now = time.monotonic()
            if now - self._last_kf_req < 0.35:
                return False
            self._last_kf_req = now
            enc = getattr(self, '_active_encoder', None)
        if enc is not None and callable(getattr(enc, 'force_keyframe', None)):
            try:
                return bool(enc.force_keyframe())
            except Exception:
                return False
        # Backend cannot force an IDR mid-stream without interrupting other viewers -> affected viewer waits for next GOP keyframe.
        return False

    def add_subscriber(self, sub):
        need_kf = False
        with self.lock:
            self.subs.add(sub)
            info = self.info_json
            if self.last_key_packet is not None and len(self.delta_since_key) <= 45:
                sub.seed_gop(self.last_key_packet, list(self.delta_since_key))
            elif self.last_key_packet is not None:
                need_kf = True
        if need_kf:
            self.request_keyframe()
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
        if len(self.key) >= 7:
            target, quality, fps, codec, is_lan, is_gaming, native_worker = self.key[:7]
        elif len(self.key) >= 6:
            target, quality, fps, codec, is_lan, is_gaming = self.key[:6]
            native_worker = None
        else:
            target, quality, fps, codec, is_lan = self.key[:5]
            is_gaming = False
            native_worker = None

        def _register_encoder(enc_obj):
            with self.lock:
                self.enc_gen += 1
                self._active_encoder = enc_obj
                self.last_key_packet = None
                self.delta_since_key = []

        state = {
            'target': target,
            'quality': quality,
            'fps': fps,
            'codec': codec,
            'is_lan': is_lan,
            'gaming': is_gaming,
            'native_worker': native_worker,
            'gen': 0,
            '_get_player_send_ms': self.effective_player_send_ms,
            '_on_encoder': _register_encoder,
        }
        with self.lock:
            self._state = state

        def _hub_send(payload, opcode=2):
            if opcode == 2:
                self._broadcast_packet(payload)
            elif opcode == 1:
                try:
                    msg = json.loads(payload)
                    mtype = msg.get('type')
                    if mtype == 'stream_info':
                        # S6: Tag stream_info with encoder generation and invalidate old cached GOP on restart!
                        with self.lock:
                            msg['enc_gen'] = self.enc_gen
                            tagged = json.dumps(msg)
                            self.info_json = tagged
                            self.last_key_packet = None
                            self.delta_since_key = []
                            targets = list(self.subs)
                        for sub in targets:
                            with sub._cond:
                                sub._q.clear()
                                sub._q_ts.clear()
                                sub._needs_key = True
                                sub._seeded_cap = sub._max_live
                            sub.info_payload = tagged
                    elif mtype == 'stream_status':
                        with self.lock:
                            self.last_status = msg
                    elif mtype == 'error':
                        with self.lock:
                            self.last_error = str(msg.get('error') or '')
                except Exception:
                    pass

        def _wrapped_factory(*args, **kwargs):
            enc = self.encoder_factory(*args, **kwargs)
            with self.lock:
                self.enc_gen += 1
                self._active_encoder = enc
                self.last_key_packet = None
                self.delta_since_key = []
            return enc
        _wrapped_factory.__name__ = getattr(self.encoder_factory, '__name__', '_wrapped_factory')

        ok_run = True
        try:
            ok_run = run_video(self.ctrl, state, self.stop, _hub_send, _wrapped_factory, on_status=self.on_status)
        finally:
            with self.lock:
                self._active_encoder = None
                if ok_run is False:
                    self.fallback_requested = True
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

    def subscribe(self, ctrl, key, encoder_factory, on_status=None, is_spectator=False):
        with self._lock:
            ch = self._channels.get(key)
            if ch is None or ch.stop.is_set():
                ch = _SharedVideoChannel(key, ctrl, encoder_factory, on_status=on_status)
                self._channels[key] = ch
            sub = _SharedVideoSubscriber(key, self, on_need_keyframe=ch.request_keyframe, is_spectator=is_spectator)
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


def subscribe_shared_channel(ctrl, target, quality, fps, codec, is_lan, gaming, encoder_factory, on_status=None, is_spectator=False, native_worker=None):
    """Subscribe an external transport (e.g. Direct UDP P2P) to the shared 1-to-N NVENC hub."""
    key = (
        str(target),
        str(quality),
        int(fps),
        str(codec),
        bool(is_lan),
        bool(gaming),
        native_worker,
    )
    return _VIDEO_HUB.subscribe(ctrl, key, encoder_factory, on_status=on_status, is_spectator=is_spectator)


def run_shared_video(ctrl, state, closed, send, encoder_factory, on_status=None):
    """Serve a client WebSocket from the 1-to-N VideoBroadcastHub (1 NVENC encode -> N players at 60-90 FPS!)."""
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
            bool(state.get('gaming', False)),
            state.get('native_worker', None),
        )
        sub, ch = _VIDEO_HUB.subscribe(
            ctrl, key, encoder_factory, on_status=None,
            is_spectator=bool(state.get('is_spectator', False)),
        )
        state['on_req_kf'] = ch.request_keyframe
        sent_info = ''
        last_st = 0.0
        my_sid = state.get('session_id', '')
        ws_send_sum_ms = 0.0
        ws_send_cnt = 0
        ws_send_max_ms = 0.0
        ws_send_session_max = 0.0

        def _with_sid(raw_info):
            if not my_sid or not raw_info:
                return raw_info
            try:
                d = json.loads(raw_info)
                d['session_id'] = my_sid
                return json.dumps(d)
            except Exception:
                return raw_info

        def _merged_status():
            nonlocal ws_send_sum_ms, ws_send_cnt, ws_send_max_ms
            base = dict(ch.last_status or {})
            avg_ms = round(ws_send_sum_ms / ws_send_cnt, 2) if ws_send_cnt > 0 else 0.0
            win_max = round(ws_send_max_ms, 2)
            base['ws_send_ms_avg'] = avg_ms
            base['ws_send_ms_win_max'] = win_max
            base['ws_send_ms_max'] = round(max(ws_send_session_max, win_max), 2)
            base['max_send_ms'] = round(max(ws_send_session_max, win_max), 2)
            base['viewer_queue_age_ms'] = round(float(getattr(sub, 'last_queue_age_ms', 0.0) or 0.0), 2)
            base['host_overflows'] = int(sub.dropped_to_key)
            ws_send_sum_ms = 0.0
            ws_send_cnt = 0
            ws_send_max_ms = 0.0
            return base

        try:
            while not closed.is_set() and state['gen'] == gen and not ch.stop.is_set():
                if sub.info_payload and sub.info_payload != sent_info:
                    send(_with_sid(sub.info_payload), opcode=1)
                    sent_info = sub.info_payload
                pkt = sub.get_packet(timeout=0.15)
                if pkt is None:
                    now = time.monotonic()
                    if now - last_st >= 1.0 and ch.last_status:
                        st_m = _merged_status()
                        if on_status:
                            on_status(st_m)
                        send(json.dumps(st_m), opcode=1)
                        last_st = now
                    continue
                if sub.info_payload and sub.info_payload != sent_info:
                    send(_with_sid(sub.info_payload), opcode=1)
                    sent_info = sub.info_payload
                if not state.get('p2p_video_paused'):
                    t_ws = time.perf_counter()
                    send(pkt, opcode=2)
                    dt_ws = (time.perf_counter() - t_ws) * 1000.0
                    sub.record_delivery(dt_ws, sub.last_queue_age_ms)
                    ws_send_sum_ms += dt_ws
                    ws_send_cnt += 1
                    if dt_ws > ws_send_max_ms:
                        ws_send_max_ms = dt_ws
                    if dt_ws > ws_send_session_max:
                        ws_send_session_max = dt_ws
                now = time.monotonic()
                if now - last_st >= 1.0 and ch.last_status:
                    st_m = _merged_status()
                    if on_status:
                        on_status(st_m)
                    send(json.dumps(st_m), opcode=1)
                    last_st = now
        except (OSError, ValueError):
            closed.set()
        finally:
            if on_status and ch.last_status:
                try:
                    on_status(_merged_status())
                except Exception:
                    pass
            if state.get('on_req_kf') == ch.request_keyframe:
                state['on_req_kf'] = None
            sub.close()
        if ch.stop.is_set() and not closed.is_set() and state['gen'] == gen:
            # F1: Propagate terminal encoder fallback cleanly instead of endlessly respawning dead encoders!
            if getattr(ch, 'fallback_requested', False):
                if getattr(ch, 'last_error', ''):
                    try:
                        send(json.dumps({'type': 'error', 'error': ch.last_error, 'fallback': True}), opcode=1)
                    except OSError:
                        pass
                return False
            closed.wait(0.4)
    return True
