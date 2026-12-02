"""Application exceptions shared by the runtime and storage layers."""

import sqlite3


class MemoryError(Exception):
    """An error reported as {"error": message, "code": code}; an error with
    more fields keeps the whole JSON payload in details, as the launcher's
    errors do."""
    code = None


class ArtifactError(MemoryError):
    def __init__(self, code, message, **details):
        super().__init__(message)
        self.code = code
        self.details = details


def store_busy(exc):
    """Whether SQLite gave up waiting for a lock that another connection holds."""
    while isinstance(exc, MemoryError) and exc.__cause__ is not None:
        exc = exc.__cause__
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        # SQLITE_BUSY includes extended result codes. SQLITE_LOCKED is a conflict
        # inside one connection, which trying again does not end.
        return (code & 0xFF) == 5
    # Python before 3.11 exposes only SQLite's error text.
    return str(exc) == "database is locked"
