"""The user's changes to past prices, applied as a run reads them (gh-151).

Stored evidence never changes. Correcting it on the way out means fills,
indicators, splits and dividends all follow from one corrected history.
"""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Mapping

from app.services.backtest.run_input_manifest import PriceCorrectionV1, SourcePricesV1

if TYPE_CHECKING:
    from app.repositories.historical_price_repo import (
        BoundedHistoricalEvidence,
        HistoricalEvidenceReadHandle,
        StoredHistoricalEvidence,
    )
    from app.repositories.price_checks_repo import PriceFix

_PRICES = ("open", "high", "low", "close")
_ACTION = {"split": "split", "payout": "dividend", "dividend": "dividend"}
_ROW_COLUMN = {"split": "stock_splits", "payout": "dividends", "dividend": "dividends"}
#: Splits first: dividends and payouts are stored divided by every split after them.
_ORDER = ("split", "dividend", "payout")


def _number(value: object) -> float:
    return float.fromhex(str(value))


def resolve(access: HistoricalEvidenceReadHandle, fix: PriceFix) -> PriceCorrectionV1:
    """Turn the user's entry into the exact correction a run pins.

    A split can be missing from the prices before it or taken off twice;
    whichever leaves the smaller move that day is the one put right, as in the
    price check. Raises ``ValueError`` when the entry cannot apply.
    """
    rows = access.bounded(through=fix.day, limit=2).rows
    if len(rows) < 2 or str(rows[-1]["session"]) != fix.day.isoformat():
        raise ValueError(f"App has no price change for {fix.ticker} that day")
    counted_twice = False
    if fix.kind == "split":
        for action in access.actions_on(fix.day):
            if action.action_type == "split" and float(action.value) != fix.amount:
                raise ValueError(
                    f"App already has a {action.value}-for-1 split for"
                    f" {fix.ticker} that day"
                )
        move = math.log(_number(rows[1]["close"]) / _number(rows[0]["close"]))
        ratio = math.log(fix.amount)
        counted_twice = abs(move - ratio) < abs(move + ratio)
    return PriceCorrectionV1(
        security_id=fix.security_id,
        session=fix.day,
        kind=fix.kind,
        amount=Decimal(str(fix.amount)),
        counted_twice=counted_twice,
    )


def resolve_dividends(
    access: HistoricalEvidenceReadHandle, start: date, end: date, factor: float
) -> tuple[PriceCorrectionV1, ...]:
    """Turn "multiply its dividends by" into what each one really paid.

    ``access`` must already have the run's added splits.
    """
    days = {
        date.fromisoformat(str(action["session"]))
        for action in access.bounded(through=end).actions
        if action["action_type"] == "dividend"
    }
    return tuple(
        PriceCorrectionV1(
            security_id=access.security_id,
            session=day,
            kind="dividend",
            amount=round(action.value * Decimal(str(factor)), 8),
        )
        for day in sorted(days)
        if start <= day <= end
        for action in access.actions_on(day)
        if action.action_type == "dividend"
    )


def scale_dividends(
    evidence: StoredHistoricalEvidence, start: date, end: date, factor: float
) -> StoredHistoricalEvidence:
    """Return ``evidence`` with the dividends of some dates multiplied."""
    actions = tuple(
        {**a, "value": (_number(a["value"]) * factor).hex()}
        if a["action_type"] == "dividend"
        and str(start) <= str(a["session"]) <= str(end)
        else a
        for a in evidence.actions
    )
    return replace(evidence, actions=actions)


def _factor(item: PriceCorrectionV1) -> float:
    """What stored prices and dividends before a split must be multiplied by."""
    return float(item.amount) if item.counted_twice else 1 / float(item.amount)


def _with_action(
    actions: tuple[Mapping[str, object], ...], item: PriceCorrectionV1, value: float
) -> tuple[Mapping[str, object], ...]:
    """Put one correction among stored actions; only a payout adds to one there."""
    key = (item.session.isoformat(), _ACTION[item.kind])
    kept = []
    for action in actions:
        if (str(action["session"]), str(action["action_type"])) == key:
            if item.kind == "payout":
                value += _number(action["value"])
            continue
        if (
            item.kind == "split"
            and action["action_type"] == "dividend"
            and str(action["session"]) < key[0]
        ):
            scaled = (_number(action["value"]) * _factor(item)).hex()
            action = {**action, "value": scaled}
        kept.append(action)
    if value:
        kept.append({"session": key[0], "action_type": key[1], "value": value.hex()})
    return tuple(sorted(kept, key=lambda a: (str(a["session"]), str(a["action_type"]))))


def _corrected_row(
    row: Mapping[str, object], item: PriceCorrectionV1, value: float
) -> Mapping[str, object]:
    day, column = item.session.isoformat(), _ROW_COLUMN[item.kind]
    if str(row["session"]) == day and column in row:
        already = _number(row[column]) if item.kind == "payout" else 0.0
        return {**row, column: (already + value).hex()}
    if item.kind != "split" or str(row["session"]) >= day:
        return row
    # Stored prices and dividends before a split are already divided by it;
    # volumes are not.
    scaled = {
        name: (_number(row[name]) * _factor(item)).hex()
        for name in (*_PRICES, "dividends")
        if name in row and row[name] is not None
    }
    return {**row, **scaled}


def correct(
    evidence: BoundedHistoricalEvidence, corrections: tuple[PriceCorrectionV1, ...]
) -> BoundedHistoricalEvidence:
    """Return ``evidence`` as if it had been stored with ``corrections``."""
    rows, actions = evidence.rows, evidence.actions
    for item in sorted(corrections, key=lambda x: (_ORDER.index(x.kind), x.session)):
        day, value = item.session.isoformat(), float(item.amount)
        if item.kind != "split":
            value /= math.prod(
                _number(a["value"])
                for a in actions
                if a["action_type"] == "split" and str(a["session"]) > day
            )
        # Reads include every later split, so prices can be put back as traded.
        if rows and str(rows[0]["session"]) <= day:
            actions = _with_action(actions, item, value)
        rows = tuple(_corrected_row(row, item, value) for row in rows)
    return replace(evidence, rows=rows, actions=actions)


def use_source[E: (BoundedHistoricalEvidence, StoredHistoricalEvidence)](
    evidence: E, item: SourcePricesV1
) -> E:
    """Return ``evidence`` with another source's prices, payouts and splits.

    Only the chosen dates change. Stored prices are divided by every later split,
    so the source's as-traded prices are too, and prices before the range are
    divided by the source's splits inside it instead of the stored ones.
    """
    start, end = item.start.isoformat(), item.end.isoformat()
    days = {row[0].isoformat(): tuple(map(float, row[1:])) for row in item.rows}
    stored = [
        (str(a["session"]), _number(a["value"]))
        for a in evidence.actions
        if a["action_type"] == "split"
    ]
    after = math.prod(value for day, value in stored if day > end)
    inside = math.prod(value for day, value in stored if start <= day <= end)
    splits = [(day, values[6]) for day, values in days.items() if values[6] != 1]
    before = inside / math.prod(value for _, value in splits)

    def scaled(row: Mapping[str, object]) -> Mapping[str, object]:
        names = [n for n in (*_PRICES, "dividends") if row.get(n) is not None]
        return {**row, **{n: (_number(row[n]) * before).hex() for n in names}}

    rows: list[Mapping[str, object]] = []
    actions: list[Mapping[str, object]] = []
    for row in evidence.rows:
        day = str(row["session"])
        if not start <= day <= end:
            rows.append(scaled(row) if day < start else row)
            continue
        if day not in days:
            raise ValueError(f"{item.source} has no price on {day}")
        *prices, volume, payout, split = days[day]
        later = after * math.prod(value for on, value in splits if on > day)
        new: dict[str, object] = {
            name: (price / later).hex() for name, price in zip(_PRICES, prices)
        }
        new |= {"adj_close": None, "volume": volume.hex()}
        new |= {"dividends": (payout / later).hex()}
        new |= {"stock_splits": (0.0 if split == 1 else split).hex()}
        rows.append({**row, **{name: new[name] for name in new if name in row}})
    for action in evidence.actions:
        day = str(action["session"])
        if day < start and action["action_type"] == "dividend":
            action = {**action, "value": (_number(action["value"]) * before).hex()}
        if not start <= day <= end:
            actions.append(action)
    first = str(evidence.rows[0]["session"]) if evidence.rows else end
    for day, (*_, payout, split) in days.items():
        later = after * math.prod(value for on, value in splits if on > day)
        for kind, value, none in (
            ("dividend", payout / later, 0),
            ("split", split, 1),
        ):
            if day >= first and value != none:
                actions.append(
                    {"session": day, "action_type": kind, "value": value.hex()}
                )
    actions.sort(key=lambda a: (str(a["session"]), str(a["action_type"])))
    return replace(evidence, rows=tuple(rows), actions=tuple(actions))
