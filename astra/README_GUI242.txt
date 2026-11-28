FarmBot GUI 2.4.2 state recovery hotfix
Install over GUI 2.4.1: stop both workers, close GUI, back up, extract into cocbot, replace files, start astra/run_gui2.bat. No settings or database files included.
Changes: result-specific visual anchors plus existing OCR fallback; current-frame classifier used by normal return and battle recovery; accounting from original verified result frame, then fresh control verification before any input; storage retry reconciles non-home state outside wall sessions. No blind taps. Pending wall purchase continues to require manual verification.
Run focused new tests from astra: python -m unittest -v test_gui242
Tests use screenshot replay and mocked device calls, not a live emulator. GUI label remains 2.4. Worker log says GUI 2.4.2 profile loaded. If stuck, retain full ADB battle_recovery.png and Recovery observed= log lines.
