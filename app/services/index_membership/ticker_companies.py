"""Companies that shared an S&P ticker with another one (gh-151).

A ticker is reused, and a price source keeps only one company under it. Each
row of ``config/ticker_companies.csv`` names one company, the inclusive dates
its shares used the ticker, and the price history that is really its own. It
becomes a separate security, so its prices never mix with the other company's.
The history is copied into the local price archive under :attr:`archive_ticker`.
"""

import csv
import gzip
import json
import sqlite3
import sys
from collections.abc import Iterable
from contextlib import closing
from datetime import date, timedelta
from fractions import Fraction
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, model_validator

from app.core.config import ROOT_DIR, WIKI_PRICES_DB
from app.repositories.index_membership_repo import MembershipInterval

COMPANIES_PATH = ROOT_DIR / "config" / "ticker_companies.csv"

type ArchiveRow = tuple[str, str, float, float, float, float, float, float, float]


class TickerCompany(BaseModel):
    """One company's use of a ticker, and where its own prices are."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ticker: str
    company: str
    start_date: date
    end_date: date
    price_source: Literal["EODHD", "WIKI"]
    price_ticker: str

    @model_validator(mode="after")
    def _dates_in_order(self) -> Self:
        if self.start_date > self.end_date:
            raise ValueError(f"{self.ticker} starts after it ends")
        return self

    @property
    def archive_ticker(self) -> str:
        """The name of this company's history, unlike any real ticker."""
        return f"{self.ticker}@{self.end_date:%Y%m%d}"


def load_companies(path: Path = COMPANIES_PATH) -> list[TickerCompany]:
    """Read the company list; two companies may not share a ticker's dates."""
    with path.open(newline="", encoding="utf-8") as handle:
        found = [TickerCompany.model_validate(row) for row in csv.DictReader(handle)]
    found.sort(key=lambda c: (c.ticker, c.start_date))
    for one, two in zip(found, found[1:]):
        if one.ticker == two.ticker and two.start_date <= one.end_date:
            raise ValueError(f"{one.ticker}: {one.company} overlaps {two.company}")
    return found


def split_interval(
    interval: MembershipInterval, company: TickerCompany
) -> tuple[MembershipInterval | None, list[MembershipInterval]]:
    """Return the part of an index interval that is ``company``'s, and the rest."""
    begin, stop = company.start_date, company.end_date + timedelta(days=1)
    start = date.fromisoformat(interval.start_date)
    end = None if interval.end_date is None else date.fromisoformat(interval.end_date)

    def part(a: date, b: date | None) -> list[MembershipInterval]:
        if b is not None and a >= b:
            return []
        dates = {"start_date": a.isoformat(), "end_date": b and b.isoformat()}
        return [interval.model_copy(update=dates)]

    until = stop if end is None else min(stop, end)
    own = part(max(start, begin), until)
    if not own:
        return None, [interval]
    before = part(start, begin) if start < begin else []
    after = part(stop, end) if end is None or stop < end else []
    return own[0], before + after


def _eodhd(folders: Iterable[Path], code: str, kind: str) -> list[dict]:
    """Join the downloads of one code; a later folder wins on the same day."""
    days: dict[str, dict] = {}
    for folder in folders:
        path = folder / f"{code}.{kind}.json.gz"
        if path.exists():
            rows = json.loads(gzip.decompress(path.read_bytes()))
            days |= {r["date"]: r for r in rows}
    return [days[day] for day in sorted(days)]


def eodhd_rows(company: TickerCompany, folders: Iterable[Path]) -> list[ArchiveRow]:
    """Return one EODHD history in the archive's as-traded shape.

    EODHD prices are as traded but its volume is divided for later splits.
    """
    folders = tuple(folders)
    splits = {
        r["date"]: float(Fraction(a) / Fraction(b))
        for r in _eodhd(folders, company.price_ticker, "splits")
        for a, b in [r["split"].split("/")]
    }
    paid = {
        r["date"]: float(r["unadjustedValue"])
        for r in _eodhd(folders, company.price_ticker, "div")
    }
    rows: list[ArchiveRow] = []
    later = 1.0
    for r in reversed(_eodhd(folders, company.price_ticker, "eod")):
        day, ratio = r["date"], splits.get(r["date"], 1.0)
        if r["close"] and day <= company.end_date.isoformat():
            values = (r["open"], r["high"], r["low"], r["close"], r["volume"] / later)
            rows.append(
                (company.archive_ticker, day, *values, paid.get(day, 0.0), ratio)
            )
        later *= ratio
    return rows[::-1]


def copy_histories(
    archive: Path, companies: Iterable[TickerCompany], folders: Iterable[Path]
) -> dict[str, int]:
    """Copy each company's own prices into the archive; return rows per name."""
    counts: dict[str, int] = {}
    folders = tuple(folders)
    with closing(sqlite3.connect(archive)) as conn, conn:
        for company in companies:
            name = company.archive_ticker
            if company.price_source == "EODHD":
                rows = eodhd_rows(company, folders)
            else:
                rows = conn.execute(
                    "SELECT ?, date, open, high, low, close, volume, ex_dividend,"
                    " split_ratio FROM wiki_prices WHERE ticker = ? AND date <= ?",
                    (name, company.price_ticker, company.end_date.isoformat()),
                ).fetchall()
            if not rows:
                raise ValueError(f"no prices for {company.company}")
            conn.execute("DELETE FROM wiki_prices WHERE ticker = ?", (name,))
            conn.executemany(
                "INSERT INTO wiki_prices VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows
            )
            conn.execute(
                "INSERT OR REPLACE INTO wiki_tickers SELECT ticker, MIN(date),"
                " MAX(date), COUNT(*) FROM wiki_prices WHERE ticker = ?",
                (name,),
            )
            counts[name] = len(rows)
    return counts


if __name__ == "__main__":
    print(copy_histories(WIKI_PRICES_DB, load_companies(), map(Path, sys.argv[1:])))
