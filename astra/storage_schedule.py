"""Adaptive check scheduling; all balances are last verified values."""

def storage_interval_for(storage, configured_interval=5):
    # A resource already full is ignored while farming the other resource;
    # the existing policy decides whether to stop or upgrade walls first.
    spaces = [capacity - balance for balance, capacity in (
        (storage.gold, storage.gold_capacity),
        (storage.elixir, storage.elixir_capacity)) if balance < capacity]
    if not spaces:
        return 1
    headroom = min(spaces)
    if headroom <= 1000000:
        interval = 1
    elif headroom <= 3000000:
        interval = 2
    elif headroom <= 5000000:
        interval = 3
    else:
        interval = 5
    return min(configured_interval, interval)
