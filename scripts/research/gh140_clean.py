"""Rerun the GH139/GH140/robustness arms without the bad price histories.

The securities listed in ``gh149/edge-decay/excluded-histories.json`` carry the
wrong company's prices, or stale ones, for the listed dates. Their prices are
hidden from the strategy on those dates, so it can neither buy them nor sell a
holding to make room for one.

Usage: ``uv run python scripts/research/gh140_clean.py ARM [--published]``.
``--published`` leaves the bad histories in, to check that this faster runner
reproduces the published result. Output: ``docs/research/robustness/clean``.
"""

import json
import sys
from bisect import bisect_right
from collections import defaultdict
from contextlib import ExitStack
from datetime import date, timedelta
from typing import Any
from unittest.mock import patch

import gh140_half_sleeve as sleeves
import gh140_sleeve_replay as replay
import pandas as pd
import price_fixes

from app.services.backtest.backtest_engine import _Engine
from app.services.backtest.market_planes import HistoricalMarketPlanes
from app.services.backtest.market_view import PRICE_HISTORY_COLUMNS, MarketView

MOMENTUM_RUN = "dc5d99ca-f06e-43a1-93cf-a1bb1d39b509"
#: Longest window the strategy asks for, and rows covering it all year.
MAX_WINDOW = 260
YEAR_ROWS = 520
STORED_HISTORY = MarketView.price_history
ARMS: dict[str, tuple[dict[str, Any], str]] = {
    "off": ({}, "none"),
    "momentum": ({}, "none"),
    "sleeve": ({}, "none"),
    "half": ({}, "none"),
    "breakout-40": ({"breakout_lookback_sessions": 40}, "none"),
    "breakout-60": ({"breakout_lookback_sessions": 60}, "none"),
    "loss-8": ({"maximum_loss_pct": 8.0}, "none"),
    "loss-12": ({"maximum_loss_pct": 12.0}, "none"),
    "volume-1.25": ({"minimum_relative_volume": 1.25}, "none"),
    "volume-1.75": ({"minimum_relative_volume": 1.75}, "none"),
    "positions-15": ({"max_concurrent_positions": 15}, "none"),
    "positions-20": ({"max_concurrent_positions": 20}, "none"),
    "weekly-sma": ({}, "sma"),
    "weekly-sma-upgrade": ({}, "sma+upgrade"),
}


class YearOfPrices:
    """Price windows served from one calendar year of evidence at a time.

    The replay's own view keeps every security's full history in memory, which
    grew past 9 GB. Rows here come from the same price-plane code.
    """

    def __init__(self) -> None:
        self.year = 0
        self.planes: dict[str, HistoricalMarketPlanes] = {}

    def plane(self, view: Any, key: str) -> HistoricalMarketPlanes:
        """Return the evidence needed for any window ending this year."""
        if not view._prepared_planes:
            # The view reads the exchange calendar off a stored plane. With none
            # it takes the last weekday as month end and, when that is a holiday,
            # shows the new month's scan a session late.
            STORED_HISTORY(view, key, limit=1)
        day = view.as_of_session
        if day.year != self.year:
            self.year = day.year
            self.planes.clear()
        if key not in self.planes:
            handle = view._price_accesses[key]
            last = min(date(day.year, 12, 31), handle.end - timedelta(days=1))
            self.planes[key] = HistoricalMarketPlanes.from_bounded_evidence(
                handle.bounded(through=last, limit=YEAR_ROWS)
            )
        return self.planes[key]

    def usable(self, view: Any, key: str) -> bool:
        """Whether this view may read ``key`` today."""
        handle = view._price_accesses.get(key)
        return (
            handle is not None
            and key in view.security_price_revisions
            and handle.start <= view.as_of_session < handle.end
        )

    def history(self, view: Any, key: str, *, limit: Any = None, columns: Any = None):
        """Replace ``MarketView.price_history`` for bounded requests."""
        if limit is None or limit > MAX_WINDOW or not self.usable(view, key):
            return STORED_HISTORY(view, key, limit=limit, columns=columns)
        plane = self.plane(view, key)
        rows = plane.split_continuous_window_as_of(view.as_of_session, limit=limit)
        names = [c for c in PRICE_HISTORY_COLUMNS if columns is None or c in columns]
        return pd.DataFrame(
            {name: [getattr(row, name) for row in rows] for name in names},
            index=pd.Index([r.session for r in rows], dtype=object, name="session"),
            columns=names,
        )

    def no_breakout(self, view: Any, key: str, lookback: int) -> bool:
        """Whether today's close is certainly not above the prior highs."""
        if not self.usable(view, key):
            return False
        rows = self.plane(view, key).as_traded()
        end = bisect_right(rows, view.as_of_session, key=lambda row: row.session)
        window = rows[max(0, end - lookback - 1) : end]
        if len(window) <= lookback or window[-1].session != view.as_of_session:
            return True
        first = window[0].session
        if any(
            action.action_type == "split" and first < action.session
            for action in self.planes[key]._actions
            if action.session <= view.as_of_session
        ):
            return False
        highs = [row.high for row in window[:-1]]
        close = window[-1].close
        return None in highs or close is None or close <= max(highs)


def skip_non_breakouts(strategy: Any, prices: YearOfPrices) -> None:
    """Reject on scan stage and prior high before the costly full check.

    Both are conditions of the full check itself, so results cannot change.
    """
    full = strategy._entry_qualification
    today: dict[str, Any] = {}
    seen: list[Any] = [None]

    def cached(view: Any, parameters: Any, key: str) -> Any:
        # Parameters never change within a run, so the view and key suffice.
        if seen[0] is not view:
            seen[0] = view
            today.clear()
        if key not in today:
            today[key] = qualify(view, parameters, key)
        return today[key]

    def qualify(view: Any, parameters: Any, key: str) -> Any:
        scan = view.scan_result(key)
        if getattr(getattr(scan, "stage", None), "value", None) != "Stage 2":
            return None
        if prices.no_breakout(view, key, parameters["breakout_lookback_sessions"]):
            return None
        return full(view, parameters, key)

    strategy._cached_entry_qualification = cached


def main() -> None:
    arm = sys.argv[1]
    published = "--published" in sys.argv
    overrides, weekly = ARMS[arm]
    study = replay.ROOT / "docs/research"
    source = study / "gh149/edge-decay/excluded-histories.json"
    banned = defaultdict(list)
    for key, _, start, end, _ in json.loads(source.read_text()):
        banned[key].append((start, end))
    resolve, visible = replay.resolve, replay.worker_module._shows_prices
    trade = _Engine._trade_sleeve
    spy_trades: dict[str, float] = defaultdict(float)

    prices = YearOfPrices()

    def resolve_fast(run_id: str) -> Any:
        found = resolve(run_id)
        skip_non_breakouts(found[4], prices)
        return found

    def shows(windows: Any, key: str, session: Any) -> bool:
        day = session.isoformat()
        if any(start <= day < end for start, end in banned.get(key, ())):
            return False
        return visible(windows, key, session)

    def record(engine: Any, side: Any, shares: Any, price: Any, day: Any) -> Any:
        value = trade(engine, side, shares, price, day)
        spy_trades[day.isoformat()] += float(value)
        return value

    with ExitStack() as stack:
        stack.enter_context(patch.object(replay, "resolve", resolve_fast))
        stack.enter_context(patch.object(_Engine, "_trade_sleeve", record))
        # A lambda, so the view binds itself like the method it replaces.
        stack.enter_context(
            patch.object(
                MarketView, "price_history", lambda *a, **k: prices.history(*a, **k)
            )
        )
        if not published:
            price_fixes.add_missing_payouts()
            stack.enter_context(
                patch.object(replay.worker_module, "_shows_prices", shows)
            )
        if arm == "momentum":
            stack.enter_context(patch.object(replay, "RUN_ID", MOMENTUM_RUN))
        if arm == "half":
            stack.enter_context(
                patch.object(_Engine, "_sweep_cash_into_sleeve", sleeves.half_sweep)
            )
        mode = "sleeve" if arm in ("sleeve", "half") else "off"
        result = replay.replay(mode, overrides, weekly)
    result["arm"] = arm
    result["sleeve_traded_base_by_day"] = spy_trades
    folder = study / "robustness" / ("published-check" if published else "clean")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{arm}.json").write_text(json.dumps(result, indent=1))
    final = result["equity_curve"][-1]["total"]
    print("Completed", arm, final, result["elapsed_seconds"], flush=True)


if __name__ == "__main__":
    main()
