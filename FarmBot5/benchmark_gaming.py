"""Side-by-side Game + Stream Benchmark Utility for FarmBot 6.

Run while playing a repeatable 5-minute game route (e.g. Elden Ring on Monitor 2)
to measure local PC capture/conversion/GPU headroom alongside the Pixel 7a session report:
  py -3.11 benchmark_gaming.py --monitor 1 --seconds 60 --reports-dir D:\\github\\cocbot\\astra\\session_reports
"""
import argparse
import json
import statistics
import subprocess
import time
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np

import fast_capture as fc


def _sample_nvidia_smi():
    """Return (gpu_util_pct, enc_util_pct, mem_used_mb) or None if unavailable."""
    try:
        out = subprocess.check_output(
            [
                'nvidia-smi',
                '--query-gpu=utilization.gpu,utilization.encoder,memory.used',
                '--format=csv,noheader,nounits',
            ],
            stderr=subprocess.DEVNULL,
            timeout=1.5,
            text=True,
        ).strip()
        if not out:
            return None
        parts = [p.strip() for p in out.splitlines()[0].split(',')]
        if len(parts) >= 3:
            return float(parts[0]), float(parts[1]), float(parts[2])
    except Exception:
        pass
    return None


def run_benchmark(monitor_idx=1, seconds=30.0, target_fps=60, reports_dir='', record_timeline=False):
    fc.ensure_1ms_timer()
    interval = 1.0 / max(10, int(target_fps))
    cap_ms_list = []
    conv_ms_list = []
    fresh_frames = 0
    repeat_frames = 0
    dxgi_frames = 0
    gdi_frames = 0
    gpu_samples = []
    enc_samples = []
    timeline = []

    t_start = time.perf_counter()
    deadline = t_start + max(3.0, float(seconds))
    next_tick = t_start
    last_smi = t_start
    sec_fresh = 0
    sec_rep = 0
    sec_cap_max = 0.0
    sec_yuv_max = 0.0
    sec_mode = 'dxgi'

    while time.perf_counter() < deadline:
        t0 = time.perf_counter()
        frame, is_fresh, _ = fc.capture_monitor_dxgi_meta(monitor_idx)
        rel_fn = None
        if frame is not None:
            dxgi_frames += 1
            sec_mode = 'dxgi'
            if is_fresh:
                fresh_frames += 1
                sec_fresh += 1
            else:
                repeat_frames += 1
                sec_rep += 1
        else:
            frame, _, rel_fn = fc.capture_monitor_gdi_owned(monitor_idx)
            gdi_frames += 1
            fresh_frames += 1
            sec_fresh += 1
            sec_mode = 'gdi'
        t1 = time.perf_counter()
        cap_ms = (t1 - t0) * 1000.0
        cap_ms_list.append(cap_ms)
        if cap_ms > sec_cap_max:
            sec_cap_max = cap_ms

        try:
            tc0 = time.perf_counter()
            _ = cv2.cvtColor(frame, cv2.COLOR_BGRA2YUV_I420)
            tc1 = time.perf_counter()
            yuv_ms = (tc1 - tc0) * 1000.0
            conv_ms_list.append(yuv_ms)
            if yuv_ms > sec_yuv_max:
                sec_yuv_max = yuv_ms
        finally:
            if rel_fn is not None:
                rel_fn()

        now = time.perf_counter()
        if now - last_smi >= 1.0:
            last_smi = now
            smi = _sample_nvidia_smi()
            gpu_p = None
            if smi:
                gpu_p = smi[0]
                gpu_samples.append(smi[0])
                enc_samples.append(smi[1])
            if record_timeline and len(timeline) < 600:
                timeline.append({
                    't': round(now - t_start, 1),
                    'cap': sec_mode,
                    'fresh': sec_fresh,
                    'rep': sec_rep,
                    'cap_ms_max': round(sec_cap_max, 2),
                    'yuv_ms_max': round(sec_yuv_max, 2),
                    'gpu_pct': gpu_p,
                })
            sec_fresh = 0
            sec_rep = 0
            sec_cap_max = 0.0
            sec_yuv_max = 0.0

        next_tick += interval
        rem = next_tick - time.perf_counter()
        if rem < -interval * 2.0:
            next_tick = time.perf_counter()
        elif rem > 0.002:
            time.sleep(rem - 0.0015)

    dur = max(0.1, time.perf_counter() - t_start)
    tot = fresh_frames + repeat_frames
    summary = {
        'timestamp': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'monitor_idx': int(monitor_idx),
        'duration_sec': round(dur, 2),
        'target_fps': int(target_fps),
        'total_fps': round(tot / dur, 1),
        'fresh_fps': round(fresh_frames / dur, 1),
        'repeat_fps': round(repeat_frames / dur, 1),
        'dxgi_frames': dxgi_frames,
        'gdi_frames': gdi_frames,
        'gdi_pct': round(100.0 * gdi_frames / max(1, tot), 1),
        'dxgi_last_error': fc.get_last_dxgi_error(monitor_idx),
        'cap_ms_median': round(statistics.median(cap_ms_list), 2) if cap_ms_list else 0.0,
        'cap_ms_p95': round(float(np.percentile(cap_ms_list, 95)), 2) if cap_ms_list else 0.0,
        'cap_ms_max': round(max(cap_ms_list), 2) if cap_ms_list else 0.0,
        'yuv_conv_ms_median': round(statistics.median(conv_ms_list), 2) if conv_ms_list else 0.0,
        'yuv_conv_ms_max': round(max(conv_ms_list), 2) if conv_ms_list else 0.0,
        'gpu_util_avg_pct': round(sum(gpu_samples) / len(gpu_samples), 1) if gpu_samples else None,
        'nvenc_util_avg_pct': round(sum(enc_samples) / len(enc_samples), 1) if enc_samples else None,
    }
    if record_timeline:
        summary['timeline'] = timeline

    if reports_dir:
        rdir = Path(reports_dir)
        rdir.mkdir(parents=True, exist_ok=True)
        latest_phone = sorted(rdir.glob('session_*Pixel*.json'), key=lambda p: p.stat().st_mtime, reverse=True)
        if latest_phone:
            summary['latest_phone_report'] = latest_phone[0].name
        out_path = rdir / f"benchmark_m{monitor_idx}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        out_path.write_text(json.dumps(summary, indent=2), encoding='utf-8')
        summary['saved_to'] = str(out_path)
    return summary


def main():
    ap = argparse.ArgumentParser(description='FarmBot 6 Local Capture + GPU Gaming Benchmark')
    ap.add_argument('--monitor', type=int, default=1, help='Monitor index (0=M1, 1=M2)')
    ap.add_argument('--seconds', type=float, default=30.0, help='Benchmark duration in seconds')
    ap.add_argument('--fps', type=int, default=60, help='Target capture FPS')
    ap.add_argument('--reports-dir', type=str, default='', help='Optional session_reports dir to save JSON summary')
    ap.add_argument('--timeline', action='store_true', help='Include 1-second aligned local timeline samples')
    args = ap.parse_args()
    res = run_benchmark(args.monitor, args.seconds, args.fps, args.reports_dir, record_timeline=args.timeline)
    print(json.dumps(res, indent=2))


if __name__ == '__main__':
    main()
