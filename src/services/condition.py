"""The condition an ad is judged by, which is not always the one ticked.

* A laptop sold for parts, or with a broken screen, counts as damaged
  whatever its seller ticked, so profiles that leave damaged ones out do.
* One ticked "new" with a CPU from :data:`OLD_CPU_YEAR` or before counts as
  refurbished: laptops with these are no longer made, and most such ads are
  for business laptops of companies that got rid of them.
* Smaller faults (:mod:`src.services.faults`) each cost some points.

Pure functions, no I/O.
"""

from __future__ import annotations

from collections.abc import Collection

from src.models.domain import Condition, Listing
from src.services.cpu_age import launch_year

__all__ = ["FAULT_POINTS", "OLD_CPU_YEAR", "condition_points", "judge_condition", "judged_condition"]

#: The newest CPUs too old to be in a new laptop. CPUs from 2021 (i3-1115G4,
#: Ryzen 5 5500U) are still sold new: 164 ads in December 2026. Move this on
#: when shops run out of them.
OLD_CPU_YEAR = 2020

CONDITION_POINTS: dict[str, float] = {
    "new": 100.0,
    "refurbished": 85.0,
    "used": 60.0,  # "good used" baseline
    "damaged": 10.0,
    "unknown": 50.0,
}
#: Faults that make a laptop a damaged one.
_DAMAGED = frozenset({"dead", "screen"})
#: Condition points another fault costs: about what its repair costs.
FAULT_POINTS: dict[str, float] = {"battery": 20.0, "part": 20.0, "charger": 10.0, "body": 10.0}


def judge_condition(ticked: Condition, cpu: str | None, faults: Collection[str]) -> Condition:
    """The condition of a laptop ticked ``ticked``, with the CPU named ``cpu``."""
    if not _DAMAGED.isdisjoint(faults):
        return "damaged"
    if ticked == "new" and (launch_year(cpu) or OLD_CPU_YEAR + 1) <= OLD_CPU_YEAR:
        return "refurbished"
    return ticked


def judged_condition(listing: Listing) -> Condition:
    specs = listing.parsed_specs
    # A CPU taken from other ads may be wrong: the seller's word counts then.
    cpu = None if specs.cpu.inferred_from and not specs.cpu.inferred_exact else specs.cpu.normalized_name
    return judge_condition(listing.condition, cpu, specs.faults)


def condition_points(listing: Listing) -> float:
    """0-100 for the condition score."""
    points = CONDITION_POINTS.get(judged_condition(listing), 50.0)
    return max(CONDITION_POINTS["damaged"], points - sum(FAULT_POINTS.get(f, 0.0) for f in listing.parsed_specs.faults))
