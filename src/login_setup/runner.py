"""login-setup: roles, partners, staff users with one seat each, partner logins and
subscriber logins, with a stored crosswalk, in ONE target transaction.

    python main.py --profile login-setup --state ld --env prodsim [--dry-run]

Every row id comes from the IdRegistry, so a re-run updates the same rows
instead of adding new ones. Nothing is truncated.
"""

from __future__ import annotations

import os
import re
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

import bcrypt
import pandas as pd
from sqlalchemy import text

from src.config.config_loader import (
    PROJECT_ROOT,
    load_base_config,
    load_column_mapping,
    load_state_config,
    load_yaml,
)
from src.connections.mysql_connection import create_mysql_engine
from src.connections.postgres_connection import create_postgres_engine
from src.login_setup.control import RunControl
from src.login_setup.db import frame_records, reset_sequence, table_columns, to_py, upsert
from src.login_setup.ids import IdRegistry
from src.login_setup.validate import run_checks
from src.transformers.basic_transformer import resolve_source_columns, transform_frame

PROFILE = "login-setup"
_MOBILE = re.compile(r"^[6-9]\d{9}$")


# --------------------------------------------------------------------------- helpers

def _blank(value: Any) -> bool:
    value = to_py(value)
    return value is None or (isinstance(value, str) and value.strip() == "")


def _s(value: Any) -> str | None:
    """Trimmed string, or None for null, blank and the literal text 'NULL'."""
    value = to_py(value)
    if value is None:
        return None
    value = str(value).strip()
    if value.upper() == "NULL":
        return None
    return value or None


def normalize_mobile(value: Any) -> str | None:
    """10-digit Indian mobile, or None. Strips +91 / 91 / 0 prefixes."""
    raw = _s(value)
    if raw is None:
        return None
    digits = re.sub(r"\D", "", raw.split(".")[0])
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    return digits if _MOBILE.match(digits) else None


def is_bcrypt(value: Any) -> bool:
    raw = _s(value)
    return bool(raw) and bool(re.match(r"^\$2[aby]\$\d\d\$.{53}$", raw))


def _hash_one(args: tuple[str, int]) -> str:
    plain, rounds = args
    return bcrypt.hashpw(plain.encode("utf-8"), bcrypt.gensalt(rounds, prefix=b"2a")).decode()


def hash_many(plains: list[str], rounds: int) -> list[str]:
    if len(plains) < 200:
        return [_hash_one((p, rounds)) for p in plains]
    with ProcessPoolExecutor(max_workers=max(1, (os.cpu_count() or 2) - 1)) as pool:
        return list(pool.map(_hash_one, [(p, rounds) for p in plains], chunksize=50))


def _read(mysql_engine, sql: str) -> pd.DataFrame:
    with mysql_engine.connect() as conn:
        return pd.read_sql_query(text(sql), conn)


# --------------------------------------------------------------------------- runner

class LoginSetup:
    def __init__(self, state: str, env: str, dry_run: bool):
        self.state_cfg = load_state_config(state, env)
        self.cfg = load_yaml("configs/login_setup/login_setup.yaml")
        self.base_cfg = load_base_config()
        self.tenant = self.state_cfg["tenant"].upper()
        self.dry_run = dry_run
        self.source_db = self.state_cfg["source"]["mysql"]["database"]
        self.mysql = create_mysql_engine(database=self.source_db)
        targets = self.state_cfg["targets"]["postgres"]
        self.map_engine = create_postgres_engine(database=targets["mapping"])
        self.dmdm_engine = create_postgres_engine(database=targets["dmdm"])
        self.conn = self.map_engine.raw_connection()
        self.conn.autocommit = False
        self.reg = IdRegistry.load(self.tenant)
        self.ctl = RunControl(self.conn, PROFILE, self.tenant, self.source_db, dry_run)
        self.now = datetime.now().replace(microsecond=0)
        self.summary: dict[str, Any] = {}
        # usernames already used in the target (lower-case) -> user_id
        self.usernames: dict[str, Any] = {}
        self.removed: dict[str, int] = {}

    # ------------------------------------------------------------------ masters
    def load_masters(self) -> None:
        with self.conn.cursor() as cur:
            cur.execute("SELECT id, name, is_active FROM templates")
            self.templates = {name: (tid, active) for tid, name, active in cur.fetchall()}
            cur.execute("SELECT id, role_name FROM roles")
            self.roles_by_name = {name.lower(): rid for rid, name in cur.fetchall() if name}
            cur.execute("SELECT lower(username), user_id FROM users")
            self.usernames = dict(cur.fetchall())
        with self.dmdm_engine.connect() as dconn:
            rows = dconn.execute(text("SELECT id, name FROM partner")).fetchall()
        self.dmdm_partner_types = {name.upper(): pid for pid, name in rows}

    def template_for(self, names: list[str]):
        for name in names:
            hit = self.templates.get(name)
            if hit and hit[1]:
                return hit[0], name
        return None, None

    def claim_username(self, step: str, ref: str, legacy_id: Any, username: str, user_id) -> bool:
        key = username.lower()
        owner = self.usernames.get(key)
        if owner is not None and owner != user_id:
            self.ctl.reject(step, ref, legacy_id, "username_taken",
                            f"username '{username}' already belongs to another user")
            return False
        self.usernames[key] = user_id
        return True

    # ------------------------------------------------------------------ roles
    def step_roles(self, staff: pd.DataFrame) -> None:
        step = "roles"
        rows = []
        pairs = staff[["official", "role"]].map(_s).drop_duplicates()
        for official, role in pairs.itertuples(index=False):
            official = official or "NONE"
            legacy_key = official if not role else f"{official}|{role}"
            role_name = official if not role else f"{official}_{role}"
            existing = self.roles_by_name.get(role_name.lower())
            own = self.reg.compute("role", legacy_key)
            if existing and existing != own:
                # a role with this name was created outside the migration: reuse it
                self.reg.match("role", legacy_key, existing, "users.official/role")
                continue
            rid = self.reg.generate("role", legacy_key, "users.official/role")
            rows.append(dict(
                id=rid, role_name=role_name, official=official,
                description=f"Migrated from legacy users (official={official}, role={role or '-'})",
                access_permission="Public", is_active=True,
                user_type=self.cfg["staff"]["role_user_type"],
                created_date=self.now, modified_date=self.now,
            ))
        loaded = upsert(self.conn, "roles", rows, ["id"])
        self.ctl.table(step, "roles", len(pairs), loaded)
        self.summary["roles_created"] = loaded
        self.summary["roles_matched"] = len(pairs) - loaded
        self.roles_this_run = {self.reg.get("role", k) for (e, k) in self.reg.issued if e == "role"}

    # ------------------------------------------------------------------ partners
    def _mapped_frame(self, table: str) -> pd.DataFrame:
        mapping = load_column_mapping("mapping", table, self.base_cfg)
        with self.mysql.connect() as conn:
            cols = {r[0] for r in conn.execute(text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = :t"), {"t": table})}
        source_cols = resolve_source_columns(mapping, cols)
        select = ", ".join(f"`{c}`" for c in source_cols)
        frame = _read(self.mysql, f"SELECT {select} FROM `{table}`")
        # generated uuids from the old YAML are replaced by the registry below
        mapping = {**mapping, "generated_columns": {}}
        return transform_frame(frame, mapping)

    def step_partners(self) -> None:
        step = "partnerdetail"
        raw = _read(self.mysql, "SELECT partnerid, ptype FROM partnerdetail")
        frame = self._mapped_frame("partnerdetail")
        target_cols = table_columns(self.conn, "partnerdetail")
        frame = frame[[c for c in frame.columns if c in target_cols]].copy()
        codes = self.cfg["partner_status_codes"]
        ptype_by_id = {int(r.partnerid): (_s(r.ptype) or "").upper() for r in raw.itertuples()}
        records = frame_records(frame)
        for rec in records:
            pid = int(rec["partnerid"])
            ptype = ptype_by_id.get(pid, "")
            rec["id"] = self.reg.generate("partner", pid, "partnerdetail.partnerid")
            rec["pstatus"] = codes.get(ptype)
            rec["partner_type_id"] = self.dmdm_partner_types.get(ptype)
            rec.setdefault("created_date", self.now)
            rec["modified_date"] = self.now
            if rec["pstatus"] is None or rec["partner_type_id"] is None:
                self.ctl.reject(step, "partnerdetail", pid, "unknown_partner_type",
                                f"ptype '{ptype}' has no PartnerStatus code or DMDM partner type; "
                                "loaded with pstatus/partner_type_id empty", severity="WARN")
        order = sorted(set().union(*records)) if records else []
        records = [{k: rec.get(k) for k in order} for rec in records]
        loaded = upsert(self.conn, "partnerdetail", records, ["id"])
        self.ctl.table(step, "partnerdetail", len(raw), loaded)
        self.summary["partners"] = loaded
        self.partner_ptype = ptype_by_id

        # partnergstdetail
        step = "partnergstdetail"
        gst = self._mapped_frame("partnergstdetail")
        rows = []
        for rec in frame_records(gst):
            pid = int(rec["partnerid"])
            parent = self.reg.get("partner", pid)
            if parent is None:
                self.ctl.reject(step, "partnergstdetail", pid, "orphan_fk", "partner not found")
                continue
            rec["id"] = self.reg.generate("partnergstdetail", pid, "partnergstdetail.partnerid")
            rec["partner_detail_id"] = parent
            rec["isactive"] = True
            rec["modified_date"] = self.now
            rows.append(rec)
        loaded = upsert(self.conn, "partnergstdetail", rows, ["id"])
        self.ctl.table(step, "partnergstdetail", len(gst), loaded)

        # partnergroup
        step = "partnergroup"
        grp = self._mapped_frame("partnergroup")
        rows = []
        for rec in frame_records(grp):
            gid = int(rec["partnergroupid"])
            fks = {}
            missing = []
            for col, target in (("anp", "partner_detail_id"), ("agp", "partner_agnp_id"),
                                ("msp", "partner_msp_id"), ("isp", "partner_isp_id")):
                legacy = rec.get(col)
                if legacy in (None, 0):
                    fks[target] = None
                    continue
                fks[target] = self.reg.get("partner", int(legacy))
                if fks[target] is None:
                    missing.append(f"{col}={legacy}")
            if missing:
                self.ctl.reject(step, "partnergroup", gid, "orphan_fk", ", ".join(missing))
                continue
            rec.update(fks)
            rec["id"] = self.reg.generate("partnergroup", gid, "partnergroup.partnergroupid")
            rec["created_date"] = rec.get("modified_date") or self.now
            rows.append(rec)
        loaded = upsert(self.conn, "partnergroup", rows, ["id"])
        reset_sequence(self.conn, "partnergroup", "partnergroupid")
        self.ctl.table(step, "partnergroup", len(grp), loaded)

    # ------------------------------------------------------------------ staff
    def step_staff(self, staff: pd.DataFrame) -> None:
        step = "staff_users"
        keep = self.cfg["users_keep_on_update"]
        users, seats, seat_users, seat_roles = [], [], [], []
        mobiles: dict[str, list] = {}
        has_active = "is_active" in staff.columns
        has_force = "forcepass" in staff.columns
        for r in staff.to_dict(orient="records"):
            lid = int(r["id"])
            username = _s(r["username"])
            if not username:
                self.ctl.reject(step, "users", lid, "blank_username")
                continue
            uid = self.reg.generate("user", lid, "users.id")
            if not self.claim_username(step, "users", lid, username, uid):
                continue
            official, role = _s(r.get("official")), _s(r.get("role"))
            password = _s(r.get("password"))
            if not is_bcrypt(password):
                kind = "empty" if not password else password[:3] + "..."
                self.ctl.reject(step, "users", lid, "password_reset_required",
                                f"{username}: legacy hash is not BCrypt ({kind}); user cannot log in "
                                "until the password is reset", severity="WARN")
            mobile = normalize_mobile(r.get("mobile"))
            if mobile is None:
                self.ctl.reject(step, "users", lid, "no_valid_mobile",
                                f"{username}: mobile '{_s(r.get('mobile')) or ''}' is not a valid "
                                "10-digit number; login OTP cannot be sent", severity="WARN")
            else:
                mobiles.setdefault(mobile, []).append(username)
            audit = to_py(r.get("auditdate")) or self.now
            active = bool(to_py(r.get("is_active"))) if has_active and to_py(r.get("is_active")) is not None else True
            users.append(dict(
                user_id=uid, id=lid, username=username,
                empname=_s(r.get("empname")) or username,
                emptitle=_s(r.get("emptitle")), empdetails=_s(r.get("empdetails")),
                password=password, official=official, role=role, addl_role=_s(r.get("addl_role")),
                mobile=mobile, email=_s(r.get("email")), remarks=_s(r.get("remarks")),
                type="EMPLOYEE", is_active=active,
                is_first_login=bool(to_py(r.get("forcepass"))) if has_force else False,
                password_changed_at=self.now, last_active_at=self.now,
                failed_login_attempts=0, locked_until=None,
                created_date=audit, modified_date=audit,
            ))
            seat_id = self.reg.generate("seat", lid, "users.id")
            code = username if len(username) <= 20 else f"U{lid}"
            seats.append(dict(
                id=seat_id, name=_s(r.get("empname")) or username, code=code,
                remarks=f"Migrated: legacy users.id={lid}, official={official or '-'}, role={role or '-'}",
                is_active=active, created_date=self.now, modified_date=self.now,
            ))
            seat_users.append(dict(
                id=self.reg.generate("seat_user", lid, "users.id"), user_id=uid, seat_id=seat_id,
                is_active=active, seat_type=self.cfg["staff"]["seat_type"],
                created_date=self.now, modified_date=self.now,
            ))
            role_key = (official or "NONE") if not role else f"{official or 'NONE'}|{role}"
            role_id = self.reg.get("role", role_key)
            seat_roles.append(dict(
                id=self.reg.generate("seat_role", f"{lid}:{role_key}", "users.id+role"),
                role_id=role_id, seat_id=seat_id,
                created_date=self.now, modified_date=self.now,
            ))
        for mobile, names in mobiles.items():
            if len(names) > 1:
                self.ctl.reject(step, "users", None, "duplicate_mobile",
                                f"{mobile} shared by {', '.join(names)}", severity="WARN")
        loaded = upsert(self.conn, "users", users, ["user_id"], keep_on_update=keep)
        upsert(self.conn, "seat", seats, ["id"])
        upsert(self.conn, "seat_user", seat_users, ["id"])
        upsert(self.conn, "seat_roles", seat_roles, ["id"])
        self.removed["seat_roles"] = sync_children(
            self.conn, "seat_roles", "seat_id", [r["seat_id"] for r in seat_roles],
            [r["id"] for r in seat_roles], "seat_role", self.tenant)
        reset_sequence(self.conn, "users", "id")
        self.ctl.table(step, "users(EMPLOYEE)", len(staff), loaded)
        self.ctl.table(step, "seat", len(staff), len(seats))
        self.ctl.table(step, "seat_user", len(staff), len(seat_users))
        self.ctl.table(step, "seat_roles", len(staff), len(seat_roles))
        self.summary["staff_users"] = loaded

    # ------------------------------------------------------------------ external
    def _external_users(self, step: str, entity: str, rows: list[dict], templates: list) -> int:
        keep = self.cfg["users_keep_on_update"]
        loaded = upsert(self.conn, "users", rows, ["user_id"], keep_on_update=keep)
        tus = [dict(id=self.reg.generate("template_user", f"{entity}:{legacy}", "users"),
                    user_id=uid, template_id=tid, created_date=self.now, modified_date=self.now)
               for (legacy, uid, tid) in templates]
        upsert(self.conn, "template_users", tus, ["id"])
        self.removed[f"template_users:{entity}"] = sync_children(
            self.conn, "template_users", "user_id", [t["user_id"] for t in tus],
            [t["id"] for t in tus], "template_user", self.tenant)
        self.ctl.table(step, "template_users", len(rows), len(tus))
        return loaded

    def step_partner_users(self) -> None:
        step = "partner_users"
        src = _read(self.mysql, """
            SELECT s.subscriberid, s.username, s.password, p.partnerid, p.partnercompanyname,
                   p.keycontactname, p.keycontactnumber, p.keycontactemail, p.district,
                   p.ptype, p.isactive
            FROM security s JOIN partnerdetail p ON p.partnerid = s.subscriberid
            WHERE s.groupid = 2""")
        orphans = _read(self.mysql, """
            SELECT s.subscriberid FROM security s LEFT JOIN partnerdetail p
              ON p.partnerid = s.subscriberid WHERE s.groupid = 2 AND p.partnerid IS NULL""")
        for o in orphans.itertuples():
            self.ctl.reject(step, "security", o.subscriberid, "orphan_fk", "no partnerdetail row")
        codes = self.cfg["partner_status_codes"]
        rows, links = [], []
        for r in src.to_dict(orient="records"):
            pid = int(r["partnerid"])
            ptype = (_s(r["ptype"]) or "").upper()
            code = codes.get(ptype)
            login = self.cfg["login_type_by_status_code"].get(code)
            if login == "ACCESS_PARTNER":
                apt = self.cfg["access_partner_type"]
                login = apt.get(self.tenant, apt["default"])
            if not login:
                self.ctl.reject(step, "security", pid, "unknown_partner_type", f"ptype '{ptype}'")
                continue
            tid, tname = self.template_for(self.cfg["partner_templates"][login])
            if tid is None:
                self.ctl.reject(step, "security", pid, "template_missing",
                                f"no active template for {login}")
                continue
            uid = self.reg.generate("partner_user", pid, "security.groupid=2")
            username = _s(r["username"]) or str(pid)
            if not self.claim_username(step, "security", pid, username, uid):
                continue
            password = _s(r["password"])
            if not is_bcrypt(password):
                password = hash_many([password], self.cfg["bcrypt_rounds"])[0] if password else None
            mobile = normalize_mobile(r["keycontactnumber"])
            if mobile is None:
                self.ctl.reject(step, "security", pid, "no_valid_mobile",
                                f"{username}: keycontactnumber not a valid mobile", severity="WARN")
            rows.append(dict(
                user_id=uid, username=username,
                empname=_s(r["keycontactname"]) or _s(r["partnercompanyname"]) or username,
                password=password, mobile=mobile, email=_s(r["keycontactemail"]),
                district=_s(r["district"]), type="TEMPLATE", user_subscriber_type=login,
                user_type_id=self.reg.get("partner", pid), user_type_name=_s(r["partnercompanyname"]),
                designation=login, remarks=f"Migrated: legacy security groupid=2 ({ptype})",
                is_active=to_py(r["isactive"]) == 1, is_first_login=False,
                password_changed_at=self.now, last_active_at=self.now,
                failed_login_attempts=0, locked_until=None,
                created_date=self.now, modified_date=self.now,
            ))
            links.append((pid, uid, tid))
        loaded = self._external_users(step, "partner_user", rows, links)
        self.ctl.table(step, "users(TEMPLATE partner)", len(src) + len(orphans), loaded)
        self.summary["partner_users"] = loaded

    def step_subscriber_users(self) -> None:
        step = "subscriber_users"
        src = _read(self.mysql, """
            SELECT s.subscriberid, s.username, s.password, d.firstname, d.middlename, d.lastname,
                   d.mobileno, d.email, d.disabled
            FROM security s JOIN subscriberdetail d ON d.subscriberid = s.subscriberid
            WHERE s.groupid = 1""")
        orphans = _read(self.mysql, """
            SELECT s.subscriberid FROM security s LEFT JOIN subscriberdetail d
              ON d.subscriberid = s.subscriberid WHERE s.groupid = 1 AND d.subscriberid IS NULL""")
        for o in orphans.itertuples():
            self.ctl.reject(step, "security", o.subscriberid, "orphan_fk", "no subscriberdetail row")
        conf = self.cfg["subscriber_login"]
        tid, _ = self.template_for([conf["template"]])
        if tid is None:
            raise RuntimeError(f"Template '{conf['template']}' missing in target")
        recs = src.to_dict(orient="records")
        plains = [(_s(r["password"]) or "") for r in recs]
        to_hash = [p for p in plains if p and not is_bcrypt(p)]
        hashed = iter(hash_many(to_hash, self.cfg["bcrypt_rounds"]))
        rows, links = [], []
        for r, plain in zip(recs, plains):
            sid = int(r["subscriberid"])
            password = None if not plain else (plain if is_bcrypt(plain) else next(hashed))
            uid = self.reg.generate("subscriber_user", sid, "security.groupid=1")
            username = _s(r["username"])
            if not username:
                self.ctl.reject(step, "security", sid, "blank_username")
                continue
            if not self.claim_username(step, "security", sid, username, uid):
                continue
            if password is None:
                self.ctl.reject(step, "security", sid, "password_reset_required",
                                f"{username}: empty legacy password", severity="WARN")
            mobile = normalize_mobile(r["mobileno"])
            if mobile is None:
                self.ctl.reject(step, "security", sid, "no_valid_mobile",
                                f"{username}: mobile not valid", severity="WARN")
            name = " ".join(x for x in (_s(r["firstname"]), _s(r["middlename"]), _s(r["lastname"])) if x)
            rows.append(dict(
                user_id=uid, username=username, empname=name or username,
                password=password, mobile=mobile, email=_s(r["email"]),
                type="TEMPLATE", user_subscriber_type=conf["user_subscriber_type"],
                user_type_id=self.reg.generate("subscriber", sid, "subscriberdetail.subscriberid"),
                user_type_name=name or username,
                remarks="Migrated: legacy security groupid=1",
                is_active=to_py(r["disabled"]) in (0, None), is_first_login=False,
                password_changed_at=self.now, last_active_at=self.now,
                failed_login_attempts=0, locked_until=None,
                created_date=self.now, modified_date=self.now,
            ))
            links.append((sid, uid, tid))
        loaded = self._external_users(step, "subscriber_user", rows, links)
        self.ctl.table(step, "users(TEMPLATE subscriber)", len(src) + len(orphans), loaded)
        self.summary["subscriber_users"] = loaded

    # ------------------------------------------------------------------ main
    def run(self) -> int:
        self.ctl.start()
        print(f"run_id={self.ctl.run_id} tenant={self.tenant} source={self.source_db} "
              f"dry_run={self.dry_run}")
        try:
            self.load_masters()
            staff = _read(self.mysql, "SELECT * FROM users ORDER BY id")
            self.step_roles(staff)
            print(f"roles: created={self.summary['roles_created']} matched={self.summary['roles_matched']}")
            self.step_partners()
            print(f"partners: {self.summary['partners']}")
            self.step_staff(staff)
            print(f"staff users: {self.summary['staff_users']}")
            self.step_partner_users()
            print(f"partner logins: {self.summary['partner_users']}")
            self.step_subscriber_users()
            print(f"subscriber logins: {self.summary['subscriber_users']}")
            self.removed["roles"] = drop_stale_roles(self.conn, self.reg, self.roles_this_run)
            self.summary["removed_stale"] = self.removed
            self.summary["id_map_rows"] = self.ctl.write_id_map(self.reg)
            checks = run_checks(self.conn, self.reg)
            self.summary["checks"] = checks
            failed = [c for c in checks if not c["passed"]]
            if failed:
                raise RuntimeError("Validation failed: " + "; ".join(c["name"] for c in failed))
            status = "DRY_RUN" if self.dry_run else "DONE"
            if self.dry_run:
                self.conn.rollback()
            else:
                self.conn.commit()
            self.ctl.finish(status, self.summary)
            report = write_report(self, status)
            print(f"{status}. Report: {report}")
            return 0
        except Exception as exc:
            self.conn.rollback()
            self.summary["error"] = repr(exc)
            self.ctl.finish("FAILED", self.summary)
            report = write_report(self, "FAILED")
            print(f"FAILED: {exc}\nReport: {report}")
            raise
        finally:
            self.conn.close()
            self.mysql.dispose()
            self.map_engine.dispose()
            self.dmdm_engine.dispose()


def sync_children(conn, table: str, parent_col: str, parents: list, keep_ids: list,
                  entity: str, tenant: str) -> int:
    """Delete rows of migrated parents that this run no longer produces
    (e.g. a seat whose legacy role changed), and their crosswalk rows.
    Rows of other parents are untouched."""
    if not parents:
        return 0
    with conn.cursor() as cur:
        cur.execute(
            f"DELETE FROM {table} WHERE {parent_col} = ANY(%s::uuid[]) "
            "AND NOT (id = ANY(%s::uuid[])) RETURNING id",
            ([str(p) for p in set(parents)], [str(i) for i in keep_ids]),
        )
        gone = [str(r[0]) for r in cur.fetchall()]
        if gone:
            cur.execute("DELETE FROM migration.id_map WHERE tenant = %s AND entity = %s "
                        "AND new_uuid = ANY(%s::uuid[])", (tenant, entity, gone))
        return len(gone)


def drop_stale_roles(conn, reg: IdRegistry, current: set) -> int:
    """Remove roles an earlier run generated (their UUID is the registry UUID of
    their legacy key) that the source no longer yields, only when nothing
    references them any more. Roles created outside the migration are never touched."""
    tenant = reg.tenant
    with conn.cursor() as cur:
        cur.execute(
            "SELECT legacy_id, new_uuid FROM migration.id_map WHERE tenant = %s AND entity = 'role'",
            (tenant,))
        stale = [str(u) for legacy, u in cur.fetchall()
                 if u not in current and u == reg.compute("role", legacy)]
        if not stale:
            return 0
        cur.execute(
            "DELETE FROM roles r WHERE r.id = ANY(%s::uuid[]) "
            "AND NOT EXISTS (SELECT 1 FROM seat_roles WHERE role_id = r.id) "
            "AND NOT EXISTS (SELECT 1 FROM template_roles WHERE role_id = r.id) "
            "AND NOT EXISTS (SELECT 1 FROM role_menus WHERE role_id = r.id) "
            "AND NOT EXISTS (SELECT 1 FROM role_actions WHERE role_id = r.id) "
            "AND NOT EXISTS (SELECT 1 FROM users WHERE role_id = r.id) RETURNING r.id", (stale,))
        gone = [str(r[0]) for r in cur.fetchall()]
        if gone:
            cur.execute("DELETE FROM migration.id_map WHERE tenant = %s AND entity = 'role' "
                        "AND new_uuid = ANY(%s::uuid[])", (tenant, gone))
        return len(gone)


def write_report(p: LoginSetup, status: str) -> Path:
    out = PROJECT_ROOT / "logs" / f"login_setup_{p.tenant}_{p.now:%Y%m%d_%H%M%S}.md"
    out.parent.mkdir(exist_ok=True)
    lines = [
        f"# Login-setup migration report: {p.tenant}",
        "",
        f"- Run id: `{p.ctl.run_id}`",
        f"- Status: **{status}**",
        f"- Source: `{p.source_db}`",
        f"- Started: {p.now}",
        "",
        "## Tables",
        "",
        "| Step | Target | Source rows | Loaded | Skipped |",
        "| --- | --- | ---: | ---: | ---: |",
    ]
    for t in p.ctl.tables:
        lines.append(f"| {t['step']} | {t['target']} | {t['source_rows']} | {t['loaded_rows']} | {t['rejected']} |")
    lines += ["", "## Checks", "", "| Check | Result | Detail |", "| --- | --- | --- |"]
    for c in p.summary.get("checks", []):
        lines.append(f"| {c['name']} | {'PASS' if c['passed'] else 'FAIL'} | {c['detail']} |")
    lines += ["", "## Rejects and warnings", ""]
    by_reason: dict[tuple[str, str, str], list] = {}
    for r in p.ctl.rejects:
        by_reason.setdefault((r["severity"], r["step"], r["reason"]), []).append(r)
    if not by_reason:
        lines.append("None.")
    else:
        lines += ["| Severity | Step | Reason | Count | Examples |", "| --- | --- | --- | ---: | --- |"]
        for (sev, step, reason), items in sorted(by_reason.items()):
            ex = "; ".join((i["detail"] or str(i["legacy_id"])) for i in items[:3])
            lines.append(f"| {sev} | {step} | {reason} | {len(items)} | {ex} |")
    removed = {k: v for k, v in p.removed.items() if v}
    lines += ["", "## Stale rows removed", "", ", ".join(f"{k}: {v}" for k, v in removed.items()) or "None."]
    if "error" in p.summary:
        lines += ["", "## Error", "", f"`{p.summary['error']}`"]
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def run_login_setup(state: str, env: str, dry_run: bool) -> int:
    return LoginSetup(state, env, dry_run).run()
