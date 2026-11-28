# -*- mode: python ; coding: utf-8 -*-

from pathlib import Path

bin_dir = Path(SPECPATH) / 'bin'
media_binaries = [
    (str(bin_dir / name), 'bin')
    for name in ('go2rtc.exe', 'ffmpeg.exe')
    if (bin_dir / name).is_file()
]

a = Analysis(
    ['desktop.py'],
    pathex=[],
    binaries=[],
    datas=[
        ('host.py', '.'),
        ('mini_qr.py', '.'),
        ('fast_capture.py', '.'),
        ('fast_touch.py', '.'),
        ('h264_streamer.py', '.'),
        ('webrtc_media.py', '.'),
        ('webrtc_source.py', '.'),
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
