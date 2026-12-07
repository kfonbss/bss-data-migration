#!/usr/bin/env bash
# Build a local rehearsal target that looks like a fresh production user-role DB:
# the schema of a deployed tenant DB (all Liquibase changesets) plus seeded masters
# only (menus, actions, templates + their roles, zones, organizations, ...), no test data.
#
#   tools/build_rehearsal_target.sh <source-mapping-db> <local-target-db> [source-dmdm-db] [local-dmdm-db]
#   e.g. tools/build_rehearsal_target.sh bss_mapping_ld_dev bss_mapping_ld_prodsim bss_dmdm_dev bss_dmdm_prodsim
#
# Source: AWS DEV (10.0.0.120, KFON-AWS VPN). Target: local Postgres.
# Env: SRC_PGPASSWORD (source appuser password), PGPASSWORD (local postgres password).
# Refuses to overwrite an existing local DB unless FORCE=1.
set -euo pipefail

SRC_DB=${1:?source mapping db}
DST_DB=${2:?local target db}
SRC_DMDM=${3:-}
DST_DMDM=${4:-}
SRC_HOST=${SRC_HOST:-10.0.0.120}
SRC_USER=${SRC_USER:-appuser}
DST_HOST=${DST_HOST:-localhost}
DST_USER=${DST_USER:-postgres}
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

MASTERS="actions categories crm_customer_type crm_customer_subtype crm_subjects crm_subject_mapping
menus organizations zones zone_districts templates transfer_status_list neox_circle_config
databasechangelog databasechangeloglock"

src() { PGPASSWORD="$SRC_PGPASSWORD" "$@" -h "$SRC_HOST" -U "$SRC_USER"; }
dst() { "$@" -h "$DST_HOST" -U "$DST_USER"; }
strip() { sed -i '/^\\restrict\|^\\unrestrict/d' "$1"; }   # pg_dump 18 meta-commands

recreate() {
  local db=$1
  if dst psql -At -d postgres -c "select 1 from pg_database where datname='$db'" | grep -q 1; then
    [ "${FORCE:-0}" = 1 ] || { echo "$db exists; set FORCE=1 to rebuild it"; exit 1; }
    dst psql -q -d postgres -c "DROP DATABASE \"$db\" WITH (FORCE)"
  fi
  dst psql -q -d postgres -c "CREATE DATABASE \"$db\""
}

echo "== $SRC_DB -> $DST_DB"
src pg_dump -d "$SRC_DB" -s -O -x -f "$WORK/schema.sql"
args=(); for t in $MASTERS; do args+=(-t "public.$t"); done
src pg_dump -d "$SRC_DB" -a -O -x --disable-triggers "${args[@]}" -f "$WORK/masters.sql" 2>/dev/null
src psql -d "$SRC_DB" -At -c "copy (select * from roles where id in (select role_id from template_roles) or role_name='ADMIN') to stdout" > "$WORK/roles.copy"
src psql -d "$SRC_DB" -At -c "copy template_roles to stdout" > "$WORK/template_roles.copy"
strip "$WORK/schema.sql"; strip "$WORK/masters.sql"
recreate "$DST_DB"
dst psql -q -v ON_ERROR_STOP=1 -d "$DST_DB" -f "$WORK/schema.sql" >/dev/null
dst psql -q -v ON_ERROR_STOP=1 -d "$DST_DB" -f "$WORK/masters.sql" >/dev/null
dst psql -q -v ON_ERROR_STOP=1 -d "$DST_DB" -c "\copy roles from $WORK/roles.copy" -c "\copy template_roles from $WORK/template_roles.copy"

if [ -n "$SRC_DMDM" ] && [ -n "$DST_DMDM" ]; then
  echo "== $SRC_DMDM -> $DST_DMDM"
  src pg_dump -d "$SRC_DMDM" -O -x -f "$WORK/dmdm.sql"
  strip "$WORK/dmdm.sql"
  recreate "$DST_DMDM"
  dst psql -q -d "$DST_DMDM" -f "$WORK/dmdm.sql" >/dev/null
fi
dst psql -At -d "$DST_DB" -c "select 'changelog rows: '||count(*) from databasechangelog" -c "select 'templates: '||count(*) from templates" -c "select 'users: '||count(*) from users"
echo "done"
