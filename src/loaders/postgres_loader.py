import pandas as pd
from sqlalchemy import text
from sqlalchemy.engine import Engine


def truncate_table(
    engine: Engine,
    table_name: str,
    schema: str = "public",
    *,
    cascade: bool = True,
) -> None:
    cascade_sql = " CASCADE" if cascade else ""
    with engine.begin() as connection:
        connection.execute(
            text(f'TRUNCATE TABLE "{schema}"."{table_name}"{cascade_sql}')
        )


def load_frame(
    engine: Engine,
    frame: pd.DataFrame,
    table_name: str,
    schema: str = "public",
) -> int:
    if frame.empty:
        return 0

    frame.to_sql(
        name=table_name,
        con=engine,
        schema=schema,
        if_exists="append",
        index=False,
        method="multi",
    )
    return len(frame)
