"""Scheduler (PRD §21.1, §4). Scaffold only — no logic.

Planned: APScheduler interval job every config.check_interval_minutes
(default 10) running the pipeline sequence: fetch -> parse -> normalize ->
NanoReview lookup -> score -> store -> notify, with retry/backoff (§18).
"""
