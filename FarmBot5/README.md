# FarmBot 5.0 — developer preview

A new shared control center for the existing 2.4.18 engine. This archive contains source, not compiled Windows or Android binaries. Do not replace your working engine with the reference snapshot. The preview is not yet a production release.

## Windows: first run

1. Stop both workers and completely exit GUI 2.4.18. Do not run both controllers against the same emulators. Back up your existing `cocbot/astra` (especially `farmbot_profiles`, config and analytics). Install the 2.4.18 audit patch first if not already installed.
2. Extract the `FarmBot5` folder beside `astra`, not inside it. Keep the existing Python 3.8 worker environment, ADB, Tesseract, and LDPlayer. Install Python 3.11 (64-bit, Windows launcher enabled) separately for the Qt desktop build.
3. Run `run_windows.bat`. The script installs Qt into a separate virtual environment. If prompted, select your existing `cocbot/astra`. The app reads the existing worker Python path from `farmbot_desktop.json`; if incorrect, run `run_windows.bat --python "C:\path\to\python.exe" --root "C:\path\to\cocbot\astra"`.
4. Check both account names, existing statistics and settings before starting workers. Settings can only be edited while that worker is stopped. The new controller does not modify recognition or deployment engine files.
5. To test without Qt, run the host from the existing worker Python: `python host.py --root "C:\path\to\cocbot\astra"`. Open `http://127.0.0.1:8765` in a PC browser and pair using the key in `astra/farmbot5_host.json`.

## Build Windows EXE / installer

Run `build_windows.bat` on Windows. It builds `dist\FarmBot5\FarmBot5.exe` with PyInstaller and copies `host.py` and `web/` beside it. Keep the entire one-folder distribution together. This is a desktop launcher, not a standalone embedded worker; it requires the existing Python/ADB/Tesseract/LDPlayer. Install Inno Setup separately and compile `FarmBot5.iss` after building to produce a setup installer. Neither build was executed in this Linux environment. Windows may warn about unsigned binaries.

For startup after Windows login, run the supplied PowerShell script with your actual paths:

```powershell
.\enable_autostart.ps1 -Exe 'C:\path\FarmBot5.exe' -Engine 'C:\path\cocbot\astra' -Python 'C:\path\python.exe'
```

To disable startup, delete `FarmBot5.lnk` from the Windows Startup folder. Startup launches the controller, not the workers. The app stays in the system tray when its window closes. Use the tray's Stop workers and quit command for a safe shutdown. Do not kill the host while workers are active; orphaned workers may require manual termination. Crash-supervised worker reattachment is not implemented.

## Phone connection (private, no cloud hosting)

1. Install Tailscale on Windows and Android and connect both devices to the same private tailnet. Enable MagicDNS/HTTPS certificates as required in the Tailscale console. Keep tailnet access private. Do not expose the host publicly or use Funnel. No dedicated hosting is needed for direct private access; relay availability and any plan limits depend on Tailscale.
2. Start FarmBot 5 on PC. In PowerShell, run `tailscale serve --bg 8765` (check `tailscale serve --help` if your installed version uses different syntax). This should produce a private HTTPS address forwarding to the loopback host. Copy that address to your phone. The host only binds 127.0.0.1 and requires a high-entropy pairing key; TLS is provided by the private proxy, not by the Python host.
3. On the desktop menu, choose Pair Android to display the key. Enter it in the phone interface. Do not share this key or your host config. To revoke it, stop the controller, delete the `token` field in `farmbot5_host.json` and restart; all clients must pair again.
4. Before building an APK, use the HTTPS address in your Android browser to test the same responsive interface. Android browser UI is the fallback if APK build fails. Do not bypass TLS errors.
5. To turn off remote sharing, run `tailscale serve reset` (verify current syntax with the installed CLI).

## Android APK

Install Flutter and Android SDK locally and ensure `flutter doctor` passes. Run `build_android.bat` (creates a Flutter Android project and adds WebView/shared-preferences dependencies). Output is `FarmBot5.apk`. Install the APK on your own phone. It is a Flutter WebView companion for the shared responsive control center, not an independent Android farming engine. The pairing endpoint is saved locally; main-page load errors retry automatically. For Android data/network interruptions, the dashboard polling resumes when reachable. No guarantee of Android background operation while the OS suspends the app. Android build and actual installation remain unverified.

## Desktop access

Off by default. Stop the app safely, edit `astra/farmbot5_host.json` to set `remote_desktop` to `true`, and restart. The worker Python must have Pillow and PyAutoGUI installed. Access is limited to the primary display, JPEG snapshots at up to about two requests/sec, with a capped image size of 1280×720. Each emulator preview reuses the worker's last 640×360 capture (not a continuous live stream). Age is shown; idle screens can be stale. There is no real video codec, multi-monitor selector, or resolution selector yet. Manual desktop actions require both workers stopped, to prevent contradictory input. Supported actions include single/double/right click, scroll, text and several shortcuts. Desktop drag, arbitrary keyboard shortcuts, file transfer, and full remote-desktop parity are not implemented. Do not enable access on a shared PC or public network.

## Current implementation

- Shared worker control service, two independent workers, start/stop/pause/resume.
- Purple responsive dashboard, account names, gold/elixir bars, verified statistics, live logs.
- Account profile editing, minimum wall costs, storage interval, hero settings; existing spell references are preserved and spell rules can be edited as JSON.
- Visual normalized troop/hero/siege/first-spell target editor. Schematic, not a guarantee of actual deployment validity. Legacy GUI is still required to crop and calibrate reference images or author new spell PNGs.
- Per-account and combined analytics, lifetime / reset / host-run periods, CSV export (up to 100,000 recent events per account).
- Non-destructive reset history in the existing SQLite and JSON files.
- Qt tray wrapper, Windows build script, Inno Setup definition, opt-in startup shortcut, Flutter source and Android build script.
- Authenticated loopback API and private HTTPS access instructions. Automatic phone retry/polling; the legacy engine retains its existing game connection recovery.

## Verification / known blockers

Eight HTTP/controller integration tests passed using simulated workers. Python source compilation and JavaScript syntax checks passed. Chromium could not load the local test URL in this environment (`ERR_BLOCKED_BY_ADMINISTRATOR`), so browser layout and actual interaction tests are unverified. No Windows or Android toolchain is installed here; neither artifact has been built or device-tested. Real game operation is unverified in the new host, and existing engine bugs (including recovery and result accounting limitations) remain possible. This version is a preview, not a complete implementation of all previously discussed features. The original 2.4.18 worker is not rewritten.

`engine_reference` is a sanitized reconstruction of the 2.4.18 engine for inspection and offline tests, without live profiles, logs, databases or screenshots. It is not the installation target. To rerun controller tests: `python -m unittest -v test_host` in this directory. `test_browser.py` is an optional test requiring Playwright and Chromium; set the `CHROMIUM` environment variable to the executable path on your machine.

## Usage warning

Automating a live third-party game may violate its terms of service and risk account restrictions. Use only in environments where automation is permitted. Never expose desktop control to the public internet.
