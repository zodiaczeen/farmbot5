Astra v1.8 — batch walls and battle recovery (install over v1.7)

Extract into cocbot, preserving config.json, earlier templates, and original assets.
python -m unittest discover -v
python astra_bot.py --mode test-wall --serial emulator-5556 --wall-count 3
python astra_bot.py --mode test-wall --serial emulator-5556 --wall-count 0
python astra_bot.py --mode run --serial emulator-5556 --cycles 3 --battle-seconds 60

Test-wall spends real gold/elixir; a regular builder is required, no full-storage requirement. The requested limit counts actual wall segments, not transactions. Zero means up to the existing max_wall_upgrades_per_cycle limit or until the selected candidate is unaffordable. Gold is used first with the configured reserve; elixir next. The code computes an affordable batch, verifies selection and displayed total, then checks the specific plural dialog's currency and cost twice before confirming. It checks exact resource deduction and unchanged gems, and target level if still visible. It never repeats an ambiguous purchase. On batch mode errors, manually close the dialog and inspect balances before restarting.

The recovery loop in normal farming resumes verified scouting, matchmaking, result, and battle-ending screens; if an active attack was interrupted it exits the battle safely rather than replaying uncertain hero taps. Unknown screens are periodically rechecked; Ctrl+C stops the worker. Recovery applies to searching, deployment, and return-home, not wall purchases or storage errors. No gem or Goblin Builder purchase is permitted.

Tests: 75 passed locally using Linux Tesseract; your Windows config is not replaced. Batch screenshots were cropped desktop screenshots, so the selection fixture is placed on a synthetic 1920x1080 canvas and is not a live ADB capture. The plural gold prompt was tested on the provided crop. Live selection geometry, enabled + buttons, plural elixir prompt, and post-batch UI behavior still need supervised testing. No guarantee that every eligible wall across the village is found. If batch selection/confirmation fails, send batch_start/batch_preview/failure raw ADB PNGs.
