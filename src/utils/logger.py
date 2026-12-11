"""Structured application logging (PRD §17 "log parsing problems", §18 run logs).

Public API (used by every module in the pipeline):

    get_logger(name: str) -> logging.Logger
        Return an app-wide logger. Safe to call before ``setup_logging`` —
        it falls back to a plain console logger so modules never crash on
        import order (PRD §17: do not crash).

    setup_logging(config: LoggingConfig | None = None, *, force: bool = False)
        Idempotent configuration of the shared "olx_tracker" root logger.
        Call once at application startup (FastAPI lifespan / CLI entry).
        Honours config.level, config.directory, config.console_output.

    LogRecord JSON formatter (LogJsonFormatter)
        Machine-readable output for the rotating file handler:
        {"timestamp", "level", "logger", "module", "function", "line",
         "message", "exc_info"} (+ any record.extra fields passed via
        ``logger.info("...", extra={"run_id": ...})``).

Output targets (per PRD §17/§18 and the project task spec):
    * Console  — human-readable:  ts | LEVEL | name | message
    * File     — JSON lines, RotatingFileHandler at <logging.directory>/app.log
                 (default ``logs/app.log``), 5 MiB x 3 backups, UTF-8.

Only the app's own loggers are configured — "olx_tracker" and "src", the
parent of every ``logging.getLogger(__name__)`` — never the global root logger,
so third-party noise (uvicorn, sqlite) stays under normal control. httpx is the
exception: it is kept quiet because it logs request URLs, and Telegram's
contain the bot token (PRD §19).
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - typing only, avoids import cycle
    from src.config import LoggingConfig

__all__ = [
    "APP_LOGGER_NAME",
    "LOG_FILENAME",
    "get_logger",
    "setup_logging",
    "shutdown_logging",
    "LogJsonFormatter",
]

#: Namespace every app logger hangs off ("olx_tracker", "olx_tracker.parser"...).
APP_LOGGER_NAME = "olx_tracker"

#: Package whose modules log through ``logging.getLogger(__name__)``.
_PACKAGE_LOGGER_NAME = "src"

#: Name of the rotating log file inside the configured directory (PRD §23 "logs").
LOG_FILENAME = "app.log"

# RotatingFileHandler limits: keep disk usage bounded (§18 "low resource usage").
MAX_BYTES = 5 * 1024 * 1024  # 5 MiB per file
BACKUP_COUNT = 3             # app.log + app.log.1..3

CONSOLE_FORMAT = "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"
CONSOLE_DATEFMT = "%Y-%m-%d %H:%M:%S"

# Extra record attributes that are part of LogRecord's standard schema and
# therefore must not be duplicated into the JSON payload.
_STANDARD_ATTRS = frozenset(
    {
        "args", "asctime", "created", "exc_info", "exc_text", "filename",
        "funcName", "levelname", "levelno", "lineno", "module", "msecs",
        "message", "msg", "name", "pathname", "process", "processName",
        "relativeCreated", "stack_info", "taskName", "thread", "threadName",
    }
)

_lock = threading.RLock()
_configured = False
_file_handler: logging.Handler | None = None


class LogJsonFormatter(logging.Formatter):
    """Render one JSON object per line for the rotating file handler."""

    def format(self, record: logging.LogRecord) -> str:  # noqa: D102
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(
                record.created, tz=timezone.utc
            ).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "module": record.module,
            "function": record.funcName,
            "line": record.lineno,
            "message": record.getMessage(),
        }
        # Structured extras: logger.info("fetched page", extra={"page": 2})
        for key, value in record.__dict__.items():
            if key not in _STANDARD_ATTRS and key not in payload:
                try:
                    json.dumps(value)
                    payload[key] = value
                except (TypeError, ValueError):
                    payload[key] = repr(value)
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        if record.stack_info:
            payload["stack_info"] = self.formatStack(record.stack_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def _resolve_settings(config: "LoggingConfig | None") -> tuple[int, str, bool]:
    """Normalise the (possibly absent) LoggingConfig into concrete settings.

    Accepts either the Pydantic ``LoggingConfig`` from Module 1 or a duck-typed
    stand-in, so this utility has no hard dependency on the config loader.
    """
    level_name = getattr(config, "level", "INFO") if config else "INFO"
    level = getattr(logging, str(level_name).upper(), logging.INFO)
    directory = getattr(config, "directory", "logs") if config else "logs"
    console_output = (
        bool(getattr(config, "console_output", True)) if config else True
    )
    return level, str(directory), console_output


def setup_logging(
    config: "LoggingConfig | None" = None,
    *,
    force: bool = False,
    log_dir_override: Path | str | None = None,
) -> logging.Logger:
    """Configure the shared app logger. Idempotent unless ``force=True``.

    Args:
        config: Optional ``src.config.LoggingConfig`` (level/directory/
            console_output). Defaults: INFO, ``logs/``, console on.
        force: Reconfigure even if already set up (used by tests/reloads).
        log_dir_override: Redirect the file handler elsewhere (tests only);
            takes precedence over ``config.directory``.

    Returns:
        The top-level ``olx_tracker`` logger.
    """
    global _configured, _file_handler

    level, directory, console_output = _resolve_settings(config)
    directory = str(log_dir_override) if log_dir_override is not None else directory

    with _lock:
        app = logging.getLogger(APP_LOGGER_NAME)
        package = logging.getLogger(_PACKAGE_LOGGER_NAME)
        if _configured and not force:
            app.setLevel(level)
            package.setLevel(level)
            return app

        for noisy in ("httpx", "httpcore"):
            logging.getLogger(noisy).setLevel(logging.WARNING)

        # Tear down previous handlers when reconfiguring.
        for handler in list(app.handlers):
            app.removeHandler(handler)
            try:
                handler.close()
            except Exception:  # pragma: no cover - defensive close
                pass
        _file_handler = None

        app.setLevel(level)
        app.propagate = False  # isolate from the global root logger

        # --- File handler: JSON lines, rotating (PRD §17 problem logging) ---
        try:
            log_path = Path(directory)
            log_path.mkdir(parents=True, exist_ok=True)
            file_handler = RotatingFileHandler(
                log_path / LOG_FILENAME,
                maxBytes=MAX_BYTES,
                backupCount=BACKUP_COUNT,
                encoding="utf-8",
            )
            file_handler.setLevel(level)
            file_handler.setFormatter(LogJsonFormatter())
            app.addHandler(file_handler)
            _file_handler = file_handler
        except OSError as exc:
            # Never crash on logging setup failure (PRD §17); degrade to console.
            fallback = logging.StreamHandler()
            fallback.setFormatter(logging.Formatter(CONSOLE_FORMAT, CONSOLE_DATEFMT))
            app.addHandler(fallback)
            app.warning("could not open log file in %r (%s); console-only logging", directory, exc)

        # --- Console handler: human-readable ---
        if console_output:
            console = logging.StreamHandler()
            console.setLevel(level)
            console.setFormatter(logging.Formatter(CONSOLE_FORMAT, CONSOLE_DATEFMT))
            app.addHandler(console)

        # Module-level loggers fetched before this point may carry the
        # pre-setup fallback; the real handlers replace it.
        for name in list(logging.Logger.manager.loggerDict):
            if name.startswith(f"{APP_LOGGER_NAME}."):
                child = logging.getLogger(name)
                child.handlers.clear()
                child.propagate = True
                child.setLevel(logging.NOTSET)
        package.handlers[:] = app.handlers
        package.setLevel(level)
        package.propagate = False

        _configured = True
        return app


def shutdown_logging() -> None:
    """Close handlers and reset configuration state (graceful app shutdown)."""
    global _configured, _file_handler
    with _lock:
        app = logging.getLogger(APP_LOGGER_NAME)
        for handler in list(app.handlers):
            app.removeHandler(handler)
            try:
                handler.close()
            except Exception:  # pragma: no cover - defensive close
                pass
        package = logging.getLogger(_PACKAGE_LOGGER_NAME)
        package.handlers.clear()
        package.propagate = True
        app.propagate = True
        _file_handler = None
        _configured = False


def get_logger(name: str) -> logging.Logger:
    """Return a namespaced app logger, e.g. ``get_logger("nanoreview")``.

    The returned logger lives under the configured ``olx_tracker`` namespace,
    so console/file formatting applies automatically. Calling this before
    :func:`setup_logging` is safe: output goes to stderr via a minimal
    fallback handler until startup configures the real handlers.
    """
    short = str(name).strip().lstrip(".")
    if not short:
        raise ValueError("logger name must be a non-empty string")
    full = APP_LOGGER_NAME if short == APP_LOGGER_NAME else f"{APP_LOGGER_NAME}.{short}"
    logger = logging.getLogger(full)
    if not _configured and not logger.handlers and not logging.getLogger("").handlers:
        # Pre-setup fallback so early imports still emit useful output.
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(CONSOLE_FORMAT, CONSOLE_DATEFMT))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger
