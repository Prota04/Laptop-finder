"""Shared pytest fixtures for the OLX Laptop Deal Tracker test suite."""

from __future__ import annotations


import json
import sys
from pathlib import Path

import pytest

# Make ``src`` importable regardless of how pytest is invoked.
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# A copy of the shipped config.json: the dashboard rewrites the live one.
REPO_CONFIG = ROOT / "tests" / "fixtures" / "config.json"


@pytest.fixture(autouse=True)
def _english():
    """Texts are in English again after a test that chose another language."""
    yield
    from src.utils import i18n

    i18n.use("en")


def _minimal_profiles() -> list[dict]:
    return [
        {
            "name": "Best Value Laptop",
            "active": True,
            "filters": {"price_max": 900, "ram_min_gb": 16},
            "weights": {"price_value": 35, "cpu_score": 20},
        }
    ]


@pytest.fixture()
def base_config_dict() -> dict:
    """A small but complete valid config dict (deep-copied per test)."""
    return {
        "app_name": "Test Tracker",
        "version": "0.0.1",
        "check_interval_minutes": 10,
        "currency": "BAM",
        "timezone": "Europe/Sarajevo",
        "database": {"path": "data/test.db"},
        "sources": [
            {
                "name": "olx_ba",
                "adapter_type": "olx",
                "enabled": True,
                "base_url": "https://www.olx.ba",
                "currency": "BAM",
                "target_shipping_country": "BA",
            }
        ],
        "exchange_rates": {"base_currency": "EUR", "rates": {"EUR": 1.0, "BAM": 0.51129}},
        "customs": {"enabled": True, "destination_country": "BA"},
        "scoring": {"default_profile": "Best Value Laptop"},
        "notification": {"enabled": True, "channels": ["console"]},
        "profiles": _minimal_profiles(),
    }


@pytest.fixture()
def write_config(tmp_path):
    """Return a helper that writes a config dict to tmp_path/config.json."""

    def _write(data: dict, name: str = "config.json") -> Path:
        path = tmp_path / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    return _write


@pytest.fixture(scope="session")
def repo_config_path() -> Path:
    """Path to a copy of the shipped config.json (schema regression target)."""
    assert REPO_CONFIG.is_file(), "tests/fixtures/config.json missing"
    return REPO_CONFIG
