"""Splits and payouts the user added, applied as a run reads its prices (gh-151).

Stored evidence never changes. Correcting it on the way out means fills,
indicators, splits and dividends all follow from one corrected history.
"""

from __future__ import annotations

import math
from dataclasses import replace
from decimal import Decimal
from typing import TYPE_CHECKING, Mapping

from app.services.backtest.run_input_manifest import PriceCorrectionV1

if TYPE_CHECKING:
    from app.repositories.historical_price_repo import (
        BoundedHistoricalEvidence,
        HistoricalEvidenceReadHandle,
    )
    from app.repositories.price_checks_repo import PriceFix

_PRICES = ("open", "high", "low", "close")
_ACTION = {"split": "split", "payout": "dividend"}
_ROW_COLUMN = {"split": "stock_splits", "payout": "dividends"}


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


def _factor(item: PriceCorrectionV1) -> float:
    """What stored prices and dividends before a split must be multiplied by."""
    return float(item.amount) if item.counted_twice else 1 / float(item.amount)


def _with_action(
    actions: tuple[Mapping[str, object], ...], item: PriceCorrectionV1, value: float
) -> tuple[Mapping[str, object], ...]:
    """Put one correction among stored actions; a payout adds to a dividend."""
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
    kept.append({"session": key[0], "action_type": key[1], "value": value.hex()})
    return tuple(sorted(kept, key=lambda a: (str(a["session"]), str(a["action_type"]))))


def _corrected_row(
    row: Mapping[str, object], item: PriceCorrectionV1, value: float
) -> Mapping[str, object]:
    day, column = item.session.isoformat(), _ROW_COLUMN[item.kind]
    if str(row["session"]) == day and column in row:
        already = _number(row[column]) if item.kind == "payout" else 0.0
        return {**row, column: (already + value).hex()}
    if item.kind == "payout" or str(row["session"]) >= day:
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
    # Splits first: a payout is stored divided by every split after it.
    for item in sorted(corrections, key=lambda x: (x.kind != "split", x.session)):
        day, value = item.session.isoformat(), float(item.amount)
        if item.kind == "payout":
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
