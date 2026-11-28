V2.1 incremental account-specific wall budget patch
Requires v1.8 (or v1.9) with v2.0 batch recognition installed.
Stop both workers, extract into cocbot, then from the astra directory run:
  python install_v21.py
The installer checks expected source anchors, preserves your current recovery version,
and makes astra_bot.pre_v21.py.bak. It does not replace config.json.
Edit wall_limits.json: use the cheapest eligible gold and elixir wall price for each
account; null means unverified. Update these after the cheapest wall group is depleted.
Gold still reserves 1800 by default. Both balances must be below configured minima
before exhaustion is reported. Actual transaction prices are still checked on-screen.
If a selected wall is unaffordable but exhaustion is not verified, the bot reports
an unresolved candidate; it does not pretend that all walls are exhausted. The 100-wall
session cap and no-regular-builder stop remain. No change to tap or deployment behavior.
Tests: python -m unittest test_wall_budget_v21 -v
Single wall-only test (real spending):
  python astra_bot.py --mode test-wall --serial emulator-5556 --wall-count 3
Dual-account farming (real gameplay):
  python astra_bot.py --mode run --cycles 0 --battle-seconds 60
