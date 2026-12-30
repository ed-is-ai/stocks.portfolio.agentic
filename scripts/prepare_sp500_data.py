"""Copy the sp500-data price file into a small local database.

The dataset (github.com/Johnbrick123/sp500-data) has a close for every S&P 500
member day, but for many old companies nothing else. Its prices may not be shared,
so the copy stays in the gitignored ``data`` folder (gh-151). It is one of the
sources ``app.services.index_membership.unify_prices`` matches and joins.

Run: uv run --with duckdb python -m scripts.prepare_sp500_data prices.parquet
"""

import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from app.core.config import SP500_DATA_DB


def main(prices: Path, target: Path = SP500_DATA_DB) -> int:
    """Write every as-traded history and return how many rows there were."""
    import duckdb  # pyrefly: ignore[missing-import]  # only this script needs it

    # Yahoo's closes in the file are divided by later splits, so they are skipped.
    rows = (
        duckdb.connect()
        .execute(
            "SELECT ticker, strftime(date, '%Y-%m-%d'), open, high, low, close,"
            " volume, dividends, stock_splits FROM read_parquet(?)"
            " WHERE close > 0 AND date >= '1997-12-31' AND ticker NOT IN (SELECT ticker"
            " FROM read_parquet(?) WHERE source LIKE 'yahoo%' AND ticker IS NOT NULL)",
            [str(prices), str(prices)],
        )
        .fetchall()
    )
    if not rows:
        raise SystemExit("No prices in that file; the copy was not changed.")
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(".partial")
    partial.unlink(missing_ok=True)
    with closing(sqlite3.connect(partial)) as conn, conn:
        conn.execute(
            "CREATE TABLE prices (label, date, open, high, low, close, volume,"
            " dividend, split, PRIMARY KEY (label, date)) WITHOUT ROWID"
        )
        conn.executemany(f"INSERT INTO prices VALUES ({', '.join('?' * 9)})", rows)
    partial.replace(target)
    return len(rows)


if __name__ == "__main__":
    print(main(Path(sys.argv[1])), "rows")
