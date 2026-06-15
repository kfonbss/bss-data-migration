from dataclasses import dataclass
import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
import yaml


load_dotenv()

PROJECT_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class DatabaseConfig:
    host: str
    port: int
    user: str
    password: str
    database: str | None = None


def _get_required_env(name: str) -> str:
    value = os.getenv(name)
    if value is None or value == "":
        raise ValueError(f"Missing required environment variable: {name}")
    return value


def _get_int_env(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None or value == "":
        return default
    try:
        return int(value)
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be an integer") from exc


def get_mysql_config(database: str | None = None) -> DatabaseConfig:
    return DatabaseConfig(
        host=_get_required_env("MYSQL_HOST"),
        port=_get_int_env("MYSQL_PORT", 3306),
        user=_get_required_env("MYSQL_USER"),
        password=_get_required_env("MYSQL_PASSWORD"),
        database=database or os.getenv("MYSQL_DATABASE"),
    )


def get_postgres_config(database: str | None = None) -> DatabaseConfig:
    return DatabaseConfig(
        host=_get_required_env("POSTGRES_HOST"),
        port=_get_int_env("POSTGRES_PORT", 5432),
        user=_get_required_env("POSTGRES_USER"),
        password=_get_required_env("POSTGRES_PASSWORD"),
        database=database or os.getenv("POSTGRES_DATABASE"),
    )


def load_yaml(path: str | Path) -> dict[str, Any]:
    config_path = Path(path)
    if not config_path.is_absolute():
        config_path = PROJECT_ROOT / config_path
    with config_path.open("r", encoding="utf-8") as file_obj:
        return yaml.safe_load(file_obj) or {}


def load_base_config() -> dict[str, Any]:
    return load_yaml("configs/base.yaml")


def load_state_config(state: str, env: str) -> dict[str, Any]:
    return load_yaml(Path("configs") / "states" / env / f"{state}.yaml")


def load_table_mapping(base_config: dict[str, Any] | None = None) -> dict[str, Any]:
    config = base_config or load_base_config()
    mapping_path = config.get("paths", {}).get(
        "table_mapping",
        "configs/mappings/table_mapping.yaml",
    )
    return load_yaml(mapping_path)


def load_column_mapping(
    module_name: str,
    table_name: str,
    base_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    config = base_config or load_base_config()
    mappings_dir = config.get("paths", {}).get(
        "column_mappings_dir",
        "configs/mappings/columns",
    )
    return load_yaml(Path(mappings_dir) / module_name / f"{table_name}.yaml")
