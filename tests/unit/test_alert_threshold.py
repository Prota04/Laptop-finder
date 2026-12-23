"""The alert score of each profile: the one its best few percent reach."""

import pytest

from src.config import AppConfig
from src.services.alert_threshold import MIN_ADS, alert_score, alert_scores


class Scores:
    """Stands in for the storage: the same scores for every profile."""

    def __init__(self, scores):
        self.scores = sorted(scores, reverse=True)

    def current_final_scores(self, profile_name):
        return self.scores


def config(base, **notification) -> AppConfig:
    own = notification.pop("own", None)
    data = {**base, "notification": {**base["notification"], "minimum_score": 70, **notification}}
    data["profiles"] = [{**base["profiles"][0], "notify_min_score": own}]
    return AppConfig.model_validate(data)


@pytest.mark.parametrize("percent, score", [(5, 95), (1, 99), (0.1, 99), (10, 90), (100, 0)])
def test_the_best_percent_of_the_profiles_ads(base_config_dict, percent, score):
    cfg = config(base_config_dict, alert_best_percent=percent)
    storage = Scores(range(100))
    name = cfg.profiles[0].name
    assert alert_score(cfg, storage, name) == score
    assert sum(s >= score for s in storage.scores) == max(1, percent)
    assert alert_scores(cfg, storage) == {name: score}


def test_a_weak_and_a_strong_profile_announce_the_same_share(base_config_dict):
    cfg = config(base_config_dict)  # 5% by default
    name = cfg.profiles[0].name
    for scores in ([40 + i / 10 for i in range(200)], [70 + i / 10 for i in range(200)]):
        threshold = alert_score(cfg, Scores(scores), name)
        assert sum(s >= threshold for s in scores) == 10


def test_what_comes_before_the_share(base_config_dict):
    many, few = Scores(range(100)), Scores(range(MIN_ADS - 1))
    name = base_config_dict["profiles"][0]["name"]
    assert alert_score(config(base_config_dict, own=66), many, name) == 66  # the profile's own
    assert alert_score(config(base_config_dict), few, name) == 70  # too few ads to tell
    assert alert_score(config(base_config_dict, alert_best_percent=0), many, name) == 70  # turned off


def test_unreadable_scores_leave_the_minimum(base_config_dict):
    cfg = config(base_config_dict)
    assert alert_score(cfg, object(), cfg.profiles[0].name) == 70


@pytest.mark.parametrize("percent", [101, -5])
def test_a_share_that_makes_no_sense_is_refused(base_config_dict, percent):
    with pytest.raises(ValueError):
        config(base_config_dict, alert_best_percent=percent)
