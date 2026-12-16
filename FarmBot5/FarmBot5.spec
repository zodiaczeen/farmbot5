# -*- mode: python ; coding: utf-8 -*-

from pathlib import Path

bin_dir = Path(SPECPATH) / 'bin'
media_binaries = [
    (str(bin_dir / name), 'bin')
    for name in ('go2rtc.exe', 'ffmpeg.exe', 'cloudflared.exe', 'farmbot7_nvenc.exe')
    if (bin_dir / name).is_file()
]

a = Analysis(
    ['desktop.py'],
    pathex=[],
    binaries=[],
    datas=[
        ('host.py', '.'),
        ('host_service.py', '.'),
        ('stream_runtime.py', '.'),
        ('access_sessions.py', '.'),
        ('audio_streamer.py', '.'),
        ('gamepad_bridge.py', '.'),
        ('cloudflare_tunnel.py', '.'),
        ('cloudflare_turn.py', '.'),
        ('mini_qr.py', '.'),
        ('fast_capture.py', '.'),
        ('wgc_capture.py', '.'),
        ('fast_touch.py', '.'),
        ('h264_streamer.py', '.'),
        ('native_nvenc_encoder.py', '.'),
        ('gaming_room.py', '.'),
        ('vm_bridge.py', '.'),
        ('vm_governor.py', '.'),
        ('resource_network_agent.py', '.'),
        ('game_catalog.py', '.'),
        ('session_report.py', '.'),
        ('report_book.py', '.'),
        ('telemetry_journal.py', '.'),
        ('udp_p2p.py', '.'),
        ('remote_gpu_profile.py', '.'),
        ('benchmark_gaming.py', '.'),
        ('webrtc_media.py', '.'),
        ('webrtc_source.py', '.'),
        ('install_bg_service.bat', '.'),
        ('uninstall_bg_service.bat', '.'),
        ('web', 'web'),
    ] + media_binaries,
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='FarmBot5',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='assets/farmbot5.ico',
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='FarmBot5',
)
