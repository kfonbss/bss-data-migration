# MySQL to PostgreSQL Migration

A Python-based migration project to move data from one MySQL source database into multiple PostgreSQL target databases.

The project supports:

- Multiple environments: `dev`, `qa`, `prod`
- State-based configuration
- One MySQL source database
- Multiple PostgreSQL target databases
- Common table mapping
- Environment-specific database names
- Logs separated by environment and state


Database names are configured manually per environment and state.
No database naming pattern is assumed.

## Setup

Create virtual environment:

```bash
python3 -m venv venv
source venv/bin/activate
```

Install dependencies:

```bash
pip install -r requirements.txt
```

Create environment file:

```bash
cp .env.example .env
```

Update `.env` with your local credentials.

## Environment Variables

```env
MYSQL_HOST=localhost
MYSQL_PORT=3306
MYSQL_USER=migration_user
MYSQL_PASSWORD=change_me

POSTGRES_HOST=localhost
POSTGRES_PORT=5432
POSTGRES_USER=postgres
POSTGRES_PASSWORD=change_me
```

## Run Migration

Run all modules for one state and environment:

```bash
python main.py --state ld --env dev
```

Run one module:

```bash
python main.py --state ld --env dev --module billing
```

Run one table:

```bash
python main.py --state ld --env dev --module billing --table bill_master
```

Dry run without moving data:

```bash
python main.py --state ld --env dev --dry-run
```

Truncate target tables before migrating:

```bash
python main.py --state ld --env dev --module mapping --truncate
```

Missing or invalid configured tables are skipped by default. Preflight errors are
printed and also written to a timestamped text file under `logs/`:

```bash
python main.py --state ld --env dev --module inventory
```

By default, the migration checks configured source tables and source columns before
loading data. Tables with missing source tables or source columns are skipped.

## Supported Environments

```text
dev
qa
prod
```

## Notes

* Do not store real passwords in config files.
* Use `.env` for credentials.
* Keep table mappings common when possible.
* Keep database names environment-specific.
* Validate row counts after every table migration.
* Review logs after every migration run.

## login-setup profile: users, partners and logins

`--profile login-setup` migrates staff users (one seat each, roles created from the
legacy `official`/`role`), partners, partner logins and subscriber logins into
the user-role (mapping) DB, so that every migrated user can log in.

* Every legacy key gets a fixed UUID: `uuid5(NAMESPACE_URL, "bss:<tenant>:<entity>:<legacy_id>")`,
  with entities registered in `configs/id_namespaces.yaml`. The crosswalk is stored in
  `migration.id_map` of the target DB; runs, per-table counts and rejects in
  `migration.run`, `migration.run_table`, `migration.reject`.
* Plain-text legacy passwords are BCrypt-hashed; legacy `$2y$` hashes are kept.
* Business rules are in `configs/login_setup/login_setup.yaml`.
* The whole phase is one transaction. Any failed check rolls it all back.
* Re-runs are idempotent (upserts, nothing truncated) and never overwrite password,
  mobile, email or login counters of users who exist already.

```bash
# rehearsal target = deployed schema + seeded masters only
SRC_PGPASSWORD=... PGPASSWORD=... tools/build_rehearsal_target.sh bss_mapping_ld_dev bss_mapping_ld_prodsim bss_dmdm_dev bss_dmdm_prodsim

python main.py --profile login-setup --state ld --env prodsim --dry-run   # everything, then rollback
python main.py --profile login-setup --state ld --env prodsim             # load + commit
# report: logs/login_setup_<TENANT>_<timestamp>.md

# log migrated users in through the real user-role service (OTP bypass on)
python tools/login_setup_smoke.py --base http://localhost:18082/bss-user-role-mapping-services \
  --tenant LD --pg-db bss_mapping_ld_prodsim --mysql-db ld_prod_20261125 --temp-hash \
  --staff ld.spoc --partners 1592750270 --subscribers ld.testuser1
```

The state file needs `tenant:` and the `mapping` and `dmdm` targets (see `configs/states/prodsim/ld.yaml`).
