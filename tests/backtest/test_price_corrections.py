"""gh-151: backtests use the splits and payouts the user added."""

import gzip
import json
import sqlite3
from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import TypeGuard

import pandas as pd
import pytest
from fastapi.testclient import TestClient

import app.api.routes.price_checks as routes
import app.services.backtest.backtest_launch_service as launch
import app.services.backtest.worker as worker_module
import app.services.price_checks as checks
import tests.backtest.test_backtest_worker as worker_tests
from app.api.app import app
from app.repositories.backtest_repo import (
    BacktestRepository,
    BacktestResultV1,
    ComparisonIneligibleReason,
)
from app.repositories.historical_price_repo import HistoricalPriceRepository
from app.repositories.price_checks_repo import (
    PriceChecksRepository,
    PriceFinding,
    PriceFix,
)
from app.services.backtest.backtest_engine import DividendAppliedEventV1
from app.services.backtest.historical_price_evidence import (
    HistoricalEvidenceRequest,
    YFinanceHistoricalEvidenceAdapter,
)
from app.services.backtest.market_planes import HistoricalMarketPlanes
from app.services.backtest.price_corrections import resolve, resolve_dividends
from app.services.backtest.run_input_manifest import (
    PriceCorrectionV1,
    SourcePricesV1,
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
    chosen: tuple[SourcePricesV1, ...] = (),
) -> BacktestResultV1:
    folder.mkdir()
    repo = worker_tests._repo(folder / "backtest.db")
    manifest = worker_tests._manifest(
        revision=revision,
        start_month="2026-06",
        end_month="2026-06",
        parameters={"watch_security_id": STOCK, "fixed_shares": 4},
    ).model_copy(update={"price_corrections": corrections, "source_prices": chosen})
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


@pytest.mark.parametrize("factor", [0.755, 2.0, 0.0])
@pytest.mark.parametrize("missed_split", [False, True])
def test_corrected_dividends_equal_the_right_ones(
    factor: float,
    missed_split: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker_tests._patch_strategy_resolution(monkeypatch)
    prices = worker_tests._price_repo(tmp_path)
    # A later 4-for-1 split: a $2 dividend is stored as $0.50.
    paid = {"dividend": 0.5, "late": 4.0}
    bad = _commit(prices, 60.0, **paid)
    good = _commit(prices, 60.0, **paid | {"dividend": 0.5 * factor})
    extra: tuple[PriceCorrectionV1, ...] = ()
    if missed_split:
        bad = _commit(prices, 120.0, **paid)
        extra = (resolve(prices.open_read(bad), _fix(bad)),)
        good = _commit(prices, 60.0, split=2.0, **paid | {"dividend": 0.5 * factor})
    access = prices.open_read(bad)
    access.corrections = extra
    items = resolve_dividends(access, SESSIONS[0], SESSIONS[-1], factor)
    assert [(x.session, float(x.amount)) for x in items] == [(DAY, 2 * factor)]
    assert resolve_dividends(access, LATE, SESSIONS[-1], factor) == ()

    run = _run(tmp_path / "bad", prices, bad, (*extra, *items))
    expected = _run(tmp_path / "good", prices, good)
    assert [p.total_equity_base for p in run.equity_curve] == pytest.approx(
        [p.total_equity_base for p in expected.equity_curve], abs=Decimal("1e-6")
    )
    assert [e.kind for e in run.events] == [e.kind for e in expected.events]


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
    same |= {
        "manifest_version": "run_input_manifest.v1",
        "left_out_dates": (),
        "source_prices": (),
    }
    item = PriceCorrectionV1(
        security_id=STOCK, session=DAY, kind="payout", amount=Decimal(10)
    )
    plain = SimpleNamespace(**same, price_corrections=())
    fixed = SimpleNamespace(**same, price_corrections=(item,))
    assert repo._compare_verified_results(fixed, fixed).eligible  # type: ignore[arg-type]
    verdict = repo._compare_verified_results(plain, fixed)  # type: ignore[arg-type]
    assert verdict.reason is ComparisonIneligibleReason.EVIDENCE_DIGEST_MISMATCH
    chosen = SimpleNamespace(
        **same | {"source_prices": (_chosen(DAY, DAY, 60.0),)}, price_corrections=()
    )
    assert repo._compare_verified_results(chosen, chosen).eligible  # type: ignore[arg-type]
    verdict = repo._compare_verified_results(plain, chosen)  # type: ignore[arg-type]
    assert verdict.reason is ComparisonIneligibleReason.EVIDENCE_DIGEST_MISMATCH


def _chosen(
    start: date, end: date, before: float, after: float = 60.0, **on_day: float
) -> SourcePricesV1:
    """EODHD's as-traded prices: ``before`` until DAY and ``after`` from then on."""
    rows = []
    for day in SESSIONS:
        if start <= day <= end:
            price = Decimal(str(before if day < DAY else after))
            extra = on_day if day == DAY else {}
            payout = Decimal(str(extra.get("payout", 0)))
            split = Decimal(str(extra.get("split", 1)))
            volume = Decimal(1_000)
            rows.append((day, price, price, price, price, volume, payout, split))
    return SourcePricesV1(
        security_id=STOCK, source="EODHD", start=start, end=end, rows=tuple(rows)
    )


@pytest.mark.parametrize(
    ("wrong", "right", "chosen"),
    [
        # The app's price is wrong until DAY; the source has it right.
        ((45.0, {}), (60.0, {}), _chosen(SESSIONS[0], SESSIONS[7], 60.0)),
        # The app misses a 2-for-1 split, or lists one that never happened.
        (
            (120.0, {"early": 1.0}),
            (60.0, {"split": 2.0, "early": 0.5}),
            _chosen(SESSIONS[6], SESSIONS[10], 120.0, split=2),
        ),
        (
            (120.0, {"early": 1.0}),
            (60.0, {"split": 2.0, "early": 0.5}),
            _chosen(DAY, DAY, 120.0, split=2),
        ),
        (
            (30.0, {"split": 2.0, "early": 0.5}),
            (60.0, {"early": 1.0}),
            _chosen(SESSIONS[6], SESSIONS[10], 60.0),
        ),
        # A payout the app misses, before a later 4-for-1 split.
        (
            (70.0, {"late": 4.0}),
            (70.0, {"late": 4.0, "dividend": 2.5}),
            _chosen(SESSIONS[6], SESSIONS[10], 280.0, 240.0, payout=10),
        ),
        # A dividend the app has and the source does not is dropped.
        (
            (70.0, {"dividend": 10.0}),
            (70.0, {}),
            _chosen(SESSIONS[6], SESSIONS[10], 70.0),
        ),
    ],
)
def test_a_run_on_a_chosen_source_equals_one_with_those_prices(
    wrong: tuple[float, dict[str, float]],
    right: tuple[float, dict[str, float]],
    chosen: SourcePricesV1,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker_tests._patch_strategy_resolution(monkeypatch)
    prices = worker_tests._price_repo(tmp_path)
    bad = _commit(prices, wrong[0], **wrong[1])
    good = _commit(prices, right[0], **right[1])
    access = prices.open_read(bad)
    access.source_prices = (chosen,)
    for through in (SESSIONS[7], DAY, SESSIONS[-1]):
        for limit in (3, 100):
            seen = [
                [
                    (r.session, r.open, r.high, r.low, r.close, r.volume)
                    for r in HistoricalMarketPlanes.from_bounded_evidence(
                        handle.bounded(through=through, limit=limit)
                    ).split_continuous_as_of(through)
                ]
                for handle in (access, prices.open_read(good))
            ]
            assert seen[0] == seen[1]

    run = _run(tmp_path / "bad", prices, bad, chosen=(chosen,))
    expected = _run(tmp_path / "good", prices, good)
    assert [p.total_equity_base for p in run.equity_curve] == [
        p.total_equity_base for p in expected.equity_curve
    ]
    assert [e.kind for e in run.events] == [e.kind for e in expected.events]
    assert [e.per_share_amount for e in run.events if _is_dividend(e)] == [
        e.per_share_amount for e in expected.events if _is_dividend(e)
    ]
    assert run.source_prices == (chosen,)


def test_the_run_record_keeps_source_prices_and_omits_an_empty_list() -> None:
    base = _run_manifest()
    assert "source_prices" not in json.loads(base.canonical_json())
    item = _chosen(EARLY, DAY, 60.1).model_copy(
        update={"security_id": base.securities[0].security_id}
    )
    values = base.model_dump(mode="python")
    kept = type(base).model_validate(values | {"source_prices": (item,)})
    again = read_run_input_manifest(kept.canonical_json())
    assert again.source_prices == (item,)
    assert again.digest() == kept.digest() != base.digest()
    stray = item.model_copy(update={"security_id": "not-in-run"})
    for bad in ((item, item), (stray,)):
        with pytest.raises(ValueError):
            type(base).model_validate(values | {"source_prices": bad})


@pytest.fixture
def screen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[TestClient, PriceChecksRepository, HistoricalPriceRepository, str]]:
    """The Past prices screen over a stock whose 2-for-1 split the app missed."""
    folder = tmp_path / "eodhd"
    folder.mkdir()

    def write(kind: str, rows: list[dict[str, object]]) -> None:
        body = gzip.compress(json.dumps(rows).encode())
        (folder / f"X.{kind}.json.gz").write_bytes(body)

    write(
        "eod",
        [
            {
                "date": str(day),
                **dict.fromkeys(("open", "high", "low"), 120 if day < DAY else 60),
                "close": 120 if day < DAY else 60,
                "adjusted_close": 60,
                "volume": 2_000 if day < DAY else 1_000,
            }
            for day in SESSIONS
            if day != SESSIONS[1]
        ],
    )
    write("splits", [{"date": str(DAY), "split": "2.000000/1.000000"}])
    write("div", [{"date": str(LATE), "unadjustedValue": 0.75}])
    prices = worker_tests._price_repo(tmp_path)
    revision = _commit(prices, 120.0)
    path = tmp_path / "checks.db"
    repo = PriceChecksRepository(lambda: sqlite3.connect(path))
    repo.ensure_schema()
    repo.claim_run()
    finding = PriceFinding(
        security_id=STOCK,
        kind="disagree",
        ticker="X",
        data_revision=revision,
        start_date=DAY,
        end_date=DAY,
        summary="Returns differ.",
    )
    repo.finish_run([finding], 1, 1)
    ever = ((pd.Timestamp("2026-06-01"), pd.Timestamp("2099-01-01")),)
    member = checks.Member(STOCK, "X", revision, ever)
    twin = checks.Member("other", "X", revision, ((ever[0][0], ever[0][0]),))
    snapshot = tmp_path / "snapshot.db"
    sqlite3.connect(snapshot).close()
    monkeypatch.setattr(checks, "BACKTEST_DB", snapshot)
    monkeypatch.setattr(checks, "snapshot_members", lambda _: [twin, member])
    monkeypatch.setattr(checks, "_member", lambda _: member)
    monkeypatch.setattr(checks, "_price_store", lambda: prices)
    monkeypatch.setattr(checks, "EODHD_PRICE_DIRS", (folder,))
    monkeypatch.setattr(checks, "WIKI_PRICES_DB", tmp_path / "none.db")
    monkeypatch.setattr(launch, "PRICE_CHECKS_DB", path)
    monkeypatch.setattr(launch, "open_repository", lambda: repo)
    app.dependency_overrides[routes.open_repository] = lambda: repo
    yield TestClient(app, client=("127.0.0.1", 50000)), repo, prices, revision
    del app.dependency_overrides[routes.open_repository]


def test_choosing_a_source_on_a_flag_reaches_the_next_run(
    screen: tuple[TestClient, PriceChecksRepository, HistoricalPriceRepository, str],
) -> None:
    client, repo, prices, revision = screen
    form = {
        "security_id": STOCK,
        "finding_kind": "disagree",
        "data_revision": revision,
        "source": "EODHD",
        "start": str(SESSIONS[6]),
        "end": str(LATE),
        "note": "app missed a split",
    }
    url = "/data-quality/prices/source"
    for bad, message in (
        ({"start": str(SESSIONS[0])}, "EODHD has no X price on 1 of 13 days"),
        ({"source": "WIKI"}, "WIKI has no X price on 7 of 7 days"),
        ({"start": "2020-01-01", "end": "2020-01-02"}, "app has no X prices"),
        ({"note": " "}, "say why"),
        ({"source": "App", "note": ""}, "say why"),
    ):
        assert message in client.post(url, data=form | bad).text
    assert repo.overrides() == []

    assert "Use EODHD prices" in client.post(url, data=form).text
    assert repo.findings() == []
    securities = worker_tests._manifest(
        revision=revision, start_month="2026-06", end_month="2026-06", parameters={}
    ).securities
    (item,) = launch.pinned_source_prices(prices, securities, "2026-06")
    found = {row[0]: row[1:] for row in item.rows}
    day_before = found[SESSIONS[7]]
    # Volume goes back to shares as they were that day.
    assert (day_before[3], day_before[4]) == (120, 1_000)
    assert (found[DAY][6], found[LATE][5]) == (2, Decimal("0.75"))
    assert launch.pinned_source_prices(prices, securities, "2026-05") == ()

    (choice,) = repo.overrides()
    edit = {"override_id": str(choice.id), "note": "shorter"}
    dates = {"start": str(SESSIONS[6]), "end": str(DAY)}
    edit_url = "/data-quality/prices/override/edit"
    client.post(edit_url, data=edit | dates)
    assert repo.overrides()[0].end_date == DAY
    refused = client.post(edit_url, data=edit | dates | {"start": str(SESSIONS[0])})
    assert "EODHD has no X price" in refused.text
    assert repo.overrides()[0].start_date == SESSIONS[6]
    off = {"override_id": str(choice.id), "enabled": "false", "note": "x"}
    client.post("/data-quality/prices/override", data=off)
    assert launch.pinned_source_prices(prices, securities, "2026-06") == ()


def test_any_stock_can_have_an_override(
    screen: tuple[TestClient, PriceChecksRepository, HistoricalPriceRepository, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, repo, prices, _ = screen
    revision = _commit(prices, 120.0, dividend=1.0)
    member = checks._member(STOCK)
    member = checks.Member(STOCK, "X", revision, member.spans)
    monkeypatch.setattr(checks, "_member", lambda _: member)
    monkeypatch.setattr(checks, "snapshot_members", lambda _: [member])
    url = "/data-quality/prices/add"
    form = {"ticker": " x", "change": "dividends", "note": "wrong", "amount": "0.5"}
    form |= {"start": str(SESSIONS[0]), "end": str(DAY)}
    for bad, message in (
        ({"ticker": "Y"}, "no single Y is in"),
        ({"amount": "1"}, "say what to multiply"),
        ({"amount": ""}, "say what to multiply"),
        ({"end": str(SESSIONS[7])}, "no X dividends on those dates"),
        ({"end": "2020-01-01"}, "first day is after the last"),
        ({"change": "split", "amount": ""}, "needs an amount"),
        ({"note": ""}, "say why"),
    ):
        assert message in client.post(url, data=form | bad).text
    assert repo.overrides() == []

    assert "Dividends × 0.5" in client.post(url, data=form).text
    securities = worker_tests._manifest(
        revision=revision, start_month="2026-06", end_month="2026-06", parameters={}
    ).securities

    def pinned() -> list[tuple[str, date, float]]:
        found = launch.pinned_price_corrections(
            prices, securities, "2026-06", "2026-06"
        )
        return [(x.kind, x.session, float(x.amount)) for x in found]

    assert pinned() == [("dividend", DAY, 0.5)]
    (item,) = repo.overrides()
    off = {"override_id": str(item.id), "enabled": "false", "note": "x"}
    client.post("/data-quality/prices/override", data=off)
    assert pinned() == []
    split = form | {"change": "split", "amount": "2", "start": str(DAY), "end": ""}
    assert "App: 2-for-1 split" in client.post(url, data=split).text
    leave = form | {"change": "leave_out", "amount": ""}
    assert "Leave prices out" in client.post(url, data=leave).text
    assert [k for k, *_ in pinned()] == ["split"]


def test_choosing_the_app_marks_the_flag_fine(
    screen: tuple[TestClient, PriceChecksRepository, HistoricalPriceRepository, str],
) -> None:
    client, repo, _, revision = screen
    form = {
        "security_id": STOCK,
        "finding_kind": "disagree",
        "data_revision": revision,
        "source": "App",
        "start": str(DAY),
        "end": str(DAY),
        "note": "a real payout",
    }
    client.post("/data-quality/prices/source", data=form)
    (finding,) = repo.findings()
    assert (finding.status, finding.note) == ("ok", "Use the app's: a real payout")
    assert repo.overrides() == []
