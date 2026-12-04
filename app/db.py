"""Acceso a Postgres con psycopg v3 (pool + dict rows). Sin ORM."""
from __future__ import annotations

import os
from pathlib import Path

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

SCHEMA_PATH = Path(__file__).resolve().parents[1] / "db" / "schema.sql"

pool: ConnectionPool | None = None


def conninfo_from_env() -> str:
    return (
        f"host={os.environ['POSTGRES_HOST']} "
        f"port={os.environ.get('POSTGRES_PORT', '5432')} "
        f"dbname={os.environ['POSTGRES_DB']} "
        f"user={os.environ['POSTGRES_USER']} "
        f"password={os.environ['POSTGRES_PASSWORD']} "
        f"application_name=buyapp"
    )


def open_pool() -> ConnectionPool:
    global pool
    if pool is None:
        pool = ConnectionPool(
            conninfo_from_env(),
            min_size=1,
            max_size=8,
            open=True,
            kwargs={"row_factory": dict_row},
            timeout=10,
        )
    return pool


def close_pool() -> None:
    global pool
    if pool is not None:
        pool.close()
        pool = None


def apply_schema() -> None:
    """Aplica db/schema.sql de forma idempotente (multi-sentencia, sin parámetros)."""
    sql = SCHEMA_PATH.read_text(encoding="utf-8")
    assert pool is not None, "abrir el pool primero"
    with pool.connection() as conn:
        conn.execute(sql)
        conn.commit()
