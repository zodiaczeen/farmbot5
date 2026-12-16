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


class _SystemResourceSampler:
    """Zero-dependency 1 Hz Windows CPU & RAM pressure sampler (<0.05ms per call)."""

    def __init__(self):
        self._prev_idle = 0
        self._prev_kernel = 0
        self._prev_user = 0

    def sample(self):
        out = {'cpu_pct': 0.0, 'ram_pct': 0.0, 'ram_avail_mb': 0}
        if os.name != 'nt':
            return out
        try:
            class _FILETIME(ctypes.Structure):
                _fields_ = [('dwLowDateTime', ctypes.c_uint32), ('dwHighDateTime', ctypes.c_uint32)]

            idle_ft, kern_ft, user_ft = _FILETIME(), _FILETIME(), _FILETIME()
            if ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle_ft), ctypes.byref(kern_ft), ctypes.byref(user_ft)):
                idle = (idle_ft.dwHighDateTime << 32) | idle_ft.dwLowDateTime
                kern = (kern_ft.dwHighDateTime << 32) | kern_ft.dwLowDateTime
                user = (user_ft.dwHighDateTime << 32) | user_ft.dwLowDateTime
                if self._prev_kernel or self._prev_user:
                    d_idle = max(0, idle - self._prev_idle)
                    d_sys = max(0, (kern - self._prev_kernel) + (user - self._prev_user))
                    if d_sys > 0:
                        out['cpu_pct'] = round(max(0.0, min(100.0, (1.0 - d_idle / float(d_sys)) * 100.0)), 1)
                self._prev_idle, self._prev_kernel, self._prev_user = idle, kern, user
        except Exception:
            pass
        try:
            class _MEMSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ('dwLength', ctypes.c_uint32),
                    ('dwMemoryLoad', ctypes.c_uint32),
                    ('ullTotalPhys', ctypes.c_uint64),
                    ('ullAvailPhys', ctypes.c_uint64),
                    ('ullTotalPageFile', ctypes.c_uint64),
                    ('ullAvailPageFile', ctypes.c_uint64),
                    ('ullTotalVirtual', ctypes.c_uint64),
                    ('ullAvailVirtual', ctypes.c_uint64),
                    ('ullAvailExtendedVirtual', ctypes.c_uint64),
                ]

            ms = _MEMSTATUSEX()
            ms.dwLength = ctypes.sizeof(_MEMSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
                out['ram_pct'] = round(float(ms.dwMemoryLoad), 1)
                out['ram_avail_mb'] = int(ms.ullAvailPhys // (1024 * 1024))
        except Exception:
            pass
        return out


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


class AdaptiveBitrateController:
    """FarmBot v7 Receiver-Driven Adaptive Smoothness Engine (LAN + WAN + Adaptive FEC + DRS).

    Combines sender-side telemetry with periodic Android receiver feedback (loss_pct, fec_rec,
    jitter_ms, q_age_ms, ren_fps, late frames, control RTT):
    - Receiver/network congestion: steps bitrate down smoothly & tightens Adaptive FEC.
    - Encoder overload: tracked separately without misattributing it to Wi-Fi/WAN.
    - Dynamic Resolution Scaling (DRS): if severe congestion persists at the bitrate floor, steps down
      one resolution tier (1080u -> 1080 -> 900 -> 720) to protect 60 FPS and restores after stability.
    """

    QUALITY_LADDER = ('1080u', '1080', '900', '720')

    def __init__(self, base_kbps, fps=60, is_lan=True, quality='1080', base_quality=None):
        self.base_kbps = max(400, int(base_kbps))
        self.fps = max(15, int(fps or 60))
        self.is_lan = bool(is_lan)
        self.base_quality = str(base_quality or quality or '1080')
        self.quality = str(quality or '1080')
        self.min_scale = 0.45 if self.is_lan else 0.38
        self.scale = 1.0
        self.cur_kbps = self.base_kbps
        self.net_high_ticks = 0
        self.enc_high_ticks = 0
        self.clean_ticks = 0
        self.drs_bad_ticks = 0
        self.drs_clean_ticks = 0
        self.fec_clean_ticks = 0
        self.fec_group = 4
        self.last_reason = 'stable'
        self.encoder_overloaded = False
        self.network_congested = False
        self.receiver_congested = False
        self.cellular_jitter_active = False
        self.cellular_cap_kbps = 2400
        self._cell_bad_ticks = 0
        self._cell_clean_ticks = 0
        self._rx_lock = threading.Lock()
        self._rx_fb = None
        self._rx_fb_at = 0.0
        self._rtt_baseline_ms = None

    def ingest_receiver_feedback(self, fb):
        """Record latest periodic Android receiver congestion report."""
        if not isinstance(fb, dict):
            return
        with self._rx_lock:
            self._rx_fb = dict(fb)
            if fb.get('rtt_fresh') is False:
                self._rx_fb.pop('rtt_ms', None)
            self._rx_fb_at = time.monotonic()
            rtt = float(self._rx_fb.get('rtt_ms') or 0.0)
            if rtt > 0.5:
                if self._rtt_baseline_ms is None:
                    self._rtt_baseline_ms = rtt
                elif rtt < self._rtt_baseline_ms:
                    self._rtt_baseline_ms = round(self._rtt_baseline_ms * 0.7 + rtt * 0.3, 2)
                else:
                    self._rtt_baseline_ms = round(self._rtt_baseline_ms * 0.96 + rtt * 0.04, 2)

    def _fresh_rx_feedback(self):
        with self._rx_lock:
            if self._rx_fb and (time.monotonic() - self._rx_fb_at) <= 4.0:
                return dict(self._rx_fb), self._rtt_baseline_ms
            return None, self._rtt_baseline_ms

    def recommended_fec_group(self):
        """Return optimal Adaptive FEC group size (0=off on lossless LAN, 2=heavy, 4=balanced, 6=light)."""
        return int(self.fec_group)

    def recommended_quality(self):
        """Return target resolution tier under Dynamic Resolution Scaling (DRS)."""
        return str(self.quality)

    def target_kbps(self):
        floor_kbps = 1200 if self.is_lan and self.quality != '360' else 400
        raw = max(floor_kbps, int(round(self.base_kbps * max(self.min_scale, min(1.0, self.scale)))))
        if (not self.is_lan) and self.cellular_jitter_active:
            return min(raw, int(self.cellular_cap_kbps))
        return raw

    def evaluate(self, eff_send_ms, enc_fps, enc_ms_max=0.0, raw_dropped=0, out_dropped=0, queue_overflows=0, enc_ms_avg=0.0):
        """Evaluate one 1-second telemetry window. Returns (new_kbps_or_None, reason)."""
        if self.quality == '360':
            return None, 'fixed_360'
        eff_send_ms = float(eff_send_ms or 0.0)
        enc_fps = float(enc_fps or 0.0)
        enc_ms_max = float(enc_ms_max or 0.0)
        enc_ms_avg = float(enc_ms_avg or 0.0)
        raw_dropped = int(raw_dropped or 0)
        out_dropped = int(out_dropped or 0)
        queue_overflows = int(queue_overflows or 0)

        rx, rtt_base = self._fresh_rx_feedback()
        rx_loss = float(rx.get('loss_pct') or 0.0) if rx else 0.0
        rx_fec = int(rx.get('fec_rec') or 0) if rx else 0
        rx_jit = float(rx.get('jitter_ms') or 0.0) if rx else 0.0
        rx_qage = float(rx.get('q_age_ms') or 0.0) if rx else 0.0
        rx_late = int(rx.get('late') or 0) if rx else 0
        rx_rtt = float(rx.get('rtt_ms') or 0.0) if rx else 0.0
        rtt_inflated = bool(rtt_base and rx_rtt >= max(30.0 if self.is_lan else 90.0, rtt_base * 2.2))

        # Adaptive FEC tuning driven by actual receiver packet loss & FEC recoveries
        if rx is not None:
            if rx_loss >= 3.0 or rx_fec >= 4:
                self.fec_group = 2
                self.fec_clean_ticks = 0
            elif rx_loss >= 0.5 or rx_fec >= 1:
                self.fec_group = 4
                self.fec_clean_ticks = 0
            else:
                self.fec_clean_ticks += 1
                if self.fec_clean_ticks >= 6:
                    # Always keep an ultra-light 1-in-6 XOR-FEC Wi-Fi shield (~16% parity) on LAN too,
                    # so single dropped Wi-Fi UDP packets recover in 0ms instead of 150-180ms NACK+IDR stalls!
                    self.fec_group = 6

        # Cellular High-Jitter Anti-Bufferbloat Guard (WAN-only: never touches 12 Mbps LAN!)
        # Prevents uplink queues on congested 4G/5G towers from inflating 70ms radio RTT into 350ms+ stalls.
        if (not self.is_lan) and rx is not None:
            if rx_jit >= 25.0 or (rx_rtt >= 140.0 and rx_jit >= 18.0):
                self._cell_bad_ticks += 1
                self._cell_clean_ticks = 0
                if self._cell_bad_ticks >= 2:
                    self.cellular_jitter_active = True
                    if self.fec_group == 0 or self.fec_group > 4:
                        self.fec_group = 4
            elif rx_jit < 15.0 and (rx_rtt <= 0.0 or rx_rtt < 110.0):
                self._cell_bad_ticks = 0
                if self.cellular_jitter_active:
                    self._cell_clean_ticks += 1
                    if self._cell_clean_ticks >= 6:
                        self.cellular_jitter_active = False
                        self._cell_clean_ticks = 0
            if self.cellular_jitter_active and self.cur_kbps > self.cellular_cap_kbps and rx_loss < 3.0 and eff_send_ms < 140.0:
                new_kbps = self.target_kbps()
                if new_kbps < self.cur_kbps:
                    self.cur_kbps = new_kbps
                    self.last_reason = 'cellular_jitter_guard'
                    return new_kbps, self.last_reason

        # NOTE: Do NOT treat rx_late (Android frame interval > 20.7ms on a 60Hz display) as network congestion!
        # A 35-45 FPS game (e.g. Elden Ring) naturally produces 22-28ms intervals, which made rx_late=35/s
        # falsely trigger receiver_congestion + drs_step_down (killing the C++ NVENC/UDP worker every 12s!).
        rx_bad = (
            rx_loss >= 1.5
            or rx_jit >= (18.0 if self.is_lan else 26.0)
            or rx_qage >= 45.0
            or rtt_inflated
        )
        net_hi_thresh = 35.0 if self.is_lan else 65.0
        net_ok_thresh = 16.0 if self.is_lan else 25.0
        net_bad = (eff_send_ms >= net_hi_thresh) or (out_dropped >= 2) or (queue_overflows >= 1) or rx_bad
        # Gate encoder pressure on sustained avg encode time (or severe >=65ms peak) so a single 29ms GPU-P frame
        # never triggers nvEncReconfigureEncoder pipeline-drain feedback loops!
        enc_bad = (not net_bad) and (
            enc_ms_avg >= 18.0
            or (enc_ms_avg <= 0.0 and enc_ms_max >= 28.0)
            or enc_ms_max >= 65.0
            or raw_dropped >= 6
        )

        self.network_congested = net_bad
        self.receiver_congested = rx_bad
        self.encoder_overloaded = enc_bad

        if net_bad:
            self.net_high_ticks += 1
            self.enc_high_ticks = 0
            self.clean_ticks = 0
            self.drs_clean_ticks = 0
            # Dynamic Resolution Scaling ONLY on WAN under real packet loss / send stall — NEVER kill & respawn
            # the native C++ NVENC/UDP worker on LAN (killing farmbot7_nvenc.exe drops UDP and causes 3-5s freezes!).
            severe = (not self.is_lan) and ((rx_loss >= 5.0) or (eff_send_ms >= 140.0))
            if severe and self.scale <= self.min_scale + 0.02 and self.quality in self.QUALITY_LADDER:
                self.drs_bad_ticks += 1
                idx = self.QUALITY_LADDER.index(self.quality)
                if self.drs_bad_ticks >= 4 and idx + 1 < len(self.QUALITY_LADDER):
                    self.quality = self.QUALITY_LADDER[idx + 1]
                    self.drs_bad_ticks = 0
                    self.scale = 0.85
                    self.last_reason = 'drs_step_down'
                    return self.target_kbps(), self.last_reason
            else:
                self.drs_bad_ticks = 0
            need_ticks = 1 if rx_loss >= 3.0 else 2
            if self.net_high_ticks >= need_ticks and self.scale > self.min_scale + 0.01:
                step = 0.16 if self.is_lan else 0.18
                self.scale = max(self.min_scale, round(self.scale - step, 2))
                self.net_high_ticks = 0
                new_kbps = self.target_kbps()
                if new_kbps != self.cur_kbps:
                    self.cur_kbps = new_kbps
                    self.last_reason = 'receiver_congestion' if rx_bad else 'network_congestion'
                    return new_kbps, self.last_reason
            return None, ('receiver_pressure' if rx_bad else 'network_pressure')

        self.drs_bad_ticks = 0
        if enc_bad:
            self.enc_high_ticks += 1
            self.net_high_ticks = 0
            self.clean_ticks = 0
            self.drs_clean_ticks = 0
            if self.enc_high_ticks >= 3 and self.scale > max(self.min_scale, 0.65):
                self.scale = max(max(self.min_scale, 0.65), round(self.scale - 0.12, 2))
                self.enc_high_ticks = 0
                new_kbps = self.target_kbps()
                if new_kbps != self.cur_kbps:
                    self.cur_kbps = new_kbps
                    self.last_reason = 'encoder_overload'
                    return new_kbps, self.last_reason
            return None, 'encoder_pressure'

        self.net_high_ticks = 0
        self.enc_high_ticks = 0
        rx_ok = (rx is None) or (rx_loss < 0.5 and rx_jit < (14.0 if self.is_lan else 20.0) and rx_qage < 30.0)
        # With smart duplicate-frame suppression, a 35 FPS game encodes 35 FPS cleanly (not overloaded!);
        # gate recovery on healthy encode latency when available instead of requiring 45+ FPS.
        enc_healthy = (enc_ms_avg < 15.0 and raw_dropped == 0) if enc_ms_avg > 0.0 else (enc_fps >= self.fps * 0.45 and raw_dropped == 0)
        if rx_ok and eff_send_ms < net_ok_thresh and out_dropped == 0 and queue_overflows == 0 and enc_healthy:
            if self.scale < 0.999:
                self.clean_ticks += 1
                need_clean = 5 if self.is_lan else 6
                if self.clean_ticks >= need_clean:
                    step_up = 0.15 if self.is_lan else 0.12
                    self.scale = min(1.0, round(self.scale + step_up, 2))
                    self.clean_ticks = 0
                    new_kbps = self.target_kbps()
                    if new_kbps != self.cur_kbps:
                        self.cur_kbps = new_kbps
                        self.last_reason = 'stability_recovery'
                        return new_kbps, self.last_reason
            elif self.quality != self.base_quality and self.quality in self.QUALITY_LADDER and self.base_quality in self.QUALITY_LADDER:
                self.drs_clean_ticks += 1
                if self.drs_clean_ticks >= 20:
                    cur_i = self.QUALITY_LADDER.index(self.quality)
                    base_i = self.QUALITY_LADDER.index(self.base_quality)
                    if cur_i > base_i:
                        self.quality = self.QUALITY_LADDER[cur_i - 1]
                        self.drs_clean_ticks = 0
                        self.last_reason = 'drs_step_up'
                        return self.target_kbps(), self.last_reason
        else:
            self.clean_ticks = 0
            self.drs_clean_ticks = 0
        return None, 'stable'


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
    # Long GOP (5s LAN / 3s WAN) avoids periodic 1 Hz 150-packet IDR Wi-Fi bursts;
    # joins and UDP packet loss trigger instant <15ms hardware IDR via PKT_NACK_KF / g_force_idr!
    gop = max(15, int(fps)) * (5 if is_lan else 3)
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
    base_q = state.setdefault('_base_quality', quality)
    abr = AdaptiveBitrateController(kbps, fps=fps, is_lan=is_lan, quality=quality, base_quality=base_q)
    state['_abr'] = abr
    try:
        import resource_network_agent as _rna
        _agent_orch = _rna.get_orchestrator(auto_start=True)
        _agent_orch.net.register_flow(target, base_kbps=kbps, is_lan=is_lan, worker=wk)
    except Exception:
        _agent_orch = None
    last_fec_group = abr.recommended_fec_group()
    res_sampler = _SystemResourceSampler()
    res_sampler.sample()  # prime baseline CPU tick counters
    cur_kbps = kbps
    last_reconf_ts = 0.0
    cap_mode = 'd3d11_zero_copy' if wk.zero_copy else 'd3d11_cross_adapter'
    ran_ok = False
    st_lock = threading.Lock()
    last_stats_seq = 0

    def _emit_status_tick():
        nonlocal last_st, pkts_out, max_send_ms, cur_kbps, last_stats_seq, last_fec_group, last_reconf_ts
        with st_lock:
            now = time.monotonic()
            if now - last_st < 0.95:
                return
            st = wk.latest_stats()
            cur_stats_seq = int(st.get('stats_seq') or 0)
            stats_stale = (cur_stats_seq > 0 and cur_stats_seq == last_stats_seq)
            if cur_stats_seq > 0:
                last_stats_seq = cur_stats_seq
            sys_res = res_sampler.sample()
            get_v_ms = state.get('_get_player_send_ms')
            eff_ms = max_send_ms
            if callable(get_v_ms):
                try:
                    v_ms = float(get_v_ms() or 0.0)
                    if v_ms > eff_ms:
                        eff_ms = round(v_ms, 2)
                except Exception:
                    pass
            enc_fps_val = 0.0 if stats_stale else round(float(st.get('enc_fps') or pkts_out), 1)
            fresh_fps_val = 0.0 if stats_stale else round(float(st.get('fresh_fps') or 0.0), 1)
            rep_fps_val = 0.0 if stats_stale else round(float(st.get('rep_fps') or 0.0), 1)
            cap_avg_val = 0.0 if stats_stale else round(float(st.get('cap_ms_avg') if st.get('cap_ms_avg') is not None else 0.0), 2)
            cap_max_val = 0.0 if stats_stale else round(float(st.get('cap_ms_max') or 0.0), 2)
            enc_avg_val = 0.0 if stats_stale else round(float(st.get('enc_ms_avg') if st.get('enc_ms_avg') is not None else 0.0), 2)
            enc_max_val = 0.0 if stats_stale else round(float(st.get('enc_ms_max') or 0.0), 2)
            raw_drop_val = 0 if stats_stale else int(st.get('raw_dropped') or 0)
            out_drop_val = 0 if stats_stale else int(st.get('out_dropped') or 0)
            new_kbps, abr_reason = abr.evaluate(
                eff_send_ms=eff_ms,
                enc_fps=enc_fps_val,
                enc_ms_max=enc_max_val,
                enc_ms_avg=enc_avg_val,
                raw_dropped=raw_drop_val,
                out_dropped=out_drop_val,
            )
            net_dec = None
            if _agent_orch is not None:
                try:
                    _rx_pair = abr._fresh_rx_feedback()
                    rx_fb = (_rx_pair[0] if isinstance(_rx_pair, tuple) else _rx_pair) or {}
                    net_dec = _agent_orch.net.observe(
                        target,
                        rtt_ms=rx_fb.get('rtt_ms', 0.0),
                        loss_pct=rx_fb.get('loss_pct', 0.0),
                        jitter_ms=rx_fb.get('jitter_ms', 0.0),
                        fec_recovered=rx_fb.get('fec_rec', rx_fb.get('fec_recovered', 0)),
                        send_ms=eff_ms,
                        queue_age_ms=rx_fb.get('q_age_ms', rx_fb.get('queue_age_ms', 0.0)),
                        late_frames=rx_fb.get('late', rx_fb.get('late_frames', 0)),
                        base_kbps=kbps,
                        is_lan=is_lan,
                    )
                    net_kbps = int(net_dec.get('target_kbps') or cur_kbps)
                    cand_kbps = new_kbps if new_kbps is not None else cur_kbps
                    if net_dec.get('state') in ('congested', 'queuing') and net_kbps < cand_kbps:
                        new_kbps = net_kbps
                        abr_reason = str(net_dec.get('reason') or abr_reason)
                except Exception:
                    net_dec = None
            # Debounce nvEncReconfigureEncoder (which drains async NVENC): require >=12% delta & >=4s cooldown
            # (or immediate >=20% drop on real congestion) and keep abr.cur_kbps synced so ABR & NetAgent never ping-pong!
            if new_kbps is not None and new_kbps != cur_kbps:
                rel_delta = abs(new_kbps - cur_kbps) / float(max(cur_kbps, 1))
                severe_drop = (new_kbps < cur_kbps) and (rel_delta >= 0.20)
                if severe_drop or (rel_delta >= 0.12 and (now - last_reconf_ts) >= 4.0):
                    if wk.reconfigure_bitrate(new_kbps):
                        cur_kbps = new_kbps
                        abr.cur_kbps = new_kbps
                        last_reconf_ts = now
            want_fec = abr.recommended_fec_group()
            if net_dec is not None:
                nf = int(net_dec.get('fec_group') or 0)
                if nf > 0 and (want_fec == 0 or nf < want_fec):
                    want_fec = nf
            if want_fec != last_fec_group and callable(getattr(wk, 'reconfigure_fec', None)):
                if wk.reconfigure_fec(want_fec):
                    last_fec_group = want_fec
            # Tighten UDP token-bucket pacing during WAN cellular jitter so keyframes don't burst into carrier queues
            if (not is_lan) and getattr(abr, 'cellular_jitter_active', False) and callable(getattr(wk, 'set_udp_pacing', None)):
                try:
                    wk.set_udp_pacing(max(1800, int(cur_kbps * 1.25)))
                except Exception:
                    pass
            want_q = abr.recommended_quality()
            if want_q != quality and abr_reason in ('drs_step_down', 'drs_step_up'):
                state['quality'] = want_q
                state['gen'] += 1
            status = {
                'type': 'stream_status',
                'target': target,
                'codec': wk.active_codec,
                'backend': wk.backend,
                'pipeline': str(st.get('pipeline') or 'async_4stage_native_udp'),
                'stats_seq': cur_stats_seq,
                'stats_stale': stats_stale,
                'nvenc_async': bool(st.get('nvenc_async', wk.nvenc_async)),
                'udp_active': bool(st.get('udp_active', wk.udp_active)),
                'udp_pkts': 0 if stats_stale else int(st.get('udp_pkts') or 0),
                'fec_group': int(st.get('fec_group', last_fec_group)),
                'present_sync_fps': 0.0 if stats_stale else round(float(st.get('present_sync_fps') or 0.0), 1),
                'quality': quality,
                'fps': fps,
                'enc_fps': enc_fps_val,
                'enc_in_fps': enc_fps_val,
                'fresh_cap_fps': fresh_fps_val,
                'repeat_fps': rep_fps_val,
                'gdi_pct': 0.0,
                'cap_ms_avg': cap_avg_val,
                'cap_ms_max': cap_max_val,
                'enc_ms_avg': enc_avg_val,
                'enc_ms_max': enc_max_val,
                'raw_dropped': raw_drop_val,
                'out_dropped': out_drop_val,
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
                'wan_scale': round(abr.scale, 2),
                'abr_scale': round(abr.scale, 2),
                'abr_reason': abr_reason,
                'cpu_pct': sys_res['cpu_pct'],
                'ram_pct': sys_res['ram_pct'],
                'ram_avail_mb': sys_res['ram_avail_mb'],
                'net_state': (net_dec or {}).get('state', 'unavailable'),
                'pacing_kbps': int((net_dec or {}).get('pacing_kbps') or 0),
                'qdelay_ms': float((net_dec or {}).get('qdelay_ms') or 0.0),
                'qdelay_fresh': bool(net_dec and rx_fb.get('rtt_ms')),
            }
            if on_status:
                on_status(status)
            try:
                send(json.dumps(status), opcode=1)
            except Exception:
                pass
            last_st = now
            pkts_out = 0
            max_send_ms = 0.0

    def _udp_status_ticker():
        # Keeps 1 Hz telemetry + ABR ticking even when Native C++ UDP is bypassing stdout pipe 100%!
        while not stop_local.wait(1.0):
            if closed.is_set() or state['gen'] != gen:
                return
            if wk.udp_active:
                _emit_status_tick()

    st_thread = threading.Thread(target=_udp_status_ticker, daemon=True)
    st_thread.start()

    try:
        for packet in wk.packets():
            if closed.is_set() or state['gen'] != gen:
                break
            ran_ok = True
            t_s = time.perf_counter()
            send(packet, opcode=2)
            dt_ms = (time.perf_counter() - t_s) * 1000.0
            with st_lock:
                pkts_out += 1
                if dt_ms > max_send_ms:
                    max_send_ms = dt_ms
            if time.monotonic() - last_st >= 1.0:
                _emit_status_tick()
    except (OSError, ValueError):
        closed.set()
    finally:
        stop_local.set()
        if _agent_orch is not None:
            try:
                _agent_orch.net.unregister_flow(target)
            except Exception:
                pass
        wk.close()
        wt.join(timeout=0.3)
        st_thread.join(timeout=0.3)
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
        self._udp_run_id = ''
        self._udp_started_at = 0.0
        self._udp_timeline = []
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def bind_udp_telemetry(self, run_id):
        """Attach a session/run ID so 1 Hz host_timeline keeps recording even when native C++ UDP bypasses WS."""
        rid = str(run_id or '').strip()
        if not rid:
            return
        with self.lock:
            if self._udp_run_id != rid:
                self._udp_run_id = rid
                self._udp_started_at = time.monotonic()
                self._udp_timeline = []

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
                            udp_rid = self._udp_run_id
                            udp_t0 = self._udp_started_at
                        if udp_rid and hasattr(self.ctrl, 'session_reports'):
                            try:
                                entry = {
                                    't': round(max(0.0, time.monotonic() - udp_t0), 1),
                                    'cap': str(msg.get('cap_mode') or ''),
                                    'gdi_pct': round(float(msg.get('gdi_pct') or 0.0), 1),
                                    'fresh': round(float(msg.get('fresh_cap_fps') or 0.0), 1),
                                    'rep': round(float(msg.get('repeat_fps') or 0.0), 1),
                                    'enc_in': round(float(msg.get('enc_in_fps') or 0.0), 1),
                                    'enc': round(float(msg.get('enc_fps') or 0.0), 1),
                                    'cap_ms': round(float(msg.get('cap_ms_avg') or 0.0), 2),
                                    'cap_max': round(float(msg.get('cap_ms_max') or 0.0), 2),
                                    'enc_ms': round(float(msg.get('enc_ms_avg') or 0.0), 2),
                                    'enc_max': round(float(msg.get('enc_ms_max') or 0.0), 2),
                                    'cpu_pct': round(float(msg.get('cpu_pct') or 0.0), 1),
                                    'ram_pct': round(float(msg.get('ram_pct') or 0.0), 1),
                                    'ram_avail_mb': int(msg.get('ram_avail_mb') or 0),
                                    'kbps': int(msg.get('bitrate_kbps') or 0),
                                }
                                with self.lock:
                                    if len(self._udp_timeline) >= 1800:
                                        self._udp_timeline.pop(0)
                                    self._udp_timeline.append(entry)
                                    tl_snap = list(self._udp_timeline)
                                self.ctrl.session_reports().record_host_metrics(
                                    str(msg.get('target') or target),
                                    dict(msg),
                                    session_id=udp_rid,
                                    timeline=tl_snap,
                                )
                            except Exception:
                                pass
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

    def find_active_native_worker(self, target, quality=None, fps=None, codec=None):
        """Return (NativeNvencWorker, _SharedVideoChannel) for an unoccupied matching native C++ stream."""
        tgt = str(target or '')
        want_q = str(quality or '').strip().lower()
        want_fps = int(fps or 0) if fps else 0
        want_codec = str(codec or '').strip().lower()
        if want_codec == 'h265':
            want_codec = 'hevc'
        with self._lock:
            channels = list(self._channels.values())
        for ch in channels:
            if ch.stop.is_set() or str(ch.key[0]) != tgt:
                continue
            if want_q and len(ch.key) > 1 and str(ch.key[1]).strip().lower() != want_q:
                continue
            if want_fps and len(ch.key) > 2 and int(ch.key[2] or 0) != want_fps:
                continue
            if want_codec and len(ch.key) > 3:
                ch_codec = str(ch.key[3]).strip().lower()
                if ch_codec == 'h265':
                    ch_codec = 'hevc'
                if ch_codec != want_codec:
                    continue
            with ch.lock:
                enc = getattr(ch, '_active_encoder', None)
            if enc is None or not bool(getattr(enc, 'native_udp', False)) or getattr(enc, 'closed', True):
                continue
            # Never hijack a native UDP slot already owned by another active viewer.
            busy_fn = getattr(enc, 'has_native_udp_owner', None)
            if (callable(busy_fn) and busy_fn()) or bool(getattr(enc, 'udp_active', False)):
                continue
            return enc, ch
        return None, None

    def ingest_rx_feedback(self, target, msg):
        """Deliver periodic Android receiver feedback to the active AdaptiveBitrateController(s) for target."""
        tgt = str(target or '')
        with self._lock:
            channels = list(self._channels.values())
        matched = False
        for ch in channels:
            if ch.stop.is_set() or (tgt and str(ch.key[0]) != tgt):
                continue
            st = getattr(ch, '_state', None)
            abr = st.get('_abr') if isinstance(st, dict) else None
            if abr is not None:
                abr.ingest_receiver_feedback(msg)
                matched = True
        return matched


_VIDEO_HUB = VideoBroadcastHub()


def find_active_native_worker(target, quality=None, fps=None, codec=None):
    """Locate an unoccupied, matching live NativeNvencWorker with built-in C++ Winsock2 UDP support."""
    return _VIDEO_HUB.find_active_native_worker(target, quality=quality, fps=fps, codec=codec)


def record_rx_feedback_for_target(target, msg):
    """Route receiver congestion feedback (loss, jitter, queue age, late frames, RTT) into v7 ABR."""
    return _VIDEO_HUB.ingest_rx_feedback(target, msg)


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
