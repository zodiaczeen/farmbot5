"""Pure farming decisions: no ADB, vision dependencies or side effects."""
from dataclasses import dataclass
from typing import Optional, Tuple


class GuardFailure(RuntimeError):
    """Uncertain or unsafe state: stop only the affected instance."""


@dataclass(frozen=True)
class Storage:
    gold: int
    elixir: int
    gold_capacity: int
    elixir_capacity: int
    free_builders: int
    gems: int

    def __post_init__(self):
        for value in (self.gold, self.elixir, self.gold_capacity,
                      self.elixir_capacity, self.free_builders, self.gems):
            if type(value) is not int or value < 0:
                raise GuardFailure('Missing or invalid storage/builder reading')
        if min(self.gold_capacity, self.elixir_capacity) <= 0:
            raise GuardFailure('Storage capacity must be positive')
        if max(self.gold, self.elixir, self.gold_capacity, self.elixir_capacity) > 1000000000:
            raise GuardFailure('Implausible resource reading')
        if self.free_builders > 6:
            raise GuardFailure('Invalid regular-builder count')

    @property
    def full(self) -> Tuple[str, ...]:
        return tuple(r for r in ('gold', 'elixir')
                     if getattr(self, r) >= getattr(self, r + '_capacity'))


@dataclass(frozen=True)
class Decision:
    action: str
    resource: Optional[str] = None


def decide(storage: Storage) -> Decision:
    full = storage.full
    if full and storage.free_builders > 0:
        # This starts a session that may spend BOTH resources, even after
        # neither storage is full. The runtime ends it only when unaffordable.
        return Decision('upgrade_wall', full[0])
    if len(full) == 2:
        return Decision('stop')
    if len(full) == 1:
        return Decision('farm', 'elixir' if full[0] == 'gold' else 'gold')
    return Decision('farm')


def accept_loot(gold: int, elixir: int, required_resource: Optional[str] = None,
                minimum: int = 1000000) -> bool:
    if any(type(v) is not int or not 0 <= v <= 100000000 for v in (gold, elixir)):
        raise GuardFailure('Unreadable opponent loot')
    if required_resource not in (None, 'gold', 'elixir'):
        raise GuardFailure('Invalid farming resource')
    useful = gold if required_resource == 'gold' else elixir
    return (gold + elixir if required_resource is None else useful) >= minimum


def choose_wall_currency(storage: Storage, gold_cost: int, elixir_cost: Optional[int],
                         gold_reserve: int = 1800) -> Optional[str]:
    if type(gold_cost) is not int or gold_cost <= 0 or (elixir_cost is not None and
            (type(elixir_cost) is not int or elixir_cost <= 0)):
        raise GuardFailure('Unreadable wall prices')
    options = []
    for resource, cost, reserve in (('gold', gold_cost, gold_reserve), ('elixir', elixir_cost, 0)):
        available = getattr(storage, resource) - reserve
        if cost is not None and available >= cost:
            options.append((available, resource))
    return max(options)[1] if options else None


def check_wall_purchase(storage: Storage, resource: str, cost: int,
                        selected_level: int, target_level: int,
                        currency: str, instant: bool, premium: bool,
                        session_started_full: bool = False, gold_reserve: int = 1800,
                         manual_test_authorized: bool = False) -> None:
    if resource not in ('gold', 'elixir'):
        raise GuardFailure('Only gold and elixir may fund wall upgrades')
    if not storage.full and session_started_full is not True and manual_test_authorized is not True:
        raise GuardFailure('Wall session must begin when at least one storage is full')
    if storage.free_builders < 1 or premium:
        raise GuardFailure('A free regular builder is required; no gems or paid builders')
    if currency != resource or not instant:
        raise GuardFailure('Unexpected currency or non-instant upgrade')
    if not 1 <= selected_level < target_level <= 99 or target_level != selected_level + 1:
        raise GuardFailure('Wall level verification failed')
    available = getattr(storage, resource) - (gold_reserve if resource == 'gold' else 0)
    if type(cost) is not int or not 0 < cost <= available:
        raise GuardFailure('Invalid or unaffordable wall cost')
