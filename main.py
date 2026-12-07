import argparse
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import text

from src.config.config_loader import (
    load_base_config,
    load_column_mapping,
    load_state_config,
    load_table_mapping,
)
from src.connections.mysql_connection import create_mysql_engine
from src.connections.postgres_connection import create_postgres_engine
from src.extractors.mysql_extractor import stream_table
from src.loaders.postgres_loader import load_frame, truncate_table
from src.transformers.basic_transformer import (
    get_required_source_columns,
    resolve_source_columns,
    transform_frame,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Migrate BSS data from MySQL to PostgreSQL")
    parser.add_argument("--state", default="ld")
    parser.add_argument("--env", default="dev")
    parser.add_argument(
        "--module",
        choices=["mapping", "inventory", "subscriber", "package", "enquiry", "billing", "dmdm"],
    )
    parser.add_argument("--table")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--truncate", action="store_true")
    parser.add_argument(
        "--profile",
        choices=["login-setup"],
        help="Run a phased migration profile (identity-aware) instead of table copy",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if args.profile == "login-setup":
        from src.login_setup.runner import run_login_setup

        raise SystemExit(run_login_setup(args.state, args.env, args.dry_run))
    base_config = load_base_config()
    state_config = load_state_config(args.state, args.env)
    table_mapping = load_table_mapping(base_config)

    modules = [args.module] if args.module else state_config.get("enabled_modules", [])
    mysql_database = state_config["source"]["mysql"]["database"]
    mysql_engine = create_mysql_engine(database=mysql_database)

    try:
        existing_mysql_tables = get_mysql_tables(mysql_engine)
        existing_mysql_columns = get_mysql_columns(mysql_engine)
        invalid_source_tables: set[str] = set()

        missing_tables = get_missing_source_tables(
            modules=modules,
            table_mapping=table_mapping,
            state_config=state_config,
            existing_tables=existing_mysql_tables,
            selected_table=args.table,
        )
        if missing_tables:
            print_missing_tables(missing_tables)
            invalid_source_tables.update(get_invalid_sources(missing_tables))

        missing_columns = get_missing_source_columns(
            modules=modules,
            table_mapping=table_mapping,
            state_config=state_config,
            base_config=base_config,
            existing_tables=existing_mysql_tables,
            existing_columns=existing_mysql_columns,
            selected_table=args.table,
        )
        if missing_columns:
            print_missing_columns(missing_columns)
            invalid_source_tables.update(get_invalid_sources(missing_columns))

        if missing_tables or missing_columns:
            error_file = write_preflight_error_report(
                missing_tables=missing_tables,
                missing_columns=missing_columns,
            )
            print(f"Preflight validation errors written to {error_file}")

        for module_name in modules:
            migrate_module(
                module_name=module_name,
                args=args,
                base_config=base_config,
                state_config=state_config,
                table_mapping=table_mapping,
                mysql_engine=mysql_engine,
                existing_mysql_tables=existing_mysql_tables,
                existing_mysql_columns=existing_mysql_columns,
                invalid_source_tables=invalid_source_tables,
            )
    finally:
        mysql_engine.dispose()


def migrate_module(
    module_name: str,
    args: argparse.Namespace,
    base_config: dict[str, Any],
    state_config: dict[str, Any],
    table_mapping: dict[str, Any],
    mysql_engine,
    existing_mysql_tables: set[str],
    existing_mysql_columns: dict[str, set[str]],
    invalid_source_tables: set[str],
) -> None:
    module_config = table_mapping["modules"][module_name]
    target_key = module_config["target_database_key"]
    postgres_database = state_config["targets"]["postgres"][target_key]
    postgres_engine = create_postgres_engine(database=postgres_database)

    try:
        for table_config in module_config.get("tables") or []:
            resolved_table_config = resolve_table_config(
                module_name,
                table_config,
                state_config,
            )
            if args.table and args.table not in {
                table_config["source"],
                table_config["target"],
                resolved_table_config["source"],
            }:
                continue
            if resolved_table_config["source"] not in existing_mysql_tables:
                print(
                    "Skipping "
                    f"{resolved_table_config['source']} -> {table_config['target']}: "
                    "source table does not exist in MySQL"
                )
                continue
            if resolved_table_config["source"] in invalid_source_tables:
                print(
                    "Skipping "
                    f"{resolved_table_config['source']} -> {table_config['target']}: "
                    "source table failed preflight validation"
                )
                continue
            migrate_table(
                table_config=resolved_table_config,
                module_name=module_name,
                args=args,
                base_config=base_config,
                mysql_engine=mysql_engine,
                postgres_engine=postgres_engine,
                existing_mysql_columns=existing_mysql_columns,
            )
    finally:
        postgres_engine.dispose()


def migrate_table(
    table_config: dict[str, Any],
    module_name: str,
    args: argparse.Namespace,
    base_config: dict[str, Any],
    mysql_engine,
    postgres_engine,
    existing_mysql_columns: dict[str, set[str]],
) -> None:
    source_table = table_config["source"]
    target_table = table_config["target"]
    schema = base_config.get("migration", {}).get("schema", "public")
    batch_size = int(
        table_config.get("batch_size")
        or base_config.get("migration", {}).get("batch_size", 5000)
    )
    truncate_before_load = args.truncate or bool(
        base_config.get("migration", {}).get("truncate_before_load", False)
    )

    try:
        column_mapping = load_table_column_mapping(
            module_name,
            table_config,
            base_config,
        )
        table_columns = existing_mysql_columns.get(source_table, set())
        source_columns = resolve_source_columns(column_mapping, table_columns)
    except FileNotFoundError:
        if args.table:
            raise
        print(f"Skipping {source_table}: column mapping not implemented yet")
        return

    source_count = count_mysql_rows(
        mysql_engine,
        source_table,
        table_config.get("where"),
        source_columns if table_config.get("distinct") else None,
    )
    print(f"Preparing {source_table} -> {target_table}: {source_count} rows")

    if args.dry_run:
        print(f"Dry run only: {source_table} would be migrated")
        return

    if truncate_before_load:
        truncate_table(postgres_engine, target_table, schema=schema)

    loaded_count = 0
    for chunk in stream_table(
        engine=mysql_engine,
        table_name=source_table,
        columns=source_columns,
        batch_size=batch_size,
        order_by=table_config.get("order_by") or table_config.get("primary_key"),
        where=table_config.get("where"),
        distinct=bool(table_config.get("distinct")),
    ):
        transformed = transform_frame(
            chunk,
            column_mapping,
            transforms=table_config.get("transforms", []),
        )
        loaded_count += load_frame(
            postgres_engine,
            transformed,
            target_table,
            schema=schema,
            disable_fk_checks=module_name == "inventory",
        )
        print(f"Loaded {loaded_count}/{source_count} rows into {target_table}")

    print(f"Finished {source_table} -> {target_table}: {loaded_count} rows loaded")


def count_mysql_rows(
    mysql_engine,
    table_name: str,
    where: str | None = None,
    distinct_columns: list[str] | None = None,
) -> int:
    if distinct_columns:
        column_sql = ", ".join(f"`{column}`" for column in distinct_columns)
        sql = f"SELECT COUNT(*) FROM (SELECT DISTINCT {column_sql} FROM `{table_name}`"
        if where:
            sql = f"{sql} WHERE {where}"
        sql = f"{sql}) AS distinct_rows"
        with mysql_engine.connect() as connection:
            return int(connection.execute(text(sql)).scalar_one())

    sql = f"SELECT COUNT(*) FROM `{table_name}`"
    if where:
        sql = f"{sql} WHERE {where}"
    with mysql_engine.connect() as connection:
        return int(connection.execute(text(sql)).scalar_one())


def get_mysql_tables(mysql_engine) -> set[str]:
    sql = """
        SELECT table_name
        FROM information_schema.tables
        WHERE table_schema = DATABASE()
    """
    with mysql_engine.connect() as connection:
        return {row[0] for row in connection.execute(text(sql))}


def get_mysql_columns(mysql_engine) -> dict[str, set[str]]:
    sql = """
        SELECT table_name, column_name
        FROM information_schema.columns
        WHERE table_schema = DATABASE()
    """
    columns: dict[str, set[str]] = {}
    with mysql_engine.connect() as connection:
        for table_name, column_name in connection.execute(text(sql)):
            columns.setdefault(table_name, set()).add(column_name)
    return columns


def get_missing_source_tables(
    modules: Iterable[str],
    table_mapping: dict[str, Any],
    state_config: dict[str, Any],
    existing_tables: set[str],
    selected_table: str | None = None,
) -> dict[str, list[dict[str, str]]]:
    missing_tables: dict[str, list[dict[str, str]]] = {}

    for module_name in modules:
        module_config = table_mapping["modules"][module_name]
        for table_config in module_config.get("tables") or []:
            resolved_table_config = resolve_table_config(
                module_name,
                table_config,
                state_config,
            )
            if selected_table and selected_table not in {
                table_config["source"],
                table_config["target"],
                resolved_table_config["source"],
            }:
                continue
            if resolved_table_config["source"] in existing_tables:
                continue
            missing_tables.setdefault(module_name, []).append(
                {
                    "source": resolved_table_config["source"],
                    "target": table_config["target"],
                }
            )

    return missing_tables


def get_missing_source_columns(
    modules: Iterable[str],
    table_mapping: dict[str, Any],
    state_config: dict[str, Any],
    base_config: dict[str, Any],
    existing_tables: set[str],
    existing_columns: dict[str, set[str]],
    selected_table: str | None = None,
) -> dict[str, list[dict[str, Any]]]:
    missing_columns: dict[str, list[dict[str, Any]]] = {}

    for module_name in modules:
        module_config = table_mapping["modules"][module_name]
        for table_config in module_config.get("tables") or []:
            resolved_table_config = resolve_table_config(
                module_name,
                table_config,
                state_config,
            )
            if not table_matches_selected(resolved_table_config, selected_table):
                continue

            source_table = resolved_table_config["source"]
            if source_table not in existing_tables:
                continue

            try:
                column_mapping = load_table_column_mapping(
                    module_name,
                    resolved_table_config,
                    base_config,
                )
            except FileNotFoundError:
                continue

            available_columns = existing_columns.get(source_table, set())
            missing = [
                column
                for column in get_required_source_columns(column_mapping)
                if column not in available_columns
            ]
            if missing:
                missing_columns.setdefault(module_name, []).append(
                    {
                        "source": source_table,
                        "target": table_config["target"],
                        "columns": missing,
                    }
                )

    return missing_columns


def resolve_table_config(
    module_name: str,
    table_config: dict[str, Any],
    state_config: dict[str, Any],
) -> dict[str, Any]:
    resolved = dict(table_config)
    override = (
        state_config.get("source_table_overrides", {})
        .get(module_name, {})
        .get(table_config["source"])
    )
    if override:
        resolved["source"] = override
    return resolved


def load_table_column_mapping(
    module_name: str,
    table_config: dict[str, Any],
    base_config: dict[str, Any],
) -> dict[str, Any]:
    source_table = table_config["source"]
    target_table = table_config["target"]
    # Prefer the target-named mapping when source and target differ so pairs like
    # state_district -> district resolve to district.yaml, not state_district.yaml.
    mapping_names = [target_table]
    if source_table not in mapping_names:
        mapping_names.append(source_table)

    candidates: list[dict[str, Any]] = []
    for mapping_name in mapping_names:
        try:
            candidates.append(load_column_mapping(module_name, mapping_name, base_config))
        except FileNotFoundError:
            continue

    if not candidates:
        raise FileNotFoundError(
            f"No column mapping found for {module_name}: "
            f"{source_table} -> {target_table}"
        )

    for mapping in candidates:
        if mapping.get("target_table") == target_table:
            return mapping

    return candidates[0]


def table_matches_selected(
    table_config: dict[str, Any],
    selected_table: str | None,
) -> bool:
    if selected_table is None:
        return True
    return selected_table in {
        table_config["source"],
        table_config["target"],
    }


def get_invalid_sources(
    validation_errors: dict[str, list[dict[str, Any]]],
) -> set[str]:
    return {
        table["source"]
        for tables in validation_errors.values()
        for table in tables
    }


def print_missing_tables(missing_tables: dict[str, list[dict[str, str]]]) -> None:
    print("Missing MySQL source tables:")
    for module_name, tables in missing_tables.items():
        print(f"  {module_name}:")
        for table in tables:
            print(f"    - {table['source']} -> {table['target']}")


def print_missing_columns(missing_columns: dict[str, list[dict[str, Any]]]) -> None:
    print("Missing MySQL source columns:")
    for module_name, tables in missing_columns.items():
        print(f"  {module_name}:")
        for table in tables:
            columns = ", ".join(table["columns"])
            print(f"    - {table['source']} -> {table['target']}: {columns}")


def write_preflight_error_report(
    missing_tables: dict[str, list[dict[str, str]]],
    missing_columns: dict[str, list[dict[str, Any]]],
) -> Path:
    log_dir = Path("logs")
    log_dir.mkdir(exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    error_file = log_dir / f"migration_errors_{timestamp}.txt"
    error_file.write_text(
        "\n".join(build_preflight_error_report(missing_tables, missing_columns)),
        encoding="utf-8",
    )
    return error_file


def build_preflight_error_report(
    missing_tables: dict[str, list[dict[str, str]]],
    missing_columns: dict[str, list[dict[str, Any]]],
) -> list[str]:
    lines = [
        "BSS data migration preflight validation errors",
        f"Generated at: {datetime.now().isoformat(timespec='seconds')}",
        "",
        "Invalid tables are skipped by default.",
    ]

    if missing_tables:
        lines.extend(["", "Missing MySQL source tables:"])
        for module_name, tables in missing_tables.items():
            lines.append(f"  {module_name}:")
            for table in tables:
                lines.append(f"    - {table['source']} -> {table['target']}")

    if missing_columns:
        lines.extend(["", "Missing MySQL source columns:"])
        for module_name, tables in missing_columns.items():
            lines.append(f"  {module_name}:")
            for table in tables:
                columns = ", ".join(table["columns"])
                lines.append(f"    - {table['source']} -> {table['target']}: {columns}")

    lines.append("")
    return lines


if __name__ == "__main__":
    main()
