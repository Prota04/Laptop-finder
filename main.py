"""OLX Laptop Deal Tracker — CLI entry point.

Modes (see README.md §5):

    python main.py --run-now     one pipeline cycle, then exit
    python main.py               continuous monitoring (check_interval loop)
    python main.py --web-only    FastAPI dashboard only
    python main.py --with-web    scheduler loop + dashboard together

The wiring is intentionally thin: config loading, storage opening and
service construction happen here; all business logic lives in ``src``.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import threading
from pathlib import Path

# Make ``src`` importable when launched as ``python main.py`` from anywhere.
ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _build_services(config_path: str | None):
    """Load config, open SQLite storage, wire notifier + NanoReview."""
    from src.config import load_config
    from src.services.nanoreview_service import NanoReviewService
    from src.services.notification_service import NotificationService
    from src.services.scheduler import PipelineScheduler
    from src.storage.database import Storage

    kwargs = {}
    if config_path:
        kwargs["path"] = config_path
    cfg = load_config(**kwargs)

    db_rel = getattr(getattr(cfg, "database", None), "path", "data/deals.db")
    db_path = Path(db_rel)
    if not db_path.is_absolute():
        db_path = ROOT / db_path
    db_path.parent.mkdir(parents=True, exist_ok=True)

    log_cfg = getattr(cfg, "logging", None)
    level = getattr(logging, str(getattr(log_cfg, "level", "INFO")).upper(), logging.INFO)
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    storage = Storage(db_path)
    notifier = NotificationService(cfg, storage)
    nanoreview = NanoReviewService(cfg.nanoreview, storage)
    scheduler = PipelineScheduler(cfg, storage, nanoreview_service=nanoreview, notifier=notifier)
    return cfg, storage, scheduler


def _run_web(app, host: str, port: int) -> None:  # pragma: no cover - manual mode
    import uvicorn

    uvicorn.run(app, host=host, port=port, log_level="info")


async def _amain(args: argparse.Namespace) -> int:  # pragma: no cover - manual mode
    cfg, storage, scheduler = _build_services(args.config)
    try:
        if args.web_only:
            from src.web.app import create_app

            _run_web(create_app(storage, cfg), args.host, args.port)
            return 0

        if args.run_now:
            result = await scheduler.run_once()
            print(
                f"run {result.run_id}: status={result.status} "
                f"listings={len(getattr(result, 'listings', []) or [])} "
                f"errors={len(result.errors)}"
            )
            for err in result.errors:
                print(f"  error: {err}", file=sys.stderr)
            return 0 if result.status in ("success", "partial") else 1

        # Continuous monitoring (+ optional web).
        from src.services.scheduler import start_loop
        from src.web.app import create_app

        sched = start_loop(scheduler)
        interval = cfg.check_interval_minutes
        print(f"Scheduler started: pipeline every {interval} minutes.")
        if args.with_web:
            app = create_app(storage, cfg)
            t = threading.Thread(
                target=_run_web, args=(app, args.host, args.port), daemon=True, name="web-dashboard"
            )
            t.start()
            print(f"Dashboard: http://{args.host}:{args.port}")
        try:
            while True:
                await asyncio.sleep(3600)
        except (KeyboardInterrupt, asyncio.CancelledError):
            pass
        finally:
            try:
                sched.shutdown(wait=False)
            except Exception:
                pass
        return 0
    finally:
        if hasattr(storage, "close"):
            storage.close()


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="main.py",
        description="OLX Laptop Deal Tracker — deal pipeline & web dashboard.",
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--run-now", action="store_true", help="execute one pipeline cycle and exit")
    modes.add_argument("--web-only", action="store_true", help="serve the dashboard without the scheduler")
    modes.add_argument("--with-web", action="store_true", help="continuous scheduler + dashboard")
    parser.add_argument("--config", default=os.environ.get("OLX_CONFIG_PATH"), help="path to config.json")
    parser.add_argument("--host", default="127.0.0.1", help="dashboard bind host (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="dashboard port (default 8000)")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    try:
        return asyncio.run(_amain(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
