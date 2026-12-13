"""Shared SQLite settings for the ASHP workers."""

import os
import sqlite3
from pathlib import Path

DB_PATH = Path(os.environ.get("ASHP_FORECASTER_DB_PATH", "/data/ashp_forecast.db"))
DB_STARTUP_RETRY_SECONDS = 5.0


def is_database_locked(error: sqlite3.Error) -> bool:
    # The low byte also handles extended result codes, such as SQLITE_BUSY_RECOVERY.
    primary_code = getattr(error, "sqlite_errorcode", 0) & 0xFF
    return primary_code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
