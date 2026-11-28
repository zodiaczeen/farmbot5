Install over v1.8 or v1.9 (does not change home recovery). Extract into cocbot.
Fix: filter pale-yellow title glyphs by component size before OCR. Require two matching explicit level/count readings; never assume a missing count is one.
Tests: python -m unittest test_batch_v18 test_batch_v20 -v
The new fixture is a losslessly stored 1920x1080 resize of the user's desktop screenshot; not a raw ADB capture. Live selection and purchasing remain unverified.
