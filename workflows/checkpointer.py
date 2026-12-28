"""LangGraph Postgres checkpointer (schema `agent`). Implemented.

setup() creates checkpoints, checkpoint_blobs, checkpoint_writes and
checkpoint_migrations in the `agent` schema (the pool's search_path) on
first start; it is idempotent on later starts.

Checkpoints are WORKING MEMORY (resume a paused workflow), not the
business record. The audit schema is the record. Old checkpoints of
finished threads may be pruned; the audit trail never is.
"""
from __future__ import annotations

from langgraph.checkpoint.postgres import PostgresSaver

from integrations.pool import get_checkpointer_pool


def create_checkpointer() -> PostgresSaver:
    """Initialize a LangGraph ``PostgresSaver`` on the checkpointer pool and ensure tables exist."""
    saver = PostgresSaver(get_checkpointer_pool())
    saver.setup()
    return saver
