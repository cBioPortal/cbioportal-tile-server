"""Shared annotation database lifecycle and versioned schema migrations.

The Postgres/Lakebase pool takes its password from the DSN, or, with
a password provider (``ANNOTATION_DATABASE_PASSWORD_PROVIDER``), from a short-lived
Lakebase credential fetched for each new connection
(``app.lakebase_credentials``).  Idle connections close after
``ANNOTATION_DB_MAX_INACTIVE_CONNECTION_LIFETIME`` seconds and every
connection is replaced once it is ``ANNOTATION_DB_MAX_CONNECTION_AGE_SECONDS``
old, so none outlives the credential it logged in with by much.

Schema setup runs inside one transaction that first takes a
transaction-scoped Postgres advisory lock (``SCHEMA_LOCK_KEY``), so several
workers or replicas starting against the same empty database apply the
migrations one at a time.  ``annotation_schema_migrations`` records each
component's version; a start applies only the steps above it, and every
step only adds tables, nullable columns and indexes.
"""

from __future__ import annotations

import os
import time
from contextlib import asynccontextmanager
from typing import AsyncIterator

import asyncpg

from . import lakebase_credentials

# Fixed advisory-lock key shared by every process that migrates this schema.
SCHEMA_LOCK_KEY = 0x6362_7769_6D69_6772  # b"cbwimigr"

# Version of the ``annotations`` component: 1 = annotations;
# 2 = annotation_comments and slide_notes; 3 = annotations.deleted_at
# (soft delete).
ANNOTATIONS_SCHEMA_VERSION = 3
# How long a schema change waits for a table lock before the start fails.
SCHEMA_LOCK_TIMEOUT = "10s"


class SchemaTooNew(RuntimeError):
    """The database was migrated by newer code than this process runs."""

_pool: asyncpg.Pool | None = None
_pool_dsn = ""
_pool_generation_started = 0.0


def _pool_size(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, str(default))))
    except ValueError:
        return default


def _seconds(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.environ.get(name, str(default))))
    except ValueError:
        return default


def max_connection_age() -> float:
    """Seconds after which every pooled connection is replaced (0 = never)."""
    return _seconds("ANNOTATION_DB_MAX_CONNECTION_AGE_SECONDS", 1800)


async def open_pool(dsn: str) -> asyncpg.Pool:
    """Open one process-local pool for the shared Postgres/Lakebase database."""
    global _pool, _pool_dsn, _pool_generation_started
    if _pool is not None and _pool_dsn == dsn:
        return _pool
    await close_pool()
    _pool = await asyncpg.create_pool(
        dsn,
        password=lakebase_credentials.password_option(),
        min_size=_pool_size("ANNOTATION_DB_POOL_MIN_SIZE", 1),
        max_size=_pool_size("ANNOTATION_DB_POOL_MAX_SIZE", 8),
        max_inactive_connection_lifetime=_seconds(
            "ANNOTATION_DB_MAX_INACTIVE_CONNECTION_LIFETIME", 300
        ),
        command_timeout=float(
            os.environ.get("ANNOTATION_DB_COMMAND_TIMEOUT", "30")
        ),
    )
    _pool_dsn = dsn
    _pool_generation_started = time.monotonic()
    return _pool


async def _expire_aged_connections(pool: asyncpg.Pool) -> None:
    """Replace every pooled connection once the current set is too old."""
    global _pool_generation_started
    age = max_connection_age()
    now = time.monotonic()
    if age and now - _pool_generation_started >= age:
        _pool_generation_started = now
        await pool.expire_connections()


async def close_pool() -> None:
    global _pool, _pool_dsn
    if _pool is not None:
        await _pool.close()
    _pool = None
    _pool_dsn = ""


@asynccontextmanager
async def connection(dsn: str) -> AsyncIterator[asyncpg.Connection]:
    pool = await open_pool(dsn)
    await _expire_aged_connections(pool)
    async with pool.acquire() as conn:
        yield conn


@asynccontextmanager
async def _schema_lock(conn: asyncpg.Connection) -> AsyncIterator[None]:
    """Run schema setup in one transaction holding the schema advisory lock.

    ``pg_advisory_xact_lock`` blocks until no other session holds the key and
    releases it at commit or rollback, so concurrent ``CREATE ... IF NOT
    EXISTS`` statements from other workers never race on the catalog.
    """
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock($1)", SCHEMA_LOCK_KEY)
        # A schema change waits this long for a table lock (an open transaction
        # on the table), then fails the start instead of queueing every query
        # behind it; the process exits and its restart retries.
        await conn.execute(f"SET LOCAL lock_timeout = '{SCHEMA_LOCK_TIMEOUT}'")
        yield


async def _ensure_migration_table(conn: asyncpg.Connection) -> None:
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS annotation_schema_migrations (
            component TEXT PRIMARY KEY,
            version INTEGER NOT NULL,
            applied_at TIMESTAMPTZ NOT NULL DEFAULT timezone('utc', now())
        )
        """
    )


async def _component_version(conn: asyncpg.Connection, component: str) -> int:
    """The schema version recorded for ``component`` (0 when none)."""
    current = await conn.fetchval(
        "SELECT version FROM annotation_schema_migrations WHERE component = $1",
        component,
    )
    return int(current) if current is not None else 0


async def _migration_complete(
    conn: asyncpg.Connection, component: str
) -> bool:
    return await _component_version(conn, component) >= 1


async def _mark_migration(
    conn: asyncpg.Connection, component: str, version: int = 1
) -> None:
    await conn.execute(
        """
        INSERT INTO annotation_schema_migrations(component, version)
        VALUES ($1, $2)
        ON CONFLICT (component) DO UPDATE SET version = EXCLUDED.version,
                                               applied_at = timezone('utc', now())
        """,
        component,
        version,
    )


async def migrate(conn: asyncpg.Connection) -> None:
    """Apply the annotation schema without destructive table rewrites."""
    async with _schema_lock(conn):
        await _migrate_annotations(conn)


async def _migrate_annotations(conn: asyncpg.Connection) -> None:
    """Bring the ``annotations`` component up to ``ANNOTATIONS_SCHEMA_VERSION``.

    Each step only adds tables, nullable columns and indexes, so rows
    written by an older version are kept as they are.
    """
    await _ensure_migration_table(conn)
    current = await _component_version(conn, "annotations")
    if current > ANNOTATIONS_SCHEMA_VERSION:
        # Older code would misread newer data (v3 soft-deleted rows look live
        # to v2 code), so a rollback below the database's version is refused.
        raise SchemaTooNew(
            f"The annotation database is at schema version {current}, newer than "
            f"this code's {ANNOTATIONS_SCHEMA_VERSION}; deploy the newer code "
            "(schema changes are forward-only)"
        )
    if current < 1:
        await _annotations_v1(conn)
        await _mark_migration(conn, "annotations", 1)
    if current < 2:
        await _annotations_v2(conn)
        await _mark_migration(conn, "annotations", 2)
    if current < 3:
        await _annotations_v3(conn)
        await _mark_migration(conn, "annotations", 3)


async def _annotations_v1(conn: asyncpg.Connection) -> None:
    """The annotations table."""
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS annotations (
            id          TEXT PRIMARY KEY,
            slide_id    TEXT NOT NULL,
            study_id    TEXT NOT NULL,
            body        TEXT NOT NULL,
            target      TEXT NOT NULL,
            created_by  TEXT NOT NULL,
            visible_to  TEXT,
            version     INTEGER NOT NULL DEFAULT 1,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT timezone('utc', now()),
            updated_at  TIMESTAMPTZ NOT NULL DEFAULT timezone('utc', now())
        )
        """
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ann_slide_study ON annotations(slide_id, study_id)"
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ann_slide ON annotations(slide_id)"
    )


async def _annotations_v2(conn: asyncpg.Connection) -> None:
    """Comment threads on annotations and slide-level notes."""
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS annotation_comments (
            id            TEXT PRIMARY KEY,
            annotation_id TEXT NOT NULL,
            study_id      TEXT NOT NULL,
            author        TEXT NOT NULL,
            body          TEXT NOT NULL,
            created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
            deleted       BOOLEAN NOT NULL DEFAULT FALSE
        )
        """
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ann_comments_annotation "
        "ON annotation_comments(annotation_id, created_at)"
    )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS slide_notes (
            id          TEXT PRIMARY KEY,
            slide_id    TEXT NOT NULL,
            study_id    TEXT NOT NULL,
            text        TEXT NOT NULL DEFAULT '',
            tags        TEXT NOT NULL DEFAULT '[]',
            created_by  TEXT NOT NULL,
            visible_to  TEXT,
            version     INTEGER NOT NULL DEFAULT 1,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_slide_notes_slide_study "
        "ON slide_notes(slide_id, study_id)"
    )


async def _annotations_v3(conn: asyncpg.Connection) -> None:
    """Soft delete: ``annotations.deleted_at`` (null while the row is live).

    A nullable column without a default is a catalog-only change, so no
    stored row is rewritten; every existing row stays live.  The partial
    index covers only deleted rows, for the retention purge.
    """
    await conn.execute(
        "ALTER TABLE annotations ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMPTZ"
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ann_deleted_at ON annotations(deleted_at)"
        " WHERE deleted_at IS NOT NULL"
    )


async def migrate_agent(conn: asyncpg.Connection) -> None:
    """Create the durable proposal audit table in the same database."""
    async with _schema_lock(conn):
        await _migrate_agent(conn)


async def _migrate_agent(conn: asyncpg.Connection) -> None:
    await _ensure_migration_table(conn)
    if not await _migration_complete(conn, "agent_actions"):
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS agent_actions (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                user_sub TEXT NOT NULL,
                study_id TEXT NOT NULL,
                slide_id TEXT NOT NULL,
                action_type TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT timezone('utc', now()),
                decided_at TIMESTAMPTZ,
                outcome_json TEXT
            )
            """
        )
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_agent_actions_session "
            "ON agent_actions(session_id, user_sub)"
        )
        await _mark_migration(conn, "agent_actions")

    if not await _migration_complete(conn, "agent_retrieval_candidates"):
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS agent_retrieval_candidates (
                session_id TEXT NOT NULL,
                user_sub TEXT NOT NULL,
                study_id TEXT NOT NULL,
                slide_id TEXT NOT NULL,
                candidate_id TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT timezone('utc', now()),
                PRIMARY KEY (session_id, user_sub, study_id, slide_id, candidate_id)
            )
            """
        )
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_agent_retrieval_candidates_session "
            "ON agent_retrieval_candidates(session_id, user_sub, study_id, slide_id)"
        )
        await _mark_migration(conn, "agent_retrieval_candidates")

    if await _migration_complete(conn, "agent_retrieval_runs"):
        return

    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_retrieval_runs (
            run_id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            user_sub TEXT NOT NULL,
            study_id TEXT NOT NULL,
            slide_id TEXT NOT NULL,
            source_fingerprint TEXT,
            viewer_generation INTEGER,
            model TEXT NOT NULL,
            query TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT timezone('utc', now()),
            expires_at TIMESTAMPTZ NOT NULL
        )
        """
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_retrieval_runs_scope "
        "ON agent_retrieval_runs(session_id, user_sub, study_id, slide_id, created_at)"
    )
    await _mark_migration(conn, "agent_retrieval_runs")
