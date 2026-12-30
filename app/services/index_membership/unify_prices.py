"""Match every source of a listed company's prices and join them (gh-167).

Each company in ``config/ticker_companies.csv`` goes through the same steps:

1. Collect: every history any source has under its ticker or a known old code.
2. Match: compare daily moves with the listed source. Moves, not prices, because
   a source may quote the same shares at another scale.
3. Unify: closes and splits come from the listed source, or the one the user
   chose for those dates. A matched source supplies the range and volume of days
   without any, and the dividends of a history that lists none.
4. Record: where each day's price, volume and dividend came from.
5. Flag: whatever leaves the match in doubt, for the user to decide.

The joined history goes into the local price archive under the company's own name.
The user's choices are ordinary past-price overrides, so they carry a reason, can
be turned off and stay in the audit.

Run: uv run python -m app.services.index_membership.unify_prices
"""

import hashlib
import json
import re
import sqlite3
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from contextlib import closing
from datetime import date
from functools import lru_cache
from itertools import groupby
from math import log, prod
from pathlib import Path
from statistics import median
from typing import Literal, NamedTuple

from pydantic import BaseModel, ConfigDict

from app.core.config import (
    EODHD_PRICE_DIRS,
    INDEX_MEMBERSHIP_DB,
    SP500_DATA_DB,
    WIKI_PRICES_DB,
)
from app.repositories.index_membership_repo import (
    IndexMembershipRepository,
    MembershipInterval,
)
from app.repositories.price_checks_repo import (
    PriceChecksRepository,
    PriceComparison,
    PriceFinding,
    PriceOverride,
    Source,
    SourcePrices,
)
from app.services.backtest.trading_calendar import TradingCalendar
from app.services.index_membership.coverage import read_only
from app.services.index_membership.sp500_import import INDEX_ID
from app.services.index_membership.ticker_companies import (
    TickerCompany,
    eodhd_rows,
    load_companies,
    load_renames,
    rename_intervals,
    split_interval,
)

#: Earlier or later codes of the same shares, for companies whose sources use them.
OTHER_CODES: dict[str, tuple[str, ...]] = {
    "AAMRQ": ("AMR",),
    "BHMSQ": ("BS",),
    "WCOEQ": ("WCOM", "MCWEQ"),
}
FIRST_DAY = "1997-12-31"
CHECK_FROM = "2000-01-01"
#: Daily returns further apart than this do not agree.
MOVE_GAP = 0.01
#: One day this far apart is a missed split, payout or wrong price on one side.
JUMP_GAP = 0.10
#: Fewer shared days than this say nothing.
MIN_DAYS = 30
#: The same shares disagree on fewer days than this share; others on far more.
SAME, DIFFERENT = 0.02, 0.20
#: A stretch at one steady scale, or with volume, has to be this long to be used:
#: strategies average volume over 50 days.
SHORTEST_RUN = 60
AVERAGE_DAYS = 50
#: This many days in the index without a price or volume are worth a flag.
MIN_MISSING = 20
#: This many days in the index with one source are worth a mention.
MIN_ALONE = 250
SOURCE_NAMES: dict[str, str] = {
    "App": "App",
    "EODHD": "EODHD",
    "WIKI": "WIKI",
    "SP500_DATA": "S&P 500 file",
}

type PriceSource = Literal["EODHD", "WIKI", "SP500_DATA"]
type Verdict = Literal["same", "unsure", "different", "too short"]
type Code = tuple[PriceSource, str]


class Day(NamedTuple):
    """One as-traded session."""

    day: str
    open: float
    high: float
    low: float
    close: float
    volume: float
    dividend: float = 0.0
    split: float = 1.0


type History = Sequence[Day]


class Origin(NamedTuple):
    """Where one day's values came from; ``None`` when there is no such value."""

    price: str
    #: ``estimated`` is the usual volume of the stretch it borders.
    volume: str | None
    dividends: str


class Match(BaseModel):
    """How one candidate history compares with the listed one."""

    model_config = ConfigDict(frozen=True)

    source: PriceSource
    code: str
    days: int
    #: Share of the days both have whose moves disagree.
    differ: float | None
    verdict: Verdict
    #: The days that disagree most, largest first.
    worst: tuple[str, ...] = ()
    #: Every day since 2000 that is far apart, even in a match that agrees overall.
    jumps: tuple[str, ...] = ()


class Stretch(BaseModel):
    """Consecutive days whose values came from the same places."""

    model_config = ConfigDict(frozen=True)

    start_date: date
    end_date: date
    days: int
    price: str
    volume: str | None
    dividends: str


class Doubt(NamedTuple):
    """Why a source the user chose is not used, or could not be checked fully."""

    text: str
    #: The day to look at, when the source has prices around it.
    code: Code | None = None
    day: str = ""


class Unified(NamedTuple):
    """One company's joined history and how it was made."""

    company: TickerCompany
    rows: list[Day]
    origins: list[Origin]
    matches: list[Match]
    doubts: tuple[Doubt, ...] = ()


def company_key(company: TickerCompany) -> str:
    """The company's name in decisions; it survives a change of last day."""
    return f"company:{company.ticker}:{company.start_date}"


def label(source: PriceSource, code: str) -> str:
    """How a history is named to the user."""
    return f"{SOURCE_NAMES[source]} {code}"


def _moves(rows: History, days: Sequence[str]) -> list[float]:
    by_day = {r.day: r for r in rows}
    picked = [by_day[day] for day in days]
    return [b.close * b.split / a.close - 1 for a, b in zip(picked, picked[1:])]


def compare(code: Code, listed: History, other: History) -> Match:
    """Judge whether two histories are the same shares by their daily moves."""
    source, name = code
    days = sorted({r.day for r in listed} & {r.day for r in other})
    if len(days) < MIN_DAYS:
        return Match(
            source=source, code=name, days=len(days), differ=None, verdict="too short"
        )
    gaps = {
        day: abs(a - b)
        for day, a, b in zip(days[1:], _moves(listed, days), _moves(other, days))
    }
    wrong = sorted((d for d in gaps if gaps[d] > MOVE_GAP), key=lambda d: -gaps[d])
    differ = len(wrong) / len(days)
    verdict: Verdict = (
        "same" if differ < SAME else "unsure" if differ < DIFFERENT else "different"
    )
    return Match(
        source=source,
        code=name,
        days=len(days),
        differ=differ,
        verdict=verdict,
        worst=tuple(wrong[:5]),
        jumps=tuple(d for d in wrong if gaps[d] > JUMP_GAP and d >= CHECK_FROM),
    )


def _scales(listed: History, other: History) -> dict[str, float]:
    """Return listed / other price on the days their scale holds steady."""
    theirs = {r.day: r for r in other}
    both = [(r.day, r.close / theirs[r.day].close) for r in listed if r.day in theirs]
    runs: list[list[tuple[str, float]]] = []
    for day, ratio in both:
        # Compared with the run so far, so a slow drift cannot pass for a scale.
        if runs and abs(ratio / median(v for _, v in runs[-1][-9:]) - 1) <= MOVE_GAP:
            runs[-1].append((day, ratio))
        else:
            runs.append([(day, ratio)])
    found: dict[str, float] = {}
    for run in runs:
        if len(run) >= SHORTEST_RUN:
            scale = median(v for _, v in run)
            scale = 1.0 if abs(scale - 1) <= MOVE_GAP else scale
            found |= {day: scale for day, _ in run}
    return found


def _add_volume(
    rows: list[Day], origins: list[Origin], code: Code, other: History
) -> None:
    """Fill days that have no volume from a matched history, at the right scale."""
    scales = _scales(rows, other)
    theirs = {r.day: r for r in other}
    for index, row in enumerate(rows):
        scale = scales.get(row.day)
        if row.volume > 0 or scale is None or theirs[row.day].volume <= 0:
            continue
        found = theirs[row.day]
        first, high, low = (v * scale for v in (found.open, found.high, found.low))
        if 0 < low <= min(first, row.close * 1.01) and high >= first:
            rows[index] = row._replace(
                open=first,
                high=max(first, high, row.close),
                low=min(first, low, row.close),
                volume=found.volume / scale,
            )
            origins[index] = origins[index]._replace(volume=label(*code))


def _settle_volume(rows: list[Day], origins: list[Origin]) -> None:
    """Keep volume only where a 50-day average of it means something.

    Short stretches are dropped. The 50 days before a stretch get its first 50-day
    average: with nothing there, its first ordinary days would look busy.
    """
    runs: list[list[int]] = []
    for index, row in enumerate(rows):
        if row.volume <= 0:
            continue
        if runs and index - runs[-1][-1] <= 5:
            runs[-1].append(index)
        else:
            runs.append([index])
    keep: dict[int, float] = {}
    for run in runs:
        if len(run) < SHORTEST_RUN:
            continue
        usual = sum(rows[i].volume for i in run[:AVERAGE_DAYS]) / AVERAGE_DAYS
        for i in range(max(0, run[0] - AVERAGE_DAYS), run[-1] + 1):
            keep.setdefault(i, usual)
        keep |= {i: rows[i].volume for i in run}
    for index, row in enumerate(rows):
        volume = keep.get(index, 0.0)
        if row.volume > 0 and volume > 0:
            continue
        rows[index] = row._replace(
            open=row.close, high=row.close, low=row.close, volume=volume
        )
        origins[index] = origins[index]._replace(volume="estimated" if volume else None)


def _add_dividends(
    rows: list[Day], origins: list[Origin], code: Code, other: History, listed: str
) -> None:
    """Give a history without dividends a matched one's, at the right scale.

    Days the user chose another source for keep that source's.
    """
    theirs = {r.day: r for r in other}
    for index, row in enumerate(rows):
        found = theirs.get(row.day)
        if found is None or origins[index].dividends != listed:
            continue
        origins[index] = origins[index]._replace(dividends=label(*code))
        if found.dividend:
            scale = row.close / found.close
            scale = 1.0 if abs(scale - 1) <= MOVE_GAP else scale
            rows[index] = row._replace(dividend=found.dividend * scale)


def _scale_change(ours: History, theirs: History) -> float:
    """Return how far two histories' scales move apart over the same days.

    One may list as a payout what the other lists as a split, so the smaller
    change with or without payouts counts.
    """
    split = prod(r.split for r in ours) / prod(r.split for r in theirs)
    paid = prod(1 + r.dividend / r.close for r in ours)
    paid /= prod(1 + r.dividend / r.close for r in theirs)
    return min(split, split * paid, key=lambda change: abs(log(change)))


def _use_choice(
    rows: list[Day],
    origins: list[Origin],
    choice: PriceOverride,
    code: Code,
    other: History,
) -> list[Doubt]:
    """Replace the chosen dates, at the scale of the prices next to them.

    A source that does not line up on both sides would add a jump that never
    happened, so nothing is replaced then. Returns that, or a side that could not be
    checked. Raises ``ValueError`` when the source lacks a price on a chosen day.
    """
    theirs = {r.day: r for r in other}
    first, last = str(choice.start_date), str(choice.end_date)
    picked = [i for i, r in enumerate(rows) if first <= r.day <= last]
    name = label(*code)
    if not picked:
        text = f"{name} is not used: no prices are held for {first} to {last}."
        return [Doubt(text)]
    for i in picked:
        if rows[i].day not in theirs:
            raise ValueError(f"{name} has no price on {rows[i].day}")
    # Each side is judged on its nearest day that both histories have.
    sides = (range(picked[0] - 1, -1, -1), range(picked[-1] + 1, len(rows)))
    doubts, scales = [], []
    for side, edge in zip(sides, (picked[0], picked[-1] + 1)):
        near = next((i for i in side if rows[i].day in theirs), None)
        if near is not None:
            scale = rows[near].close / theirs[rows[near].day].close
            # Splits between that day and the chosen ones change the scale. The
            # chosen days bring their own; the day after them keeps ours.
            if near < picked[0]:
                start, end = rows[near].day, rows[picked[0] - 1].day
            else:
                start, end = rows[picked[-1]].day, rows[near].day
            change = _scale_change(
                [r for r in rows if start < r.day <= end],
                [r for r in other if start < r.day <= end],
            )
            scales.append(scale / change if near < picked[0] else scale * change)
        elif side:
            text = f"{name} has no days on one side of your dates to line up with"
            doubts.append(Doubt(f"{text}, so check the move on {rows[edge].day}."))
    step = scales[-1] / scales[0] - 1 if scales else 0.0
    if abs(step) > MOVE_GAP:
        day = rows[picked[-1] + 1].day
        text = (
            f"{name} is not used for {first} to {last}. It does not line up with the"
            f" prices on both sides, and would add a false {step:+.0%} move. Edit"
            " its dates under Overrides to start and end where both sources agree."
        )
        return [Doubt(text, code, day)]
    scale = scales[0] if scales and abs(scales[0] - 1) > MOVE_GAP else 1.0
    for i in picked:
        row, found = rows[i], theirs[rows[i].day]
        close = found.close * scale
        if found.volume > 0:
            shape = (found.open * scale, found.high * scale, found.low * scale)
            volume, origin = found.volume / scale, name
        else:  # Bare closes: keep the volume there was, not the rejected prices.
            shape = (close, close, close)
            volume, origin = row.volume, origins[i].volume
        rows[i] = Day(
            row.day, *shape, close, volume, found.dividend * scale, found.split
        )
        origins[i] = Origin(name, origin, name)
    return doubts


def _matching(
    company: TickerCompany, choice: PriceOverride, matches: list[Match]
) -> Code:
    """Return the chosen source's history of the same shares.

    Raises ``ValueError`` when it has none.
    """
    name = SOURCE_NAMES[choice.source]
    if choice.source == company.price_source:
        raise ValueError(f"{name} is already the source of these prices")
    for m in matches:
        if m.source == choice.source and m.verdict in ("same", "unsure"):
            return m.source, m.code
    raise ValueError(f"{name} has no history that matches {company.company}")


def unify(
    company: TickerCompany,
    histories: Mapping[Code, History],
    choices: Iterable[PriceOverride] = (),
    *,
    strict: PriceOverride | None = None,
) -> Unified:
    """Match and join one company's histories.

    A choice that does not fit is left out and returned as a doubt. Raises
    ``ValueError`` when the listed source has no prices and when the ``strict``
    choice is not the same shares or has no price on a date it was chosen for.
    """
    until = company.end_date.isoformat()
    listed: Code = (company.price_source, company.price_ticker)
    base = [r for r in histories.get(listed, ()) if FIRST_DAY <= r.day <= until]
    if not base:
        hint = (
            "; run scripts.prepare_sp500_data first"
            if company.price_source == "SP500_DATA"
            else ""
        )
        raise ValueError(f"no prices for {company.company} in {label(*listed)}{hint}")
    others = {code: rows for code, rows in histories.items() if code != listed}
    matches = [compare(code, base, rows) for code, rows in others.items()]
    # The clearest match first; a longer one where they are as clear.
    order: dict[Verdict, int] = {"same": 0, "unsure": 1, "different": 2, "too short": 3}
    matches.sort(key=lambda m: (order[m.verdict], -m.days, m.source, m.code))
    rows = list(base)
    origins = [
        Origin(label(*listed), label(*listed) if r.volume > 0 else None, label(*listed))
        for r in rows
    ]
    same = [(m.source, m.code) for m in matches if m.verdict == "same"]
    if company.price_source == "SP500_DATA":  # The one source with bare closes.
        partly = [(m.source, m.code) for m in matches if m.verdict != "too short"]
        for code in partly:  # Its steady stretches are matched one by one.
            _add_volume(rows, origins, code, others[code])
    doubts: list[Doubt] = []
    chosen = sorted(choices, key=lambda c: c.start_date)
    for choice in chosen:
        try:
            code = _matching(company, choice, matches)
            doubts += _use_choice(rows, origins, choice, code, others[code])
        except ValueError as problem:
            if choice is strict:
                raise
            doubts.append(Doubt(f"Your chosen source is not used: {problem}."))
    if company.price_source == "SP500_DATA":
        _settle_volume(rows, origins)
    if not any(r.dividend for r in base):
        paying = [code for code in same if any(r.dividend for r in others[code])]
        if paying:
            _add_dividends(rows, origins, paying[0], others[paying[0]], label(*listed))
    if chosen:  # What is still in doubt is about the prices as they are now.
        again = {(m.source, m.code): m for m in matches}
        matches = [compare(code, rows, others[code]) for code in again]
    return Unified(company, rows, origins, matches, tuple(doubts))


def stretches(found: Unified) -> list[Stretch]:
    """Shorten the source of every day to runs of days with the same ones."""
    pairs = zip(found.origins, found.rows)
    result = []
    for origin, group in groupby(pairs, key=lambda pair: pair[0]):
        days = [row.day for _, row in group]
        result.append(
            Stretch(
                start_date=date.fromisoformat(days[0]),
                end_date=date.fromisoformat(days[-1]),
                days=len(days),
                **origin._asdict(),
            )
        )
    return result


def revision(found: Unified) -> str:
    """A digest of the joined prices and what is in doubt: a decision is on these."""
    matches = [(m.source, m.code, m.verdict, m.jumps) for m in found.matches]
    about = [found.rows, matches, *(doubt.text for doubt in found.doubts)]
    return hashlib.sha256(json.dumps(about).encode()).hexdigest()


def _comparison(
    match: Match,
    worst: Iterable[str],
    found: Unified,
    histories: Mapping[Code, History],
) -> list[PriceComparison]:
    """Show the days a match disagrees on most."""
    other = {r.day: r for r in histories[match.source, match.code]}
    ours = {r.day: r for r in found.rows}
    days = [r.day for r in found.rows if r.day in other]
    result = []
    for day in worst:
        if day not in days or not days.index(day):
            continue
        before = days[days.index(day) - 1]
        sources: dict[Source, SourcePrices] = {}
        both: list[tuple[Source, dict[str, Day]]] = [
            ("App", ours),
            (match.source, other),
        ]
        for name, rows in both:
            a, b = rows[before], rows[day]
            sources[name] = SourcePrices(
                before=a.close,
                after=b.close,
                change=(b.close + b.dividend) * b.split / a.close - 1,
            )
        result.append(
            PriceComparison(
                start=date.fromisoformat(before),
                end=date.fromisoformat(day),
                provider=label(found.company.price_source, found.company.price_ticker),
                sources=sources,
            )
        )
    return result


def _unexplained(
    rows: History, same: Sequence[Match], histories: Mapping[Code, History]
) -> list[tuple[Match, list[str]]]:
    """Return the far-apart days on which no other matched source agrees with us."""
    ours = {r.day for r in rows}
    # A source shows no move on the first day it shares with us.
    held = {
        (m.source, m.code): set(
            sorted(ours & {r.day for r in histories[m.source, m.code]})[1:]
        )
        for m in same
    }
    result = []
    for m in same:
        days = [
            day
            for day in m.jumps
            if not any(
                day in held[o.source, o.code] and day not in o.jumps for o in same
            )
        ]
        if days:
            result.append((m, days))
    return result


def check_match(
    found: Unified,
    histories: Mapping[Code, History],
    sessions: Iterable[str],
) -> PriceFinding | None:
    """Flag a company whose match is in doubt or leaves days unusable.

    ``sessions`` are the trading days it was in the index.
    """
    company = found.company
    same = [m for m in found.matches if m.verdict == "same"]
    unsure = [m for m in found.matches if m.verdict == "unsure"]
    reasons: list[str] = []
    reasons.extend(doubt.text for doubt in found.doubts)
    apart = _unexplained(found.rows, same, histories)
    for m, days in apart:
        reasons.append(
            f"{label(m.source, m.code)} moves very differently on"
            f" {len(days)} {'day' if len(days) == 1 else 'days'}: look for a missed"
            " split, a payout or a wrong price."
        )
    for m in unsure:
        reasons.append(
            f"{label(m.source, m.code)} disagrees on {m.differ:.1%} of {m.days:,}"
            " days: too many for the same shares, too few for another company."
        )
    if not same and not unsure:
        told = [m for m in found.matches if m.verdict == "different"]
        extra = "".join(
            f" {label(m.source, m.code)} moves differently on {m.differ:.0%} of days."
            for m in told
        )
        reasons.append(f"No second source confirms these prices.{extra}")
    wanted = set(sessions)
    priced = {r.day for r in found.rows}
    bare = {r.day for r in found.rows if r.volume <= 0}
    seconds = [histories[m.source, m.code] for m in same + unsure]
    alone = (wanted & priced).difference(*({r.day for r in rows} for rows in seconds))
    if seconds and len(alone) >= MIN_ALONE:
        reasons.append(f"{len(alone):,} days in the index have only one source.")
    for days, text in (
        (wanted - priced, "days in the index have no price."),
        (
            wanted & bare,
            "days in the index have no volume, so a strategy that needs a volume"
            " rise cannot buy then.",
        ),
    ):
        if len(days) >= MIN_MISSING:
            reasons.append(f"{len(days):,} {text}")
    if not reasons:
        return None
    shown: list[PriceComparison] = []
    by_code = {(m.source, m.code): m for m in found.matches}
    for doubt in found.doubts:
        if doubt.code is not None:
            shown += _comparison(by_code[doubt.code], [doubt.day], found, histories)
    if apart and not shown:
        shown = _comparison(*apart[0], found, histories)[:5]
    elif unsure and not shown:
        shown = _comparison(unsure[0], unsure[0].worst, found, histories)
    return PriceFinding(
        security_id=company_key(company),
        kind="matching",
        ticker=company.ticker,
        data_revision=revision(found),
        start_date=date.fromisoformat(found.rows[0].day),
        end_date=date.fromisoformat(found.rows[-1].day),
        summary=f"{company.company}: {reasons[0]}",
        evidence=tuple(reasons[1:]),
        comparisons=tuple(shown),
    )


def _base(code: str) -> str:
    """Drop what a source adds to tell apart users of a ticker."""
    plain = re.sub(r"(-\d{6}|_old\d*|(?<=[A-Z])\d)$", "", code)
    return plain.replace("_", "-").replace(".", "-")


class PriceSources:
    """Every history on this computer, found by ticker."""

    def __init__(
        self,
        wiki: Path = WIKI_PRICES_DB,
        eodhd: Sequence[Path] = EODHD_PRICE_DIRS,
        sp500: Path = SP500_DATA_DB,
    ) -> None:
        self._wiki, self._sp500 = wiki, sp500
        self._eodhd = tuple(reversed(eodhd))  # The first folder wins.
        self._codes: dict[str, list[Code]] = defaultdict(list)
        found: list[Code] = [("WIKI", t) for t in self._tickers(wiki, "ticker")]
        found.extend(("SP500_DATA", t) for t in self._tickers(sp500, "label"))
        names = {
            path.name.removesuffix(".eod.json.gz")
            for folder in eodhd
            for path in folder.glob("*.eod.json.gz")
        }
        found.extend(("EODHD", name) for name in sorted(names))
        for source, code in found:
            self._codes[_base(code)].append((source, code))

    @staticmethod
    def _tickers(path: Path, column: str) -> list[str]:
        if not path.is_file():
            return []
        table = "wiki_tickers" if column == "ticker" else "prices"
        with closing(read_only(path)) as conn:
            rows = conn.execute(f"SELECT DISTINCT {column} FROM {table} ORDER BY 1")
            return [name for (name,) in rows if "@" not in name]

    def histories(self, company: TickerCompany) -> dict[Code, History]:
        """Return every history that may be the company's, its listed one first."""
        listed: Code = (company.price_source, company.price_ticker)
        names = [_base(company.ticker), _base(company.price_ticker)]
        names += OTHER_CODES.get(company.ticker, ())
        codes = [listed, *(code for name in names for code in self._codes[name])]
        return {code: self._read(code) for code in dict.fromkeys(codes)}

    def _read(self, code: Code) -> History:
        source, name = code
        if source == "EODHD":
            anyone = TickerCompany(
                ticker=name,
                company=name,
                start_date=date.min,
                end_date=date.max,
                price_source="EODHD",
                price_ticker=name,
            )
            rows = [Day(*row[1:]) for row in eodhd_rows(anyone, self._eodhd)]
            return [r for r in rows if r.close > 0 and r.day >= FIRST_DAY]
        path, query = (
            (
                self._wiki,
                "SELECT date, open, high, low, close, volume, ex_dividend, split_ratio"
                " FROM wiki_prices WHERE ticker = ?",
            )
            if source == "WIKI"
            else (
                self._sp500,
                "SELECT date, open, high, low, close, volume, dividend, split"
                " FROM prices WHERE label = ?",
            )
        )
        if not path.is_file():
            return []
        found = []
        with closing(read_only(path)) as conn:
            rows = conn.execute(
                f"{query} AND close > 0 AND date >= ? ORDER BY date", (name, FIRST_DAY)
            )
            for day, first, high, low, close, volume, paid, split in rows:
                real = all((first, high, low, volume)) and (
                    low <= min(first, close) and high >= max(first, close)
                )
                shape = (first, high, low, close, volume) if real else None
                if source == "WIKI" and not real:
                    shape = (first, high, low, close, volume or 0.0)
                shape = shape or (close, close, close, close, 0.0)
                found.append(Day(day, *shape, paid or 0.0, split or 1.0))
        return found


_TABLES = """
CREATE TABLE IF NOT EXISTS price_day_sources (
    ticker     TEXT NOT NULL,
    start_date TEXT NOT NULL,
    stretch    TEXT NOT NULL,
    PRIMARY KEY (ticker, start_date)
);
CREATE TABLE IF NOT EXISTS price_matches (
    ticker  TEXT NOT NULL,
    company TEXT NOT NULL,
    match   TEXT NOT NULL
);
"""


def save(archive: Path, found: Sequence[Unified], *, whole: bool = False) -> None:
    """Replace companies' histories in the archive, with where each day came from.

    ``whole`` also drops the histories of companies no longer listed.
    """
    with closing(sqlite3.connect(archive, timeout=30)) as conn, conn:
        conn.executescript(_TABLES)
        conn.execute("BEGIN IMMEDIATE")
        names = ["%@%"] if whole else [u.company.archive_ticker for u in found]
        for table in ("wiki_prices", "wiki_tickers", "price_day_sources"):
            conn.executemany(
                f"DELETE FROM {table} WHERE ticker LIKE ?", [(n,) for n in names]
            )
        conn.executemany(
            "DELETE FROM price_matches WHERE ticker LIKE ?", [(n,) for n in names]
        )
        for item in found:
            name = item.company.archive_ticker
            conn.executemany(
                "INSERT INTO wiki_prices VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(name, *row) for row in item.rows],
            )
            conn.execute(
                "INSERT INTO wiki_tickers VALUES (?, ?, ?, ?)",
                (name, item.rows[0].day, item.rows[-1].day, len(item.rows)),
            )
            conn.executemany(
                "INSERT INTO price_day_sources VALUES (?, ?, ?)",
                [
                    (name, s.start_date.isoformat(), s.model_dump_json())
                    for s in stretches(item)
                ],
            )
            conn.executemany(
                "INSERT INTO price_matches VALUES (?, ?, ?)",
                [
                    (name, item.company.company, m.model_dump_json())
                    for m in item.matches
                ],
            )


class DaySources(BaseModel):
    """What is on record about one company's joined prices."""

    model_config = ConfigDict(frozen=True)

    company: TickerCompany
    matches: list[Match]
    stretches: list[Stretch]
    #: Whether there is a price on the day asked about.
    priced: bool = False


def day_sources(
    ticker: str, day: date | None = None, archive: Path = WIKI_PRICES_DB
) -> list[DaySources]:
    """Look up where the prices of each company that used a ticker came from."""
    listed = [c for c in load_companies() if c.ticker == ticker]
    if not listed or not archive.is_file():
        return []
    result = []
    with closing(read_only(archive)) as conn:
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'price_day_sources'"
        ).fetchone():
            return []
        for company in listed:
            name = (company.archive_ticker,)
            runs = conn.execute(
                "SELECT stretch FROM price_day_sources WHERE ticker = ?"
                " ORDER BY start_date",
                name,
            ).fetchall()
            matches = conn.execute(
                "SELECT match FROM price_matches WHERE ticker = ? ORDER BY rowid", name
            ).fetchall()
            priced = conn.execute(
                "SELECT 1 FROM wiki_prices WHERE ticker = ? AND date = ?",
                (*name, str(day)),
            ).fetchone()
            if runs:
                result.append(
                    DaySources(
                        priced=priced is not None,
                        company=company,
                        matches=[Match.model_validate_json(m) for (m,) in matches],
                        stretches=[Stretch.model_validate_json(s) for (s,) in runs],
                    )
                )
    return result


@lru_cache(maxsize=1)
def _sessions() -> tuple[str, ...]:
    days = TradingCalendar().sessions_in_range(
        "XNYS", date.fromisoformat(CHECK_FROM), date.today()
    )
    return tuple(day.isoformat() for day in days)


def _member_days(
    company: TickerCompany, intervals: Iterable[MembershipInterval]
) -> list[str]:
    """Return the trading days a company was in the index since 2000."""
    owned = [own for i in intervals if (own := split_interval(i, company)[0])]
    return [
        day
        for day in _sessions()
        if any(i.start_date <= day < (i.end_date or "9999") for i in owned)
    ]


def _choices(repo: PriceChecksRepository) -> dict[str, list[PriceOverride]]:
    """Group the source choices that are on by the company they are about."""
    found: dict[str, list[PriceOverride]] = defaultdict(list)
    for item in repo.overrides():
        if item.enabled and item.kind == "use_source":
            found[item.security_id].append(item)
    return found


def _membership() -> IndexMembershipRepository:
    return IndexMembershipRepository(lambda: read_only(INDEX_MEMBERSHIP_DB))


def _unify_listed(
    company: TickerCompany, sources: PriceSources, choices: Sequence[PriceOverride]
) -> tuple[Unified, PriceFinding | None]:
    histories = sources.histories(company)
    found = unify(company, histories, choices)
    renames = load_renames()
    codes = [
        company.ticker,
        *(old for old, new in renames.items() if new == company.ticker),
    ]
    intervals = [
        i for code in codes for i in _membership().intervals_for(INDEX_ID, code)
    ]
    days = _member_days(company, rename_intervals(intervals, renames))
    return found, check_match(found, histories, days)


def unify_all(repo: PriceChecksRepository, archive: Path = WIKI_PRICES_DB) -> int:
    """Unify every listed company, save them and replace the matching flags."""
    sources, companies = PriceSources(archive), load_companies()
    choices = _choices(repo)
    done = {c: _unify_listed(c, sources, choices[company_key(c)]) for c in companies}
    now = _choices(repo)  # The user may have chosen something meanwhile.
    for c in companies:
        if now[company_key(c)] != choices[company_key(c)]:
            done[c] = _unify_listed(c, sources, now[company_key(c)])
    save(archive, [found for found, _ in done.values()], whole=True)
    repo.replace_matching([flag for _, flag in done.values() if flag is not None])
    repo.mark_unlisted([company_key(c) for c in companies])
    return len(done)


def _company(security_id: str) -> TickerCompany:
    for company in load_companies():
        if company_key(company) == security_id:
            return company
    raise ValueError("that company is no longer in the list")


def is_match(security_id: str) -> bool:
    """Whether a decision is about a match, not a stock backtests hold."""
    return security_id.startswith("company:")


def check_choice(repo: PriceChecksRepository, choice: PriceOverride) -> None:
    """Raise ``ValueError`` when a source cannot supply the dates chosen for it."""
    company = _company(choice.security_id)
    if not any(
        str(choice.start_date) <= r.day <= str(choice.end_date)
        for r in unify(company, PriceSources().histories(company)).rows
    ):
        raise ValueError(f"{company.ticker} has no prices on those dates")
    kept = [c for c in _choices(repo)[choice.security_id] if c.id != choice.id]
    unify(company, PriceSources().histories(company), [*kept, choice], strict=choice)


class NotJoinedError(RuntimeError):
    """A choice was saved, but the prices could not be joined again."""


def unify_again(repo: PriceChecksRepository, security_id: str) -> None:
    """Join one company's prices again after a choice about them changed.

    A company no longer listed has none to join. Raises ``NotJoinedError`` when the
    prices cannot be read or the archive cannot be written.
    """
    try:
        listed = [c for c in load_companies() if company_key(c) == security_id]
        if not listed:
            repo.replace_matching([], security_id)
            return
        choices = _choices(repo)[security_id]
        found, flag = _unify_listed(listed[0], PriceSources(), choices)
        save(WIKI_PRICES_DB, [found])
        repo.replace_matching([] if flag is None else [flag], security_id)
    except (OSError, sqlite3.Error, ValueError) as error:
        raise NotJoinedError(str(error)) from error


def choose(
    repo: PriceChecksRepository,
    finding: PriceFinding,
    source: Source,
    dates: tuple[date, date],
    reason: str,
) -> None:
    """Use one source for some of a company's dates and join its prices again.

    Raises ``ValueError`` when the source lacks them or no reason is given.
    """
    check_choice(
        repo,
        PriceOverride(
            id=0,
            security_id=finding.security_id,
            ticker=finding.ticker,
            data_revision=finding.data_revision,
            kind="use_source",
            source=source,
            start_date=dates[0],
            end_date=dates[1],
            amount=None,
            reason="",
            enabled=True,
            outdated=False,
        ),
    )
    repo.add_range(finding, "use_source", dates, reason, source)
    unify_again(repo, finding.security_id)


def main() -> None:
    """Unify every listed company and say what needs a look."""
    from app.services.price_checks import open_repository

    repo = open_repository()
    count = unify_all(repo)
    flags = [f for f in repo.findings() if f.kind == "matching"]
    waiting = sum(f.status == "open" for f in flags)
    print(f"{count} companies matched and joined; {waiting} to review")


if __name__ == "__main__":
    main()
