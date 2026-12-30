"""Companies that shared an S&P ticker with another one (gh-151).

A ticker is reused, and a price source keeps only one company under it. Each
row of ``config/ticker_companies.csv`` names one company, the inclusive dates
its shares used the ticker, and the price history that is really its own. It
becomes a separate security, so its prices never mix with the other company's.
The history is copied into the local price archive under :attr:`archive_ticker`.

The list also holds companies Yahoo no longer has. ``config/renamed_tickers.csv``
covers those that only changed ticker: their old index dates join the new one.
"""

import csv
import gzip
import json
import sqlite3
import sys
from collections.abc import Iterable, Mapping
from contextlib import closing
from datetime import date, timedelta
from fractions import Fraction
from math import prod
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, model_validator

from app.core.config import ROOT_DIR, WIKI_PRICES_DB
from app.repositories.index_membership_repo import MembershipInterval

COMPANIES_PATH = ROOT_DIR / "config" / "ticker_companies.csv"
RENAMES_PATH = ROOT_DIR / "config" / "renamed_tickers.csv"

#: Splits EODHD has wrong, by code and day, as new shares per old one. Each day's
#: price change shows the true ratio (gh-151).
SPLIT_FIXES: dict[tuple[str, str], float] = {
    ("GTW", "1999-09-08"): 1.0,  # Earlier prices are already divided by it.
    ("JWN", "1999-12-21"): 0.467,  # Earlier prices are 0.467 of WIKI's.
    ("KATE", "2002-01-17"): 1.0,  # Earlier prices are already divided by it.
    ("MRO", "2002-12-20"): 0.5,  # Earlier prices are halved; WIKI has no jump.
    ("PBCT", "2007-04-16"): 1.0,  # Earlier prices are already divided by it.
    ("RTN", "2001-05-14"): 1.0,  # A 1-for-20 that WIKI and the price do not show.
    ("SII_old", "2005-08-25"): 2.0,  # Halved that day with no split listed.
    ("WWY", "2001-03-01"): 4.0,  # Earlier prices are double what was traded.
}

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


def load_renames(path: Path = RENAMES_PATH) -> dict[str, str]:
    """Read ``old ticker -> ticker the same shares use now``."""
    with path.open(newline="", encoding="utf-8") as handle:
        found = {r["old_ticker"]: r["new_ticker"] for r in csv.DictReader(handle)}
    if chained := found.keys() & found.values():
        raise ValueError(f"renamed more than once: {sorted(chained)}")
    return found


def rename_intervals(
    intervals: Iterable[MembershipInterval], renames: Mapping[str, str]
) -> list[MembershipInterval]:
    """Give renamed companies one ticker, joining index dates that touch.

    A joined interval keeps the key of the one that ends last, so an exit
    pinned to the day of the rename does not end it.
    """
    found: list[MembershipInterval] = []
    named = (
        i.model_copy(update={"ticker": renames.get(i.ticker, i.ticker)})
        for i in intervals
    )
    for item in sorted(named, key=lambda i: (i.ticker, i.start_date)):
        last = found[-1] if found else None
        if last is None or last.ticker != item.ticker:
            found.append(item)
        elif last.end_date is not None and last.end_date < item.start_date:
            found.append(item)
        else:
            ends_last = max(last, item, key=lambda i: i.end_date or "9999")
            dates = {"start_date": last.start_date}
            found[-1] = ends_last.model_copy(update=dates)
    return found


def _eodhd(folders: Iterable[Path], code: str, kind: str) -> list[dict]:
    """Join the downloads of one code; a later folder wins on the same day."""
    days: dict[str, dict] = {}
    for folder in folders:
        path = folder / f"{code}.{kind}.json.gz"
        if path.exists():
            rows = json.loads(gzip.decompress(path.read_bytes()))
            days |= {r["date"]: r for r in rows}
    return [days[day] for day in sorted(days)]


def _split_ratios(
    code: str, prices: list[dict], splits: list[dict]
) -> dict[str, float]:
    """Return the splits that still have to be applied to as-traded prices.

    EODHD sometimes lists a split its earlier prices are already divided by.
    Its adjusted price then moves like the plain close, and the split is left
    out. A split on a day without a price counts on the next one.
    """
    listed = {
        r["date"]: float(Fraction(*map(Fraction, r["split"].split("/"))))
        for r in splits
    }
    found: dict[str, float] = {}
    for before, row in zip(prices, prices[1:]):
        ratio = prod(v for d, v in listed.items() if before["date"] < d <= row["date"])
        if ratio == 1.0:
            continue
        plain = row["close"] / before["close"]
        old, new = before.get("adjusted_close"), row.get("adjusted_close")
        if old and new and abs(plain - new / old) < abs(plain * ratio - new / old):
            continue
        found[row["date"]] = ratio
    return found | {day: v for (name, day), v in SPLIT_FIXES.items() if name == code}


def eodhd_rows(company: TickerCompany, folders: Iterable[Path]) -> list[ArchiveRow]:
    """Return one EODHD history in the archive's as-traded shape.

    EODHD prices are as traded but its volume is divided for later splits.
    """
    folders, code = tuple(folders), company.price_ticker
    prices = [r for r in _eodhd(folders, code, "eod") if r["close"]]
    splits = _split_ratios(code, prices, _eodhd(folders, code, "splits"))
    paid = {
        r["date"]: float(r["unadjustedValue"]) for r in _eodhd(folders, code, "div")
    }
    rows: list[ArchiveRow] = []
    later = 1.0
    for r in reversed(prices):
        day, ratio = r["date"], splits.get(r["date"], 1.0)
        if day <= company.end_date.isoformat():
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
