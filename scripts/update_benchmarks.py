#!/usr/bin/env python3
"""Rebuild ``data/benchmarks.json`` from PassMark's CPU and GPU lists.

Reads PassMark's two catalog pages (CPU Mark and G3D Mark for every part they
list), reduces each name to the key the app looks it up under
(:func:`src.services.hardware_benchmarks.name_key`), and scales the raw scores
to 0-100 against a top mobile flagship:

    score = min(100, round(100 * (raw / ceiling) ** EXPONENT, 1))

A part as fast as the flagship scores 100, and faster ones stay at 100. The
gentle curve spreads the mid-range U and H chips most ads have across the
middle of the scale instead of bunching them near the bottom, as a straight
line against desktop parts would.

The app reads the file at run time and never contacts PassMark: run this
script now and then (PassMark adds new parts every week) and commit the file.

    python scripts/update_benchmarks.py                 # fetch and write
    python scripts/update_benchmarks.py --dry-run       # fetch, print, write nothing
    python scripts/update_benchmarks.py --from-html cpu.html gpu.html

The existing file is replaced only after both lists were read in full: a
failed request, a blocked one, or a list much shorter than usual leaves it
untouched.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean, quantiles
from typing import Any, Iterable, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import httpx  # noqa: E402
from bs4 import BeautifulSoup  # noqa: E402

from src.config import DEFAULT_USER_AGENT  # noqa: E402
from src.services.hardware_benchmarks import HardwareKind, lookup_keys, name_key  # noqa: E402

# "cpu_list.php" now redirects to Intel's tab only; "all" has every vendor.
CPU_LIST_URL = "https://www.cpubenchmark.net/cpu-list/all"
GPU_LIST_URL = "https://www.videocardbenchmark.net/gpu_list.php"
DEFAULT_OUTPUT = REPO_ROOT / "data" / "benchmarks.json"

#: The parts that score 100 (by lookup key): flagships of the laptops most
#: ads offer. Faster parts are capped at 100.
CPU_CEILING_MODEL = "amd ryzen ai 9 hx 370"
GPU_CEILING_MODEL = "nvidia geforce rtx 4090 laptop gpu"
#: Below 1, the curve lifts the middle of the scale.
EXPONENT = 0.85

#: Fewer rows than this means the page changed or was cut short.
MIN_CPUS = 1000
MIN_GPUS = 500

USER_AGENT = DEFAULT_USER_AGENT
REQUEST_TIMEOUT_SECONDS = 60.0
PAUSE_BETWEEN_REQUESTS_SECONDS = 5.0

#: Printed after a run, to check the scale on chips common in ads.
SAMPLE_CPUS = (
    "Intel Core i5-8250U", "Intel Core i5-8350U", "Intel Core i5-1135G7", "Intel Core i5-1235U",
    "AMD Ryzen 5 5500U", "AMD Ryzen 5 5600H", "AMD Ryzen 7 8845HS", "Apple M1",
)
SAMPLE_GPUS = (
    "Intel Iris Xe Graphics", "NVIDIA GeForce GTX 1650 Laptop",
    "NVIDIA GeForce RTX 3060 Laptop", "NVIDIA GeForce RTX 4060 Laptop",
)


class SyncError(Exception):
    """The lists could not be read well enough to replace the dataset."""


@dataclass(frozen=True)
class Entry:
    """One row of a PassMark list."""

    name: str
    raw: int


# --------------------------------------------------------------------------- #
# Reading the lists
# --------------------------------------------------------------------------- #


def parse_list(html: str, kind: HardwareKind) -> list[Entry]:
    """The (name, raw score) rows of a PassMark list page. Rows are
    ``<tr id="cpu123">`` / ``<tr id="gpu123">``: the name, then the score."""
    soup = BeautifulSoup(html, "html.parser")
    entries: list[Entry] = []
    for row in soup.find_all("tr", id=re.compile(rf"^{kind}\d+$")):
        cells = row.find_all("td")
        if len(cells) < 2:
            continue
        name = cells[0].get_text(" ", strip=True)
        raw = re.sub(r"[,\s]", "", cells[1].get_text())
        if name and raw.isdigit() and int(raw) > 0:
            entries.append(Entry(name, int(raw)))
    return entries


#: Rows that name no chip: runs inside a virtual machine, and names with an
#: "@" in them, which the site's email protection replaced.
_NOT_A_CHIP_RE = re.compile(r"\bvirtual\b|\[email", re.IGNORECASE)


def raw_scores(entries: Iterable[Entry], kind: HardwareKind) -> dict[str, float]:
    """Raw score per lookup key. Where several rows share a key, a laptop build
    wins, then plain rows, then variants (PRO, core count, memory size); rows
    of the same standing are averaged."""
    groups: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for entry in entries:
        if _NOT_A_CHIP_RE.search(entry.name):
            continue
        found = name_key(kind, entry.name)
        if found is None or not found.key[:1].isalpha():
            continue  # "- 8 Core 0 MHz", "100-000000575": unnamed or engineering samples
        if kind == "cpu" and not re.search(r"\d", found.key):
            continue  # a CPU without a model number names no chip
        standing = 0 if found.laptop_build else 2 if found.qualified else 1
        groups[found.key].append((standing, entry.raw))
    table: dict[str, float] = {}
    for key, rows in groups.items():
        best = min(standing for standing, _ in rows)
        table[key] = mean(raw for standing, raw in rows if standing == best)
    return table


def scale(raw: float, ceiling: float, exponent: float = EXPONENT) -> float:
    """``raw`` on the 0-100 laptop scale: 100 at ``ceiling``, never above."""
    return min(100.0, round(100.0 * (max(raw, 0.0) / ceiling) ** exponent, 1))


def build_dataset(
    cpu_html: str,
    gpu_html: str,
    *,
    generated_at: datetime | None = None,
    min_cpus: int | None = None,
    min_gpus: int | None = None,
) -> dict[str, Any]:
    """The contents of ``benchmarks.json``. Raises :class:`SyncError` when a
    list is too short or lacks its ceiling part."""
    min_cpus = MIN_CPUS if min_cpus is None else min_cpus
    min_gpus = MIN_GPUS if min_gpus is None else min_gpus
    cpu_rows, gpu_rows = parse_list(cpu_html, "cpu"), parse_list(gpu_html, "gpu")
    if len(cpu_rows) < min_cpus:
        raise SyncError(f"only {len(cpu_rows)} CPUs read (expected at least {min_cpus}): "
                        "the page was blocked, cut short or changed")
    if len(gpu_rows) < min_gpus:
        raise SyncError(f"only {len(gpu_rows)} GPUs read (expected at least {min_gpus}): "
                        "the page was blocked, cut short or changed")
    cpu_raw, gpu_raw = raw_scores(cpu_rows, "cpu"), raw_scores(gpu_rows, "gpu")
    for table, model in ((cpu_raw, CPU_CEILING_MODEL), (gpu_raw, GPU_CEILING_MODEL)):
        if model not in table:
            raise SyncError(f"the ceiling part {model!r} is not in the list")
    cpu_ceiling, gpu_ceiling = cpu_raw[CPU_CEILING_MODEL], gpu_raw[GPU_CEILING_MODEL]
    stamp = (generated_at or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return {
        "meta": {
            "source": "passmark",
            "generated_at": stamp.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            "cpu_list_url": CPU_LIST_URL,
            "gpu_list_url": GPU_LIST_URL,
            "cpu_ceiling_model": CPU_CEILING_MODEL,
            "gpu_ceiling_model": GPU_CEILING_MODEL,
            "cpu_ceiling_raw": round(cpu_ceiling),
            "gpu_ceiling_raw": round(gpu_ceiling),
            "exponent": EXPONENT,
            "cpu_count": len(cpu_raw),
            "gpu_count": len(gpu_raw),
        },
        "cpus": {key: scale(raw, cpu_ceiling) for key, raw in sorted(cpu_raw.items())},
        "gpus": {key: scale(raw, gpu_ceiling) for key, raw in sorted(gpu_raw.items())},
    }


# --------------------------------------------------------------------------- #
# Fetching and writing
# --------------------------------------------------------------------------- #


def fetch(url: str, client: httpx.Client) -> str:
    """The page at ``url``; :class:`SyncError` for anything but a 200."""
    try:
        response = client.get(url)
    except httpx.HTTPError as exc:
        raise SyncError(f"could not reach {url}: {exc}") from exc
    if response.status_code != 200:
        raise SyncError(f"{url} answered HTTP {response.status_code}; not retrying")
    return response.text


def fetch_lists() -> tuple[str, str]:
    with httpx.Client(
        headers={"User-Agent": USER_AGENT, "Accept": "text/html"},
        timeout=REQUEST_TIMEOUT_SECONDS,
        follow_redirects=True,
    ) as client:
        cpu_html = fetch(CPU_LIST_URL, client)
        time.sleep(PAUSE_BETWEEN_REQUESTS_SECONDS)
        gpu_html = fetch(GPU_LIST_URL, client)
    return cpu_html, gpu_html


def write_atomic(path: Path, data: dict[str, Any]) -> None:
    """Write ``data`` as JSON to ``path`` through a temporary file, so a crash
    never leaves a half-written dataset behind."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1, ensure_ascii=False)
            fh.write("\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# --------------------------------------------------------------------------- #
# Report
# --------------------------------------------------------------------------- #


def _sample(table: dict[str, float], kind: HardwareKind, name: str) -> str:
    found = name_key(kind, name)
    key = next((k for k in lookup_keys(kind, found.key) if k in table), None) if found else None
    score = f"{table[key]:5.1f}" if key else "    -"
    return f"  {name:34} {score}  {key or 'not listed'}"


def summary(data: dict[str, Any]) -> str:
    meta = data["meta"]
    lines = [
        f"PassMark lists read {meta['generated_at']}: {meta['cpu_count']} CPUs, {meta['gpu_count']} GPUs",
        f"100 = {meta['cpu_ceiling_model']} ({meta['cpu_ceiling_raw']}) / "
        f"{meta['gpu_ceiling_model']} ({meta['gpu_ceiling_raw']}), exponent {meta['exponent']}",
    ]
    for kind, plural, samples in (("cpu", "cpus", SAMPLE_CPUS), ("gpu", "gpus", SAMPLE_GPUS)):
        values = sorted(data[plural].values())
        deciles = quantiles(values, n=10)
        capped = sum(1 for v in values if v >= 100.0)
        lines.append(f"{kind.upper()} deciles: " + ", ".join(f"{d:.1f}" for d in deciles)
                     + f"; {capped} at 100")
        lines.extend(_sample(data[plural], kind, name) for name in samples)
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT,
                        help=f"where to write the dataset (default: {DEFAULT_OUTPUT.relative_to(REPO_ROOT)})")
    parser.add_argument("--dry-run", action="store_true", help="read and report, write nothing")
    parser.add_argument("--from-html", nargs=2, type=Path, metavar=("CPU_HTML", "GPU_HTML"),
                        help="read saved copies of the two list pages instead of fetching them")
    args = parser.parse_args(argv)

    try:
        if args.from_html:
            cpu_html, gpu_html = (p.read_text(encoding="utf-8", errors="replace") for p in args.from_html)
        else:
            cpu_html, gpu_html = fetch_lists()
        data = build_dataset(cpu_html, gpu_html)
    except (SyncError, OSError) as exc:
        print(f"error: {exc}; {args.output} left unchanged", file=sys.stderr)
        return 1

    print(summary(data))
    if args.dry_run:
        print("dry run: nothing written")
    else:
        write_atomic(args.output, data)
        print(f"wrote {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
