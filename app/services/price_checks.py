"""Look for faults in the past prices the strategy backtests use.

Read-only over the active backtest snapshot's pinned price revisions, the
index membership and any second price source on disk. The checks are the ones
that found real faults by hand in GH-149: a ticker reused by another company,
returns a second source does not show, stuck or barely traded prices, missing
days, and one company stored twice. They raise suspicions, not verdicts; the
user decides, and the stored prices are never changed.
"""

import gzip
import json
import math
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Iterable
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import closing
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from threading import Event
from typing import Literal, cast

import numpy as np
import pandas as pd

from app.core.config import (
    BACKTEST_DB,
    EODHD_PRICE_DIRS,
    HISTORICAL_PRICE_CACHE,
    INDEX_MEMBERSHIP_DB,
    PRICE_CHECKS_DB,
    ROOT_DIR,
    WIKI_PRICES_DB,
)
from app.repositories.historical_price_repo import (
    HistoricalPriceRepository,
    StoredHistoricalEvidence,
)
from app.repositories.price_checks_repo import (
    RANGES,
    Kind,
    FixKind,
    PriceChecksRepository,
    PriceComparison,
    PriceFinding,
    PriceFix,
    PriceOverride,
    Source,
    SourcePrices,
)
from app.services.backtest.price_corrections import resolve as resolve_correction
from app.services.backtest.price_corrections import scale_dividends, use_source
from app.services.backtest.run_input_manifest import SourcePricesV1, SourceRowV1
from app.services.index_membership import unify_prices
from app.services.index_membership.coverage import read_only
from app.services.ticker_ids import Listing, check_ids
from app.services.index_membership.ticker_companies import load_companies

#: Prices before this are not used by any backtest.
CHECK_FROM = pd.Timestamp("2000-01-01")
#: A one-day move this large needs a second source to confirm it.
JUMP = 0.25
#: Sources whose returns for a day differ by more than this disagree.
DAY_GAP = 0.10
#: Two sources of one company's daily returns correlate above this.
SAME_COMPANY = 0.90
#: Two different companies' daily returns do not correlate above this.
DUPLICATE = 0.97
#: An index member trades far more than this many dollars a day.
MIN_DOLLAR_VOLUME = 1_000_000
#: This many closes in a row at one price is not real trading.
STUCK_DAYS = 10
#: Calendar days of missing prices worth reporting.
GAP_DAYS = 30
#: Two sources' dividends for a day differ by more than this share.
DIVIDEND_GAP = 0.05
#: This many wrong or missing dividends are worth reporting.
MIN_DIVIDENDS = 3
MIN_DAYS = 60
MAX_EVIDENCE = 5
#: Exits after which a company's own shares stop trading.
GONE = {
    "acquisition": "was taken over",
    "bankruptcy": "went bankrupt",
    "delisting": "was delisted",
}

#: What an override does, as the user picks it.
Change = Literal["leave_out", "EODHD", "WIKI", "dividends", "split", "payout"]

#: Each second source's total-return ``index``, as-traded ``traded`` close and
#: dividends ``paid`` that day.
Others = dict[Source, pd.DataFrame]
Spans = tuple[tuple[pd.Timestamp, pd.Timestamp], ...]
Fixes = list[PriceFix]


@dataclass(frozen=True)
class Exit:
    """When and why a company left the index."""

    day: pd.Timestamp
    reason: str


@dataclass(frozen=True)
class Stock:
    """One stock's stored prices and when it was in the index."""

    security_id: str
    ticker: str
    data_revision: str
    provider: str
    spans: Spans
    #: Daily total-return index, closes (split-adjusted and as traded), dollar
    #: volume, dividends paid and spin-off adjustments by session.
    prices: pd.DataFrame


def _finding(
    stock: Stock,
    kind: Kind,
    start: pd.Timestamp,
    end: pd.Timestamp,
    summary: str,
    evidence: Iterable[str] = (),
) -> PriceFinding:
    return PriceFinding(
        security_id=stock.security_id,
        kind=kind,
        ticker=stock.ticker,
        data_revision=stock.data_revision,
        start_date=start.date(),
        end_date=end.date(),
        summary=summary,
        evidence=tuple(evidence),
    )


def in_index(stock: Stock) -> pd.DataFrame:
    """Return the prices of the days the stock was in the index."""
    days = stock.prices.index
    inside = np.zeros(len(days), dtype=bool)
    for start, end in stock.spans:
        inside |= (days >= start) & (days < end)
    return stock.prices[inside]


def check_identity(stock: Stock, exits: Iterable[Exit]) -> PriceFinding | None:
    """Flag prices that start late or outlive the company: a reused ticker."""
    if stock.prices.empty or not stock.spans:
        return None
    first, last = stock.prices.index[0], stock.prices.index[-1]
    slack = pd.Timedelta(days=GAP_DAYS)
    reasons: list[tuple[str, pd.Timestamp, pd.Timestamp]] = []
    for start, end in stock.spans:
        if first > start + slack:
            text = (
                f"Joined the index by {start.date()}, but prices only start"
                f" {first.date()}."
            )
            reasons.append((text, start, end))
    for left in exits:
        if left.reason in GONE and last > left.day + slack:
            text = (
                f"The company {GONE[left.reason]} in {left.day:%B %Y}, but prices"
                f" run to {last.date()}."
            )
            reasons.append((text, stock.spans[0][0], left.day))
    if not reasons:
        return None
    return _finding(
        stock,
        "identity",
        min(start for _, start, _ in reasons),
        min(max(end for _, _, end in reasons), last),
        reasons[0][0],
        [text for text, _, _ in reasons[1:]],
    )


def check_gap(stock: Stock, sessions: pd.DatetimeIndex) -> PriceFinding | None:
    """Flag long stretches in the index without a price.

    Prices that only start after the stock joined are ``check_identity``'s.
    """
    held = stock.prices.index
    if held.empty:
        return None
    found: list[tuple[pd.Timestamp, pd.Timestamp]] = []
    for start, end in stock.spans:
        expected = sessions[(sessions >= max(start, held[0])) & (sessions < end)]
        # Each expected day's position among held days is constant across a hole.
        position = held.searchsorted(expected)
        missing = ~expected.isin(held)
        for hole in np.unique(position[missing]):
            days = expected[missing & (position == hole)]
            if (days[-1] - days[0]).days >= GAP_DAYS:
                found.append((days[0], days[-1]))
    if not found:
        return None
    days = sum((end - start).days + 1 for start, end in found)
    return _finding(
        stock,
        "gap",
        found[0][0],
        found[-1][1],
        f"No prices for {days:,} days while in the index.",
        [f"{a.date()} to {b.date()}" for a, b in found[:MAX_EVIDENCE]],
    )


def check_volume(stock: Stock) -> PriceFinding | None:
    """Flag years that barely trade and prices that do not move."""
    prices = in_index(stock)
    if len(prices) < MIN_DAYS:
        return None
    reasons: list[tuple[str, pd.Timestamp, pd.Timestamp]] = []
    dollars = prices.dollars.fillna(0)
    for year, traded in dollars.groupby(pd.DatetimeIndex(prices.index).year):
        if len(traded) >= 20 and traded.median() < MIN_DOLLAR_VOLUME:
            text = f"{year}: usually ${traded.median():,.0f} of shares a day"
            reasons.append((text, traded.index[0], traded.index[-1]))
    moved = np.flatnonzero(np.diff(prices.close.to_numpy(), prepend=np.nan) != 0)
    lengths = np.diff(moved, append=len(prices))
    for first, length in zip(moved, lengths):
        if length >= STUCK_DAYS:
            days = prices.index[first : first + length]
            text = f"{length} days at {prices.close.iloc[first]:,.2f}"
            reasons.append((f"{text} from {days[0]:%Y-%m-%d}", days[0], days[-1]))
    if not reasons:
        return None
    return _finding(
        stock,
        "volume",
        min(start for _, start, _ in reasons),
        max(end for _, _, end in reasons),
        "Trades far too little for a large company, or its price is stuck.",
        [text for text, _, _ in reasons[:MAX_EVIDENCE]],
    )


def _days(count: int) -> str:
    return f"{count} day{'' if count == 1 else 's'}"


def compare(
    stock: Stock, others: Others, start: pd.Timestamp, end: pd.Timestamp
) -> PriceComparison:
    """Return what every source shows between two days."""

    def shown(prices: pd.DataFrame) -> SourcePrices:
        rows = prices.reindex([start, end])
        before, after = (None if pd.isna(v) else float(v) for v in rows.traded)
        change = float(rows["index"].iloc[1] / rows["index"].iloc[0] - 1)
        return SourcePrices(
            before=before, after=after, change=change if math.isfinite(change) else None
        )

    every: Others = {"App": stock.prices, **others}
    return PriceComparison(
        start=start.date(),
        end=end.date(),
        provider=stock.provider,
        sources={name: shown(prices) for name, prices in every.items()},
    )


def _compared(stock: Stock, others: Others, finding: PriceFinding) -> PriceFinding:
    """Add the prices at both ends of a finding that names no single days."""
    days = stock.prices.loc[str(finding.start_date) : str(finding.end_date)].index
    if finding.kind in ("duplicate", "reused") or finding.comparisons or len(days) < 2:
        return finding
    ends = compare(stock, others, days[0], days[-1])
    return finding.model_copy(update={"comparisons": (ends,)})


def fix_prices(prices: pd.DataFrame, fix: PriceFix) -> pd.DataFrame:
    """Return one source's prices with a split or payout put right.

    A split can be missing or counted twice; whichever way leaves the smaller
    move that day is the one applied.
    """
    day = pd.Timestamp(fix.day)
    place = int(prices.index.searchsorted(day))
    if place in (0, len(prices)) or prices.index[place] != day:
        raise ValueError(f"{fix.source} has no price change for {fix.ticker} that day")
    index = prices["index"].copy()
    growth = float(index.iloc[place] / index.iloc[place - 1])
    if fix.kind == "payout":
        fixed = growth + fix.amount / float(prices.traded.iloc[place - 1])
    else:
        fixed = min(
            growth * fix.amount, growth / fix.amount, key=lambda g: abs(math.log(g))
        )
    index.iloc[place:] *= fixed / growth
    return prices.assign(index=index)


def _fixed(
    prices: pd.DataFrame, stock_key: tuple[str, str], source: Source, fixes: Fixes
) -> pd.DataFrame:
    for fix in fixes:
        if ((fix.security_id, fix.data_revision), fix.source) == (stock_key, source):
            try:
                prices = fix_prices(prices, fix)
            except ValueError:
                continue  # That source's file changed since; the flag returns.
    return prices


def check_returns(stock: Stock, others: Others) -> list[PriceFinding]:
    """Compare daily returns with other sources; flag what none confirms."""
    index = in_index(stock)["index"]
    own = index.pct_change().iloc[1:]
    if own.empty:
        return []
    gaps: dict[str, pd.Series] = {}
    unlike: list[str] = []
    for name, other in others.items():
        both = pd.concat([index, other["index"]], axis=1, join="inner").dropna()
        change = both.pct_change().iloc[1:]
        if change.empty:
            continue
        ours, theirs = change.iloc[:, 0], change.iloc[:, 1]
        gaps[name] = (ours - theirs).abs()
        # Capped, so one bad day does not look like a different company.
        cap = (-DAY_GAP, DAY_GAP)
        alike = float(ours.clip(*cap).corr(theirs.clip(*cap)))
        if len(both) >= MIN_DAYS and alike < SAME_COMPANY:
            unlike.append(
                f"Moves differently from {name}: {alike:.0%} alike over"
                f" {len(both):,} days. One of them may be another company."
            )
    # A day's gap is the best any source manages: one agreeing source is enough.
    gap = pd.DataFrame(gaps, index=own.index).min(axis=1)
    wrong = gap[gap > DAY_GAP].sort_values(ascending=False)

    def shown(days: pd.Index) -> tuple[PriceComparison, ...]:
        """Compare the largest of these days with the day before each."""
        places = index.index.get_indexer(days[:MAX_EVIDENCE])
        return tuple(
            compare(stock, others, index.index[i - 1], index.index[i]) for i in places
        )

    found: list[PriceFinding] = []
    if unlike or len(wrong):
        summary = " ".join(unlike) or (
            f"No second source shows our price change on {_days(len(wrong))}."
            " Look for a missing payout or split."
        )
        span = own.index if unlike else wrong.index
        found.append(
            _finding(stock, "disagree", span.min(), span.max(), summary).model_copy(
                update={"comparisons": shown(wrong.index)}
            )
        )
    alone = own[(own.abs() > JUMP) & gap.isna()]
    if len(alone):
        largest = alone.reindex(alone.abs().sort_values(ascending=False).index)
        found.append(
            _finding(
                stock,
                "jump",
                alone.index.min(),
                alone.index.max(),
                f"Moved more than {JUMP:.0%} on {_days(len(alone))}, with no second"
                " source to confirm it.",
            ).model_copy(update={"comparisons": shown(largest.index)})
        )
    return found


def check_dividends(stock: Stock, others: Others) -> PriceFinding | None:
    """Flag regular dividends that other sources do not confirm.

    One agreeing source is enough, with two exceptions about spin-offs, whose
    price adjustment Yahoo and EODHD sometimes apply to dividends wrongly. WIKI
    differing by exactly that adjustment is believed even if EODHD agrees with
    the app, and EODHD is ignored once WIKI mostly sides with the app against it.
    """
    prices = in_index(stock)
    if "paid" not in prices or prices.empty:
        return None
    ours = prices.paid[prices.paid > 0]
    ratios, near = {}, pd.Timedelta(days=10)
    unpaid: pd.DatetimeIndex | None = None
    for name, other in others.items():
        listed = other.paid[other.paid > 0] if "paid" in other else pd.Series()
        if listed.empty:
            continue
        both = ours.index.intersection(listed.index)
        ratios[name] = (ours[both] / listed[both]).reindex(ours.index)
        inside = listed.index.intersection(prices.index[prices.paid.notna()])
        apart = [d for d in inside if not len(ours[d - near : d + near])]
        unpaid = pd.DatetimeIndex(apart) if unpaid is None else unpaid.union(apart)
    if not ratios or unpaid is None:
        return None
    ratio = pd.DataFrame(ratios)
    off = (ratio - 1).abs() > DIVIDEND_GAP
    spun = prices.spun[ours.index]
    spin = pd.Series(False, ours.index)
    if "WIKI" in ratio:
        wiki = ratio["WIKI"]
        spin = off["WIKI"] & (wiki / spun - 1).abs().lt(0.02)
        if "EODHD" in ratio:
            disputed = off["EODHD"] & wiki.notna()
            if (disputed & ~off["WIKI"]).sum() > disputed.sum() / 2:
                off["EODHD"] = False
    agree = (ratio.notna() & ~off).any(axis=1)
    wrong = pd.DatetimeIndex(ours.index[(off.any(axis=1) & ~agree) | spin])
    reasons, days = [], pd.DatetimeIndex([])
    factor = None
    if len(wrong) >= MIN_DIVIDENDS:
        days = days.union(wrong)
        shown = ratio.loc[wrong].where(off.loc[wrong]).bfill(axis=1).iloc[:, 0]
        factor = round(float((1 / shown).median()), 6)
        if spin[wrong].mean() > 0.5:
            factor = round(float((1 / spun[wrong]).median()), 6)
            # The same mistake runs up to the spin-off, past where WIKI ends.
            days = days.union(spun.index[spun == spun[wrong].iloc[-1]])
        reasons.append(
            f"{len(wrong)} of {len(ours)} dividends differ from another source."
            f" The app's are usually {1 / factor:.4g} times as large."
        )
    if len(unpaid) >= MIN_DIVIDENDS:
        days = days.union(unpaid)
        reasons.append(f"The app has no record of {len(unpaid)} dividends.")
    if not reasons:
        return None

    def line(day: pd.Timestamp) -> str:
        found = [("App", prices.paid)] + [(n, o.paid) for n, o in others.items()]
        listed = (f"{n} ${v[day]:,.4g}" for n, v in found if v.get(day, 0) > 0)
        return f"{day.date()}: {', '.join(listed)}"

    picked = days[np.unique(np.linspace(0, len(days) - 1, MAX_EVIDENCE).astype(int))]
    return _finding(
        stock, "dividends", days[0], days[-1], " ".join(reasons), map(line, picked)
    ).model_copy(update={"factor": factor})


def check_duplicates(stocks: list[Stock]) -> list[PriceFinding]:
    """Flag pairs of stocks whose returns are nearly the same."""
    by_id = {s.security_id: s for s in stocks}
    returns = pd.DataFrame(
        {key: s.prices["index"].pct_change() for key, s in by_id.items()}
    )
    alike = returns.corr(min_periods=250).to_numpy()
    matches: dict[str, list[tuple[str, float]]] = {}
    for a, b in zip(*np.where(np.triu(alike > DUPLICATE, k=1))):
        left, right = returns.columns[a], returns.columns[b]
        matches.setdefault(left, []).append((right, float(alike[a, b])))
    found = []
    for key, pairs in matches.items():
        stock = by_id[key]
        names = ", ".join(by_id[other].ticker for other, _ in pairs)
        days = stock.prices.index
        found.append(
            _finding(
                stock,
                "duplicate",
                days[0],
                days[-1],
                f"Moves almost exactly like {names}. The same company twice, or"
                " two share classes?",
                [f"{by_id[o].ticker}: {v:.1%} alike" for o, v in pairs[:MAX_EVIDENCE]],
            )
        )
    return found


def total_return(close: pd.Series, dividend: pd.Series, split: pd.Series) -> pd.Series:
    """Chain as-traded closes, dividends and splits into a return index."""
    growth = (close + dividend) * split / close.shift()
    return growth.fillna(1.0).cumprod()


def _prices(evidence: StoredHistoricalEvidence) -> pd.DataFrame:
    """Decode one revision into return index, close and dollar volume."""

    def column(name: str) -> list[float]:
        values = (row.get(name) for row in evidence.rows)
        return [math.nan if v is None else float.fromhex(str(v)) for v in values]

    days = pd.to_datetime([str(row["session"]) for row in evidence.rows])
    frame = pd.DataFrame(
        {name: column(name) for name in ("close", "adj_close", "volume")}, index=days
    )
    frame = frame[frame.close > 0]
    if frame.adj_close.notna().all():
        index = frame.adj_close
    else:
        # Closes and dividends are both already divided by later splits here.
        dividend = pd.Series(0.0, frame.index)
        for action in evidence.actions:
            day = pd.Timestamp(str(action["session"]))
            value = float.fromhex(str(action["value"]))
            if action["action_type"] == "dividend":
                dividend[frame.index == day] = value
        one = pd.Series(1.0, frame.index)
        index = total_return(frame.close, dividend, one)
    traded, spun = frame.close.copy(), pd.Series(1.0, frame.index)
    paid = pd.Series(0.0, frame.index)
    for action in evidence.actions:
        day, value = str(action["session"]), float.fromhex(str(action["value"]))
        if action["action_type"] == "dividend":
            paid[paid.index == day] = value
    for action in evidence.actions:
        day, value = str(action["session"]), float.fromhex(str(action["value"]))
        if action["action_type"] == "split":
            before = traded.index < pd.Timestamp(day)
            traded[before] *= value
            paid[before] *= value
            # A real split is a simple ratio such as 3-for-2; a spin-off is not.
            if abs(float(Fraction(value).limit_denominator(20)) - value) > 1e-6:
                spun[before] *= value
    return pd.DataFrame(
        {
            "paid": paid,
            "spun": spun,
            "index": index,
            "close": frame.close,
            "traded": traded,
            "dollars": frame.close * frame.volume,
        }
    )


def wiki_prices(conn: sqlite3.Connection, ticker: str) -> pd.DataFrame | None:
    """Return the WIKI archive's return index and closes for an S&P ticker."""
    rows = conn.execute(
        "SELECT date, close, COALESCE(ex_dividend, 0), COALESCE(split_ratio, 1)"
        " FROM wiki_prices WHERE ticker = ? AND close > 0 ORDER BY date",
        (ticker.replace(".", "_"),),
    ).fetchall()
    if not rows:
        return None
    days, close, dividend, split = zip(*rows)
    frame = pd.DataFrame(
        {"c": close, "d": dividend, "s": split}, index=pd.to_datetime(days)
    )
    index = total_return(frame.c, frame.d, frame.s)
    return pd.DataFrame({"index": index, "traded": frame.c})


def eodhd_prices(
    ticker: str, folders: Iterable[Path] = EODHD_PRICE_DIRS
) -> pd.DataFrame | None:
    """Return the EODHD download's return index and closes for an S&P ticker."""
    for folder in folders:
        path = folder / f"{ticker.replace('.', '-')}.eod.json.gz"
        if not path.exists():
            continue
        rows = json.loads(gzip.decompress(path.read_bytes()))
        if isinstance(rows, list) and rows:
            days = pd.to_datetime([r["date"] for r in rows])
            columns = {"index": "adjusted_close", "traded": "close"}
            frame = pd.DataFrame(
                {name: [r[key] for r in rows] for name, key in columns.items()},
                index=days,
                dtype=float,
            )
            return frame[frame["index"] > 0].groupby(level=0).last()
    return None


def _eodhd_rows(ticker: str) -> list[tuple]:
    """Return an EODHD download's as-traded days, payouts and splits.

    Its prices are as traded, but its volume is divided for later splits.
    """

    def read(kind: str) -> dict[str, dict]:
        days: dict[str, dict] = {}
        for folder in reversed(EODHD_PRICE_DIRS):  # The first folder wins.
            path = folder / f"{ticker.replace('.', '-')}.{kind}.json.gz"
            if path.exists():
                rows = json.loads(gzip.decompress(path.read_bytes()))
                days |= {r["date"]: r for r in rows if isinstance(r, dict)}
        return days

    paid, ratios = read("div"), {}
    for day, row in read("splits").items():
        new, old = map(float, row["split"].split("/"))
        ratios[day] = new / old
    found, later = [], 1.0
    for day, row in sorted(read("eod").items(), reverse=True):
        prices = [row[name] for name in ("open", "high", "low", "close")]
        payout = paid[day]["unadjustedValue"] if day in paid else 0.0
        ratio = ratios.get(day, 1.0)
        found.append((day, *prices, (row["volume"] or 0) / later, payout, ratio))
        later *= ratio
    return found[::-1]


def _paid(source: Source, ticker: str) -> dict[pd.Timestamp, float]:
    """Return the dividends a second source lists, as paid that day."""
    if source == "EODHD":
        found: dict[str, float] = {}
        for folder in reversed(EODHD_PRICE_DIRS):  # The first folder wins.
            path = folder / f"{ticker.replace('.', '-')}.div.json.gz"
            if path.exists():
                rows = json.loads(gzip.decompress(path.read_bytes()))
                found |= {r["date"]: r["unadjustedValue"] or 0.0 for r in rows}
    else:
        with closing(_wiki_connection()) as conn:
            found = dict(
                conn.execute(
                    "SELECT date, ex_dividend FROM wiki_prices"
                    " WHERE ticker = ? AND ex_dividend > 0",
                    (ticker.replace(".", "_"),),
                )
            )
    return {pd.Timestamp(day): float(value) for day, value in found.items()}


def _wiki_rows(ticker: str) -> list[tuple]:
    with closing(_wiki_connection()) as conn:
        return conn.execute(
            "SELECT date, open, high, low, close, COALESCE(volume, 0),"
            " COALESCE(ex_dividend, 0), COALESCE(split_ratio, 1) FROM wiki_prices"
            " WHERE ticker = ? ORDER BY date",
            (ticker.replace(".", "_"),),
        ).fetchall()


def _origin(evidence: StoredHistoricalEvidence) -> str:
    """Return the source the app's prices came from.

    Joined prices are all kept in the WIKI archive, wherever they came from.
    """
    name = evidence.requested_symbol
    if "@" in name:
        for company in load_companies():
            if company.archive_ticker == name:
                return company.price_source.lower()
    return evidence.provider


def source_prices(
    evidence: StoredHistoricalEvidence,
    choice: PriceOverride,
    fixes: Fixes,
    *,
    through: date = date.max,
) -> SourcePricesV1 | None:
    """Return the chosen source's prices for the app's days in the range, if any.

    Splits and payouts the user added to that source are included. Raises
    ``ValueError`` when it has no usable price on one of those days.
    """
    if choice.source in ("App", "SP500_DATA"):
        raise ValueError("choose EODHD or WIKI")
    end = min(choice.end_date, through)
    if choice.source.lower() == _origin(evidence):
        raise ValueError(
            f"the app's {choice.ticker} prices are already {choice.source}"
        )
    read = _eodhd_rows if choice.source == "EODHD" else _wiki_rows
    held = {
        date.fromisoformat(day): values
        for day, *values in read(choice.ticker)
        if all(values[:4]) and min(values[:4]) > 0
    }
    added = {
        (fix.day, fix.kind): fix.amount
        for fix in fixes
        if (fix.security_id, fix.source) == (choice.security_id, choice.source)
        and fix.data_revision == evidence.data_revision
    }
    days = [date.fromisoformat(str(row["session"])) for row in evidence.rows]
    days = [day for day in days if choice.start_date <= day <= end]
    if not days:
        return None
    if missing := [day for day in days if day not in held]:
        raise ValueError(
            f"{choice.source} has no {choice.ticker} price on {len(missing):,} of"
            f" {_days(len(days))}, the first on {missing[0]}"
        )
    rows: list[SourceRowV1] = []
    for day in days:
        first, high, low, last, volume, payout, ratio = held[day]
        payout += added.get((day, "payout"), 0.0)
        ratio = added.get((day, "split"), ratio)
        # A rounded high or low can sit just inside the open or the close.
        high, low = max(first, high, last), min(first, low, last)
        values = (first, high, low, last, volume, payout, ratio)
        one, two, three, four, five, six, seven = (Decimal(str(v)) for v in values)
        rows.append((day, one, two, three, four, five, six, seven))
    return SourcePricesV1(
        security_id=choice.security_id,
        source=choice.source,
        start=choice.start_date,
        end=end,
        rows=tuple(rows),
    )


@dataclass(frozen=True)
class Member:
    """An index member of the active snapshot and the prices pinned to it."""

    security_id: str
    ticker: str
    data_revision: str
    spans: Spans


def snapshot_members(conn: sqlite3.Connection) -> list[Member]:
    """Return the active snapshot's index members with their price revisions."""
    active = conn.execute(
        "SELECT profile_hash, canonical_manifest_json FROM active_snapshot_profile"
        " JOIN snapshot_profiles USING (profile_hash)"
        " JOIN reconstruction_rosters USING (roster_digest)"
    ).fetchone()
    if active is None:
        raise ValueError("no strategy history has been prepared yet")
    roster = json.loads(active[1])
    tickers = {
        (
            row["provider"],
            row["provider_symbol"],
            str(row["membership_intervals"]),
        ): row["symbol"]
        for source in roster["sources"]
        if source["source"] == "sp500_point_in_time"
        for row in source["original_payload"]
    }
    # SQLite returns the revision of the row holding the MAX.
    pinned = {
        security_id: revision
        for security_id, _, revision in conn.execute(
            "SELECT security_id, MAX(snapshot_month), provider_data_revision"
            " FROM snapshot_members WHERE profile_hash = ?"
            " AND resolution = 'valid_scan' GROUP BY security_id",
            (active[0],),
        )
    }
    members = []
    for row in roster["members"]:
        intervals = row["membership_intervals"]
        if not intervals or row["security_id"] not in pinned:
            continue
        key = (row["provider"], row["provider_symbol"], str(intervals))
        spans = tuple(
            (max(pd.Timestamp(start), CHECK_FROM), pd.Timestamp(end or "2099-01-01"))
            for start, end in intervals
            if end is None or pd.Timestamp(end) > CHECK_FROM
        )
        if spans:
            members.append(
                Member(
                    security_id=row["security_id"],
                    ticker=str(tickers.get(key) or row["provider_symbol"]),
                    data_revision=pinned[row["security_id"]],
                    spans=spans,
                )
            )
    return members


def index_exits(conn: sqlite3.Connection) -> dict[tuple[str, str], str]:
    """Return why each ticker's membership ended, by (ticker, exit date)."""
    return {
        (ticker, day): reason
        for ticker, day, reason in conn.execute(
            "SELECT ticker, exit_date, event_type FROM terminal_events"
            " WHERE import_id = (SELECT MAX(import_id) FROM terminal_events)"
        )
    }


def check_all(
    stocks: list[Stock],
    exits: dict[tuple[str, str], str],
    second_sources: Callable[[Stock], Others],
) -> tuple[list[PriceFinding], int]:
    """Run every check; return findings and how many had a second source."""
    sessions = pd.DatetimeIndex([])
    if stocks:
        counts = pd.concat([s.prices.close for s in stocks]).groupby(level=0).size()
        # A real session is one that most of a typical day's stocks traded on.
        sessions = pd.DatetimeIndex(
            counts.index[counts.to_numpy() > counts.median() / 4]
        )
    findings: list[PriceFinding] = []
    compared = 0
    for stock in stocks:
        left = [
            Exit(end, exits[(stock.ticker, f"{end:%Y-%m-%d}")])
            for _, end in stock.spans
            if (stock.ticker, f"{end:%Y-%m-%d}") in exits
        ]
        others = second_sources(stock)
        compared += bool(others)
        one = [check_identity(stock, left), check_gap(stock, sessions)]
        one += [check_volume(stock), check_dividends(stock, others)]
        one += check_returns(stock, others)
        findings += [_compared(stock, others, f) for f in one if f is not None]
    return findings + check_duplicates(stocks), compared


def _load(
    prices: HistoricalPriceRepository,
    member: Member,
    fixes: Fixes,
    choices: Iterable[PriceOverride] = (),
) -> Stock:
    """Read one member's pinned prices, with the user's changes to them."""
    evidence = stored = prices.get(member.data_revision)
    choices = tuple(choices)
    for choice in choices:
        if choice.security_id != member.security_id:
            continue
        if choice.kind == "dividends":
            if choice.data_revision == member.data_revision:
                dates = choice.start_date, choice.end_date
                evidence = scale_dividends(evidence, *dates, choice.amount or 0.0)
        elif choice.kind == "use_source":
            try:
                chosen = source_prices(stored, choice, fixes)
            except ValueError:
                continue  # That source's file changed since; the flag returns.
            evidence = use_source(evidence, chosen) if chosen else evidence
    key = (member.security_id, member.data_revision)
    frame = _fixed(_prices(evidence).loc[CHECK_FROM:], key, "App", fixes)
    for choice in choices:
        if (choice.security_id, choice.kind) == (member.security_id, "leave_out"):
            # Nothing is held then, so its dividends do not matter.
            used = (frame.index < pd.Timestamp(choice.start_date)) | (
                frame.index > pd.Timestamp(choice.end_date)
            )
            frame = frame.assign(paid=frame.paid.where(used))
    return Stock(
        security_id=member.security_id,
        ticker=member.ticker,
        data_revision=member.data_revision,
        provider=_origin(evidence),
        spans=member.spans,
        prices=frame,
    )


def _second_sources(wiki: sqlite3.Connection, stock: Stock, fixes: Fixes) -> Others:
    """Read the other sources' prices, with the user's fixes to them.

    The source the app's own prices came from would only confirm itself.
    """
    found: dict[Source, pd.DataFrame | None] = {
        "EODHD": eodhd_prices(stock.ticker),
        "WIKI": wiki_prices(wiki, stock.ticker),
    }
    key = (stock.security_id, stock.data_revision)
    return {
        name: _fixed(prices, key, name, fixes).assign(
            paid=pd.Series(_paid(name, stock.ticker), dtype=float)
        )
        for name, prices in found.items()
        if prices is not None and name.lower() != stock.provider
    }


def _price_store() -> HistoricalPriceRepository:
    return HistoricalPriceRepository(lambda: read_only(HISTORICAL_PRICE_CACHE))


def _member(security_id: str) -> Member:
    with closing(read_only(BACKTEST_DB)) as conn:
        for member in snapshot_members(conn):
            if member.security_id == security_id:
                return member
    raise ValueError("That stock is no longer in the prepared strategy history")


def _read(
    member: Member, fixes: Fixes, choices: Iterable[PriceOverride] = ()
) -> tuple[Stock, Others]:
    stock = _load(_price_store(), member, fixes, choices)
    with closing(_wiki_connection()) as wiki:
        return stock, _second_sources(wiki, stock, fixes)


def _check_fix(member: Member, fix: PriceFix) -> None:
    """Raise ``ValueError`` when a fix cannot apply to that source and day."""
    if member.data_revision != fix.data_revision:
        raise ValueError(f"{fix.ticker} has new prices; check prices again first")
    stock, others = _read(member, [])
    prices = {"App": stock.prices, **others}.get(fix.source)
    if prices is None:
        raise ValueError(f"{fix.source} has no prices for {fix.ticker}")
    fix_prices(prices, fix)
    if fix.source == "App":
        access = _price_store().open_read(fix.data_revision)
        try:
            resolve_correction(access, fix)  # Backtests must be able to use it.
        finally:
            access.close()


def add_fix(repo: PriceChecksRepository, fix: PriceFix, reason: str) -> None:
    """Save a split or payout and check the stock again.

    Raises ``ValueError`` when it cannot apply or no reason is given.
    """
    member = _member(fix.security_id)
    _check_fix(member, fix)
    repo.add_fix(fix, reason)
    _recheck(repo, member)


def _chosen(repo: PriceChecksRepository) -> list[PriceOverride]:
    return [o for o in repo.overrides() if o.enabled and o.kind in RANGES]


def choose_source(
    repo: PriceChecksRepository,
    finding: PriceFinding,
    source: Source,
    dates: tuple[date, date],
    reason: str,
) -> None:
    """Use another source's prices for some dates, and check the stock again.

    Raises ``ValueError`` when it lacks those prices, another override clashes or
    no reason is given.
    """
    if unify_prices.is_match(finding.security_id):
        unify_prices.choose(repo, finding, source, dates, reason)
        return
    member = _member(finding.security_id)
    if member.data_revision != finding.prices:
        raise ValueError(f"{finding.ticker} has new prices; check prices again first")
    _check_choice(repo, member, source, dates)
    repo.add_range(finding, "use_source", dates, reason, source)
    _recheck(repo, member)


def _check_choice(
    repo: PriceChecksRepository,
    member: Member,
    source: Source,
    dates: tuple[date, date],
) -> None:
    """Raise ``ValueError`` when a source cannot give its prices for the dates."""
    if source == "App":
        raise ValueError("choose another source")
    choice = PriceOverride(
        id=0,
        security_id=member.security_id,
        ticker=member.ticker,
        data_revision=member.data_revision,
        kind="use_source",
        source=source,
        start_date=dates[0],
        end_date=dates[1],
        amount=None,
        reason="",
        enabled=True,
        outdated=False,
    )
    evidence = _price_store().get(member.data_revision)
    if source_prices(evidence, choice, repo.fixes()) is None:
        raise ValueError(f"the app has no {member.ticker} prices on those dates")


def _check_dividends(
    member: Member, dates: tuple[date, date], factor: float | None
) -> None:
    """Raise ``ValueError`` when a dividend correction would change nothing."""
    if factor is None or not 0 <= factor <= 100 or factor == 1:
        raise ValueError("say what to multiply its dividends by, such as 0.755")
    if not any(
        action["action_type"] == "dividend"
        and str(dates[0]) <= str(action["session"]) <= str(dates[1])
        for action in _price_store().get(member.data_revision).actions
    ):
        raise ValueError(f"the app has no {member.ticker} dividends on those dates")


@dataclass(frozen=True)
class UsedPrices:
    """The prices backtests hold for one stock now, and any chosen over them."""

    provider: str
    first: str
    last: str
    choices: tuple[PriceOverride, ...]


def used_prices(repo: PriceChecksRepository, ticker: str) -> list[UsedPrices]:
    """Return where backtests get each stock that used a ticker from today."""
    try:
        with closing(read_only(BACKTEST_DB)) as conn:
            members = [m for m in snapshot_members(conn) if m.ticker == ticker]
    except (sqlite3.Error, ValueError):  # No strategy history was prepared here.
        return []
    found = []
    for member in members:
        try:
            evidence = _price_store().get(member.data_revision)
        except (sqlite3.Error, LookupError, ValueError):
            continue  # The stored prices are not on this computer.
        days = sorted(str(row["session"]) for row in evidence.rows)
        if not days:
            continue
        chosen = tuple(
            o
            for o in _chosen(repo)
            if (o.security_id, o.kind) == (member.security_id, "use_source")
        )
        found.append(UsedPrices(evidence.provider, days[0], days[-1], chosen))
    return found


def _named(ticker: str, day: date) -> Member:
    """Return the one stock that used a ticker, telling two apart by the day."""
    with closing(read_only(BACKTEST_DB)) as conn:
        found = [m for m in snapshot_members(conn) if m.ticker == ticker]
    if len(found) > 1:
        at = pd.Timestamp(day)
        found = [m for m in found if any(a <= at < b for a, b in m.spans)]
    if len(found) != 1:
        raise ValueError(f"no single {ticker} is in the prepared strategy history then")
    return found[0]


def add_override(
    repo: PriceChecksRepository,
    ticker: str,
    change: Change,
    dates: tuple[date, date],
    amount: float | None,
    reason: str,
) -> None:
    """Add an override for any stock, flagged or not, and check it again.

    Raises ``ValueError`` when it cannot apply or no reason is given.
    """
    if dates[0] > dates[1]:
        raise ValueError("the first day is after the last")
    member = _named(ticker, dates[0])
    if change in ("split", "payout"):
        if amount is None or not 0 < amount <= 1000:
            raise ValueError("a split or payout needs an amount")
        fix = PriceFix(
            security_id=member.security_id,
            data_revision=member.data_revision,
            ticker=member.ticker,
            source="App",
            day=dates[0],
            kind=cast(FixKind, change),
            amount=amount,
        )
        add_fix(repo, fix, reason)
        return
    subject = PriceFinding(
        security_id=member.security_id,
        kind="dividends",
        ticker=member.ticker,
        data_revision=member.data_revision,
        start_date=dates[0],
        end_date=dates[1],
        summary="",
    )
    if change == "leave_out":
        repo.add_range(subject, "leave_out", dates, reason)
    elif change == "dividends":
        _check_dividends(member, dates, amount)
        repo.add_range(subject, "dividends", dates, reason, amount=amount)
        _recheck(repo, member)
    else:
        choose_source(repo, subject, cast(Source, change), dates, reason)


def _get(repo: PriceChecksRepository, override_id: int) -> PriceOverride:
    for item in repo.overrides():
        if item.id == override_id:
            return item
    raise ValueError("that override does not exist")


def _current(security_id: str) -> Member | None:
    """Return the stock as backtests use it now, if they still do."""
    try:
        return _member(security_id)
    except ValueError:
        return None


def _check_again(
    repo: PriceChecksRepository, member: Member, item: PriceOverride
) -> None:
    """Raise ``ValueError`` when an override can no longer apply."""
    dates = item.start_date, item.end_date
    if item.kind == "use_source":
        _check_choice(repo, member, item.source, dates)
    elif item.kind == "dividends":
        if member.data_revision != item.data_revision:
            raise ValueError(f"{item.ticker} has new prices; edit it to confirm it")
        _check_dividends(member, dates, item.amount)
    elif item.fix is not None:
        _check_fix(member, item.fix)


def switch_override(
    repo: PriceChecksRepository, override_id: int, enabled: bool, note: str
) -> None:
    """Turn an override on or off, and check the stock again if it needs it.

    Raises ``ValueError`` when it does not exist, can no longer apply or no
    reason is given.
    """
    item = _get(repo, override_id)
    if unify_prices.is_match(item.security_id):
        if enabled:
            unify_prices.check_choice(repo, item)
        repo.switch(override_id, enabled, note)
        unify_prices.unify_again(repo, item.security_id)
        return
    if item.kind == "leave_out":
        repo.switch(override_id, enabled, note)
        return
    if enabled:
        _check_again(repo, _member(item.security_id), item)
    repo.switch(override_id, enabled, note)
    member = _current(item.security_id)
    # A change to prices since replaced does nothing that needs checking.
    if member is not None and (
        item.kind == "use_source" or member.data_revision == item.data_revision
    ):
        _recheck(repo, member)


def edit_override(
    repo: PriceChecksRepository,
    override_id: int,
    reason: str,
    dates: tuple[date, date] | None = None,
) -> None:
    """Change an override's reason and, unless it has one day, its start and end.

    Choosing the dates again also confirms them for the stock's current prices.
    """
    item, member = _get(repo, override_id), None
    if unify_prices.is_match(item.security_id):
        if dates is not None and item.enabled:
            moved = {"start_date": dates[0], "end_date": dates[1]}
            unify_prices.check_choice(repo, item.model_copy(update=moved))
        repo.edit(override_id, reason, dates)
        unify_prices.unify_again(repo, item.security_id)
        return
    if dates is not None and item.kind in RANGES:
        member = _current(item.security_id)
    if dates is not None and member is not None and item.enabled:
        changes = {"data_revision": member.data_revision}
        changes |= {"start_date": dates[0], "end_date": dates[1]}
        _check_again(repo, member, item.model_copy(update=changes))
    revision = None if member is None else member.data_revision
    repo.edit(override_id, reason, dates, revision)
    if member is not None and item.kind != "leave_out":
        _recheck(repo, member)


def _recheck(repo: PriceChecksRepository, member: Member) -> None:
    """Compare one stock's returns again; refresh its other findings' prices."""
    stock, others = _read(member, repo.fixes(), _chosen(repo))
    kept = [
        PriceFinding(
            **f.model_dump(include=set(PriceFinding.model_fields) - {"comparisons"})
        )
        for f in repo.findings()
        if f.security_id == stock.security_id
        and f.kind not in ("disagree", "jump", "dividends")
    ]
    dividends = check_dividends(stock, others)
    kept += [dividends] if dividends else []
    found = [_compared(stock, others, f) for f in kept + check_returns(stock, others)]
    repo.replace_stock(stock.security_id, found)


def _check_owners(
    repo: PriceChecksRepository, members: list[Member], stop: Event
) -> tuple[list[PriceFinding], dict[str, str]]:
    """Flag tickers that another company has now."""
    downloads = _downloads()
    listings = [
        Listing(
            m.security_id,
            m.ticker,
            tuple((start.date(), end.date()) for start, end in m.spans),
            m.data_revision,
            downloads.get(m.data_revision),
        )
        for m in members
    ]
    return check_ids(repo, listings, date.today(), stop)


def _downloads() -> dict[str, date]:
    """Return when each price revision was downloaded from Yahoo by its ticker."""
    with closing(read_only(HISTORICAL_PRICE_CACHE)) as conn:
        return {
            revision: date.fromisoformat(acquired[:10])
            for revision, acquired in conn.execute(
                "SELECT data_revision, first_acquired_at"
                " FROM historical_price_revisions WHERE provider = 'yfinance'"
            )
        }


def _finish(
    repo: PriceChecksRepository,
    owners: Future[tuple[list[PriceFinding], dict[str, str]]],
    findings: list[PriceFinding],
    stocks: list[Stock],
    compared: int,
) -> None:
    """Store the run, keeping the last flag of any ticker not looked up."""
    while not wait([owners], timeout=30).done:
        repo.progress(len(stocks), len(stocks))  # Still going, not stalled.
    problem = owners.exception()
    reused, unclear = ([], {}) if problem else owners.result()
    old = [
        PriceFinding(**f.model_dump(include=set(PriceFinding.model_fields)))
        for f in repo.findings()
        if f.kind == "reused" and (problem or f.security_id in unclear)
    ]
    note = None
    if unclear:
        note = f"no clear owner was found for {', '.join(sorted({*unclear.values()}))}"
    revisions = {s.security_id: s.data_revision for s in stocks}
    repo.finish_run(findings + reused + old, len(stocks), compared, revisions, note)
    if problem:
        error = "the prices were checked, but not who has each ticker now"
        repo.fail_run(f"{error} ({problem or type(problem).__name__})")


def run_checks(repo: PriceChecksRepository) -> None:
    """Check every pinned history and store the findings of a claimed run."""
    stop = Event()
    try:
        with closing(read_only(BACKTEST_DB)) as conn:
            members = snapshot_members(conn)
        with closing(read_only(INDEX_MEMBERSHIP_DB)) as conn:
            exits = index_exits(conn)
        prices, fixes, choices = _price_store(), repo.fixes(), _chosen(repo)
        # It waits between requests, so it runs while the prices are read.
        pool = ThreadPoolExecutor(1)
        owners = pool.submit(_check_owners, repo, members, stop)
        pool.shutdown(wait=False)
        stocks = []
        for done, m in enumerate(members):
            if done % 20 == 0:
                repo.progress(done, len(members))
            stocks.append(_load(prices, m, fixes, choices))
        repo.progress(len(members), len(members))
        with closing(_wiki_connection()) as wiki:
            findings, compared = check_all(
                stocks, exits, lambda stock: _second_sources(wiki, stock, fixes)
            )
        _finish(repo, owners, findings, stocks, compared)
    except BaseException as error:  # Also Ctrl-C, which would leave it running.
        repo.fail_run(str(error) or type(error).__name__)
        raise
    finally:
        stop.set()


def _wiki_connection() -> sqlite3.Connection:
    """Open the WIKI archive, or an empty stand-in when it is not installed."""
    if WIKI_PRICES_DB.exists():
        return read_only(WIKI_PRICES_DB)
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE wiki_prices (ticker, date, open, high, low, close, volume,"
        " ex_dividend, split_ratio)"
    )
    return conn


def open_repository() -> PriceChecksRepository:
    """Return the findings store, created on first use."""
    repo = PriceChecksRepository(lambda: sqlite3.connect(PRICE_CHECKS_DB, timeout=10))
    repo.ensure_schema()
    return repo


def start_checks(repo: PriceChecksRepository) -> bool:
    """Start the checks in their own process; ``False`` if already running."""
    if not repo.claim_run():
        return False
    argv = [sys.executable, "-m", "app.cli.check_prices", "--claimed"]
    try:
        subprocess.Popen(
            argv,
            cwd=ROOT_DIR,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as error:
        repo.fail_run(str(error))
    return True
