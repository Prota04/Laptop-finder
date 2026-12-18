"""scripts/update_benchmarks.py: PassMark's lists -> data/benchmarks.json.

Offline: the lists are small saved pages in tests/fixtures/benchmarks/.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "benchmarks"
CPU_HTML = FIXTURES / "cpu_list.html"
GPU_HTML = FIXTURES / "gpu_list.html"


def _load_script():
    spec = importlib.util.spec_from_file_location("update_benchmarks", ROOT / "scripts" / "update_benchmarks.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["update_benchmarks"] = module
    spec.loader.exec_module(module)
    return module


sync = _load_script()


@pytest.fixture
def small_lists(monkeypatch):
    """The fixtures hold a few dozen rows, not thousands."""
    monkeypatch.setattr(sync, "MIN_CPUS", 5)
    monkeypatch.setattr(sync, "MIN_GPUS", 5)


def build(**kwargs):
    return sync.build_dataset(CPU_HTML.read_text(), GPU_HTML.read_text(),
                              generated_at=datetime(2026, 12, 15, tzinfo=timezone.utc),
                              min_cpus=5, min_gpus=5, **kwargs)


class TestParsing:
    def test_rows(self):
        rows = sync.parse_list(CPU_HTML.read_text(), "cpu")
        assert rows[0] == sync.Entry("Intel Core i5-8250U @ 1.60GHz", 5781)  # "5,781"
        assert "Intel Atom 230 @ 1.60GHz" not in {r.name for r in rows}      # score "NA"

    def test_upper_case_markup(self):
        rows = sync.parse_list(GPU_HTML.read_text(), "gpu")
        assert sync.Entry("GeForce RTX 4060 Laptop GPU", 17311) in rows

    def test_a_page_without_the_table(self):
        assert sync.parse_list("<html><body><h1>403 Forbidden</h1></body></html>", "cpu") == []


class TestDataset:
    def test_shape(self):
        data = build()
        meta = data["meta"]
        assert meta["source"] == "passmark"
        assert meta["generated_at"] == "2026-12-15T00:00:00Z"
        assert meta["cpu_ceiling_raw"] == 34937 and meta["gpu_ceiling_raw"] == 27018
        assert meta["exponent"] == 0.85
        assert meta["cpu_count"] == len(data["cpus"]) and meta["gpu_count"] == len(data["gpus"])

    def test_names_take_the_apps_spelling(self):
        cpus, gpus = build()["cpus"], build()["gpus"]
        for key in ("intel core i5-8250u", "amd ryzen 7 8845hs", "apple m1 pro", "intel n4500",
                    "intel n5030", "intel n305", "qualcomm snapdragon x elite x1e78100"):
            assert key in cpus, key
        for key in ("nvidia geforce rtx 4060 laptop gpu", "nvidia geforce rtx 4060",
                    "nvidia geforce gtx 1650 laptop gpu", "nvidia geforce gtx 1650 max-q",
                    "intel iris xe", "intel uhd 620", "intel hd 520", "amd radeon 780m",
                    "nvidia rtx 2000 ada laptop gpu", "nvidia t1200 laptop gpu"):
            assert key in gpus, key

    def test_laptop_and_desktop_gpus_stay_apart(self):
        gpus = build()["gpus"]
        assert gpus["nvidia geforce rtx 4060 laptop gpu"] < gpus["nvidia geforce rtx 4060"]

    def test_power_curve(self):
        cpus = build()["cpus"]
        assert cpus["amd ryzen ai 9 hx 370"] == 100.0                        # the ceiling
        assert cpus["intel core i5-8250u"] == round(100 * (5781 / 34937) ** 0.85, 1)

    def test_faster_than_the_ceiling_stays_at_100(self):
        data = build()
        assert data["cpus"]["intel core ultra 9 285hx"] == 100.0
        assert data["gpus"]["nvidia geforce rtx 5090 laptop gpu"] == 100.0
        assert all(0.0 <= v <= 100.0 for table in ("cpus", "gpus") for v in data[table].values())

    @pytest.mark.parametrize(("raw", "expected"), [(0, 0.0), (34937, 100.0), (10 ** 6, 100.0)])
    def test_scale(self, raw, expected):
        assert sync.scale(raw, 34937) == expected

    def test_the_plain_row_beats_a_pro_variant(self):
        cpus = build()["cpus"]
        assert cpus["amd ryzen 3 7330u"] == sync.scale(9963, 34937)          # not the PRO 11,949
        assert cpus["amd ryzen 5 5650u"] == sync.scale(13739, 34937)         # only the PRO is listed

    def test_core_count_variants_are_averaged(self):
        assert build()["cpus"]["apple m1 pro"] == sync.scale((17172 + 21935) / 2, 34937)

    def test_the_laptop_build_wins(self):
        assert build()["cpus"]["apple a18 pro"] == sync.scale(11806, 34937)  # "(MacBook Neo)"

    def test_rows_that_name_no_chip_are_dropped(self):
        cpus = build()["cpus"]
        assert cpus["apple m1"] == sync.scale(14119, 34937)                  # not the virtual machine
        assert not any(k.startswith(("virtual", "-")) for k in cpus)

    def test_a_trailing_gpu_word_is_a_variant(self):
        assert build()["gpus"]["intel arc"] == sync.scale(5480, 27018)       # not "Intel Arc GPU"

    def test_a_short_list_is_refused(self):
        with pytest.raises(sync.SyncError, match="CPUs"):
            sync.build_dataset(CPU_HTML.read_text(), GPU_HTML.read_text())  # default: 1000 CPUs

    def test_a_list_without_its_ceiling_part_is_refused(self, monkeypatch):
        monkeypatch.setattr(sync, "GPU_CEILING_MODEL", "nvidia geforce rtx 9090 laptop gpu")
        with pytest.raises(sync.SyncError, match="ceiling"):
            build()


class TestWriting:
    def test_writes_the_file(self, tmp_path, small_lists, capsys):
        out = tmp_path / "benchmarks.json"
        assert sync.main(["--from-html", str(CPU_HTML), str(GPU_HTML), "--output", str(out)]) == 0
        data = json.loads(out.read_text())
        assert data["cpus"]["intel core i5-1235u"] == sync.scale(12375, 34937)
        report = capsys.readouterr().out
        assert "Intel Core i5-1235U" in report and "wrote" in report

    def test_dry_run_writes_nothing(self, tmp_path, small_lists):
        out = tmp_path / "benchmarks.json"
        assert sync.main(["--from-html", str(CPU_HTML), str(GPU_HTML), "--output", str(out), "--dry-run"]) == 0
        assert not out.exists()

    def test_bad_input_leaves_the_old_file(self, tmp_path, capsys):
        out = tmp_path / "benchmarks.json"
        out.write_text('{"old": true}')
        blocked = tmp_path / "blocked.html"
        blocked.write_text("<html><body>403 Forbidden</body></html>")
        assert sync.main(["--from-html", str(blocked), str(GPU_HTML), "--output", str(out)]) == 1
        assert out.read_text() == '{"old": true}'
        assert "left unchanged" in capsys.readouterr().err

    def test_a_failed_write_leaves_the_old_file(self, tmp_path, monkeypatch):
        out = tmp_path / "benchmarks.json"
        out.write_text('{"old": true}')

        def broken_dump(*args, **kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(sync.json, "dump", broken_dump)
        with pytest.raises(OSError):
            sync.write_atomic(out, {"cpus": {}, "gpus": {}})
        assert out.read_text() == '{"old": true}'
        assert [p.name for p in tmp_path.iterdir()] == ["benchmarks.json"]  # no temporary file left


class TestFetching:
    @staticmethod
    def client(answer):
        return httpx.Client(transport=httpx.MockTransport(answer))

    def test_an_error_status_is_not_retried(self):
        asked = []

        def forbidden(request):
            asked.append(request.url)
            return httpx.Response(403)

        with pytest.raises(sync.SyncError, match="HTTP 403"):
            sync.fetch("https://example.invalid/cpu-list/all", self.client(forbidden))
        assert len(asked) == 1

    def test_an_unreachable_site_is_a_sync_error(self):
        def down(request):
            raise httpx.ConnectError("connection refused", request=request)

        with pytest.raises(sync.SyncError, match="could not reach"):
            sync.fetch("https://example.invalid/cpu-list/all", self.client(down))

    def test_the_user_agent_names_the_app(self):
        assert sync.USER_AGENT.startswith("OLX-Laptop-Deal-Tracker/")
