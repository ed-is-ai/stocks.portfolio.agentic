"""gh-151: backtests use the splits and payouts the user added."""

import json
import sqlite3
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import TypeGuard

import pandas as pd
import pytest

import app.services.backtest.backtest_launch_service as launch
import app.services.backtest.worker as worker_module
import tests.backtest.test_backtest_worker as worker_tests
from app.repositories.backtest_repo import (
    BacktestRepository,
    BacktestResultV1,
    ComparisonIneligibleReason,
)
from app.repositories.historical_price_repo import HistoricalPriceRepository
from app.repositories.price_checks_repo import PriceChecksRepository, PriceFix
from app.services.backtest.backtest_engine import DividendAppliedEventV1
from app.services.backtest.historical_price_evidence import (
    HistoricalEvidenceRequest,
    YFinanceHistoricalEvidenceAdapter,
)
from app.services.backtest.market_planes import HistoricalMarketPlanes
from app.services.backtest.price_corrections import resolve
from app.services.backtest.run_input_manifest import (
    PriceCorrectionV1,
    read_run_input_manifest,
)
from tests.backtest.test_point_in_time_runs import _manifest as _run_manifest

STOCK = worker_tests.SECURITY_ID
SESSIONS = worker_tests.TradingCalendar().sessions_in_range(
    "XNYS", date(2026, 6, 1), date(2026, 7, 1)
)
EARLY, DAY, LATE = SESSIONS[4], SESSIONS[8], SESSIONS[12]


def _commit(
    prices: HistoricalPriceRepository,
    before: float,
    *,
    split: float = 0.0,
    dividend: float = 0.0,
    early: float = 0.0,
    late: float = 0.0,
) -> str:
    """Store a stock at ``before`` until DAY and 60 from then on.

    ``early`` is a dividend before DAY and ``late`` a split after it.
    """
    paid = {EARLY: early, DAY: dividend}
    ratios = {DAY: split, LATE: late}
    close = [before if day < DAY else 60.0 for day in SESSIONS]
    frame = pd.DataFrame(
        {
            **dict.fromkeys(("Open", "High", "Low", "Close", "Adj Close"), close),
            "Volume": 1_000.0,
            "Dividends": [paid.get(day, 0.0) for day in SESSIONS],
            "Stock Splits": [ratios.get(day, 0.0) for day in SESSIONS],
        },
        index=pd.DatetimeIndex([str(d) for d in SESSIONS], tz="America/New_York"),
    )
    payload = YFinanceHistoricalEvidenceAdapter(
        lambda _: worker_tests._FakeTicker(frame, STOCK),
        clock=lambda: worker_tests.NOW,
    ).fetch(
        HistoricalEvidenceRequest(
            security_id=STOCK,
            alias_revision="4" * 64,
            symbol=STOCK,
            start=SESSIONS[0],
            end=SESSIONS[-1] + timedelta(days=1),
            expected_currency="USD",
            expected_quote_unit="USD",
            expected_timezone="America/New_York",
            expected_sessions=SESSIONS,
            allowed_observed_symbols=(STOCK,),
        )
    )
    prices.commit(payload)
    return payload.data_revision


def _fix(revision: str, **changes: object) -> PriceFix:
    values: dict[str, object] = {
        "security_id": STOCK,
        "data_revision": revision,
        "ticker": "X",
        "source": "App",
        "day": DAY,
        "kind": "split",
        "amount": 2.0,
    }
    return PriceFix.model_validate(values | changes)


def _is_dividend(event: object) -> TypeGuard[DividendAppliedEventV1]:
    return isinstance(event, DividendAppliedEventV1)


def _run(
    folder: Path,
    prices: HistoricalPriceRepository,
    revision: str,
    corrections: tuple[PriceCorrectionV1, ...] = (),
) -> BacktestResultV1:
    folder.mkdir()
    repo = worker_tests._repo(folder / "backtest.db")
    manifest = worker_tests._manifest(
        revision=revision,
        start_month="2026-06",
        end_month="2026-06",
        parameters={"watch_security_id": STOCK, "fixed_shares": 4},
    ).model_copy(update={"price_corrections": corrections})
    worker_tests._enqueue(repo, manifest)
    claim = repo.claim_next_strategy_job()
    assert claim is not None
    engine = worker_module.build_backtest_engine(claim.job.id, claim.claim_token, repo)
    engine._prices = prices  # type: ignore[attr-defined]
    engine.run(claim.job.id, claim.claim_token)
    return repo.backtest_result(claim.job.id)


@pytest.mark.parametrize(
    ("wrong", "right", "fix"),
    [
        # A 2-for-1 split from 120 to 60: missed, taken off twice, listed or not.
        ((120.0, {}), (60.0, {"split": 2.0}), {}),
        ((30.0, {"split": 2.0}), (60.0, {"split": 2.0}), {}),
        ((30.0, {}), (60.0, {"split": 2.0}), {}),
        ((120.0, {"split": 2.0}), (60.0, {"split": 2.0}), {}),
        # The same, with a $1 dividend paid earlier on the shares of that day.
        ((120.0, {"early": 1.0}), (60.0, {"split": 2.0, "early": 0.5}), {}),
        (
            (30.0, {"split": 2.0, "early": 0.25}),
            (60.0, {"split": 2.0, "early": 0.5}),
            {},
        ),
        # A $10 payout before a later 4-for-1 split is stored as $2.50.
        (
            (70.0, {"late": 4.0}),
            (70.0, {"late": 4.0, "dividend": 2.5}),
            {"kind": "payout", "amount": 10.0},
        ),
        # A $10 payout, alone and on the day of an ordinary dividend.
        ((70.0, {}), (70.0, {"dividend": 10.0}), {"kind": "payout", "amount": 10.0}),
        (
            (70.0, {"dividend": 0.5}),
            (70.0, {"dividend": 10.5}),
            {"kind": "payout", "amount": 10.0},
        ),
    ],
)
def test_a_corrected_run_equals_one_with_the_right_prices(
    wrong: tuple[float, dict[str, float]],
    right: tuple[float, dict[str, float]],
    fix: dict[str, object],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker_tests._patch_strategy_resolution(monkeypatch)
    prices = worker_tests._price_repo(tmp_path)
    bad = _commit(prices, wrong[0], **wrong[1])
    good = _commit(prices, right[0], **right[1])
    stored = prices.get(bad)
    access = prices.open_read(bad)
    item = resolve(access, _fix(bad, **fix))

    access.corrections = (item,)
    planes = [
        HistoricalMarketPlanes.from_bounded_evidence(
            handle.bounded(through=SESSIONS[-1])
        )
        for handle in (access, prices.open_read(good))
    ]
    for day in (SESSIONS[7], DAY, SESSIONS[-1]):
        seen = [
            [
                (r.session, r.open, r.high, r.low, r.close, r.volume)
                for r in p.split_continuous_as_of(day)
            ]
            for p in planes
        ]
        assert seen[0] == seen[1]

    corrected = _run(tmp_path / "bad", prices, bad, (item,))
    expected = _run(tmp_path / "good", prices, good)
    assert [p.total_equity_base for p in corrected.equity_curve] == [
        p.total_equity_base for p in expected.equity_curve
    ]
    kinds = [e.kind for e in corrected.events]
    assert kinds == [e.kind for e in expected.events]
    if item.kind == "split":
        assert kinds.count("split_applied") == 1
        assert [e.per_share_amount for e in corrected.events if _is_dividend(e)] == [
            Decimal(1)
        ] * kinds.count("dividend_applied")
    else:
        (credit,) = [e for e in corrected.events if _is_dividend(e)]
        paid_already = Decimal(str(wrong[1].get("dividend", 0)))
        assert credit.per_share_amount == 10 + paid_already
    assert corrected.price_corrections == (item,)
    assert prices.get(bad) == stored


def test_an_entry_that_cannot_apply_is_refused(tmp_path: Path) -> None:
    prices = worker_tests._price_repo(tmp_path)
    access = prices.open_read(_commit(prices, 60.0, split=2.0))
    with pytest.raises(ValueError, match="already has a 2.0-for-1 split"):
        resolve(access, _fix(access.data_revision, amount=3.0))
    for day in (SESSIONS[0], date(2026, 6, 6)):  # the first day, and a Saturday
        with pytest.raises(ValueError, match="no price change"):
            resolve(access, _fix(access.data_revision, day=day))


def test_only_entries_for_the_runs_own_prices_are_pinned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prices = worker_tests._price_repo(tmp_path)
    revision = _commit(prices, 120.0)
    securities = worker_tests._manifest(
        revision=revision, start_month="2026-06", end_month="2026-06", parameters={}
    ).securities
    path = tmp_path / "checks.db"
    monkeypatch.setattr(launch, "PRICE_CHECKS_DB", path)

    def pinned(start: str, end: str) -> tuple[PriceCorrectionV1, ...]:
        return launch.pinned_price_corrections(prices, securities, start, end)

    assert pinned("2026-06", "2026-06") == ()
    repo = PriceChecksRepository(lambda: sqlite3.connect(path))
    repo.ensure_schema()
    monkeypatch.setattr(launch, "open_repository", lambda: repo)
    for entry in (
        _fix(revision),
        _fix(revision, kind="payout", amount=10.0),
        _fix(revision, source="EODHD"),
        _fix("f" * 64),
        _fix(revision, security_id="not-in-run"),
    ):
        repo.add_fix(entry, "x")
    assert {x.kind for x in pinned("2026-06", "2026-06")} == {"split", "payout"}
    # An earlier split changes the look-back; an earlier payout pays nobody.
    assert [x.kind for x in pinned("2026-07", "2026-07")] == ["split"]
    assert pinned("2026-05", "2026-05") == ()


def test_the_run_record_keeps_corrections_and_omits_an_empty_list() -> None:
    base = _run_manifest()
    assert "price_corrections" not in json.loads(base.canonical_json())
    item = PriceCorrectionV1(
        security_id=base.securities[0].security_id,
        session=DAY,
        kind="split",
        amount=Decimal("1.5"),
    )
    values = base.model_dump(mode="python")
    kept = type(base).model_validate(values | {"price_corrections": (item,)})
    again = read_run_input_manifest(kept.canonical_json())
    assert again.price_corrections == (item,)
    assert again.digest() == kept.digest() != base.digest()
    stray = item.model_copy(update={"security_id": "not-in-run"})
    for bad in ((item, item), (stray,)):
        with pytest.raises(ValueError):
            type(base).model_validate(values | {"price_corrections": bad})


def test_runs_with_different_corrections_are_not_comparable(tmp_path: Path) -> None:
    repo = BacktestRepository(lambda: sqlite3.connect(tmp_path / "backtest.db"))
    same = dict.fromkeys(
        (
            "start_month",
            "end_month",
            "profile_hash",
            "ordered_month_digest",
            "base_currency",
            "execution_contract_digest",
            "universe_selection",
        )
    )
    same |= {"manifest_version": "run_input_manifest.v1", "left_out_dates": ()}
    item = PriceCorrectionV1(
        security_id=STOCK, session=DAY, kind="payout", amount=Decimal(10)
    )
    plain = SimpleNamespace(**same, price_corrections=())
    fixed = SimpleNamespace(**same, price_corrections=(item,))
    assert repo._compare_verified_results(fixed, fixed).eligible  # type: ignore[arg-type]
    verdict = repo._compare_verified_results(plain, fixed)  # type: ignore[arg-type]
    assert verdict.reason is ComparisonIneligibleReason.EVIDENCE_DIGEST_MISMATCH
