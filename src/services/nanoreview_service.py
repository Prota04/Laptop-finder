"""NanoReview Comparison Service (PRD §21.5, §6.2–§6.6). Scaffold only — no logic.

Planned: accept normalized hardware names; check local cache; query NanoReview
politely (delay, timeout, max_new_lookups_per_run, stop_on_block); parse and
normalize scores; fallback chain: cache -> internal benchmarks -> heuristics
-> low-confidence flag. Respect NanoReview ToS/robots (PRD §3.2, §20).
"""
