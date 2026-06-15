from collections.abc import Iterable
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import pandas as pd


def get_source_columns(column_mapping: dict[str, Any]) -> list[str]:
    return [column["source"] for column in column_mapping.get("columns", [])]


def get_target_columns(column_mapping: dict[str, Any]) -> list[str]:
    mapped_columns = [column["target"] for column in column_mapping.get("columns", [])]
    generated_columns = list(column_mapping.get("generated_columns", {}).keys())
    return [*mapped_columns, *generated_columns]


def transform_frame(
    frame: pd.DataFrame,
    column_mapping: dict[str, Any],
    transforms: Iterable[str] | None = None,
) -> pd.DataFrame:
    transformed = apply_column_mapping(frame, column_mapping)
    if column_mapping.get("generated_columns"):
        transformed = apply_generated_columns(transformed, column_mapping)
    for transform_name in transforms or []:
        if transform_name == "subscriberinovoice_defaults":
            # legacy explicit trigger; generated now auto-applied above when present
            pass
        else:
            raise ValueError(f"Unknown transform: {transform_name}")

    return transformed[get_target_columns(column_mapping)]


def apply_column_mapping(
    frame: pd.DataFrame,
    column_mapping: dict[str, Any],
) -> pd.DataFrame:
    transformed = pd.DataFrame(index=frame.index)

    for column in column_mapping.get("columns", []):
        target = column["target"]
        transformed[target] = frame[column["source"]]
        if column.get("cast") == "integer":
            transformed[target] = _decimal_to_nullable_integer(transformed[target])
        elif column.get("cast") == "boolean":
            transformed[target] = _to_nullable_boolean(transformed[target])

    return transformed


def apply_generated_columns(
    frame: pd.DataFrame,
    column_mapping: dict[str, Any],
) -> pd.DataFrame:
    transformed = frame.copy()

    for target, rule in column_mapping.get("generated_columns", {}).items():
        if "value" in rule:
            transformed[target] = rule["value"]
        elif "source" in rule:
            transformed[target] = transformed[rule["source"]]
        elif "uuid_from" in rule:
            transformed[target] = _uuid_from(transformed[rule["uuid_from"]], rule)
        elif "coalesce" in rule:
            transformed[target] = _coalesce_datetime(transformed, rule)
        else:
            raise ValueError(f"No generation rule configured for column: {target}")

    return transformed


def _uuid_from(series: pd.Series, rule: dict[str, Any]) -> pd.Series:
    namespace = rule.get("namespace", "bss-data-migration")

    def build_uuid(value: Any) -> str | None:
        if pd.isna(value):
            return None
        return str(uuid5(NAMESPACE_URL, f"{namespace}:{value}"))

    return series.map(build_uuid)


def _coalesce_datetime(frame: pd.DataFrame, rule: dict[str, Any]) -> pd.Series:
    now = pd.Timestamp.now().floor("s")
    result = pd.Series(pd.NaT, index=frame.index, dtype="datetime64[ns]")

    for source_column in rule["coalesce"]:
        result = result.combine_first(_to_datetime(frame[source_column]))

    if rule.get("fallback") == "now":
        result = result.fillna(now)

    return result


def _to_datetime(series: pd.Series) -> pd.Series:
    return pd.to_datetime(series, errors="coerce")


def _decimal_to_nullable_integer(series: pd.Series) -> pd.Series:
    numeric = pd.to_numeric(series, errors="coerce")
    return numeric.round().astype("Int64")


def _to_nullable_boolean(series: pd.Series) -> pd.Series:
    numeric = pd.to_numeric(series, errors="coerce")
    return numeric.astype("Int64").astype("boolean")
