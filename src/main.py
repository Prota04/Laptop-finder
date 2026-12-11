"""OLX Laptop Deal Tracker — application entrypoint.

Scaffold only (PRD §21/§22, Option A: Python + FastAPI + SQLite + APScheduler).
No business logic implemented yet. Wiring happens in later milestones:
  - src/api/app.py        -> FastAPI application factory
  - src/services/scheduler.py -> APScheduler job loop (default: 10 minutes)
"""

# TODO(milestone 1): create FastAPI app factory and mount routers from src/api/routes
# TODO(milestone 2): start APScheduler with check_interval_minutes from config.json


def main() -> None:
    raise NotImplementedError("Scaffolding phase — implementation pending.")


if __name__ == "__main__":
    main()
