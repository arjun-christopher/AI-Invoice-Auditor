"""Postgres connection pools. Implemented (shared infra).

Three pools, three roles / purposes:
  agent pool        -> agent_app role, search_path=audit (repositories)
  checkpointer pool -> agent_app role, search_path=agent, autocommit
                       (LangGraph PostgresSaver requirement)
  reader pool       -> audit_reader role (read-only; text-to-SQL)
"""
from __future__ import annotations

import logging

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from config.config import get_settings

log = logging.getLogger(__name__)

_agent: ConnectionPool | None = None
_checkpointer: ConnectionPool | None = None
_reader: ConnectionPool | None = None


def _pool(dsn: str, name: str, *, search_path: str, autocommit: bool, max_size: int) -> ConnectionPool:
    """Create, configure, and open a PostgreSQL connection pool.

    Configures ``dict_row`` row factories, the requested ``search_path``, and
    ``autocommit`` mode (disabling prepared statements when autocommit is
    enabled so LangGraph ``PostgresSaver`` pipelines work across pooled
    connections). Waits up to ``STARTUP_TIMEOUT_SECONDS`` for startup.
    """
    s = get_settings()
    kwargs = {"row_factory": dict_row, "autocommit": autocommit,
              "options": f"-c search_path={search_path}"}
    if autocommit:
        # PostgresSaver uses pipelines; prepared statements break across pooled conns
        kwargs["prepare_threshold"] = 0
    pool = ConnectionPool(dsn, min_size=s.DB_POOL_MIN, max_size=max_size, kwargs=kwargs,
                          name=name, open=False, timeout=10)
    pool.open(wait=True, timeout=s.STARTUP_TIMEOUT_SECONDS)
    return pool


def init_pools() -> None:
    """Lazily initialize the agent, checkpointer, and read-only connection pools."""
    global _agent, _checkpointer, _reader
    s = get_settings()
    if _agent is None:
        _agent = _pool(s.agent_dsn, "agent", search_path="audit", autocommit=False, max_size=s.DB_POOL_MAX)
    if _checkpointer is None:
        _checkpointer = _pool(s.agent_dsn, "checkpointer", search_path="agent", autocommit=True,
                              max_size=s.DB_POOL_MAX)
    if _reader is None:
        _reader = _pool(s.reader_dsn, "reader", search_path="audit", autocommit=False, max_size=4)
    log.info("postgres pools ready")


def get_agent_pool() -> ConnectionPool:
    """Return the transactional ``agent`` pool (``audit`` schema); raises if uninitialized."""
    if _agent is None:
        raise RuntimeError("init_pools() was not called")
    return _agent


def get_checkpointer_pool() -> ConnectionPool:
    """Return the autocommit ``checkpointer`` pool (``agent`` schema); raises if uninitialized."""
    if _checkpointer is None:
        raise RuntimeError("init_pools() was not called")
    return _checkpointer


def get_reader_pool() -> ConnectionPool:
    """Return the read-only ``reader`` pool (``audit_reader`` role); raises if uninitialized."""
    if _reader is None:
        raise RuntimeError("init_pools() was not called")
    return _reader


def close_pools() -> None:
    """Close all open connection pools and reset module-level pool references to ``None``."""
    global _agent, _checkpointer, _reader
    for p in (_agent, _checkpointer, _reader):
        if p is not None:
            p.close()
    _agent = _checkpointer = _reader = None


def ping() -> bool:
    """Run ``SELECT 1`` on the agent pool (3s timeout) and return ``True`` if reachable."""
    try:
        with get_agent_pool().connection(timeout=3) as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:  # noqa: BLE001
        return False
