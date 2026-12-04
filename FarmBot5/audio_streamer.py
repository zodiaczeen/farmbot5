"""Ultra-low-latency Windows WASAPI Loopback -> AAC-LC (ADTS) audio streamer for FarmBot 6.

Captures all PC system/game/YouTube audio with zero virtual audio cables required,
encodes via bundled ffmpeg to 48 kHz Stereo AAC-LC (~128 kbps = 16 KB/s), and emits
individual ADTS frames over WebSocket (/ws/audio) for Android low-latency AudioTrack.
"""
import os
import queue
import shutil
import subprocess
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def _find_ffmpeg():
    bundled = HERE / 'bin' / 'ffmpeg.exe'
    if bundled.is_file():
        return str(bundled)
    return shutil.which('ffmpeg') or ''


def set_pc_speaker_mute(muted):
    """Best-effort Windows default speaker mute/unmute via Win32 APPCOMMAND (zero extra deps)."""
    if os.name != 'nt':
        return False
    try:
        import ctypes
        u32 = ctypes.windll.user32
        # Track our mute toggle safely using a process-level state flag
        want = bool(muted)
        cur = getattr(set_pc_speaker_mute, '_muted', False)
        if want != cur:
            # VK_VOLUME_MUTE = 0xAD
            u32.keybd_event(0xAD, 0, 0, 0)
            u32.keybd_event(0xAD, 0, 2, 0)
            set_pc_speaker_mute._muted = want
        return True
    except Exception:
        return False


def audio_available():
    if os.name != 'nt':
        return False
    try:
        import pyaudiowpatch  # noqa: F401
        return bool(_find_ffmpeg())
    except Exception:
        return False


class WasapiAudioStreamer:
    """Streams live Windows default-output loopback audio as ADTS AAC frames."""

    def __init__(self, bitrate_kbps=128):
        self.ffmpeg = _find_ffmpeg()
        if not self.ffmpeg:
            raise RuntimeError('ffmpeg unavailable for audio streaming')
        try:
            import pyaudiowpatch as pa
        except ImportError as exc:
            raise RuntimeError('PyAudioWPatch not installed on PC (pip install PyAudioWPatch)') from exc
        self._pa_mod = pa
        self.bitrate = max(64, min(192, int(bitrate_kbps)))
        self.closed = False
        self._close_lock = threading.Lock()
        self._pcm_q = queue.Queue(maxsize=16)
        self._pa = pa.PyAudio()
        try:
            wasapi = self._pa.get_host_api_info_by_type(pa.paWASAPI)
            default_out = self._pa.get_device_info_by_index(wasapi['defaultOutputDevice'])
            dev = default_out
            if not dev.get('isLoopbackDevice'):
                for lb in self._pa.get_loopback_device_info_generator():
                    if default_out['name'] in lb['name']:
                        dev = lb
                        break
            self.device_name = dev['name']
            self.channels = max(1, min(2, int(dev.get('maxInputChannels', 2) or 2)))
            self.rate = int(dev.get('defaultSampleRate', 48000) or 48000)
        except Exception as exc:
            self._pa.terminate()
            raise RuntimeError(f'No Windows WASAPI loopback audio device found: {exc}') from exc

        cmd = [
            self.ffmpeg,
            '-hide_banner', '-loglevel', 'error',
            '-fflags', 'nobuffer', '-flags', 'low_delay',
            '-f', 's16le',
            '-ar', str(self.rate),
            '-ac', str(self.channels),
            '-i', 'pipe:0',
            '-c:a', 'aac',
            '-ar', '48000',
            '-ac', '2',
            '-b:a', f'{self.bitrate}k',
            '-flush_packets', '1',
            '-f', 'adts',
            'pipe:1',
        ]
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            creationflags=CREATE_NO_WINDOW,
        )
        self._stdin_fd = self.proc.stdin.fileno()
        self._frames_per_buf = max(256, int(self.rate * 0.02))  # 20 ms chunks

        def _cb(in_data, frame_count, time_info, status_flags):
            if self.closed:
                return (None, pa.paComplete)
            if in_data:
                try:
                    self._pcm_q.put_nowait(in_data)
                except queue.Full:
                    try:
                        self._pcm_q.get_nowait()
                        self._pcm_q.put_nowait(in_data)
                    except queue.Empty:
                        pass
            return (None, pa.paContinue)

        self._stream = self._pa.open(
            format=pa.paInt16,
            channels=self.channels,
            rate=self.rate,
            input=True,
            input_device_index=dev['index'],
            frames_per_buffer=self._frames_per_buf,
            stream_callback=_cb,
        )
        self._stream.start_stream()
        self._pump_thread = threading.Thread(target=self._pump_loop, daemon=True)
        self._pump_thread.start()

    def _pump_loop(self):
        silence = b'\x00' * (self._frames_per_buf * self.channels * 2)
        while not self.closed and self.proc.poll() is None:
            try:
                data = self._pcm_q.get(timeout=0.025)
            except queue.Empty:
                # WASAPI loopback emits no callbacks during complete silence; feed silent PCM to keep ADTS clock alive
                data = silence
            if self.closed:
                break
            try:
                os.write(self._stdin_fd, data)
            except OSError:
                break

    def iter_adts_frames(self):
        """Yield individual complete ADTS AAC frames (starts with 0xFFF syncword)."""
        buf = bytearray()
        fd = self.proc.stdout.fileno()
        while not self.closed:
            try:
                chunk = os.read(fd, 8192)
            except OSError:
                break
            if not chunk:
                break
            buf.extend(chunk)
            while len(buf) >= 7:
                # Find ADTS syncword 0xFFFx
                if not (buf[0] == 0xFF and (buf[1] & 0xF0) == 0xF0):
                    idx = buf.find(b'\xff', 1)
                    if idx < 0:
                        buf.clear()
                        break
                    del buf[:idx]
                    continue
                frame_len = ((buf[3] & 0x03) << 11) | (buf[4] << 3) | ((buf[5] & 0xE0) >> 5)
                if frame_len < 7 or frame_len > 8192:
                    del buf[:2]
                    continue
                if len(buf) < frame_len:
                    break
                frame = bytes(buf[:frame_len])
                del buf[:frame_len]
                yield frame

    def close(self):
        with self._close_lock:
            if self.closed:
                return
            self.closed = True
        try:
            self._pump_thread.join(timeout=0.4)
        except Exception:
            pass
        try:
            if self._stream.is_active():
                self._stream.stop_stream()
            self._stream.close()
        except Exception:
            pass
        try:
            self._pa.terminate()
        except Exception:
            pass
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.terminate()
            self.proc.wait(timeout=1.0)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass
        try:
            if self.proc.stdout:
                self.proc.stdout.close()
        except Exception:
            pass
