import re
from collections.abc import Iterable
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import pandas as pd

_MYSQL_DATE_PREFIX = re.compile(r"^(-?\d+)-\d{1,2}-\d{1,2}")
_MYSQL_DATETIME_LIKE = re.compile(
    r"^(-?\d+)-\d{1,2}-\d{1,2}(?:[ T]\d{1,2}:\d{2}:\d{2}(?:\.\d+)?)?$"
)
_PANDAS_NS_MIN_YEAR = 1677
_PANDAS_NS_MAX_YEAR = 2262


def is_optional_column(column: dict[str, Any]) -> bool:
    return bool(column.get("optional"))


def get_source_columns(column_mapping: dict[str, Any]) -> list[str]:
    return [column["source"] for column in column_mapping.get("columns", [])]


def get_required_source_columns(column_mapping: dict[str, Any]) -> list[str]:
    return [
        column["source"]
        for column in column_mapping.get("columns", [])
        if not is_optional_column(column)
    ]


def resolve_source_columns(
    column_mapping: dict[str, Any],
    available_columns: set[str],
) -> list[str]:
    resolved: list[str] = []
    seen: set[str] = set()
    for column in column_mapping.get("columns", []):
        source = column["source"]
        if source in available_columns and source not in seen:
            resolved.append(source)
            seen.add(source)
    return resolved


def get_target_columns(column_mapping: dict[str, Any]) -> list[str]:
    mapped_columns = [
        column["target"]
        for column in column_mapping.get("columns", [])
        if not column.get("omit")
    ]
    generated_columns = list(column_mapping.get("generated_columns", {}).keys())
    combined = [*mapped_columns, *generated_columns]
    seen: set[str] = set()
    unique_columns: list[str] = []
    for column in combined:
        if column in seen:
            continue
        seen.add(column)
        unique_columns.append(column)
    return unique_columns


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

    result = transformed[get_target_columns(column_mapping)]
    return _sanitize_frame(result)


def apply_column_mapping(
    frame: pd.DataFrame,
    column_mapping: dict[str, Any],
) -> pd.DataFrame:
    transformed = pd.DataFrame(index=frame.index)

    for column in column_mapping.get("columns", []):
        target = column["target"]
        source = column["source"]
        if source in frame.columns:
            transformed[target] = frame[source]
        elif is_optional_column(column):
            # Do not overwrite a target already filled by another source mapping
            if target not in transformed.columns:
                transformed[target] = pd.NA
        else:
            raise ValueError(f"Required source column missing from extract: {source}")
        if column.get("map"):
            transformed[target] = _apply_value_map(
                transformed[target],
                column["map"],
                column.get("map_default"),
            )
        if column.get("cast") == "integer":
            transformed[target] = _decimal_to_nullable_integer(transformed[target])
            if "on_overflow" in column and column["on_overflow"] in (None, "null"):
                transformed[target] = _null_integer_overflow(transformed[target])
        elif column.get("cast") == "boolean":
            transformed[target] = _to_nullable_boolean(transformed[target])
        elif column.get("cast") == "string":
            transformed[target] = _to_nullable_string(transformed[target])
        elif column.get("cast") == "datetime":
            transformed[target] = _to_datetime(transformed[target])

        suffix_from = column.get("suffix_from")
        max_length = column.get("max_length")
        if suffix_from:
            # Append id for uniqueness, trimming the base name so the
            # suffix always fits within max_length (e.g. "Long Name…-42").
            transformed[target] = _suffix_with_id(
                transformed[target],
                transformed[suffix_from],
                separator=column.get("suffix_separator", "-"),
                max_length=max_length,
            )
        elif max_length is not None:
            transformed[target] = _truncate_string(transformed[target], max_length)

        fillna = column.get("fillna")
        if fillna is not None:
            transformed[target] = transformed[target].fillna(fillna)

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
            if rule.get("cast") == "string":
                transformed[target] = _to_nullable_string(transformed[target])
            elif rule.get("cast") == "boolean":
                transformed[target] = _to_nullable_boolean(transformed[target])
            elif rule.get("cast") == "integer":
                transformed[target] = _decimal_to_nullable_integer(transformed[target])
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
        if rule.get("skip_zero") and value in (0, "0"):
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
    normalized = series.map(_normalize_mysql_datetime)
    parsed = pd.to_datetime(normalized, errors="coerce")
    return _coerce_datetime64_ns(parsed)


def _is_out_of_pandas_ns_year(year: int | None) -> bool:
    return year is None or year <= 0 or year < _PANDAS_NS_MIN_YEAR or year > _PANDAS_NS_MAX_YEAR


def _coerce_datetime64_ns(series: pd.Series) -> pd.Series:
    if pd.api.types.is_datetime64_any_dtype(series):
        try:
            return series.astype("datetime64[ns]")
        except pd.errors.OutOfBoundsDatetime:
            pass

    def to_ns(value: Any) -> pd.Timestamp:
        if pd.isna(value):
            return pd.NaT
        try:
            timestamp = pd.Timestamp(value)
            if _is_out_of_pandas_ns_year(timestamp.year):
                return pd.NaT
            return timestamp.to_datetime64()
        except (OverflowError, pd.errors.OutOfBoundsDatetime, ValueError, TypeError):
            return pd.NaT

    return pd.Series(
        (to_ns(value) for value in series.tolist()),
        index=series.index,
        dtype="datetime64[ns]",
    )


def _normalize_mysql_datetime(value: Any) -> Any:
    if pd.isna(value):
        return pd.NA
    if isinstance(value, str):
        stripped = value.strip()
        if stripped == "":
            return ""
        if stripped.startswith("0000-00-00"):
            return pd.NA
        if not _MYSQL_DATETIME_LIKE.match(stripped):
            return value
        year_match = _MYSQL_DATE_PREFIX.match(stripped)
        if year_match is not None:
            try:
                if _is_out_of_pandas_ns_year(int(year_match.group(1))):
                    return pd.NA
            except ValueError:
                return pd.NA
    if hasattr(value, "year") and _is_out_of_pandas_ns_year(getattr(value, "year", None)):
        return pd.NA
    return value


def _apply_value_map(
    series: pd.Series,
    mapping: dict[Any, Any],
    default: Any = None,
) -> pd.Series:
    return series.map(lambda value: mapping.get(value, default))


def _strip_null_bytes(value: Any) -> Any:
    if pd.isna(value):
        return pd.NA
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, bytes):
        return value.replace(b"\x00", b"").decode("utf-8", errors="replace")
    return value


def _sanitize_value(value: Any) -> Any:
    return _normalize_mysql_datetime(_strip_null_bytes(value))


def _sanitize_frame(frame: pd.DataFrame) -> pd.DataFrame:
    sanitized = frame.copy()
    for column in sanitized.columns:
        sanitized[column] = sanitized[column].map(_sanitize_value)
    return sanitized


def _decimal_to_nullable_integer(series: pd.Series) -> pd.Series:
    numeric = pd.to_numeric(series, errors="coerce")
    return numeric.round().astype("Int64")


def _null_integer_overflow(series: pd.Series) -> pd.Series:
    min_value = -(2**31)
    max_value = 2**31 - 1
    overflow = series.notna() & ((series < min_value) | (series > max_value))
    if not overflow.any():
        return series
    result = series.copy()
    result.loc[overflow] = pd.NA
    return result


def _to_nullable_boolean(series: pd.Series) -> pd.Series:
    numeric = pd.to_numeric(series, errors="coerce")
    return numeric.astype("Int64").astype("boolean")


def _to_nullable_string(series: pd.Series) -> pd.Series:
    return series.map(lambda value: None if pd.isna(value) else str(value))


def _suffix_with_id(
    series: pd.Series,
    id_series: pd.Series,
    *,
    separator: str = "-",
    max_length: int | None = None,
) -> pd.Series:
    def build(value: Any, id_value: Any) -> str | None:
        if pd.isna(value):
            return None
        base = str(value)
        if pd.isna(id_value):
            text = base
        else:
            suffix = f"{separator}{id_value}"
            if max_length is not None:
                # Prefer keeping the full id suffix; shorten the name only.
                allowed = max(0, max_length - len(suffix))
                base = base[:allowed]
            text = f"{base}{suffix}"
        if max_length is not None:
            return text[:max_length]
        return text

    return pd.Series(
        (
            build(value, id_value)
            for value, id_value in zip(series.tolist(), id_series.tolist(), strict=True)
        ),
        index=series.index,
        dtype="object",
    )


def _truncate_string(series: pd.Series, max_length: int) -> pd.Series:
    def truncate(value: Any) -> Any:
        if pd.isna(value):
            return None
        text = str(value)
        return text[:max_length]

    return series.map(truncate)
