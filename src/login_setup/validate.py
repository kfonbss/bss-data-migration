"""Post-load checks. Each must pass or the whole login-setup transaction is rolled back."""

from __future__ import annotations

from typing import Any

CHECKS: list[tuple[str, str, str]] = [
    # (name, sql returning a count of bad rows, what a failure means)
    (
        "every crosswalk login exists in users",
        """SELECT count(*) FROM migration.id_map m LEFT JOIN users u ON u.user_id = m.new_uuid
           WHERE m.tenant = %(tenant)s
             AND m.entity IN ('user','partner_user','subscriber_user') AND u.user_id IS NULL""",
        "a generated login UUID has no users row",
    ),
    (
        "every active EMPLOYEE has an active seat with a role",
        """SELECT count(*) FROM users u
           WHERE u.type = 'EMPLOYEE' AND u.is_active AND NOT EXISTS (
             SELECT 1 FROM seat_user su JOIN seat s ON s.id = su.seat_id AND s.is_active
             JOIN seat_roles sr ON sr.seat_id = s.id
             WHERE su.user_id = u.user_id AND su.is_active)""",
        "login would fail with 'Seat is not mapped' / 'No roles mapped'",
    ),
    (
        "every EMPLOYEE has at most one active seat",
        """SELECT count(*) FROM (SELECT user_id FROM seat_user WHERE is_active
           GROUP BY user_id HAVING count(*) > 1) x""",
        "findByUser...IsActiveTrue would return two rows",
    ),
    (
        "every TEMPLATE user has exactly one active template",
        """SELECT count(*) FROM users u WHERE u.type = 'TEMPLATE' AND (
             SELECT count(*) FROM template_users tu JOIN templates t ON t.id = tu.template_id
             WHERE tu.user_id = u.user_id AND t.is_active) <> 1""",
        "login would fail with 'External User Template is not mapped'",
    ),
    (
        "partner logins point at a real partner",
        """SELECT count(*) FROM users u LEFT JOIN partnerdetail p ON p.id = u.user_type_id
           WHERE u.user_subscriber_type IN ('LNP','ANP','AGNP','MSP','ISP','OTT','IPTV','ONT')
             AND u.parent_user_id IS NULL AND p.id IS NULL""",
        "token partnerId would be empty or wrong",
    ),
    (
        "subscriber logins carry the registry subscriber UUID",
        """SELECT count(*) FROM users u JOIN migration.id_map m
             ON m.new_uuid = u.user_id AND m.entity = 'subscriber_user' AND m.tenant = %(tenant)s
           LEFT JOIN migration.id_map s
             ON s.entity = 'subscriber' AND s.tenant = m.tenant AND s.legacy_id = m.legacy_id
           WHERE s.new_uuid IS DISTINCT FROM u.user_type_id""",
        "Phase 2 subscriberdetail.id would not match the login",
    ),
    (
        "partnergroup FKs resolve",
        """SELECT count(*) FROM partnergroup g
           WHERE (g.anp IS NOT NULL AND g.partner_detail_id IS NULL)
              OR (g.agp IS NOT NULL AND g.agp <> 0 AND g.partner_agnp_id IS NULL)
              OR (g.msp IS NOT NULL AND g.msp <> 0 AND g.partner_msp_id IS NULL)
              OR (g.isp IS NOT NULL AND g.isp <> 0 AND g.partner_isp_id IS NULL)""",
        "partner hierarchy broken",
    ),
    (
        "usernames unique ignoring case",
        "SELECT count(*) FROM (SELECT lower(username) FROM users GROUP BY 1 HAVING count(*) > 1) x",
        "findByUsernameIgnoreCase would return two rows",
    ),
    (
        "passwords are BCrypt or empty",
        "SELECT count(*) FROM users WHERE password IS NOT NULL AND password !~ '^\\$2[aby]\\$' "
        "AND user_id IN (SELECT new_uuid FROM migration.id_map WHERE tenant = %(tenant)s)",
        "non-BCrypt hashes can never match (reported as password_reset_required)",
    ),
    (
        "users.id sequence is ahead of the data",
        "SELECT CASE WHEN (SELECT last_value FROM users_id_seq) >= "
        "(SELECT COALESCE(max(id),0) FROM users) THEN 0 ELSE 1 END",
        "the next user created in the UI would fail with a duplicate key",
    ),
    (
        "partnergroup sequence is ahead of the data",
        "SELECT CASE WHEN (SELECT last_value FROM partnergroup_partnergroupid_seq) >= "
        "(SELECT COALESCE(max(partnergroupid),0) FROM partnergroup) THEN 0 ELSE 1 END",
        "the next partner group would fail with a duplicate key",
    ),
]

# Warnings that are reported but do not fail the run
SOFT = {"passwords are BCrypt or empty"}


def run_checks(conn, registry) -> list[dict[str, Any]]:
    results = []
    with conn.cursor() as cur:
        for name, sql, meaning in CHECKS:
            cur.execute(sql, {"tenant": registry.tenant})
            bad = cur.fetchone()[0]
            passed = bad == 0 or name in SOFT
            results.append(dict(
                name=name, passed=passed,
                detail="0 bad rows" if bad == 0 else f"{bad} bad rows: {meaning}",
            ))
    return results
