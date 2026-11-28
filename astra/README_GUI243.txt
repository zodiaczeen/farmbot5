FarmBot GUI 2.4.3 - Adaptive storage scheduling
Requires GUI 2.4.2 and earlier cumulative patches already installed.
Stop workers and close GUI. Extract into cocbot (merge astra directory).
Launch astra/run_gui2.bat as usual. Installer checks source and creates a backup before changing the engine. It is idempotent.

Last verified remaining capacity of the nearest non-full gold/elixir storage:
>5M: 5 attacks; >3M through 5M: 3; >1M through 3M: 2; <=1M: 1.
Configured interval is an additional upper bound. Existing early refresh when estimated available opponent loot plus the 1M safety buffer approaches capacity, unknown loot, recovery, and final cycle remain in force. The intervals are maximums, not guarantees of exactly that many attacks. Full resource is ignored for scheduling only when policy permits farming the other resource. No wall policy changes.
No statistics, profiles, worker or GUI code replaced. GUI header stays unchanged. Offline mocked loop tests do not establish live reliability.
