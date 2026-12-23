"""How far the check in progress is, for the dashboard's progress bar.

A check goes through a fixed list of steps. Each step has a weight: roughly
how many seconds it takes at most. Steps that make paced requests (searching,
reading ad pages) weigh the number of requests times the delay between
them; the other steps take a second or two. The bar shows the share of the
total weight done, so it moves with time rather than with step count. A step
that turns out shorter than planned gives up its unused weight, so the bar
only ever moves forward.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping

from ..utils.i18n import _, plural

__all__ = ["STEPS", "RunProgress"]

#: (key, label) in the order a check runs them.
STEPS: tuple[tuple[str, str], ...] = (
    ("search", "Searching OLX"),
    ("save", "Saving listings"),
    ("ad_pages", "Reading new ads' pages"),
    ("scoring", "Scoring"),
    ("alerts", "Sending alerts"),
    ("older_ad_pages", "Reading older ads' pages"),
)
#: Weight of a step that makes no paced requests, in seconds.
QUICK_STEP_SECONDS = 2.0


@dataclass
class _Step:
    key: str
    label: str
    weight: float  # seconds at most; only ever lowered
    units: int | None = None  # how much work the weight stands for (pages, ads)
    total: int | None = None  # how much work there is, once known
    done: int = 0
    total_is_bound: bool = False  # the total is an upper limit: show only `done`
    state: str = "waiting"  # waiting | running | done

    @property
    def share(self) -> float:
        if self.state == "done":
            return 1.0
        if not self.total:
            return 0.0
        return min(1.0, self.done / self.total)

    def set_total(self, total: int) -> None:
        """How much work the step has; its weight shrinks to fit."""
        self.total = max(0, total)
        if self.units:
            self.weight = min(self.weight, self.weight * self.total / self.units)
            self.units = self.total

    def finish(self) -> None:
        """Keep only the weight of the work actually done."""
        if self.state == "waiting":
            self.weight = 0.0
        elif self.total:
            self.weight *= min(1.0, self.done / self.total)
        self.state = "done"


class RunProgress:
    """The steps of one check and how far it is through them.

    ``plan`` maps a step key to ``(seconds, units)``: the most the step can
    take and how many requests that is. Steps not in ``plan`` weigh
    :data:`QUICK_STEP_SECONDS`; one mapped to None is not part of the check.
    """

    def __init__(
        self,
        run_id: str,
        started_at: datetime,
        plan: Mapping[str, tuple[float, int] | None] | None = None,
    ) -> None:
        self.run_id = run_id
        self.started_at = started_at
        plan = plan or {}
        self._steps = [
            _Step(key, label, *(plan.get(key) or (QUICK_STEP_SECONDS, None)))
            for key, label in STEPS if key not in plan or plan[key] is not None
        ]
        self._current = -1

    @property
    def step(self) -> _Step | None:
        return self._steps[self._current] if self._current >= 0 else None

    def start(self, key: str, total: int | None = None, *, total_is_bound: bool = False) -> None:
        """Begin step ``key``; the steps before it are over, run or not.

        Starting the current step again only sets its total.
        """
        index = next(i for i, s in enumerate(self._steps) if s.key == key)
        if index == self._current and total is not None:
            self._steps[index].set_total(total)
        if index <= self._current:
            return
        for step in self._steps[: index]:
            if step.state != "done":
                step.finish()
        self._current = index
        step = self._steps[index]
        step.state = "running"
        step.total_is_bound = total_is_bound
        if total is not None:
            step.set_total(total)

    def advance(self, n: int = 1) -> None:
        """``n`` more units of the current step's work are done."""
        if self.step is not None:
            self.step.done += n

    def drop(self, n: int) -> None:
        """``n`` units of the current step's work will not be done after all."""
        step = self.step
        if step is not None and step.total is not None:
            step.set_total(step.total - n)

    @property
    def fraction(self) -> float:
        """Share of the check done, 0..1; it never goes down."""
        total = sum(s.weight for s in self._steps)
        if total <= 0:
            return 0.0
        done = sum(s.weight * s.share for s in self._steps)
        return min(1.0, done / total)

    def snapshot(self, now: datetime) -> dict[str, Any]:
        """What the dashboard shows, as plain data in the chosen language."""
        step = self.step
        detail = ""
        if step is not None and step.total is not None:
            if step.total_is_bound:
                if step.done:
                    detail = plural(step.done, "{n} page read", "{n} pages read")
            elif step.total:
                detail = _("{done} of {total}", done=min(step.done, step.total), total=step.total)
        return {
            "run_id": self.run_id,
            "started_at": self.started_at.isoformat(),
            "elapsed_seconds": max(0, int((now - self.started_at).total_seconds())),
            "step": step.key if step else None,
            "label": _(step.label if step else "Starting"),
            "detail": detail,
            "step_number": self._current + 1 if step else 0,
            "steps": len(self._steps),
            "percent": int(self.fraction * 100),
        }
