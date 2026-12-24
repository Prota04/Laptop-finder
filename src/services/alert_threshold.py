"""The score from which an ad is worth an alert, for each profile.

One fixed score does not mean the same in every profile: a budget with many
strong laptops has a third of its ads above 70, one for cheap laptops none
(December 2026: 44% of Programming's, none of Student Basic's). So the score
is the one a profile's best ads reach: ``notification.alert_best_percent`` of
them. A profile's own ``notify_min_score`` counts above it, and
``notification.minimum_score`` stands in for profiles with too few ads to tell.
"""

from __future__ import annotations

import logging
import math
from typing import Any

from src.config import AppConfig

__all__ = ["MIN_ADS", "alert_score", "alert_scores"]

log = logging.getLogger(__name__)

#: Scored ads a profile needs before its best few percent say anything.
MIN_ADS = 40


def alert_score(config: AppConfig, storage: Any, profile_name: str) -> float:
    """The score from which ``profile_name``'s ads are announced."""
    profile = config.get_profile(profile_name)
    if profile is not None and profile.notify_min_score is not None:
        return profile.notify_min_score
    percent = config.notification.alert_best_percent
    if percent > 0:
        try:
            scores = storage.current_final_scores(profile_name)
        except Exception as exc:  # defensive: the fixed score still works
            log.warning("scores of %s unreadable, using the minimum score: %s", profile_name, exc)
            scores = []
        if len(scores) >= MIN_ADS:
            return scores[math.ceil(len(scores) * percent / 100) - 1]
    return config.notification.minimum_score


def alert_scores(config: AppConfig | None, storage: Any) -> dict[str, float]:
    """:func:`alert_score` of every profile."""
    return {p.name: alert_score(config, storage, p.name) for p in config.profiles} if config is not None else {}
