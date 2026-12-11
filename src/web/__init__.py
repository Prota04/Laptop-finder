"""Web dashboard package (Module 10A — application only).

Exposes :func:`create_app`, a FastAPI factory that renders server-side Jinja2
pages for deals, profiles, logs and settings (PRD §14 "simple dashboard").

Importing this package must NOT require a database file or any runtime state;
callers inject an already-constructed :class:`src.storage.database.Storage`.
"""
from src.web.app import create_app

__all__ = ["create_app"]
