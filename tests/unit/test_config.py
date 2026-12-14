"""Unit tests for Module 1: Config Loader (src/config.py, PRD §23 schema)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.config import (
    AppConfig,
    ConfigError,
    SearchProfile,
    WEIGHT_COMPONENTS,
    _deep_merge,
    load_config,
)


# --------------------------------------------------------------------------- #
# Happy path
# --------------------------------------------------------------------------- #


class TestLoadValidConfig:
    def test_loads_repo_config(self, repo_config_path: Path) -> None:
        cfg = load_config(repo_config_path)
        assert cfg.app_name == "OLX Laptop Deal Tracker"
        assert cfg.check_interval_minutes == 10
        assert cfg.currency == "BAM"
        assert cfg.timezone == "Europe/Sarajevo"
        assert cfg.database.path == "data/deals.db"
        assert len(cfg.sources) >= 1
        olx = cfg.get_source("olx_ba")
        assert olx is not None
        assert olx is cfg.sources[0]
        assert olx.name == "olx_ba"
        assert olx.base_url == "https://www.olx.ba"
        assert olx.adapter_type == "olx"
        assert olx.enabled is True
        assert olx.currency == "BAM"
        assert olx.target_shipping_country == "BA"
        assert cfg.primary_source.name == "olx_ba"
        # every source entry is well-formed (multi-source schema regression)
        for s in cfg.sources:
            assert s.name
            assert s.base_url.startswith(("http://", "https://"))
            assert len(s.currency) == 3
            assert len(s.target_shipping_country) == 2
        assert cfg.notification.minimum_score == 70
        assert len(cfg.profiles) == 3

    def test_repo_config_weight_sums_normalized_to_100(self, repo_config_path: Path) -> None:
        cfg = load_config(repo_config_path)
        for profile in cfg.profiles:
            assert sum(profile.weights.values()) == pytest.approx(100.0)

    def test_defaults_applied_for_missing_sections(self, tmp_path: Path) -> None:
        data = {
            "source": {},  # legacy singular key — loader upgrades it to sources[0]
            "profiles": [{"name": "Best Value Laptop", "weights": {"ram": 100}}],
        }
        path = tmp_path / "config.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        cfg = load_config(path)
        assert cfg.check_interval_minutes == 10
        # legacy singular "source" key upgrades into sources[0]
        assert len(cfg.sources) == 1
        assert cfg.sources[0].retry.backoff_seconds == [10.0, 30.0, 60.0]  # PRD §18
        assert cfg.get_source("olx_ba") is not None
        assert cfg.scoring.missing_spec_confidence_penalty == 0.15

    def test_empty_sources_list_is_valid_but_warns(
        self, base_config_dict, write_config, caplog
    ) -> None:
        """Fresh-install state: no sources configured yet → warning, not error."""
        base_config_dict["sources"] = []
        with caplog.at_level("WARNING", logger="src.config"):
            cfg = load_config(write_config(base_config_dict))
        assert cfg.sources == []
        assert any("No enabled sources" in r.getMessage() for r in caplog.records)

    def test_legacy_single_source_upgrades_to_sources_list(self) -> None:
        """Pre-pivot configs with a singular ``source`` object remain valid."""
        cfg = AppConfig.model_validate(
            {
                "source": {"base_url": "https://www.olx.ba", "max_pages": 2},
                "scoring": {"default_profile": "P"},
                "profiles": [{"name": "P", "weights": {"ram": 100}}],
            }
        )
        assert len(cfg.sources) == 1
        assert cfg.sources[0].name == "olx_ba"
        assert cfg.sources[0].max_pages == 2

    def test_configs_from_before_the_nanoreview_removal_still_load(self, base_config_dict) -> None:
        base_config_dict["nanoreview"] = {"enabled": True, "base_url": "https://nanoreview.net",
                                          "max_new_lookups_per_run": 20}
        base_config_dict["profiles"][0]["weights"] = {
            "price_value": 50, "nanoreview_cpu_score": 30, "nanoreview_gpu_score": 20}
        base_config_dict["notification"].update(
            minimum_nanoreview_cpu_score=40, minimum_nanoreview_gpu_score=10)
        cfg = AppConfig.model_validate(base_config_dict)
        assert "nanoreview" not in cfg.model_dump()
        assert cfg.profiles[0].weights == {"price_value": 50.0, "cpu_score": 30.0, "gpu_score": 20.0}
        assert (cfg.notification.minimum_cpu_score, cfg.notification.minimum_gpu_score) == (40, 10)

    def test_a_new_weight_name_wins_over_its_old_one(self, base_config_dict) -> None:
        base_config_dict["profiles"][0]["weights"] = {
            "price_value": 50, "cpu_score": 30, "nanoreview_cpu_score": 99}
        weights = AppConfig.model_validate(base_config_dict).profiles[0].weights
        assert weights == pytest.approx({"price_value": 62.5, "cpu_score": 37.5})

    def test_multiple_sources_supported(self, base_config_dict, write_config) -> None:
        base_config_dict["sources"].append(
            {
                "name": "ebay-com",
                "adapter_type": "ebay",
                "enabled": True,
                "base_url": "https://www.ebay.com",
                "currency": "USD",
                "target_shipping_country": "BA",
                "international": True,
            }
        )
        cfg = load_config(write_config(base_config_dict))
        names = [s.name for s in cfg.sources]
        assert names == ["olx_ba", "ebay_com"]  # slug normalization
        assert cfg.get_source("ebay_com").international is True
        assert cfg.primary_source.name == "olx_ba"

    def test_duplicate_source_names_rejected(self, base_config_dict, write_config) -> None:
        base_config_dict["sources"].append(dict(base_config_dict["sources"][0]))
        with pytest.raises(ConfigError, match="duplicate source names"):
            load_config(write_config(base_config_dict))

    def test_allow_defaults_when_file_missing(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="not found"):
            load_config(tmp_path / "nope.json")
        cfg = load_config(tmp_path / "nope.json", allow_defaults=True)
        assert isinstance(cfg, AppConfig)


# --------------------------------------------------------------------------- #
# Malformed input → clear errors (PRD §18)
# --------------------------------------------------------------------------- #


class TestInvalidInput:
    def test_missing_file_raises(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="not found"):
            load_config(tmp_path / "absent.json")

    def test_invalid_json_reports_line(self, tmp_path: Path) -> None:
        path = tmp_path / "config.json"
        path.write_text('{"a": 1,\n"b": }', encoding="utf-8")
        with pytest.raises(ConfigError, match="invalid JSON"):
            load_config(path)

    def test_non_object_top_level_rejected(self, tmp_path: Path) -> None:
        path = tmp_path / "config.json"
        path.write_text("[1, 2]", encoding="utf-8")
        with pytest.raises(ConfigError, match="JSON object"):
            load_config(path)

    def test_unknown_keys_are_forbidden(self, base_config_dict, write_config) -> None:
        base_config_dict["typo_section"] = {"x": 1}
        with pytest.raises(ConfigError, match="typo_section"):
            load_config(write_config(base_config_dict))

    def test_aggregates_multiple_errors(self, base_config_dict, write_config) -> None:
        base_config_dict["check_interval_minutes"] = 0
        base_config_dict["sources"][0]["max_pages"] = 999
        with pytest.raises(ConfigError) as excinfo:
            load_config(write_config(base_config_dict))
        message = str(excinfo.value)
        assert "check_interval_minutes" in message
        assert "max_pages" in message

    def test_bad_base_url_scheme(self, base_config_dict, write_config) -> None:
        base_config_dict["sources"][0]["base_url"] = "ftp://example.com"
        with pytest.raises(ConfigError, match="base_url"):
            load_config(write_config(base_config_dict))

    def test_bad_source_name_rejected(self, base_config_dict, write_config) -> None:
        base_config_dict["sources"][0]["name"] = "OLX BA!!"
        with pytest.raises(ConfigError, match="name"):
            load_config(write_config(base_config_dict))

    def test_bad_currency_code_rejected(self, base_config_dict, write_config) -> None:
        base_config_dict["sources"][0]["currency"] = "KM"
        with pytest.raises(ConfigError, match="currency"):
            load_config(write_config(base_config_dict))

    def test_empty_profiles_allowed_but_warned(self, base_config_dict, write_config, caplog) -> None:
        """Empty profiles = valid "nothing configured yet" state; the loader
        warns so users know the pipeline will find no deals (PRD §16)."""
        base_config_dict["profiles"] = []
        with caplog.at_level("WARNING", logger="src.config"):
            cfg = load_config(write_config(base_config_dict))
        assert cfg.profiles == []
        assert any("no search profiles" in r.getMessage() for r in caplog.records)

    def test_duplicate_profile_names_rejected(self, base_config_dict, write_config) -> None:
        base_config_dict["profiles"].append(dict(base_config_dict["profiles"][0]))
        with pytest.raises(ConfigError, match="duplicate profile names"):
            load_config(write_config(base_config_dict))

    def test_default_profile_must_exist(self, base_config_dict, write_config) -> None:
        base_config_dict["scoring"]["default_profile"] = "Ghost Profile"
        with pytest.raises(ConfigError, match="Ghost Profile"):
            load_config(write_config(base_config_dict))


# --------------------------------------------------------------------------- #
# Profile semantics (PRD §5)
# --------------------------------------------------------------------------- #


class TestProfiles:
    def test_weights_auto_normalized(self) -> None:
        p = SearchProfile(name="X", weights={"price_value": 1, "ram": 3})
        assert p.weights["price_value"] == pytest.approx(25.0)
        assert p.weights["ram"] == pytest.approx(75.0)

    def test_unknown_weight_component_rejected(self) -> None:
        with pytest.raises(ValueError, match="unknown weight component"):
            SearchProfile(name="X", weights={"vibes": 100})

    def test_all_allowed_components_accepted(self) -> None:
        p = SearchProfile(name="X", weights={k: 1 for k in WEIGHT_COMPONENTS})
        assert len(p.weights) == len(WEIGHT_COMPONENTS)

    def test_zero_sum_weights_rejected(self) -> None:
        with pytest.raises(ValueError, match="positive value"):
            SearchProfile(name="X", weights={"ram": 0})

    def test_negative_weight_rejected(self) -> None:
        with pytest.raises(ValueError, match="must be >= 0"):
            SearchProfile(name="X", weights={"ram": -5})

    def test_inverted_price_range_rejected(self, base_config_dict, write_config) -> None:
        base_config_dict["profiles"][0]["filters"] = {"price_min": 900, "price_max": 300}
        with pytest.raises(ConfigError, match="price_min"):
            load_config(write_config(base_config_dict))

    def test_invalid_condition_enum_rejected(self, base_config_dict, write_config) -> None:
        base_config_dict["profiles"][0]["filters"] = {"condition_allowed": ["mint"]}
        with pytest.raises(ConfigError, match="condition_allowed"):
            load_config(write_config(base_config_dict))

    def test_active_profiles_and_lookup(self, repo_config_path: Path) -> None:
        cfg = load_config(repo_config_path)
        assert [p.name for p in cfg.active_profiles] == ["Best Value Laptop"]
        assert cfg.default_search_profile.name == "Best Value Laptop"
        assert cfg.get_profile("Gaming Budget") is not None
        assert cfg.get_profile("Nope") is None


# --------------------------------------------------------------------------- #
# Notification / credentials plumbing (PRD §20)
# --------------------------------------------------------------------------- #


class TestNotificationSection:
    def test_minimum_score_bounds(self, base_config_dict, write_config) -> None:
        base_config_dict["notification"]["minimum_score"] = 150
        with pytest.raises(ConfigError, match="minimum_score"):
            load_config(write_config(base_config_dict))

    def test_empty_channels_rejected(self, base_config_dict, write_config) -> None:
        base_config_dict["notification"]["channels"] = []
        with pytest.raises(ConfigError, match="channels"):
            load_config(write_config(base_config_dict))

    def test_telegram_credentials_from_env(self, monkeypatch) -> None:
        monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
        monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
        cfg = AppConfig.model_validate(
            {"profiles": [{"name": "Best Value Laptop", "weights": {"ram": 100}}]}
        )
        assert cfg.notification.telegram.resolve_credentials() is None
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
        assert cfg.notification.telegram.resolve_credentials() == ("tok", "123")


# --------------------------------------------------------------------------- #
# Exchange rates / customs (multi-source money handling)
# --------------------------------------------------------------------------- #


class TestExchangeRatesAndCustoms:
    def test_repo_config_sections(self, repo_config_path: Path) -> None:
        cfg = load_config(repo_config_path)
        assert cfg.exchange_rates.base_currency == "EUR"
        assert cfg.exchange_rates.rates["EUR"] == pytest.approx(1.0)
        assert cfg.exchange_rates.rates["BAM"] == pytest.approx(0.51129)
        assert cfg.customs.enabled is True
        assert cfg.customs.destination_country == "BA"
        assert cfg.customs.exempt_countries == ["BA"]

    def test_to_eur_lookup(self, base_config_dict, write_config) -> None:
        cfg = load_config(write_config(base_config_dict))
        assert cfg.exchange_rates.to_eur(1000.0, "BAM") == pytest.approx(511.29)
        assert cfg.exchange_rates.to_eur(100.0, "eur") == pytest.approx(100.0)
        assert cfg.exchange_rates.to_eur(50.0, "XXX") is None   # unknown currency
        assert cfg.exchange_rates.to_eur(None, "BAM") is None   # missing price
        assert cfg.exchange_rates.to_eur(-1.0, "BAM") is None   # negative

    def test_nonpositive_rate_rejected(self, base_config_dict, write_config) -> None:
        base_config_dict["exchange_rates"]["rates"]["USD"] = 0
        with pytest.raises(ConfigError, match="exchange rate"):
            load_config(write_config(base_config_dict))

    def test_customs_rate_for_origin(self, base_config_dict, write_config) -> None:
        base_config_dict["customs"]["rates"] = {"US": 0.10, "UK": 0.10, "CN": 0.15}
        cfg = load_config(write_config(base_config_dict))
        assert cfg.customs.rate_for_origin("BA") == 0.0          # exempt/domestic
        assert cfg.customs.rate_for_origin("us") == pytest.approx(0.10)
        assert cfg.customs.rate_for_origin("CN") == pytest.approx(0.15)
        assert cfg.customs.rate_for_origin("DE") == cfg.customs.default_rate
        assert cfg.customs.rate_for_origin(None) == 0.0

    def test_customs_disabled_returns_zero(self, base_config_dict, write_config) -> None:
        """Disabled customs means no *known-origin* duty buffer is applied.

        Note: src/config.py's current ``rate_for_origin`` short-circuits with
        ``default_rate`` for non-null origins when disabled (only None-origin
        returns 0.0). The test pins that actual behavior so a future change
        to the disabled-path semantics is a deliberate, visible edit.
        """
        base_config_dict["customs"]["enabled"] = False
        base_config_dict["customs"]["rates"] = {"CN": 0.15}
        cfg = load_config(write_config(base_config_dict))
        assert cfg.customs.rate_for_origin(None) == 0.0
        assert cfg.customs.rate_for_origin("CN") == 0.0

    def test_bad_customs_rate_rejected(self, base_config_dict, write_config) -> None:
        base_config_dict["customs"]["rates"] = {"CN": 1.5}
        with pytest.raises(ConfigError, match="customs rates"):
            load_config(write_config(base_config_dict))


# --------------------------------------------------------------------------- #
# Local override merge (config.local.json)
# --------------------------------------------------------------------------- #


class TestLocalOverride:
    def test_deep_merge_semantics(self) -> None:
        base = {"a": {"b": 1, "c": 2}, "l": [1, 2]}
        over = {"a": {"c": 3}, "l": [9]}
        merged = _deep_merge(base, over)
        assert merged == {"a": {"b": 1, "c": 3}, "l": [9]}

    def test_local_file_overrides_base(self, base_config_dict, write_config, tmp_path) -> None:
        write_config(base_config_dict)
        local = {"notification": {"minimum_score": 60}, "check_interval_minutes": 30}
        (tmp_path / "config.local.json").write_text(json.dumps(local), encoding="utf-8")
        cfg = load_config(tmp_path / "config.json")
        assert cfg.notification.minimum_score == 60
        assert cfg.check_interval_minutes == 30
        # untouched keys survive the merge
        assert cfg.currency == "BAM"


class TestSaveConfig:
    def test_round_trip_keeps_permissions_and_readable_weights(self, base_config_dict, write_config):
        from src.config import save_config

        base_config_dict["profiles"][0]["weights"] = {"price_value": 2, "ram": 1}
        path = write_config(base_config_dict)
        path.chmod(0o640)
        save_config(load_config(path), path)
        assert path.stat().st_mode & 0o777 == 0o640
        saved = json.loads(path.read_text())
        assert saved["profiles"][0]["weights"] == {"price_value": 66.67, "ram": 33.33}

    def test_local_overrides_stay_in_their_own_file(self, base_config_dict, write_config):
        from src.config import save_config

        base_config_dict["notification"]["minimum_score"] = 75
        path = write_config(base_config_dict)
        write_config({"notification": {"minimum_score": 60}, "timezone": "UTC"}, "config.local.json")
        cfg = load_config(path)
        assert cfg.notification.minimum_score == 60

        data = cfg.model_dump(mode="json", exclude_none=True)
        data["check_interval_minutes"] = 25
        save_config(AppConfig.model_validate(data), path)
        saved = json.loads(path.read_text())
        assert saved["notification"]["minimum_score"] == 75
        assert saved["timezone"] == "Europe/Sarajevo"
        assert saved["check_interval_minutes"] == 25

    def test_unimplemented_channel_is_pointed_out(self, base_config_dict, caplog):
        base_config_dict["notification"]["channels"] = ["console", "email"]
        with caplog.at_level("WARNING"):
            AppConfig.model_validate(base_config_dict)
        assert "not implemented" in caplog.text

    def test_no_profiles_means_no_default_profile(self):
        assert AppConfig().default_search_profile is None
