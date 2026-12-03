"""On-demand 60 FPS GPU-encoded H.264 producer for go2rtc WebRTC streaming.

Invoked directly by go2rtc (`exec:python webrtc_source.py --target ...`) ONLY while a viewer
is actively watching a screen (0% CPU/GPU when idle).

Pipeline:
  1. Monitor 0/1  -> DXGI Desktop Duplication (dxcam, ~1ms) with GDI BitBlt fallback.
  2. LDPlayer 0/1 -> DXGI 1ms GPU crop when unobscured, automatic PrintWindow fallback when covered.
  3. Hardware GPU Encode -> modern ffmpeg h264_qsv (Intel UHD QuickSync, 83+ FPS @ 1080p)
     or libx264 ultrafast zerolatency fallback, writing raw Annex-B H.264 directly to stdout
     so go2rtc packetizes into WebRTC RTP/UDP with zero Python output overhead.
"""
import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import cv2
import numpy as np

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import fast_capture as fc

CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def find_modern_ffmpeg():
    bundled = HERE / 'bin' / 'ffmpeg.exe'
    if bundled.is_file():
        return str(bundled)
    exe = shutil.which('ffmpeg')
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe() or ''
    except Exception:
        return ''


def probe_qsv(ffmpeg_exe):
    """Return True if Intel QuickSync hardware encoder (h264_qsv) works on this host."""
    try:
        r = subprocess.run(
            [
                ffmpeg_exe, '-hide_banner', '-loglevel', 'error',
                '-f', 'lavfi', '-i', 'color=c=black:s=256x256:r=30:d=0.1',
                '-pix_fmt', 'nv12', '-c:v', 'h264_qsv', '-preset', 'veryfast',
                '-low_power', '1', '-f', 'null', '-',
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            creationflags=CREATE_NO_WINDOW,
        )
        return r.returncode == 0
    except Exception:
        return False


def _build_ffmpeg_cmd(ffmpeg_exe, width, height, fps, bitrate_kbps, use_qsv, rtsp_out=''):
    width = int(width) & ~1
    height = int(height) & ~1
    fps = max(10, min(60, int(fps)))
    bitrate = max(500, min(10000, int(bitrate_kbps)))
    maxrate = int(bitrate * 1.25)
    bufsize = max(400, int(bitrate * 0.5))

    base = [
        ffmpeg_exe,
        '-hide_banner', '-loglevel', 'error',
        '-fflags', 'nobuffer', '-flags', 'low_delay',
        '-f', 'rawvideo',
        '-pix_fmt', 'yuv420p',
        '-s', f'{width}x{height}',
        '-r', str(fps),
        '-i', 'pipe:0',
    ]
    out_args = ['-rtsp_transport', 'tcp', '-f', 'rtsp', rtsp_out] if rtsp_out else ['-f', 'h264', 'pipe:1']
    gop = max(10, fps // 2)
    if use_qsv:
        return base + [
            '-pix_fmt', 'nv12',
            '-c:v', 'h264_qsv',
            '-preset', 'veryfast',
            '-low_power', '1',
            '-profile:v', 'baseline',
            '-bf', '0',
            '-g', str(gop),
            '-keyint_min', str(gop),
            '-b:v', f'{bitrate}k',
            '-maxrate', f'{maxrate}k',
            '-bufsize', f'{bufsize}k',
            *out_args,
        ]
    return base + [
        '-c:v', 'libx264',
        '-preset', 'ultrafast',
        '-tune', 'zerolatency',
        '-threads', '4',
        '-profile:v', 'baseline',
        '-level', '4.2',
        '-pix_fmt', 'yuv420p',
        '-bf', '0',
        '-g', str(gop),
        '-keyint_min', str(gop),
        '-b:v', f'{bitrate}k',
        '-maxrate', f'{maxrate}k',
        '-bufsize', f'{bufsize}k',
        '-x264-params', 'repeat-headers=1:annexb=1:sliced-threads=1',
        *out_args,
    ]


def _make_placeholder(width, height, label):
    im = np.full((height, width, 3), (27, 13, 17), dtype=np.uint8)
    cv2.putText(
        im, label, (max(20, width // 10), height // 2),
        cv2.FONT_HERSHEY_SIMPLEX, 1.0, (210, 190, 240), 2, cv2.LINE_AA,
    )
    return cv2.cvtColor(im, cv2.COLOR_BGR2YUV_I420)


def run_producer(target, width, height, fps, bitrate_kbps, encoder='auto', rtsp_out='', root=None):
    fc.ensure_dpi_v2()
    fc.ensure_1ms_timer()

    ffmpeg_exe = find_modern_ffmpeg()
    if not ffmpeg_exe:
        sys.stderr.write('ffmpeg not found\n')
        return 2

    if encoder == 'qsv':
        use_qsv = True
    elif encoder == 'x264':
        use_qsv = False
    else:
        use_qsv = probe_qsv(ffmpeg_exe)

    width = int(width) & ~1
    height = int(height) & ~1
    fps = max(10, min(60, int(fps)))
    interval = 1.0 / fps

    cmd = _build_ffmpeg_cmd(ffmpeg_exe, width, height, fps, bitrate_kbps, use_qsv, rtsp_out=rtsp_out)
    stdout_target = subprocess.DEVNULL if rtsp_out else sys.stdout.buffer.fileno()
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=stdout_target,
        stderr=subprocess.DEVNULL,
        bufsize=0,
        creationflags=CREATE_NO_WINDOW,
    )
    stdin_fd = proc.stdin.fileno()

    is_monitor = target.startswith('monitor:')
    mon_idx = int(target.split(':', 1)[1]) if is_monitor else 0
    emu_serial = target.split(':', 1)[1] if target.startswith('emu:') else ''
    import json
    cfg_p = Path(root or HERE.parent / 'astra') / 'config.json'
    cfg = json.loads(cfg_p.read_text(encoding='utf-8')) if cfg_p.is_file() else {}
    instance = next((i for i in cfg.get('instances', []) if i.get('serial') == emu_serial), {})
    emu_serial = instance.get('device_serial') or emu_serial
    emu_idx = 0
    if emu_serial:
        try:
            emu_idx = max(0, (int(emu_serial.split('-')[-1]) - 5554) // 2)
        except Exception:
            emu_idx = 0
    emu_titles = ['LDPlayer', 'LDPlayer-0'] if emu_idx == 0 else [f'LDPlayer-{emu_idx}']
    # Also honor explicit window titles from astra/config.json if present
    try:
        import json
        cfg_p = Path(root or HERE.parent / 'astra') / 'config.json'
        if cfg_p.is_file():
            cfg = json.loads(cfg_p.read_text(encoding='utf-8'))
            for inst in cfg.get('instances', []):
                if inst.get('serial') == emu_serial and inst.get('window'):
                    if inst['window'] not in emu_titles:
                        emu_titles.insert(0, inst['window'])
    except Exception:
        pass

    reuse_buf = None
    hwnd = None
    last_hwnd_check = 0.0
    last_adb_grab = 0.0
    adb_exe = r'C:\adb\adb.exe'
    try:
        import json as _json
        cfg_p = Path(root or HERE.parent / 'astra') / 'config.json'
        if cfg_p.is_file():
            adb_exe = _json.loads(cfg_p.read_text(encoding='utf-8')).get('adb') or adb_exe
    except Exception:
        pass
    if not os.path.isfile(adb_exe):
        adb_exe = shutil.which('adb') or 'adb'
    last_i420 = _make_placeholder(width, height, f'Connecting to {target}...')

    def grab_adb_bgr():
        if not emu_serial:
            return None
        try:
            data = subprocess.check_output(
                [adb_exe, '-s', emu_serial, 'exec-out', 'screencap', '-p'],
                timeout=3.5,
                creationflags=CREATE_NO_WINDOW,
            )
            if not data or not data.startswith(b'\x89PNG'):
                return None
            arr = np.frombuffer(data, dtype=np.uint8)
            return cv2.imdecode(arr, cv2.IMREAD_COLOR)
        except Exception:
            return None

    def grab_frame():
        nonlocal hwnd, last_hwnd_check, last_adb_grab, reuse_buf
        if is_monitor:
            raw = fc.capture_monitor_dxgi_bgra(mon_idx)
            if raw is None:
                try:
                    raw, _ = fc.capture_monitor_bgra_into(mon_idx, reuse=reuse_buf)
                    reuse_buf = raw
                except Exception:
                    return None
            return raw
        now = time.monotonic()
        if not hwnd or (now - last_hwnd_check) >= 2.0:
            for title in emu_titles:
                try:
                    hwnd = fc.find_ldplayer_hwnd(title)
                except Exception:
                    hwnd = None
                if hwnd:
                    break
            last_hwnd_check = now
        if hwnd:
            try:
                raw = fc.capture_hwnd_fast_bgra(hwnd, reuse=reuse_buf)
                if raw is not None:
                    if raw.flags['C_CONTIGUOUS']:
                        reuse_buf = raw
                    return raw
                hwnd = None
            except Exception:
                hwnd = None
        # Seamless ADB fallback when LDPlayer window is minimized or title changed
        if (now - last_adb_grab) >= 0.35:
            last_adb_grab = now
            return grab_adb_bgr()
        return None

    def write_all(buf_mv):
        total = len(buf_mv)
        sent = 0
        while sent < total:
            n = os.write(stdin_fd, buf_mv[sent:])
            if n <= 0:
                return False
            sent += n
        return True

    # Decoupled capture thread: grab + resize + BGRA->I420 runs asynchronously from the
    # 60 FPS encoder pacing loop so even covered PrintWindow windows never stall ffmpeg!
    import threading
    stop_ev = threading.Event()
    frame_lock = threading.Lock()
    shared = {'i420': last_i420, 'captured': 0.0}
    stale_frame = _make_placeholder(width, height, 'Capture unavailable - check host Diagnostics')

    def capture_loop():
        while not stop_ev.is_set() and proc.poll() is None:
            t_start = time.monotonic()
            raw = grab_frame()
            if raw is not None:
                rh, rw = raw.shape[:2]
                if rw != width or rh != height:
                    raw = cv2.resize(raw, (width, height), interpolation=cv2.INTER_LINEAR)
                code = cv2.COLOR_BGRA2YUV_I420 if raw.shape[2] == 4 else cv2.COLOR_BGR2YUV_I420
                i420 = cv2.cvtColor(raw, code)
                with frame_lock:
                    shared['i420'] = i420
                    shared['captured'] = time.monotonic()
            elapsed = time.monotonic() - t_start
            rem = interval - elapsed
            if rem > 0.002:
                time.sleep(rem - 0.001)

    cap_thread = threading.Thread(target=capture_loop, daemon=True)
    cap_thread.start()

    next_tick = time.monotonic()
    try:
        while proc.poll() is None:
            with frame_lock:
                cur = shared['i420'] if time.monotonic() - shared['captured'] < 2.0 else stale_frame
            mv = memoryview(cur).cast('B')
            if not write_all(mv):
                break
            next_tick += interval
            now = time.monotonic()
            rem = next_tick - now
            if rem > 0.002:
                time.sleep(rem - 0.001)
            elif rem < -interval * 3:
                next_tick = now
    except (BrokenPipeError, OSError, KeyboardInterrupt):
        pass
    finally:
        stop_ev.set()
        try:
            proc.stdin.close()
        except Exception:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=1.5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    return 0


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--target', required=True)
    p.add_argument('--root')
    p.add_argument('--width', type=int, default=1280)
    p.add_argument('--height', type=int, default=720)
    p.add_argument('--fps', type=int, default=60)
    p.add_argument('--bitrate', type=int, default=4500)
    p.add_argument('--encoder', choices=('auto', 'qsv', 'x264'), default='auto')
    p.add_argument('--rtsp', default='')
    args = p.parse_args()
    raise SystemExit(run_producer(args.target, args.width, args.height, args.fps, args.bitrate, args.encoder, args.rtsp, args.root))


if __name__ == '__main__':
    main()
