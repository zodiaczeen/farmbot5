"""Account-specific lower bounds; actual purchases still require live prices."""
import json
from policy import GuardFailure


def load_wall_limits(path, serials):
    try:
        data = json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError) as exc:
        raise GuardFailure('Cannot read wall_limits.json: {}'.format(exc)) from exc
    if not isinstance(data, dict):
        raise GuardFailure('wall_limits.json must be an object keyed by serial')
    for serial, entry in data.items():
        if serial not in serials or not isinstance(entry, dict) or set(entry) != {'gold', 'elixir'}:
            raise GuardFailure('Invalid wall limits for {}'.format(serial))
        for value in entry.values():
            if value is not None and (type(value) is not int or not 1 <= value <= 1000000000):
                raise GuardFailure('Wall minimum must be a positive integer or null')
    return data


def exhausted(storage, instance, config):
    """True only if both resources cannot afford the configured minimum."""
    limits = config.get('wall_minimums', {})
    if not limits:
        return False
    entry = limits.get(instance['serial'], {})
    g, e = entry.get('gold'), entry.get('elixir')
    if g is None or e is None:
        return False  # No unsupported claim of exhaustion.
    return (max(0, storage.gold - config.get('gold_reserve', 1800)) < g
            and storage.elixir < e)
