"""Async database layer (SQLAlchemy Core with plain SQL): Postgres in production, SQLite for development."""

import os
import ssl
from pathlib import Path

import certifi
from sqlalchemy import inspect, make_url, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

SCHEMA = [
    """create table if not exists drafts (id text primary key, task text, preset text, depth text, plan text,
       created double precision, own_sources text)""",
    """create table if not exists jobs (id text primary key, draft text, task text, preset text, depth text, plan text,
       user_id text, chat_id text, message_id text, run_when text, status text, created double precision,
       started double precision, finished double precision, events text, report text, stats text, evidence text,
       error text, heartbeat double precision, delivery text, own_sources text)""",
    "create index if not exists jobs_status_idx on jobs (status, created)",
]


# columns added after the first release: `create table if not exists` does not touch existing tables
MIGRATIONS = [
    ("drafts", "own_sources", "text"),
    ("jobs", "own_sources", "text"),
    ("drafts", "user_id", "text"),
    ("jobs", "owner", "text"),
    ("jobs", "attempts", "integer"),
    ("jobs", "delivery_tries", "integer"),
    ("jobs", "request_id", "text"),
    ("drafts", "privacy", "text"),  # the user's answer on personal data (models/research.py PrivacyRequest)
    ("jobs", "privacy", "text"),
]
# indexes after the columns exist; `create index if not exists` is a no-op on a database that has them
INDEXES = [
    "create index if not exists jobs_user_idx on jobs (user_id)",
    "create index if not exists jobs_message_idx on jobs (chat_id, message_id)",
    "create index if not exists jobs_draft_idx on jobs (draft)",
    "create index if not exists drafts_created_idx on drafts (created)",
]
INIT_LOCK = 727274  # pg_advisory_xact_lock key: several pods starting at once must not race on the schema


def asyncpg_tls(url: str) -> tuple[str, dict]:
    """Move libpq TLS parameters (``sslmode``, ``sslrootcert``) out of a Postgres URL into asyncpg's ``ssl`` argument.

    SQLAlchemy hands URL query parameters to ``asyncpg.connect`` as keyword arguments, and asyncpg knows only ``ssl``.
    ``verify-ca``/``verify-full`` verify against ``sslrootcert``, else ``PGSSLROOTCERT``, else certifi (the image has
    no system CA store).

    Args:
        url: SQLAlchemy async URL.

    Returns:
        The URL without the libpq parameters and the ``connect_args`` for ``create_async_engine``.
    """
    u = make_url(url)
    query = {k: v[-1] for k, v in u.normalized_query.items()}  # a repeated parameter: the last one wins, as in libpq
    if not u.drivername.startswith("postgresql") or not {"sslmode", "sslrootcert"} & set(query):
        return url, {}
    mode = query.get("sslmode", "prefer")
    root = query.get("sslrootcert") or os.getenv("PGSSLROOTCERT")
    rest = u.difference_update_query(["sslmode", "sslrootcert"]).render_as_string(hide_password=False)
    if mode not in ("verify-ca", "verify-full"):
        return rest, {"ssl": mode}
    # as asyncpg builds it: create_default_context() adds VERIFY_X509_STRICT, which libpq does not and which rejects
    # CA certificates without a key usage extension
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = mode == "verify-full"
    ctx.load_verify_locations(cafile=root or certifi.where())
    return rest, {"ssl": ctx}


class DB:
    """Async database access (Postgres in production, SQLite for development and tests)."""

    def __init__(self, url: str):
        """Create the engine (connections open on first use).

        Args:
            url: SQLAlchemy async URL (``postgresql+asyncpg://`` or ``sqlite+aiosqlite://``).
        """
        kw = {"pool_pre_ping": True}
        if not url.startswith("sqlite"):
            kw.update(pool_size=5, max_overflow=5)
        self.url = url
        if url.startswith("sqlite") and ":memory:" not in url:
            Path(url.split(":///", 1)[1]).parent.mkdir(parents=True, exist_ok=True)
        url, connect_args = asyncpg_tls(url)
        self.engine: AsyncEngine = create_async_engine(url, connect_args=connect_args, **kw)

    async def init(self) -> None:
        """Create the tables, add columns of later versions and the indexes (Postgres: under an advisory lock)."""
        async with self.engine.begin() as con:
            pg = con.dialect.name == "postgresql"
            if pg:
                await con.execute(text(f"select pg_advisory_xact_lock({INIT_LOCK})"))  # released at commit
            for stmt in SCHEMA:
                await con.execute(text(stmt))
            for table, column, kind in MIGRATIONS:
                if pg:
                    await con.execute(text(f"alter table {table} add column if not exists {column} {kind}"))
                    continue
                have = await con.run_sync(lambda c, t=table: {col["name"] for col in inspect(c).get_columns(t)})
                if column not in have:
                    await con.execute(text(f"alter table {table} add column {column} {kind}"))
            for stmt in INDEXES:
                await con.execute(text(stmt))

    async def run(self, sql: str, **params) -> list[dict]:
        """Run one statement in its own transaction; returns rows as dicts (empty for writes)."""
        async with self.engine.begin() as con:
            res = await con.execute(text(sql), params)
            return [dict(r._mapping) for r in res.fetchall()] if res.returns_rows else []

    async def execute(self, sql: str, **params) -> int:
        """Run a write statement; returns the number of affected rows."""
        async with self.engine.begin() as con:
            return (await con.execute(text(sql), params)).rowcount

    async def ping(self) -> None:
        """Run a trivial query (raises if the database is unreachable)."""
        await self.run("select 1")

    async def close(self) -> None:
        """Close all connections."""
        await self.engine.dispose()
