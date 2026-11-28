FarmBot GUI 2.4 - reporting period reset
Requires GUI 2.3 and its earlier patches. Stop both workers and close GUI before extracting into cocbot. Start astra/run_gui2.bat as usual.

The dashboard Reset session button archives both accounts into the next numbered Reset N and starts a new reporting period without stopping running workers. Use Analytics > scope selector to view Reset 1, Reset 2, Current reset period, or Since installation. Actual storage, builder availability and settings are unchanged. Rates are unavailable until a denominator exists. Each archive stores account names, period boundaries, and the full set of saved counters; recovery events become persistent starting with this patch.

Lifetime SQLite databases and event history are never cleared. Reset snapshots and the active baseline are saved in farmbot_profiles/reset_history.json. Back up that file together with the account statistics SQLite databases. The first reset includes all previously recorded lifetime statistics. Reset periods are based on committed events. A battle completed after the reset counts wholly in the new period (including its combat time). Worker runtime is checkpointed by the existing worker; an outstanding runtime chunk may be credited after the reset. Previously unrecorded recovery counts or missed results cannot be reconstructed by this patch.

The engine, worker, five-attack interval, hero recognition, reward and recovery logic are unchanged. Tested against the GUI 2.3 source, offline; live Windows operation not tested.
