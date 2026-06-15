from collections.abc import Iterator, Sequence

import pandas as pd
from sqlalchemy import text
from sqlalchemy.engine import Engine


def stream_table(
    engine: Engine,
    table_name: str,
    columns: Sequence[str],
    batch_size: int,
    order_by: str | None = None,
    where: str | None = None,
    distinct: bool = False,
) -> Iterator[pd.DataFrame]:
    column_sql = ", ".join(f"`{column}`" for column in columns)
    distinct_sql = "DISTINCT " if distinct else ""
    sql = f"SELECT {distinct_sql}{column_sql} FROM `{table_name}`"
    if where:
        sql = f"{sql} WHERE {where}"
    if order_by:
        sql = f"{sql} ORDER BY `{order_by}`"

    with engine.connect() as connection:
        for chunk in pd.read_sql_query(
            text(sql),
            connection,
            chunksize=batch_size,
        ):
            yield chunk
