"""Side-by-side Game + Stream Benchmark Utility for FarmBot 6.

Run while playing a repeatable 5-minute game route (e.g. Elden Ring on Monitor 2)
to measure local PC capture/conversion/GPU headroom alongside the Pixel 7a session report:
  py -3.11 benchmark_gaming.py --monitor 1 --seconds 60 --reports-dir D:\\github\\cocbot\\astra\\session_reports
"""
import argparse
import json
import statistics
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np

import fast_capture as fc


def _sample_nvidia_smi():
    """Return (gpu_util_pct, enc_util_pct, mem_used_mb, gpu_name) for all NVIDIA GPUs or None."""
    try:
        out = subprocess.check_output(
            [
                'nvidia-smi',
                '--query-gpu=name,utilization.gpu,utilization.encoder,memory.used',
                '--format=csv,noheader,nounits',
            ],
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            timeout=1.5,
            text=True,
        ).strip()
        if not out:
            return None
        lines = [ln for ln in out.splitlines() if ln.strip()]
        # Prefer discrete NVIDIA RTX/GTX adapter if multiple are listed (B4)
        best = lines[0]
        for ln in lines:
            if 'rtx' in ln.lower() or 'gtx' in ln.lower():
                best = ln
                break
        parts = [p.strip() for p in best.split(',')]
        if len(parts) >= 4:
            return float(parts[1]), float(parts[2]), float(parts[3]), parts[0]
    except Exception:
        pass
    return None


def run_benchmark(monitor_idx=1, seconds=30.0, target_fps=60, reports_dir='', record_timeline=False, mode='capture', codec='hevc', width=1920, height=1080, bitrate_kbps=14000):
    """B4: Supports both 'capture' (DXGI/WGC + YUV reuse) and 'e2e' (full production H264/HEVC NVENC encode)."""
    fc.ensure_1ms_timer()
    interval = 1.0 / max(10, int(target_fps))
    t_start = time.perf_counter()
    deadline = t_start + max(3.0, float(seconds))
    next_tick = t_start
    dxgi_frames = 0
    wgc_frames = 0
    gdi_frames = 0
    fresh_frames = 0
    repeat_frames = 0
    cap_ms_list = []
    conv_ms_list = []
    enc_ms_list = []
    gpu_samples = []
    enc_samples = []
    gpu_name = None
    timeline = []
    yuv_buf = None
    run_wall_start = time.time()
    e2e_enc = None
    e2e_pkts = [0]
    e2e_bytes = [0]
    e2e_reader = None
    if str(mode).lower() == 'e2e':
        import h264_streamer as _h264
        e2e_enc = _h264.H264Encoder(
            int(width), int(height), fps=int(target_fps),
            bitrate_kbps=int(bitrate_kbps), codec=str(codec),
            is_lan=True, gaming=True,
        )
        def _drain_enc():
            try:
                for pkt in e2e_enc.packets():
                    e2e_pkts[0] += 1
                    e2e_bytes[0] += len(pkt)
            except Exception:
                pass
        e2e_reader = threading.Thread(target=_drain_enc, daemon=True)
        e2e_reader.start()

    # B2: Sample nvidia-smi on a background thread so synchronous subprocess latency never stalls capture!
    smi_stop = threading.Event()
    smi_latest = {'val': None}

    def _smi_worker():
        while not smi_stop.is_set():
            val = _sample_nvidia_smi()
            if val is not None:
                smi_latest['val'] = val
            smi_stop.wait(1.0)

    smi_thread = threading.Thread(target=_smi_worker, daemon=True)
    smi_thread.start()

    last_smi = t_start
    sec_fresh = 0
    sec_rep = 0
    sec_cap_max = 0.0
    sec_yuv_max = 0.0
    sec_mode = 'dxgi'

    try:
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
                # B1: Try production WGC fallback before GDI!
                wgc_frame, wgc_fresh, _ = fc.capture_monitor_wgc_meta(monitor_idx) if hasattr(fc, 'capture_monitor_wgc_meta') else (None, False, 0.0)
                if wgc_frame is not None:
                    frame = wgc_frame
                    wgc_frames += 1
                    sec_mode = 'wgc'
                    if wgc_fresh:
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
                if e2e_enc is not None:
                    e2e_enc.push_frame(frame, cap_ts=t1)
                    enc_ms = (time.perf_counter() - tc0) * 1000.0
                    enc_ms_list.append(enc_ms)
                    yuv_ms = enc_ms
                else:
                    h_f, w_f = frame.shape[:2]
                    exp_shape = (h_f * 3 // 2, w_f)
                    if yuv_buf is None or yuv_buf.shape != exp_shape:
                        yuv_buf = np.empty(exp_shape, dtype=np.uint8)
                    cv2.cvtColor(frame, cv2.COLOR_BGRA2YUV_I420, dst=yuv_buf)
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
                smi = smi_latest['val']
                gpu_p = None
                if smi:
                    gpu_p = smi[0]
                    gpu_samples.append(smi[0])
                    enc_samples.append(smi[1])
                    if len(smi) >= 4 and smi[3]:
                        gpu_name = smi[3]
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
    finally:
        smi_stop.set()
        smi_thread.join(timeout=1.5)
        if e2e_enc is not None:
            try:
                e2e_enc.close()
            except Exception:
                pass
        if e2e_reader is not None:
            e2e_reader.join(timeout=2.0)

    run_wall_end = time.time()
    dur = max(0.1, time.perf_counter() - t_start)
    tot = fresh_frames + repeat_frames
    summary = {
        'timestamp': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'mode': str(mode).lower(),
        'monitor_idx': int(monitor_idx),
        'duration_sec': round(dur, 2),
        'target_fps': int(target_fps),
        'total_fps': round(tot / dur, 1),
        'fresh_fps': round(fresh_frames / dur, 1),
        'repeat_fps': round(repeat_frames / dur, 1),
        'dxgi_frames': dxgi_frames,
        'wgc_frames': wgc_frames,
        'gdi_frames': gdi_frames,
        'gdi_pct': round(100.0 * gdi_frames / max(1, tot), 1),
        'dxgi_last_error': fc.get_last_dxgi_error(monitor_idx),
        'encoder_gpu': gpu_name,
        'encoder_backend': getattr(e2e_enc, 'backend', None) if e2e_enc is not None else None,
        'encoded_fps': round(e2e_pkts[0] / dur, 1) if e2e_enc is not None else None,
        'encoded_mbps': round((e2e_bytes[0] * 8.0) / (dur * 1_000_000.0), 2) if e2e_enc is not None else None,
        'enc_push_ms_p95': round(float(np.percentile(enc_ms_list, 95)), 2) if enc_ms_list else None,
        'cap_ms_median': round(statistics.median(cap_ms_list), 2) if cap_ms_list else 0.0,
        'cap_ms_p95': round(float(np.percentile(cap_ms_list, 95)), 2) if cap_ms_list else 0.0,
        'cap_ms_p99': round(float(np.percentile(cap_ms_list, 99)), 2) if cap_ms_list else 0.0,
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
        # B3: Only pair a phone report matching this monitor AND overlapping this benchmark run window!
        want_tgt = f'monitor:{int(monitor_idx)}'
        matched_phone = None
        for cand in sorted(rdir.glob('session_*.json'), key=lambda p: p.stat().st_mtime, reverse=True):
            try:
                j = json.loads(cand.read_text(encoding='utf-8'))
                if str(j.get('source') or '').lower() == 'pc-host':
                    continue
                if str((j.get('intended') or {}).get('target') or '') != want_tgt:
                    continue
                saved_at = float(j.get('saved_at') or cand.stat().st_mtime)
                rep_dur = float(j.get('duration_sec') or 0.0)
                if saved_at >= run_wall_start - 5.0 and (saved_at - rep_dur) <= run_wall_end + 5.0:
                    matched_phone = cand.name
                    break
            except Exception:
                continue
        summary['latest_phone_report'] = matched_phone
        out_path = rdir / f"benchmark_m{monitor_idx}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        out_path.write_text(json.dumps(summary, indent=2), encoding='utf-8')
        summary['saved_to'] = str(out_path)
    return summary


def main():
    ap = argparse.ArgumentParser(description='FarmBot 6 Local Capture + GPU Gaming Benchmark')
    ap.add_argument('--monitor', type=int, default=1, help='Monitor index (0=M1, 1=M2)')
    ap.add_argument('--seconds', type=float, default=30.0, help='Benchmark duration in seconds')
    ap.add_argument('--fps', type=int, default=60, help='Target capture FPS')
    ap.add_argument('--mode', choices=('capture', 'e2e'), default='capture', help='capture-only or end-to-end NVENC encode')
    ap.add_argument('--codec', choices=('hevc', 'h264'), default='hevc', help='Codec for e2e mode')
    ap.add_argument('--reports-dir', type=str, default='', help='Optional session_reports dir to save JSON summary')
    ap.add_argument('--timeline', action='store_true', help='Include 1-second aligned local timeline samples')
    args = ap.parse_args()
    res = run_benchmark(
        args.monitor, args.seconds, args.fps, args.reports_dir,
        record_timeline=args.timeline, mode=args.mode, codec=args.codec,
    )
    print(json.dumps(res, indent=2))


if __name__ == '__main__':
    main()
