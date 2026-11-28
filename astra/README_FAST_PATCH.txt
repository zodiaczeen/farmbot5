Astra v1.2 – farming integration patch

Install over the existing v1.1 astra folder. Extract into cocbot, not into astra.
Preserve config.json, original PNG assets in cocbot, captures and previous templates.
The storage-check interval defaults to 10 completed attacks (or earlier when
estimated incoming loot approaches capacity; a final check also runs at exit).
This estimate is not a guarantee: bonuses and other resource changes may fill
storage earlier. Existing wall-purchase safeguards and Goblin Builder exclusion remain.

Test one supervised cycle:
  python astra_bot.py --mode run --serial emulator-5556 --cycles 1 --battle-seconds 60

Regression tests (no ADB input):
  python -m unittest test_policy test_vision test_patch test_home_patch test_fast_patch -v

The six new tests cover captured troop/hero recognition, observed active hero
health bars, the supplied surrender dialog, rejection of a wall purchase dialog,
and storage-check scheduling. Live deployment/ability activation and return home
remain unverified. Only the four observed hero appearances plus existing templates
are supported; no guarantee of detection for different skins, hidden cards or spells.
The screenshot fixtures were normalized/cropped from the supplied images and are
not original ADB frames. Do not replace the existing config with a test config.
