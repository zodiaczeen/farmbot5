# FarmBot 5 & Astra Engine

Cross-platform Android emulator automation engine (`astra/`) paired with a desktop, web, and Android control center (`FarmBot5/`) featuring hardware-encoded WebRTC streaming, userspace `evdev` multitouch input, and transactional safety guards.

## Architecture

### `astra/` — Automation & Computer-Vision Engine
- **Pure Decision Policy (`policy.py`):** Side-effect-free resource/builder decision logic with hard invariants (`GuardFailure`, regular-builder-only enforcement, gem-unchanged verification, and `purchase_pending` transaction locks).
- **Vision & OCR (`vision.py`, `batch_wall.py`, `selected_wall_digits.py`, `wall_price_digits.py`):** OpenCV template/HSV masking, baseline-aligned game-font glyph recognition, dual-pass Otsu confirmation OCR, and pet-independent hero detection (`farmbot_heroes.py`).
- **Connection & Popup Recovery (`game_connection.py`, `reward_recovery.py`, `farmbot_worker.py`):**
  - Automatic detection of `Connection error`, `Connection lost`, `Another device is connecting`, inactivity `RELOAD` / `TRY AGAIN`, `Welcome Back`, and `Items Delivered / OKAY` dialogs.
  - PC internet connectivity probe (`waiting_internet`) that pauses cleanly offline and taps `TRY AGAIN` immediately once connectivity returns.
  - Idempotent ledger accounting (`farmbot_stats.py`) with restart-safe result deduplication.

### `FarmBot5/` — Desktop, Web & Android Control Center
- **Authenticated Loopback Backend (`host.py`):** Binds `127.0.0.1:8765` with pairing-key/cookie auth and origin checks, designed to pair cleanly with Tailscale Serve HTTPS for remote mobile access.
- **60 FPS WebRTC Media Plane (`webrtc_media.py`, `webrtc_source.py`, `fast_capture.py`):**
  - Multi-GPU DXGI Desktop Duplication (`dxcam`, with `PrintWindow`/GDI fallbacks) + Intel QuickSync (`h264_qsv`) / `libx264` encoding routed on-demand through `go2rtc` into native `<video>` WebRTC elements (with WebSocket H.264/JPEG fallback).
- **Low-Latency Touch & Human Override (`fast_touch.py`):**
  - Persistent userspace Linux `evdev` multitouch injector (`struct input_event` → `/dev/input/event2`) eliminating per-tap `adb shell input` ART startup overhead.
  - Automatic **Human Override Hold** (`paused_human`) whenever local mouse or remote touch input is detected, pausing the worker safely and reconciling game state on resume.
- **Desktop & Mobile Packaging:** PySide6 desktop shell (`desktop.py`), Inno Setup installer script (`FarmBot5.iss`), and Android WebView wrapper source (`android_native/`).

## Runtime Prerequisites (Excluded from Git)

Large third-party binaries and local secrets are intentionally excluded via `.gitignore`:
- **ADB** (`C:\adb\adb.exe`) & **Tesseract OCR** (`C:\Program Files\Tesseract-OCR\tesseract.exe`)
- **Python 3.8+** worker environment (`opencv-python`, `numpy`, `pytesseract`, `Pillow`, `dxcam`, `imageio-ffmpeg`)
- **WebRTC sidecar binaries** placed in `FarmBot5/bin/`:
  - `go2rtc.exe` ([AlexxIT/go2rtc](https://github.com/AlexxIT/go2rtc/releases))
  - `ffmpeg.exe` (modern GPL build with `h264_qsv` / `libx264`)

## Running Tests

```bash
python -m unittest astra/test_live_audit_fixes.py FarmBot5/test_host_unit.py FarmBot5/test_stress_mechanics.py -v
```
