"""login-setup smoke test: logs migrated users in through the real
user-role service (/api/auth/login + /login/verify-otp) and checks the JWT
claims against the migration crosswalk.

    python tools/login_setup_smoke.py --base http://localhost:18082/bss-user-role-mapping-services \
        --tenant LD --pg-db bss_mapping_ld_prodsim --mysql-db ld_prod_20261125 --otp 123456

DB connections come from .env (same as main.py). The service must run with OTP bypass on. For staff and partner logins the real
password is unknown (legacy BCrypt), so the test swaps in a temporary legacy-format
($2y$) hash of a test password and restores the original hash afterwards. Use
--temp-hash only on a rehearsal database, never on production.
"""

from __future__ import annotations

import argparse
import base64
import json
import sys
from pathlib import Path
import urllib.error
import urllib.request

import bcrypt
import psycopg2
import pymysql

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.config.config_loader import get_mysql_config, get_postgres_config  # noqa: E402  (reads .env)

TEST_PASSWORD = "Mig@Test123"


def post(url: str, body: dict, tenant: str) -> tuple[int, dict]:
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json", "X-Tenant-ID": tenant})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read() or b"{}")


def claims(token: str) -> dict:
    payload = token.split(".")[1]
    payload += "=" * (-len(payload) % 4)
    return json.loads(base64.urlsafe_b64decode(payload))


def unwrap(body: dict) -> dict:
    return body.get("data") if isinstance(body.get("data"), dict) else body


def login(base: str, tenant: str, username: str, password: str, otp: str) -> tuple[bool, str, dict]:
    status, body = post(f"{base}/api/auth/login",
                        {"username": username, "password": password, "tenantId": tenant}, tenant)
    if status != 200:
        return False, f"login HTTP {status}: {body.get('message') or body}", {}
    step1 = unwrap(body)
    status, body = post(f"{base}/api/auth/login/verify-otp",
                        {"otpRefId": step1["otpRefId"], "otp": otp,
                         "loginSessionToken": step1["loginSessionToken"]}, tenant)
    if status != 200:
        return False, f"verify-otp HTTP {status}: {body.get('message') or body}", {}
    data = unwrap(body)
    return True, "ok", {"response": data, "claims": claims(data["token"])}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True)
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--pg-db", required=True)
    ap.add_argument("--mysql-db", required=True)
    ap.add_argument("--otp", default="123456")
    ap.add_argument("--temp-hash", action="store_true",
                    help="swap a temporary hash in for staff/partner users (rehearsal DB only)")
    ap.add_argument("--staff", nargs="*", default=[])
    ap.add_argument("--partners", nargs="*", default=[])
    ap.add_argument("--subscribers", nargs="*", default=[])
    ap.add_argument("--expect-fail", nargs="*", default=[])
    a = ap.parse_args()

    pc = get_postgres_config(a.pg_db)
    pg = psycopg2.connect(host=pc.host, port=pc.port, user=pc.user, password=pc.password, dbname=pc.database)
    pg.autocommit = True
    mc = get_mysql_config(a.mysql_db)
    my = pymysql.connect(host=mc.host, port=mc.port, user=mc.user, password=mc.password, database=mc.database)

    def idmap(entity: str, legacy: str):
        with pg.cursor() as cur:
            cur.execute("SELECT new_uuid::text FROM migration.id_map WHERE tenant=%s AND entity=%s "
                        "AND legacy_id=%s", (a.tenant, entity, legacy))
            row = cur.fetchone()
            return row[0] if row else None

    results = []

    def record(kind, username, ok, detail, extra=""):
        results.append((kind, username, "PASS" if ok else "FAIL", detail, extra))

    # PHP password_hash() writes $2y$; python-bcrypt only writes $2b$, which is the same
    # algorithm, so relabel it to test exactly the legacy format.
    temp = "$2y$" + bcrypt.hashpw(TEST_PASSWORD.encode(), bcrypt.gensalt(10)).decode()[4:]

    def with_temp_hash(username, fn):
        with pg.cursor() as cur:
            cur.execute("SELECT password FROM users WHERE username=%s", (username,))
            original = cur.fetchone()[0]
            cur.execute("UPDATE users SET password=%s WHERE username=%s", (temp, username))
        try:
            return fn(TEST_PASSWORD)
        finally:
            with pg.cursor() as cur:
                cur.execute("UPDATE users SET password=%s, failed_login_attempts=0, "
                            "locked_until=NULL WHERE username=%s", (original, username))

    # staff
    for username in a.staff:
        ok, msg, out = with_temp_hash(username, lambda p: login(a.base, a.tenant, username, p, a.otp))
        if ok:
            c = out["claims"]
            with pg.cursor() as cur:
                cur.execute("SELECT id FROM users WHERE username=%s", (username,))
                legacy = str(cur.fetchone()[0])
            want = idmap("user", legacy)
            roles = [r["name"] for r in c.get("roles", [])]
            ok = c.get("userType") == "EMPLOYEE" and c.get("userId") == want and roles
            msg = f"userType={c.get('userType')} roles={roles} userId matches crosswalk={c.get('userId') == want}"
        record("staff", username, ok, msg)

    # partners
    for username in a.partners:
        ok, msg, out = with_temp_hash(username, lambda p: login(a.base, a.tenant, username, p, a.otp))
        if ok:
            c = out["claims"]
            want = idmap("partner", username)
            ok = c.get("partnerId") == want
            msg = (f"partnerType={c.get('partnerType')} partnerName={c.get('partnerName')} "
                   f"roles={[r['name'] for r in c.get('roles', [])]} partnerId matches crosswalk={ok}")
        record("partner", username, ok, msg)

    # subscribers: real legacy password from the source
    for username in a.subscribers:
        with my.cursor() as cur:
            cur.execute("SELECT subscriberid, password FROM security WHERE groupid=1 AND username=%s",
                        (username,))
            sid, plain = cur.fetchone()
        ok, msg, out = login(a.base, a.tenant, username, plain, a.otp)
        if ok:
            c = out["claims"]
            want = idmap("subscriber", str(sid))
            ok = c.get("subscriberId") == want
            msg = (f"subscriberType={c.get('subscriberType')} roles={[r['name'] for r in c.get('roles', [])]} "
                   f"subscriberId matches crosswalk={ok}")
        record("subscriber (real legacy password)", username, ok, msg)

    for username in a.expect_fail:
        ok, msg, _ = login(a.base, a.tenant, username, "wrong-or-unknown", a.otp)
        record("expected failure", username, not ok, msg)

    print("| Type | Username | Result | Detail |\n| --- | --- | --- | --- |")
    for kind, username, res, detail, _ in results:
        print(f"| {kind} | {username} | {res} | {detail} |")
    return 0 if all(r[2] == "PASS" for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
