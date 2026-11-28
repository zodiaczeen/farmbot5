Astra v1.1 — targeted home/tooltip correction (requires previous v1 patch)

Back up astra_bot.py and vision.py. Extract this archive into cocbot, merging
astra and replacing the two Python files. Keep all existing assets and config.

Tests (no emulator inputs):
python -m unittest test_policy test_vision test_patch test_home_patch -v
The new test uses the supplied capture already on your computer:
captures/emulator-5556/20261126_045422_677881_home.png

1. Manually tap empty village ground until tooltip and wall menu both disappear.
2. python astra_bot.py --mode observe --serial emulator-5556
3. python astra_bot.py --mode calibrate --serial emulator-5556
If a test fails, send the HOME READ / CAPACITY / STATE messages and latest PNGs.

Changes: distinguish home buttons from a clear resource HUD; explicitly reject
blocked reads; dismiss tooltip/selected wall using a detected green patch in
village interior, at most 3 times; recheck after each tap; log reading errors
and accepted values. Observe mode remains read-only. The grass detection is a
heuristic, not a guarantee of an empty tile. Live dismissal is unverified.
Builder logic is unchanged: goblin-icon layout reports zero regular free
builders rather than assuming the paid extra builder is usable. The new 1/7
layout needs independent verification. No purchases were made or tested.
40 offline tests passed with Linux Tesseract path override. New tests cover
stuck screenshot, clean screenshot, read-only refusal, and mocked dismissal
success and bounded failure. Do not run unattended gameplay yet.
