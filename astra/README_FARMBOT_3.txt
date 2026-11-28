FARMBOT 3.0 — desktop prototype (requires working v2.2 engine)
==========================================================
Install: stop all workers, extract this ZIP into cocbot. It adds files in
astra; it does not overwrite astra_bot.py, vision.py, config.json, or wall_limits.json.
Keep your original PNG assets, templates, and existing Python environment.

1. In astra, run `python farmbot_gui.py` or double-click run_farmbot.bat.
2. For a Windows EXE, double-click build_farmbot_exe.bat. It installs PyInstaller
   and Pillow and builds FarmBot.exe in the same folder. Keep the EXE in astra.
   The EXE is the GUI only: it launches your existing Python interpreter and
   scripts. If needed, browse to the python.exe that already runs the bot.
3. Account settings: enter both wall minima (leave blank if unknown), desired
   loot, battle seconds, check interval (1–10), cycle count, mode and recovery.
   Profiles are saved under farmbot_profiles/<serial>/profile.json, not the
   old CLI configuration. Settings apply at next start. Start either or both.
4. First choose observe mode and Start on each account. This is read-only.
   Then try one attack per account with mode run, cycles 1. Existing purchase
   safeguards remain. Test-wall spends real gold or elixir, not gems.
5. Deployment editor: capture a full 1920x1080 emulator screenshot or open a
   saved full ADB screenshot. Click points (normalized to the battlefield).
   Troop holds rotate through configured points. Hero and siege points are
   separate. Existing defaults are retained until you change them.
6. Heroes: the four observed portrait references are cropped below the pet
   badge at runtime. Royal Champion / Minion Prince use original champion.png /
   minion.png when available; those original assets were not available for
   offline testing. For these heroes or alternate skins, register a tight
   face-only crop from a live battle/scouting capture. A missing match is skipped.
   Avoid lowering confidence indiscriminately. Default threshold 0.89.
7. Spells: optional, user-calibrated only. Register a crop of the actual spell
   icon (not quantity, level, or border), specify casts and delay, then click
   target. Spell rules execute after troop/hero/siege deployment; no automatic
   tactical decisions, no guarantee target is valid on every opponent.
   No spell rules by default. Test them individually with a supervised attack.
8. Pause waits for a battle boundary. Stop is cooperative and waits while a
   committed wall transaction is being verified; it may leave an active battle
   open. Force stop can leave a purchase unverified. Inspect before restarting.
   Do not use the GUI and CLI simultaneously on the same account.
9. Logs: live worker output; balances are last verified values and wall counts
   are logged purchases, not direct server telemetry. Recovery count is logged
   events (not distinct incidents). No autonomous restart of purchase failures.
10. 'Allow automatic wall upgrades' off prevents spending in run mode; if the
    original engine requires a wall session, the worker stops for manual action.
    Dedicated test-wall mode is still an explicit spending operation.

Test: `python -m unittest test_farmbot3 -v` (existing v1.2 screenshot fixture
is needed for the observed-hero test). Windows live operation, EXE build,
new hero skins, spell casts and pause/stop on a real emulator remain unverified.
The desktop uses Tkinter + Pillow, not PySide6, to minimize added dependencies.
The worker adapts deployment only; the original engine's recovery, purchase
verification and state logic remain intact. Game automation can violate rules.
