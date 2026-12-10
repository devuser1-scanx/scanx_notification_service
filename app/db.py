"""psycopg 3 connection pool over DB_URL (secret). For Cloud SQL over the unix socket the URL
looks like postgresql://user:pass@/scanx_app?host=/cloudsql/project:region:instance."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from psycopg import Connection
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from app.config import get_settings

_pool: ConnectionPool | None = None


def open_pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        s = get_settings()
        if not s.db_url:
            raise RuntimeError("DB_URL is not set")
        _pool = ConnectionPool(
            s.psycopg_url,
            min_size=0,
            max_size=s.db_pool_max,
            kwargs={"row_factory": dict_row},
            open=True,
        )
    return _pool


def close_pool() -> None:
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


@contextmanager
def transaction() -> Iterator[Connection]:
    """A pooled connection inside one transaction: commits on success, rolls back on error."""
    with open_pool().connection() as conn:
        yield conn
