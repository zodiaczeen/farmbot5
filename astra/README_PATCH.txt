ASTRA PATCH — offline-tested, not live-validated

Install: back up cocbot/astra, then extract this ZIP into cocbot (merge its
astra folder with the existing one). Keep all original captures, templates,
logs, parent-directory PNGs and config.json. No original assets overwritten.
Run from cocbot/astra using your existing Python environment.

1. python -m unittest test_policy test_vision test_patch -v
2. python astra_bot.py --mode observe --serial emulator-5556
3. python astra_bot.py --mode calibrate --serial emulator-5556
   (opens resource tooltips; no purchase)
4. python astra_bot.py --mode inspect-wall --serial emulator-5556
   (navigates wall list; no purchase)
5. Only after these pass, optionally test --mode run --serial emulator-5556
   --cycles 1 under supervision. This mode sends gameplay inputs and can spend
   gold/elixir; automated gameplay may violate Supercell rules.

Changes: corrected scout coordinates, dedicated two-mask glyph recognition for
resource values/capacities/loot, bounded wait for resource tooltips, six attempts
for two matching home readings, wall-before-battle ordering, useful-resource
threshold, bounded search retry, configurable loot/time, generic visible troop
count badges. Existing confirmation/premium currency guards retained.

Limits: 1920x1080 inspected UI only. Digit samples came from captured home and
gold capacity; two scout screens and elixir-capacity screenshot held out from
sample construction. Troop badge sample came from the same UI and was checked
against other screenshots of that army, not arbitrary army layouts. Heroes and
siege still use existing templates. Spells and off-screen troop cards are not
covered. Wall navigation, multi-candidate exhaustion and purchase/return-home
integration are not proven. Search exhaustion retries only after verified
return home; uncertain spending state still stops. No live emulator actions
were performed while preparing this patch.

Offline results: 35/35 tests passed using supplied screenshots and Linux
Tesseract executable override. Windows config remains unchanged. No ADB calls.
