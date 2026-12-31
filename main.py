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
import os
import sys
from pathlib import Path

# Make ``src`` importable when launched as ``python main.py`` from anywhere.
ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _under_root(path: str) -> Path:
    """Relative paths in the config are relative to the project, not the CWD."""
    p = Path(path)
    return p if p.is_absolute() else ROOT / p


def _build_services(config_path: str):
    """Load config, open SQLite storage, wire the notifier."""
    from src.config import load_config
    from src.services.notification_service import NotificationService
    from src.services.scheduler import PipelineScheduler
    from src.sources import spec_catalog
    from src.storage.database import Storage
    from src.utils.logger import setup_logging

    cfg = load_config(config_path)
    setup_logging(cfg.logging, log_dir_override=_under_root(cfg.logging.directory))

    storage = Storage(
        _under_root(cfg.database.path), max_recent_runs=cfg.logging.max_recent_runs
    )
    notifier = NotificationService(cfg, storage)
    db = storage.db_path
    scheduler = PipelineScheduler(
        cfg, storage, notifier=notifier, lock_path=db.with_name(db.name + ".lock"),
        catalog_lookup=spec_catalog.look_up,
    )
    return cfg, storage, scheduler


def _print_summary(result) -> None:
    """Run summary with the best deals (PRD §25)."""
    from src.utils.formatters import format_age, format_price

    print(
        f"Run {result.run_id}: {result.status}\n"
        f"Fetched listings: {result.raw_listings_fetched}\n"
        f"New listings: {result.new_listings}\n"
        f"Price changes: {result.updated_listings}\n"
        f"Ad pages read: {result.ad_pages_read} "
        f"({result.ad_pages_ruled_out} not needed: could not be a deal)\n"
        f"Scored listings: {result.scored_count}\n"
        f"Deals above threshold: {result.deals_above_threshold}\n"
        f"Notifications sent: {result.notifications_sent}"
    )
    best = sorted(
        (sl for pr in result.profile_results for sl in pr.scored),
        key=lambda sl: sl.final_score,
        reverse=True,
    )[:3]
    if best:
        print("\nTop deals:")
    for rank, sl in enumerate(best, start=1):
        listing = sl.listing
        print(
            f"\n{rank}. {sl.final_score:.0f}/100  {listing.title}\n"
            f"   {format_price(listing.price, listing.currency)}, "
            f"posted {format_age(listing.posted_at)} ({sl.profile_name})\n"
            f"   {listing.url or ''}"
        )
    for warning in result.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    for err in result.errors:
        print(f"error: {err}", file=sys.stderr)


def _web_config(app, host: str, port: int):
    """How the dashboard is served."""
    import uvicorn
    from starlette.middleware.trustedhost import TrustedHostMiddleware

    own_names = ["127.0.0.1", "localhost"]
    if host in own_names:
        # There is no login, and another site's name can be made to lead here.
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=own_names)
    # No line per request: open pages ask how a check is doing every second,
    # and this terminal is where alerts show.
    return uvicorn.Config(app, host=host, port=port, log_level="info", access_log=False)


async def _run_web_async(app, host: str, port: int) -> None:  # pragma: no cover - manual mode
    import uvicorn

    await uvicorn.Server(_web_config(app, host, port)).serve()


async def _amain(args: argparse.Namespace) -> int:  # pragma: no cover - manual mode
    from src.config import ConfigError
    from src.storage.database import StorageError

    try:
        cfg, storage, scheduler = _build_services(args.config)
    except (ConfigError, StorageError) as exc:
        print(exc, file=sys.stderr)
        return 2
    try:
        if args.web_only:
            from src.web.app import create_app

            app = create_app(storage, cfg, config_path=args.config, scheduler=scheduler)
            await _run_web_async(app, args.host, args.port)
            return 0

        if args.run_now:
            result = await scheduler.run_once()
            _print_summary(result)
            return 0 if result.status in ("success", "partial") else 1

        # Continuous monitoring (+ optional web).
        from src.services.scheduler import start_loop
        from src.web.app import create_app

        sched = start_loop(scheduler)
        print(f"Scheduler started: pipeline every {cfg.check_interval_minutes} minutes.")
        try:
            if args.with_web:
                # Same event loop as the scheduler: the two share its run lock
                # and HTTP clients, which belong to one loop.
                app = create_app(storage, cfg, config_path=args.config, scheduler=scheduler)
                print(f"Dashboard: http://{args.host}:{args.port}")
                await _run_web_async(app, args.host, args.port)
            else:
                await asyncio.Event().wait()
        finally:
            sched.shutdown(wait=False)
        return 0
    finally:
        # A check still running (from the loop or the dashboard) records that
        # it was stopped while the database is still open.
        await scheduler.stop()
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
    parser.add_argument("--config", default=os.environ.get("OLX_CONFIG_PATH") or str(ROOT / "config.json"), help="path to config.json")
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
