"""Idempotent writes: INSERT ... ON CONFLICT (pk) DO UPDATE."""

from __future__ import annotations

import math
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Iterable, Sequence

import numpy as np
import pandas as pd
from psycopg2.extras import execute_values


def to_py(value: Any) -> Any:
    """Plain Python values psycopg2 can adapt (no numpy / pandas NA)."""
    if value is None:
        return None
    if value is pd.NaT:
        return None
    if isinstance(value, float) and math.isnan(value):
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, pd.Timestamp):
        return value.to_pydatetime()
    if isinstance(value, (datetime, date, Decimal)):
        return value
    return value


def upsert(
    conn,
    table: str,
    rows: Sequence[dict[str, Any]],
    conflict: Sequence[str],
    keep_on_update: Iterable[str] = (),
) -> int:
    """Insert rows; on a primary-key conflict update every column except the
    conflict columns and `keep_on_update`. Re-running with the same input
    leaves the table as it was."""
    if not rows:
        return 0
    columns = list(rows[0].keys())
    for row in rows:
        if list(row.keys()) != columns:
            raise ValueError(f"{table}: every row must have the same columns in the same order")
    keep = set(keep_on_update) | set(conflict)
    updates = [c for c in columns if c not in keep]
    col_sql = ", ".join(f'"{c}"' for c in columns)
    conflict_sql = ", ".join(f'"{c}"' for c in conflict)
    if updates:
        set_sql = ", ".join(f'"{c}" = EXCLUDED."{c}"' for c in updates)
        action = f"DO UPDATE SET {set_sql}"
    else:
        action = "DO NOTHING"
    sql = f"INSERT INTO {table} ({col_sql}) VALUES %s ON CONFLICT ({conflict_sql}) {action}"
    values = [tuple(to_py(row[c]) for c in columns) for row in rows]
    with conn.cursor() as cur:
        execute_values(cur, sql, values, page_size=1000)
    return len(rows)


def frame_records(frame: pd.DataFrame) -> list[dict[str, Any]]:
    return [{k: to_py(v) for k, v in rec.items()} for rec in frame.to_dict(orient="records")]


def table_columns(conn, table: str) -> set[str]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = %s",
            (table,),
        )
        return {r[0] for r in cur.fetchall()}


def reset_sequence(conn, table: str, column: str) -> None:
    with conn.cursor() as cur:
        cur.execute("SELECT pg_get_serial_sequence(%s, %s)", (f"public.{table}", column))
        seq = cur.fetchone()[0]
        if seq:
            cur.execute(
                f'SELECT setval(%s, GREATEST((SELECT COALESCE(MAX("{column}"), 0) FROM public."{table}"), 1))',
                (seq,),
            )
