FARMBOT / GUI 2.0 - desktop beta (source update, not an EXE)

INSTALL
1. Stop both workers and close FarmBot. Back up your complete cocbot folder, especially astra/farmbot_profiles and any existing statistics.json or SQLite files.
2. Extract this ZIP into cocbot (it contains an astra folder). Replace overlapping files. Keep your existing config, profiles, names, templates, and parent PNG assets.
3. Double-click astra/run_gui2.bat. It applies the source-checked v2.1 and v2.2 engine patches if missing, then adds golden scouting recognition. It preserves an astra_bot.pre_gui2.py.bak copy of the previous engine. The installer refuses unrecognized source.
4. Use Account settings -> Observe on both emulators first. Check Diagnostics for your local paths/assets. Test a few supervised attacks before long runs.
5. If anything fails, stop the worker and retain the terminal/log output and original full 1920x1080 ADB capture. Do not delete your existing profiles or statistics.

CHANGES
- Recognize yellow 2x scouting digits using a title anchor and two color masks; no second multiplication of the displayed values. Ordinary white reader retained.
- Result numbers also try yellow masks if white OCR fails. Tested on an artificially recolored prior victory fixture; not on a live event result.
- Retry the observed Connection lost dialog in run mode, with increasing delays; discard interrupted step and re-evaluate. No retry of an uncertain wall transaction.
- SQLite per-account event ledger imports existing statistics.json totals on first write, preserving the original JSON. New statistics.sqlite3 is authoritative thereafter. Do not switch back to an old GUI/worker without considering database migration. Pre-update events cannot be reconstructed from cumulative JSON. Session deduplication is not a guarantee across worker restarts.
- Dashboard: lifetime gold/elixir/dark elixir, separate spending, total walls, worker runtime and average gold+elixir per worker hour. Rates exclude imported totals with no associated runtime. Runtime includes waits/pauses and checkpoint intervals; forced crashes can lose elapsed time since checkpoint. Combined worker-hour rate uses sum of account runtimes, not wall-clock hours.
- Analytics: per-account and combined totals, session scope, recent hourly gold/elixir chart, CSV of up to 100,000 recent events per account.
- Empty battlefield editor: click or drag points; schematic only. Verify positions against actual calibrated battle screenshot. All existing hero/spell calibration preserved.
- Preview: cached 640x360 JPEG frames from the worker's existing captures, with frame age; not video. Does not add ADB screenshot requests during farming.
- Diagnostics: local path, parent asset and profile checks. Does not perform a live connectivity or dependency install check.
- Purple theme and scrollable dashboard/settings, preserving existing Tkinter framework to avoid untested Qt rewrite. Qt, system tray, full installer/EXE and Android/remote streaming deferred.

TESTS
From astra, after installing: python -m unittest -v test_gui2 test_farmbot_stats test_farmbot3 test_recovery_v22 test_wall_budget_v21 test_policy test_wall_batch
The supplied archive omits some older raw captures and original parent PNGs, so this focused suite is not a complete end-to-end test. On Linux the existing tests use installed tesseract. No LDPlayer or Windows integration test was performed. In-game automation may violate the game's terms.
