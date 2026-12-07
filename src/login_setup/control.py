"""Run control, crosswalk and reject tables, kept in a separate `migration` schema
of each target database so they never mix with service tables."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from psycopg2.extras import execute_values

DDL = """
CREATE SCHEMA IF NOT EXISTS migration;

CREATE TABLE IF NOT EXISTS migration.id_map (
    tenant      varchar(8)   NOT NULL,
    entity      varchar(64)  NOT NULL,
    legacy_id   varchar(128) NOT NULL,
    new_uuid    uuid         NOT NULL,
    origin      varchar(16)  NOT NULL,          -- generated | matched
    source_ref  varchar(128),
    run_id      uuid         NOT NULL,
    created_at  timestamp    NOT NULL DEFAULT now(),
    updated_at  timestamp    NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant, entity, legacy_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_id_map_uuid ON migration.id_map (tenant, entity, new_uuid);

CREATE TABLE IF NOT EXISTS migration.run (
    run_id      uuid PRIMARY KEY,
    profile     varchar(32)  NOT NULL,
    tenant      varchar(8)   NOT NULL,
    source_db   varchar(128) NOT NULL,
    dry_run     boolean      NOT NULL,
    status      varchar(16)  NOT NULL,          -- STARTED | DONE | FAILED
    started_at  timestamp    NOT NULL DEFAULT now(),
    finished_at timestamp,
    summary     jsonb
);

CREATE TABLE IF NOT EXISTS migration.run_table (
    run_id      uuid         NOT NULL REFERENCES migration.run(run_id),
    step        varchar(64)  NOT NULL,
    target      varchar(128) NOT NULL,
    source_rows integer      NOT NULL,
    loaded_rows integer      NOT NULL,
    rejected    integer      NOT NULL,
    PRIMARY KEY (run_id, step, target)
);

CREATE TABLE IF NOT EXISTS migration.reject (
    run_id      uuid         NOT NULL REFERENCES migration.run(run_id),
    step        varchar(64)  NOT NULL,
    source_ref  varchar(128) NOT NULL,
    legacy_id   varchar(128),
    severity    varchar(8)   NOT NULL,          -- SKIP (row not loaded) | WARN (loaded, needs action)
    reason      varchar(64)  NOT NULL,
    detail      text,
    created_at  timestamp    NOT NULL DEFAULT now()
);
"""


class RunControl:
    def __init__(self, conn, profile: str, tenant: str, source_db: str, dry_run: bool):
        self.conn = conn
        self.run_id: UUID = uuid4()
        self.profile = profile
        self.tenant = tenant
        self.source_db = source_db
        self.dry_run = dry_run
        self.tables: list[dict[str, Any]] = []
        self.rejects: list[dict[str, Any]] = []

    def start(self) -> None:
        with self.conn.cursor() as cur:
            cur.execute(DDL)
            cur.execute(
                "INSERT INTO migration.run (run_id, profile, tenant, source_db, dry_run, status) "
                "VALUES (%s, %s, %s, %s, %s, 'STARTED')",
                (self.run_id, self.profile, self.tenant, self.source_db, self.dry_run),
            )
        self.conn.commit()

    def reject(self, step: str, source_ref: str, legacy_id: Any, reason: str,
               detail: str = "", severity: str = "SKIP") -> None:
        self.rejects.append(
            dict(step=step, source_ref=source_ref,
                 legacy_id=None if legacy_id is None else str(legacy_id),
                 severity=severity, reason=reason, detail=detail)
        )

    def table(self, step: str, target: str, source_rows: int, loaded_rows: int) -> None:
        rejected = sum(1 for r in self.rejects if r["step"] == step and r["severity"] == "SKIP")
        self.tables.append(dict(step=step, target=target, source_rows=source_rows,
                                loaded_rows=loaded_rows, rejected=rejected))

    def write_id_map(self, registry) -> int:
        rows = [
            (registry.tenant, entity, legacy_id, value, origin, source_ref, self.run_id)
            for (entity, legacy_id), (value, origin, source_ref) in registry.issued.items()
        ]
        with self.conn.cursor() as cur:
            execute_values(
                cur,
                "INSERT INTO migration.id_map "
                "(tenant, entity, legacy_id, new_uuid, origin, source_ref, run_id) VALUES %s "
                "ON CONFLICT (tenant, entity, legacy_id) DO UPDATE SET "
                "new_uuid = EXCLUDED.new_uuid, origin = EXCLUDED.origin, "
                "source_ref = EXCLUDED.source_ref, run_id = EXCLUDED.run_id, updated_at = now()",
                rows,
                page_size=1000,
            )
        return len(rows)

    def finish(self, status: str, summary: dict[str, Any]) -> None:
        with self.conn.cursor() as cur:
            if self.tables:
                execute_values(
                    cur,
                    "INSERT INTO migration.run_table "
                    "(run_id, step, target, source_rows, loaded_rows, rejected) VALUES %s",
                    [(self.run_id, t["step"], t["target"], t["source_rows"],
                      t["loaded_rows"], t["rejected"]) for t in self.tables],
                )
            if self.rejects:
                execute_values(
                    cur,
                    "INSERT INTO migration.reject "
                    "(run_id, step, source_ref, legacy_id, severity, reason, detail) VALUES %s",
                    [(self.run_id, r["step"], r["source_ref"], r["legacy_id"], r["severity"],
                      r["reason"], r["detail"]) for r in self.rejects],
                )
            cur.execute(
                "UPDATE migration.run SET status = %s, finished_at = %s, summary = %s "
                "WHERE run_id = %s",
                (status, datetime.now(), json.dumps(summary, default=str), self.run_id),
            )
        self.conn.commit()
