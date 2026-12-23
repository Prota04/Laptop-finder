"""The year a laptop CPU came out, from its model number.

It dates the laptop: an ad seldom gives a year, but "i5-8250U" does. Used to
tell what a laptop is worth (:mod:`src.services.market_price`) and that one
"new" in 2026 with a CPU from 2017 is not (:mod:`src.services.condition`).

A series is given the year its laptops were first sold widely; from one part
to the next that can be a year off. Pure functions, no I/O.
"""

from __future__ import annotations

import functools
import re

from src.services.hardware_benchmarks import benchmark_key

__all__ = ["launch_year"]

_CORE_I = {1: 2010, 2: 2011, 3: 2012, 4: 2013, 5: 2015, 6: 2015, 7: 2017, 8: 2018, 9: 2019, 10: 2020,
           11: 2021, 12: 2022, 13: 2023, 14: 2024}
_CORE_SERIES = {1: 2024, 2: 2025, 3: 2026}  # Core 5 120U, Core Ultra 7 255H ...
_CORE_M = {5: 2015, 6: 2015, 7: 2017, 8: 2018}
_RYZEN = {2: 2018, 3: 2019, 4: 2020, 5: 2021, 6: 2022, 7: 2023, 8: 2024, 9: 2025}
_APPLE = {"m1": 2020, "m2": 2022, "m3": 2023, "m4": 2024, "m5": 2025, "m6": 2026, "a18": 2026}
#: Patterns of :func:`benchmark_key` names, the first that fits counts.
_OTHERS: tuple[tuple[re.Pattern[str], int], ...] = tuple((re.compile(rx), year) for rx, year in (
    (r"amd ryzen ai \d (?:hx )?4\d\d", 2026),
    (r"amd ryzen ai ", 2025),
    (r"amd ryzen \d \d\d\b", 2026),           # Ryzen 5 40
    (r"amd ryzen \d [12]\d\d\b", 2025),       # Ryzen 7 250
    (r"amd athlon (?:gold |silver )?7\d\d\d", 2022),
    (r"amd athlon (?:gold |silver )?3\d\d\d", 2020),
    (r"amd athlon (?:gold |silver )?\d{3}", 2019),
    (r"amd a\d+-9|amd e2-9", 2017),
    (r"amd (?:a\d+|e\d)\b", 2014),
    (r"qualcomm snapdragon x2", 2026),
    (r"qualcomm snapdragon x", 2025),
    (r"intel (?:core 3 |core i3-)?n(?:150|250|35\d)", 2025),
    (r"intel (?:core i3-)?n(?:50|9\d|100|200|30\d)", 2023),
    (r"intel n[456][56]\d\d|intel n6000|intel n4500|intel n5100", 2021),
    (r"intel n[45]\d\d\d", 2019),
    (r"intel n[34][234]\d\d", 2016),
    (r"intel n[23]\d\d\d", 2014),
    (r"intel (?:celeron|pentium) 7\d\d\d", 2022),
    (r"intel (?:celeron|pentium) (?:63\d\d|7505)", 2021),
    (r"intel (?:celeron|pentium) (?:gold )?(?:[56]405u?|4[24]\d\du|5205u?)", 2019),
    (r"intel (?:celeron|pentium) (?:38|44)\d\d", 2016),
    (r"intel (?:celeron|pentium) \d{3,4}", 2013),
    (r"intel xeon w-11", 2021),
    (r"intel xeon w-10", 2020),
    (r"intel xeon e-22", 2019),
    (r"intel xeon e-21", 2018),
    (r"intel xeon e3-\d+m? ?v6", 2017),
    (r"intel xeon e3-", 2015),
    (r"intel core 2 ", 2008),
))
_CORE_I_RE = re.compile(r"intel core i\d(?:-(\d{3,5})\w*| (?:gen )?(\d{1,2})(?:st|nd|rd|th) gen)")
_SERIES_RE = re.compile(r"intel core (?:ultra x?)?[3579] ([123])\d\d")
_RYZEN_RE = re.compile(r"amd ryzen [3579] ([2-9])\d{3}")


@functools.lru_cache(maxsize=4096)
def launch_year(cpu: str | None) -> int | None:
    """The year ``cpu`` (a name as the Spec Normalizer gives it) came out;
    None when its name does not tell."""
    key = benchmark_key("cpu", cpu) or ""
    m = _CORE_I_RE.match(key)
    if m:
        number = m.group(1)
        if number is None:
            return _CORE_I.get(int(m.group(2)))
        generation = 1 if len(number) == 3 else int(number[:2]) if number[0] == "1" else int(number[0])
        return _CORE_I.get(generation)
    m = _SERIES_RE.match(key)
    if m:
        return _CORE_SERIES[int(m.group(1))]
    m = re.match(r"intel core m\d?-(\d)", key)
    if m:
        return _CORE_M.get(int(m.group(1)))
    m = re.match(r"apple ([am]\d+)", key)
    if m:
        return 2021 if key in ("apple m1 pro", "apple m1 max") else _APPLE.get(m.group(1))
    m = _RYZEN_RE.match(key)
    if m:
        return _RYZEN[int(m.group(1))]
    return next((year for rx, year in _OTHERS if rx.match(key)), None)
