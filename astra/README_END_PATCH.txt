Astra v1.3 – battle ending and one-wall diagnostic
Install over v1.2 by extracting into cocbot. Keep config, captures, and previous assets.
Both Surrender? and End Battle? dialogs are recognized using text and paired buttons.
The return-home flow also handles an already open confirmation and natural results.
Test one supervised attack from a clear home village:
  python astra_bot.py --mode run --serial emulator-5556 --cycles 1 --battle-seconds 60
Then test repeated attacks with --cycles 3, followed by --cycles 10 if successful.
To test exactly one actual wall upgrade, a regular builder must be free and at least
one gold/elixir storage must be full. Explicitly select that account's serial:
  python astra_bot.py --mode test-wall --serial emulator-5556
This spends gold or elixir if all existing purchase checks pass; it does not farm.
If an account is ineligible the test stops before purchase. Goblin builders excluded.
Run offline tests:
  python -m unittest test_policy test_vision test_patch test_home_patch test_fast_patch test_end_patch -v
All 51 tests passed locally with the Linux Tesseract executable. The new fixture is
from the provided desktop screenshot, not a raw ADB capture. Runtime navigation and
single-wall mode are also tested with mocks, not live emulator actions. Existing
wall selection still does not prove exhaustive affordability across every wall.
