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


_SAVED_PC_VOL = None
_SAVED_PC_MUTE = None
_SAVED_ENDPOINT_ID = None
_PC_SILENCED_BY_US = False
_PC_MUTED_BY_US = False
_AUDIO_ROUTE_LOCK = threading.Lock()


def _get_endpoint_volume():
    """Return Windows Core Audio IAudioEndpointVolume COM interface for the default speakers."""
    import ctypes
    from ctypes import POINTER, c_float, c_int, c_uint, c_void_p
    import comtypes
    from comtypes import CLSCTX_ALL, COMMETHOD, GUID, IUnknown

    class IAudioEndpointVolume(IUnknown):
        _iid_ = GUID('{5CDF2C82-841E-4546-9722-0CF74078229A}')
        _methods_ = [
            COMMETHOD([], ctypes.HRESULT, 'RegisterControlChangeNotify', (['in'], c_void_p, 'pNotify')),
            COMMETHOD([], ctypes.HRESULT, 'UnregisterControlChangeNotify', (['in'], c_void_p, 'pNotify')),
            COMMETHOD([], ctypes.HRESULT, 'GetChannelCount', (['out'], POINTER(c_uint), 'pnChannelCount')),
            COMMETHOD([], ctypes.HRESULT, 'SetMasterVolumeLevel', (['in'], c_float, 'fLevelDB'), (['in'], c_void_p, 'pguidEventContext')),
            COMMETHOD([], ctypes.HRESULT, 'SetMasterVolumeLevelScalar', (['in'], c_float, 'fLevel'), (['in'], c_void_p, 'pguidEventContext')),
            COMMETHOD([], ctypes.HRESULT, 'GetMasterVolumeLevel', (['out'], POINTER(c_float), 'pfLevelDB')),
            COMMETHOD([], ctypes.HRESULT, 'GetMasterVolumeLevelScalar', (['out'], POINTER(c_float), 'pfLevel')),
            COMMETHOD([], ctypes.HRESULT, 'SetChannelVolumeLevel', (['in'], c_uint, 'nChannel'), (['in'], c_float, 'fLevelDB'), (['in'], c_void_p, 'pguidEventContext')),
            COMMETHOD([], ctypes.HRESULT, 'SetChannelVolumeLevelScalar', (['in'], c_uint, 'nChannel'), (['in'], c_float, 'fLevel'), (['in'], c_void_p, 'pguidEventContext')),
            COMMETHOD([], ctypes.HRESULT, 'GetChannelVolumeLevel', (['in'], c_uint, 'nChannel'), (['out'], POINTER(c_float), 'pfLevelDB')),
            COMMETHOD([], ctypes.HRESULT, 'GetChannelVolumeLevelScalar', (['in'], c_uint, 'nChannel'), (['out'], POINTER(c_float), 'pfLevel')),
            COMMETHOD([], ctypes.HRESULT, 'SetMute', (['in'], c_int, 'bMute'), (['in'], c_void_p, 'pguidEventContext')),
            COMMETHOD([], ctypes.HRESULT, 'GetMute', (['out'], POINTER(c_int), 'pbMute')),
        ]

    class IMMDevice(IUnknown):
        _iid_ = GUID('{D666063F-1587-4E43-81F1-B948E807363F}')
        _methods_ = [
            COMMETHOD([], ctypes.HRESULT, 'Activate',
                      (['in'], POINTER(GUID), 'iid'),
                      (['in'], c_uint, 'dwClsCtx'),
                      (['in'], c_void_p, 'pActivationParams'),
                      (['out'], POINTER(c_void_p), 'ppInterface')),
            COMMETHOD([], ctypes.HRESULT, 'OpenPropertyStore',
                      (['in'], c_uint, 'stgmAccess'), (['out'], POINTER(c_void_p), 'ppProperties')),
            COMMETHOD([], ctypes.HRESULT, 'GetId',
                      (['out'], POINTER(ctypes.c_wchar_p), 'ppstrId')),
        ]

    class IMMDeviceEnumerator(IUnknown):
        _iid_ = GUID('{A95664D2-9614-4F35-A746-DE8DB63617E6}')
        _methods_ = [
            COMMETHOD([], ctypes.HRESULT, 'EnumAudioEndpoints',
                      (['in'], c_int, 'dataFlow'), (['in'], c_uint, 'dwStateMask'), (['out'], POINTER(c_void_p), 'ppDevices')),
            COMMETHOD([], ctypes.HRESULT, 'GetDefaultAudioEndpoint',
                      (['in'], c_int, 'dataFlow'), (['in'], c_int, 'role'), (['out'], POINTER(POINTER(IMMDevice)), 'ppEndpoint')),
        ]

    clsid_enum = GUID('{BCDE0395-E52F-467C-8E3D-C4579291692E}')
    enum = comtypes.CoCreateInstance(clsid_enum, interface=IMMDeviceEnumerator, clsctx=CLSCTX_ALL)
    dev = enum.GetDefaultAudioEndpoint(0, 1)  # eRender=0, eMultimedia=1
    iid = IAudioEndpointVolume._iid_
    ptr = dev.Activate(ctypes.byref(iid), CLSCTX_ALL, None)
    return ctypes.cast(ptr, POINTER(IAudioEndpointVolume))


def _get_default_endpoint_id():
    try:
        import ctypes
        from ctypes import POINTER, c_int, c_uint, c_void_p, c_wchar_p
        import comtypes
        from comtypes import CLSCTX_ALL, COMMETHOD, GUID, IUnknown

        class _IMMDev(IUnknown):
            _iid_ = GUID('{D666063F-1587-4E43-81F1-B948E807363F}')
            _methods_ = [
                COMMETHOD([], ctypes.HRESULT, 'Activate', (['in'], POINTER(GUID), 'iid'), (['in'], c_uint, 'dwClsCtx'), (['in'], c_void_p, 'pActivationParams'), (['out'], POINTER(c_void_p), 'ppInterface')),
                COMMETHOD([], ctypes.HRESULT, 'OpenPropertyStore', (['in'], c_uint, 'stgmAccess'), (['out'], POINTER(c_void_p), 'ppProperties')),
                COMMETHOD([], ctypes.HRESULT, 'GetId', (['out'], POINTER(c_wchar_p), 'ppstrId')),
            ]

        class _IMMEnum(IUnknown):
            _iid_ = GUID('{A95664D2-9614-4F35-A746-DE8DB63617E6}')
            _methods_ = [
                COMMETHOD([], ctypes.HRESULT, 'EnumAudioEndpoints', (['in'], c_int, 'dataFlow'), (['in'], c_uint, 'dwStateMask'), (['out'], POINTER(c_void_p), 'ppDevices')),
                COMMETHOD([], ctypes.HRESULT, 'GetDefaultAudioEndpoint', (['in'], c_int, 'dataFlow'), (['in'], c_int, 'role'), (['out'], POINTER(POINTER(_IMMDev)), 'ppEndpoint')),
            ]

        comtypes.CoInitialize()
        enum = dev = None
        try:
            enum = comtypes.CoCreateInstance(GUID('{BCDE0395-E52F-467C-8E3D-C4579291692E}'), interface=_IMMEnum, clsctx=CLSCTX_ALL)
            dev = enum.GetDefaultAudioEndpoint(0, 1)
            return str(dev.GetId() or '')
        finally:
            dev = None
            enum = None
            comtypes.CoUninitialize()
    except Exception:
        return ''


def process_loopback_supported():
    """Return True on Windows 10 20348+ / Windows 11 where WASAPI Process-Tree Loopback is available."""
    if os.name != 'nt':
        return False
    try:
        import sys
        ver = sys.getwindowsversion()
        return int(getattr(ver, 'build', 0)) >= 20348
    except Exception:
        return False


class ProcessLoopbackAudioStreamer:
    """A2: Windows 10/11 WASAPI Process-Tree Audio Loopback -> AAC-LC (ADTS) streamer.

    Captures ONLY the target game's process tree (excluding unrelated desktop apps/browser/calls).
    Never silently substitutes full-system loopback if process activation fails.
    """

    def __init__(self, target_pid, bitrate_kbps=128):
        self.target_pid = int(target_pid or 0)
        if self.target_pid <= 0:
            raise RuntimeError('Process-tree audio isolation requires a valid target game PID')
        if not process_loopback_supported():
            raise RuntimeError('Windows build does not support WASAPI process-tree loopback (requires build >= 20348)')
        self.ffmpeg = _find_ffmpeg()
        if not self.ffmpeg:
            raise RuntimeError('ffmpeg unavailable for process-tree audio streaming')
        self.bitrate = max(64, min(192, int(bitrate_kbps)))
        self.rate = 48000
        self.channels = 2
        self.device_name = f'ProcessLoopback(pid={self.target_pid})'
        self.isolated = True
        self.closed = False
        self._close_lock = threading.Lock()
        self._pcm_q = queue.Queue(maxsize=24)
        self._ready_ev = threading.Event()
        self._init_err = None
        self._device_changed = False

        cmd = [
            self.ffmpeg,
            '-hide_banner', '-loglevel', 'error',
            '-probesize', '32', '-analyzeduration', '0',
            '-fflags', '+nobuffer+flush_packets', '-flags', 'low_delay',
            '-f', 's16le', '-ar', str(self.rate), '-ac', str(self.channels),
            '-i', 'pipe:0',
            '-c:a', 'aac', '-ar', '48000', '-ac', '2', '-b:a', f'{self.bitrate}k',
            '-avioflags', 'direct', '-flush_packets', '1', '-f', 'adts', 'pipe:1',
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
        self._cap_thread = threading.Thread(target=self._wasapi_process_loop, daemon=True)
        self._cap_thread.start()
        if not self._ready_ev.wait(timeout=3.0):
            self.close()
            raise RuntimeError(f'Process-tree audio loopback timed out for PID {self.target_pid}')
        if self._init_err is not None:
            self.close()
            raise RuntimeError(f'Process-tree audio loopback failed for PID {self.target_pid}: {self._init_err}')
        self._pump_thread = threading.Thread(target=self._pump_loop, daemon=True)
        self._pump_thread.start()

    def _wasapi_process_loop(self):
        import ctypes
        import time as _t
        from ctypes import POINTER, Structure, byref, c_int, c_long, c_ubyte, c_uint, c_uint16, c_uint32, c_uint64, c_ushort, c_void_p, c_wchar_p
        import comtypes
        from comtypes import COMMETHOD, GUID, IUnknown

        class WAVEFORMATEX(Structure):
            _fields_ = [
                ('wFormatTag', c_ushort), ('nChannels', c_ushort),
                ('nSamplesPerSec', c_uint32), ('nAvgBytesPerSec', c_uint32),
                ('nBlockAlign', c_ushort), ('wBitsPerSample', c_ushort), ('cbSize', c_ushort),
            ]

        class AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS(Structure):
            _fields_ = [('TargetProcessId', c_uint32), ('ProcessLoopbackMode', c_uint32)]

        class AUDIOCLIENT_ACTIVATION_PARAMS(Structure):
            _fields_ = [('ActivationType', c_uint32), ('ProcessLoopbackParams', AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS)]

        class BLOB(Structure):
            _fields_ = [('cbSize', c_uint32), ('pBlobData', c_void_p)]

        class PROPVARIANT_BLOB(Structure):
            _fields_ = [
                ('vt', c_ushort), ('wReserved1', c_ushort), ('wReserved2', c_ushort), ('wReserved3', c_ushort),
                ('blob', BLOB),
            ]

        IID_IAudioClient = GUID('{1CB9AD4C-DBFA-4c32-B178-C2F568A703B2}')
        IID_IAudioCaptureClient = GUID('{C8ADBD64-E71E-48a0-A4DE-185C395CD317}')
        IID_IActivateCompletion = GUID('{41D949AB-9862-444A-80F6-C261334DA5EB}')
        IID_IAgileObject = GUID('{94EA2B94-E9CC-49E0-C0FF-EE64CA8F5B90}')

        class IActivateAudioInterfaceAsyncOperation(IUnknown):
            _iid_ = GUID('{72A22D78-CDE4-431D-B8CC-843A71199B6D}')
            _methods_ = [
                COMMETHOD([], ctypes.HRESULT, 'GetActivateResult',
                          (['out'], POINTER(ctypes.HRESULT), 'activateResult'),
                          (['out'], POINTER(POINTER(IUnknown)), 'activatedInterface')),
            ]

        class IAudioClient(IUnknown):
            _iid_ = IID_IAudioClient
            _methods_ = [
                COMMETHOD([], ctypes.HRESULT, 'Initialize',
                          (['in'], c_uint32, 'ShareMode'), (['in'], c_uint32, 'StreamFlags'),
                          (['in'], c_uint64, 'hnsBufferDuration'), (['in'], c_uint64, 'hnsPeriodicity'),
                          (['in'], POINTER(WAVEFORMATEX), 'pFormat'), (['in'], c_void_p, 'AudioSessionGuid')),
                COMMETHOD([], ctypes.HRESULT, 'GetBufferSize', (['out'], POINTER(c_uint32), 'pNumBufferFrames')),
                COMMETHOD([], ctypes.HRESULT, 'GetStreamLatency', (['out'], POINTER(c_uint64), 'phnsLatency')),
                COMMETHOD([], ctypes.HRESULT, 'GetCurrentPadding', (['out'], POINTER(c_uint32), 'pNumPaddingFrames')),
                COMMETHOD([], ctypes.HRESULT, 'IsFormatSupported', (['in'], c_uint32, 'ShareMode'), (['in'], POINTER(WAVEFORMATEX), 'pFormat'), (['out'], POINTER(c_void_p), 'ppClosestMatch')),
                COMMETHOD([], ctypes.HRESULT, 'GetMixFormat', (['out'], POINTER(c_void_p), 'ppDeviceFormat')),
                COMMETHOD([], ctypes.HRESULT, 'GetDevicePeriod', (['out'], POINTER(c_uint64), 'phnsDefault'), (['out'], POINTER(c_uint64), 'phnsMin')),
                COMMETHOD([], ctypes.HRESULT, 'Start'),
                COMMETHOD([], ctypes.HRESULT, 'Stop'),
                COMMETHOD([], ctypes.HRESULT, 'Reset'),
                COMMETHOD([], ctypes.HRESULT, 'SetEventHandle', (['in'], c_void_p, 'eventHandle')),
                COMMETHOD([], ctypes.HRESULT, 'GetService', (['in'], POINTER(GUID), 'riid'), (['out'], POINTER(c_void_p), 'ppv')),
            ]

        class IAudioCaptureClient(IUnknown):
            _iid_ = IID_IAudioCaptureClient
            _methods_ = [
                COMMETHOD([], ctypes.HRESULT, 'GetBuffer',
                          (['out'], POINTER(c_void_p), 'ppData'), (['out'], POINTER(c_uint32), 'pNumFramesToRead'),
                          (['out'], POINTER(c_uint32), 'pdwFlags'), (['out'], POINTER(c_uint64), 'pu64DevicePosition'),
                          (['out'], POINTER(c_uint64), 'pu64QPCPosition')),
                COMMETHOD([], ctypes.HRESULT, 'ReleaseBuffer', (['in'], c_uint32, 'NumFramesRead')),
                COMMETHOD([], ctypes.HRESULT, 'GetNextPacketSize', (['out'], POINTER(c_uint32), 'pNumFramesInNextPacket')),
            ]

        class IActivateAudioInterfaceCompletionHandler(IUnknown):
            _iid_ = IID_IActivateCompletion
            _methods_ = [
                COMMETHOD([], ctypes.HRESULT, 'ActivateCompleted', (['in'], POINTER(IActivateAudioInterfaceAsyncOperation), 'activateOperation')),
            ]

        done_ev = threading.Event()
        res_holder = {'hr': -1, 'unk': None}

        class IAgileObject(IUnknown):
            _iid_ = IID_IAgileObject
            _methods_ = []

        class _Handler(comtypes.COMObject):
            _com_interfaces_ = [IActivateAudioInterfaceCompletionHandler, IAgileObject]

            def ActivateCompleted(self, this, op):
                try:
                    hr, unk = op.GetActivateResult()
                    res_holder['hr'] = int(hr)
                    res_holder['unk'] = unk
                except Exception as exc:
                    res_holder['err'] = exc
                finally:
                    done_ev.set()
                return 0

        com_inited = False
        audio_client = None
        try:
            ctypes.windll.ole32.CoInitializeEx(None, 0)  # COINIT_MULTITHREADED
            com_inited = True
            params = AUDIOCLIENT_ACTIVATION_PARAMS()
            params.ActivationType = 1  # AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK
            params.ProcessLoopbackParams.TargetProcessId = self.target_pid
            params.ProcessLoopbackParams.ProcessLoopbackMode = 0  # INCLUDE_TARGET_PROCESS_TREE

            pv = PROPVARIANT_BLOB()
            pv.vt = 65  # VT_BLOB
            pv.blob.cbSize = ctypes.sizeof(params)
            pv.blob.pBlobData = ctypes.addressof(params)

            handler = _Handler()
            handler_ptr = handler.QueryInterface(IActivateAudioInterfaceCompletionHandler)
            mmdev = ctypes.windll.mmdevapi
            mmdev.ActivateAudioInterfaceAsync.argtypes = [
                c_wchar_p, POINTER(GUID), POINTER(PROPVARIANT_BLOB),
                POINTER(IActivateAudioInterfaceCompletionHandler), POINTER(POINTER(IActivateAudioInterfaceAsyncOperation)),
            ]
            mmdev.ActivateAudioInterfaceAsync.restype = ctypes.HRESULT
            async_op = POINTER(IActivateAudioInterfaceAsyncOperation)()
            hr_call = mmdev.ActivateAudioInterfaceAsync(
                'VAD\\Process_Loopback', byref(IID_IAudioClient), byref(pv), handler_ptr, byref(async_op),
            )
            if hr_call < 0:
                raise OSError(f'ActivateAudioInterfaceAsync HRESULT=0x{hr_call & 0xFFFFFFFF:08X}')
            if not done_ev.wait(timeout=2.5):
                raise TimeoutError('ActivateAudioInterfaceAsync timed out')
            if res_holder.get('err') is not None:
                raise res_holder['err']
            if res_holder['hr'] < 0 or res_holder['unk'] is None:
                raise OSError(f'Process loopback activation failed HRESULT=0x{res_holder["hr"] & 0xFFFFFFFF:08X}')

            audio_client = res_holder['unk'].QueryInterface(IAudioClient)
            wfx = WAVEFORMATEX()
            wfx.wFormatTag = 1  # WAVE_FORMAT_PCM
            wfx.nChannels = 2
            wfx.nSamplesPerSec = 48000
            wfx.wBitsPerSample = 16
            wfx.nBlockAlign = 4
            wfx.nAvgBytesPerSec = 48000 * 4
            wfx.cbSize = 0
            # AUDCLNT_STREAMFLAGS_LOOPBACK (0x00020000) | AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM (0x80000000) | AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY (0x08000000)
            flags = 0x00020000 | 0x80000000 | 0x08000000
            audio_client.Initialize(0, flags, 200000, 0, byref(wfx), None)  # 20ms buffer
            cap_ptr = audio_client.GetService(byref(IID_IAudioCaptureClient))
            cap = ctypes.cast(cap_ptr, POINTER(IAudioCaptureClient))
            audio_client.Start()
            self._ready_ev.set()

            while not self.closed:
                pkt_frames = int(cap.GetNextPacketSize())
                if pkt_frames <= 0:
                    _t.sleep(0.008)
                    continue
                while pkt_frames > 0 and not self.closed:
                    data_ptr, num_frames, buf_flags, _, _ = cap.GetBuffer()
                    n_bytes = int(num_frames) * 4
                    if n_bytes > 0:
                        if (buf_flags & 0x2) or not data_ptr:  # AUDCLNT_BUFFERFLAGS_SILENT or null discontinuity ptr
                            chunk = b'\x00' * n_bytes
                        else:
                            chunk = ctypes.string_at(data_ptr, n_bytes)
                        try:
                            self._pcm_q.put_nowait(chunk)
                        except queue.Full:
                            try:
                                self._pcm_q.get_nowait()
                                self._pcm_q.put_nowait(chunk)
                            except queue.Empty:
                                pass
                    cap.ReleaseBuffer(num_frames)
                    pkt_frames = int(cap.GetNextPacketSize())
        except Exception as exc:
            self._init_err = exc
            self._ready_ev.set()
        finally:
            if audio_client is not None:
                try:
                    audio_client.Stop()
                except Exception:
                    pass
            # Explicitly drop COM wrappers BEFORE CoUninitialize to prevent 0xC0000005 teardown faults
            cap = None
            audio_client = None
            res_holder['unk'] = None
            if com_inited:
                try:
                    ctypes.windll.ole32.CoUninitialize()
                except Exception:
                    pass

    def _pump_loop(self):
        silence = b'\x00' * (960 * 4)  # 20ms of 48kHz stereo s16le
        while not self.closed and self.proc.poll() is None:
            try:
                # 45ms wait absorbs normal WASAPI callback jitter without splicing synthetic silence into live audio
                data = self._pcm_q.get(timeout=0.045)
            except queue.Empty:
                data = silence
            if self.closed:
                break
            try:
                os.write(self._stdin_fd, data)
            except OSError:
                break

    def iter_adts_frames(self):
        return WasapiAudioStreamer.iter_adts_frames(self)

    def close(self):
        with self._close_lock:
            if self.closed:
                return
            self.closed = True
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


def set_pc_audio_route(mode):
    """Route laptop speakers cleanly without breaking WASAPI loopback or unmuting originally muted speakers (A1).

    - 'phone': sets laptop speaker scalar volume to 0.0 (unmuted!) so laptop is silent while WASAPI
               loopback STILL sends 100% full-amplitude digital audio to the phone!
    - 'mute': hardware-mutes laptop speakers via SetMute(1) (phone closes /ws/audio so BOTH are silent).
    - 'both' / 'pc': restores saved mute & volume state if FarmBot changed them.
    """
    global _SAVED_PC_VOL, _SAVED_PC_MUTE, _SAVED_ENDPOINT_ID, _PC_SILENCED_BY_US, _PC_MUTED_BY_US
    if os.name != 'nt':
        return False
    mode = str(mode or 'both').lower()
    with _AUDIO_ROUTE_LOCK:
        try:
            cur_ep_id = _get_default_endpoint_id()
            import comtypes
            comtypes.CoInitialize()
        except Exception:
            return False
        ep = None
        try:
            ep = _get_endpoint_volume()
            cur_vol = float(ep.GetMasterVolumeLevelScalar())
            try:
                cur_mute = int(bool(ep.GetMute()))
            except Exception:
                cur_mute = 0
            if mode == 'phone':
                if not _PC_SILENCED_BY_US and not _PC_MUTED_BY_US:
                    _SAVED_PC_VOL = cur_vol
                    _SAVED_PC_MUTE = cur_mute
                    _SAVED_ENDPOINT_ID = cur_ep_id
                # Keep unmuted on 'phone' so WASAPI loopback keeps sending full signal even with laptop silent!
                ep.SetMasterVolumeLevelScalar(0.0, None)
                if cur_mute != 0:
                    ep.SetMute(0, None)
                _PC_SILENCED_BY_US = True
                _PC_MUTED_BY_US = False
            elif mode == 'mute':
                if not _PC_SILENCED_BY_US and not _PC_MUTED_BY_US:
                    _SAVED_PC_VOL = cur_vol
                    _SAVED_PC_MUTE = cur_mute
                    _SAVED_ENDPOINT_ID = cur_ep_id
                ep.SetMute(1, None)
                _PC_MUTED_BY_US = True
            else:
                if _PC_SILENCED_BY_US or _PC_MUTED_BY_US:
                    same_ep = (not _SAVED_ENDPOINT_ID) or (not cur_ep_id) or (cur_ep_id == _SAVED_ENDPOINT_ID)
                    if same_ep:
                        if _PC_SILENCED_BY_US and _SAVED_PC_VOL is not None:
                            ep.SetMasterVolumeLevelScalar(float(_SAVED_PC_VOL), None)
                        # Restore original mute state — never unmute speakers the user had muted before streaming!
                        if _SAVED_PC_MUTE is not None:
                            ep.SetMute(int(_SAVED_PC_MUTE), None)
                        else:
                            ep.SetMute(0, None)
                    _PC_SILENCED_BY_US = False
                    _PC_MUTED_BY_US = False
                    _SAVED_PC_VOL = None
                    _SAVED_PC_MUTE = None
                    _SAVED_ENDPOINT_ID = None
                elif mode == 'pc':
                    ep.SetMute(0, None)
            return True
        except Exception:
            return False
        finally:
            ep = None
            comtypes.CoUninitialize()


def restore_pc_speaker():
    """Restore laptop speaker volume/mute if we changed it for Phone-only / Mute mode."""
    if _PC_SILENCED_BY_US or _PC_MUTED_BY_US:
        set_pc_audio_route('both')


def set_pc_speaker_mute(muted):
    return set_pc_audio_route('mute' if muted else 'both')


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
            '-probesize', '32', '-analyzeduration', '0',
            '-fflags', '+nobuffer+flush_packets', '-flags', 'low_delay',
            '-f', 's16le',
            '-ar', str(self.rate),
            '-ac', str(self.channels),
            '-i', 'pipe:0',
            '-c:a', 'aac',
            '-ar', '48000',
            '-ac', '2',
            '-b:a', f'{self.bitrate}k',
            '-avioflags', 'direct',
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

        self._default_out_name = default_out.get('name', '')
        self._default_endpoint_id = _get_default_endpoint_id()
        self._device_changed = False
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

    def _check_default_device_changed(self):
        """Return True if Windows default playback device changed (live Core Audio COM check, not stale PortAudio cache)."""
        try:
            cur_id = _get_default_endpoint_id()
            if cur_id and self._default_endpoint_id and cur_id != self._default_endpoint_id:
                return True
        except Exception:
            pass
        return False

    def _pump_loop(self):
        import time as _t
        silence = b'\x00' * (self._frames_per_buf * self.channels * 2)
        last_dev_chk = _t.monotonic()
        while not self.closed and self.proc.poll() is None:
            try:
                # 45ms wait absorbs normal WASAPI callback jitter without splicing silence into live game audio
                data = self._pcm_q.get(timeout=0.045)
            except queue.Empty:
                # WASAPI loopback emits no callbacks during complete silence; feed silent PCM to keep ADTS clock alive
                data = silence
            if self.closed:
                break
            now = _t.monotonic()
            if now - last_dev_chk >= 2.5:
                last_dev_chk = now
                if self._check_default_device_changed():
                    self._device_changed = True
                    try:
                        if self.proc.stdin:
                            self.proc.stdin.close()
                    except Exception:
                        pass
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


class _AudioSubscription:
    """Per-client non-blocking ADTS audio stream backed by the shared AudioBroadcastHub."""

    def __init__(self, hub, device_name):
        self._hub = hub
        self.device_name = device_name
        # 96 ADTS frames (~2.0s) absorbs 4G/5G cellular TCP jitter bursts without dropping audio frames (LAN drains at ~0 depth)
        self._q = queue.Queue(maxsize=96)
        self._closed = False

    def push(self, frame):
        if self._closed:
            return
        try:
            self._q.put_nowait(frame)
        except queue.Full:
            try:
                self._q.get_nowait()
                self._q.put_nowait(frame)
            except queue.Empty:
                pass

    def iter_adts_frames(self):
        while not self._closed:
            try:
                frame = self._q.get(timeout=0.5)
            except queue.Empty:
                if not self._hub.is_running():
                    break
                continue
            if frame is None:
                break
            yield frame

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self._q.put_nowait(None)
        except queue.Full:
            pass
        self._hub.unsubscribe(self)


class AudioBroadcastHub:
    """Single shared WASAPI loopback + AAC encoder fanning out to unlimited phones simultaneously.

    Fixes PortAudio/WASAPI multi-instance collision & Pa_Terminate crash when Phone A and Phone B
    both stream PC audio at the same time (or when one disconnects while the other keeps listening).
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._streamer = None
        self._subs = set()
        self._fanout_thread = None

    def is_running(self):
        with self._lock:
            return self._streamer is not None and not self._streamer.closed

    def subscribe(self, bitrate_kbps=128):
        with self._lock:
            if self._streamer is None or self._streamer.closed:
                self._streamer = WasapiAudioStreamer(bitrate_kbps=bitrate_kbps)
                streamer = self._streamer
                self._fanout_thread = threading.Thread(
                    target=self._fanout_loop, args=(streamer,), daemon=True,
                )
                self._fanout_thread.start()
            sub = _AudioSubscription(self, self._streamer.device_name)
            self._subs.add(sub)
            return sub

    def _fanout_loop(self, streamer):
        reopen_bitrate = getattr(streamer, 'bitrate', 128)
        should_reopen = False
        try:
            for frame in streamer.iter_adts_frames():
                with self._lock:
                    if streamer is not self._streamer:
                        break
                    targets = list(self._subs)
                if not targets:
                    break
                for sub in targets:
                    sub.push(frame)
            should_reopen = bool(getattr(streamer, '_device_changed', False))
        finally:
            stale = []
            next_streamer = None
            with self._lock:
                if self._streamer is streamer:
                    self._streamer = None
                    if should_reopen and self._subs:
                        try:
                            next_streamer = WasapiAudioStreamer(bitrate_kbps=reopen_bitrate)
                            self._streamer = next_streamer
                            for s in self._subs:
                                s.device_name = next_streamer.device_name
                            self._fanout_thread = threading.Thread(
                                target=self._fanout_loop, args=(next_streamer,), daemon=True,
                            )
                            self._fanout_thread.start()
                        except Exception:
                            next_streamer = None
                    if next_streamer is None:
                        stale = list(self._subs)
                        self._subs.clear()
            for sub in stale:
                sub.push(None)
            try:
                streamer.close()
            except Exception:
                pass

    def unsubscribe(self, sub):
        to_close = None
        with self._lock:
            self._subs.discard(sub)
            if not self._subs and self._streamer is not None:
                to_close = self._streamer
                self._streamer = None
        if to_close is not None:
            try:
                to_close.close()
            except Exception:
                pass


_AUDIO_HUB = AudioBroadcastHub()
_PROC_AUDIO_HUBS = {}
_PROC_HUB_LOCK = threading.Lock()


def subscribe_audio(bitrate_kbps=128, game_pid=0, isolate_game=False):
    """Subscribe a client WebSocket to shared system WASAPI or A2 process-tree game audio.

    When isolate_game=True (and game_pid > 0), captures ONLY that game's process tree and
    NEVER silently substitutes full-system audio on failure!
    """
    pid = int(game_pid or 0)
    if isolate_game:
        if pid <= 0:
            raise RuntimeError('Game-only audio requested but no verified game PID is active')
        return ProcessLoopbackAudioStreamer(target_pid=pid, bitrate_kbps=bitrate_kbps)
    return _AUDIO_HUB.subscribe(bitrate_kbps=bitrate_kbps)
