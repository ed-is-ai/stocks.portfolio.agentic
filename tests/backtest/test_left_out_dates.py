"""gh-151: backtests skip past prices the user left out."""

import json
import sqlite3
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.services.backtest.backtest_launch_service as launch
import app.services.backtest.worker as worker_module
import tests.backtest.test_backtest_worker as worker_tests
from app.repositories.backtest_repo import (
    BacktestRepository,
    ComparisonIneligibleReason,
)
from app.repositories.price_checks_repo import PriceChecksRepository, PriceFinding
from app.services.backtest.backtest_engine import (
    EntryFillEventV1,
    SkippedSignalEventV1,
    SkipReasonCode,
    TerminalSettlementEventV1,
    run_simulation,
)
from app.services.backtest.result_presenter import trade_log_view
from app.services.backtest.run_input_manifest import (
    LeftOutDatesV1,
    read_run_input_manifest,
)
from tests.backtest.test_backtest_engine import (
    DIGEST_A,
    _build_security,
    _manifest,
    _market_view_factory,
    _ScriptedStrategy,
)
from tests.backtest.test_point_in_time_runs import (
    PointInTimeRepo,
    _launched,
)
from tests.backtest.test_point_in_time_runs import _manifest as _run_manifest
from tests.backtest.test_terminal_settlement import SESSIONS, _buy

FIRST, LAST = SESSIONS[10], SESSIONS[20]


def _left_out(start: date = FIRST, end: date = LAST) -> LeftOutDatesV1:
    return LeftOutDatesV1(security_id="sec-a", start=start, end=end)


def _run(buys: list[date], left_out: tuple[LeftOutDatesV1, ...]):
    market_data, pinned = _build_security(
        "sec-a",
        "XNYS",
        SESSIONS,
        revision=DIGEST_A,
        price_overrides={SESSIONS[9]: (100.0, 77.0), FIRST: (5.0, 5.0)},
        dividend_by_session={FIRST: 0.5},
    )
    return run_simulation(
        manifest=_manifest(
            securities=(pinned,),
            start_month="2008-05",
            end_month="2008-06",
            starting_capital=Decimal("10000"),
        ).model_copy(update={"left_out_dates": left_out}),
        strategy=_ScriptedStrategy(entries={day: [_buy(day)] for day in buys}),
        market_view_factory=_market_view_factory(),
        security_market_data=(market_data,),
    )


def test_a_held_position_is_sold_at_the_last_close_before_the_range() -> None:
    output = _run([SESSIONS[0]], (_left_out(),))
    (sale,) = [e for e in output.events if isinstance(e, TerminalSettlementEventV1)]
    assert (sale.session, sale.exit_type) == (FIRST, "left_out")
    assert sale.settlement_price_native == Decimal("77")
    assert output.final_open_positions == ()
    # Nothing dated inside the range reaches the result, dividends included.
    assert "dividend_applied" not in {e.kind for e in output.events}

    assert BacktestRepository._parse_trade_log_event(sale.model_dump(mode="json")) == (
        sale
    )
    result = SimpleNamespace(events=output.events, base_currency="USD")
    view = trade_log_view(result, {})  # type: ignore[arg-type]
    row = next(r for r in view.rows if r.kind == "terminal_settlement")
    assert row.kind_label == "Sold: prices left out"
    assert row.detail.startswith("Not a strategy sale")


def test_nothing_is_bought_inside_the_range_but_buying_resumes_after() -> None:
    # Signalled the day before (would fill inside), inside, and on the last day.
    output = _run([SESSIONS[9], SESSIONS[15], LAST, SESSIONS[21]], (_left_out(),))
    fills = [e for e in output.events if isinstance(e, EntryFillEventV1)]
    assert [e.fill_session for e in fills] == [SESSIONS[22]]
    reasons = [e.reason for e in output.events if isinstance(e, SkippedSignalEventV1)]
    assert reasons == [SkipReasonCode.PRICES_LEFT_OUT] * 3


def test_a_run_without_left_out_dates_is_unchanged() -> None:
    plain = _run([SESSIONS[0]], ())
    manifest = _run_manifest()
    assert "left_out_dates" not in json.loads(manifest.canonical_json())
    elsewhere = _run([SESSIONS[0]], (_left_out(date(1999, 1, 1), date(1999, 12, 31)),))
    assert plain.events == elsewhere.events
    assert plain.equity_curve == elsewhere.equity_curve
    assert plain.manifest_digest != elsewhere.manifest_digest


def test_the_run_record_keeps_the_ranges_and_rejects_bad_ones() -> None:
    base = _run_manifest()
    security_id = base.securities[0].security_id
    values = base.model_dump(mode="python")

    def rebuilt(*ranges: tuple[str, int, int]):
        return type(base).model_validate(
            values
            | {
                "left_out_dates": tuple(
                    LeftOutDatesV1(
                        security_id=name,
                        start=FIRST + timedelta(days=a),
                        end=FIRST + timedelta(days=b),
                    )
                    for name, a, b in ranges
                )
            }
        )

    kept = rebuilt((security_id, 5, 9), (security_id, 0, 3))
    again = read_run_input_manifest(kept.canonical_json())
    assert again.digest() == kept.digest() != base.digest()
    assert set(again.left_out_dates) == set(kept.left_out_dates)
    for bad in (
        ((security_id, 0, 5), (security_id, 5, 9)),
        (("not-in-run", 0, 1),),
        ((security_id, 3, 1),),
    ):
        with pytest.raises(ValueError):
            rebuilt(*bad)


def _decide(repo: PriceChecksRepository, *choices: tuple[str, str, str, str]) -> None:
    findings = [
        PriceFinding(
            security_id=security_id,
            kind=kind,  # type: ignore[arg-type]
            ticker="X",
            data_revision="r",
            start_date=date(2000, 1, 1),
            end_date=date(2030, 1, 1),
            summary="s",
        )
        for security_id, kind, _, _ in choices
    ]
    repo.claim_run()
    repo.finish_run(findings, 1, 1)
    for finding, (_, _, start, end) in zip(findings, choices):
        repo.decide(
            finding, "exclude", date.fromisoformat(start), date.fromisoformat(end), "x"
        )


def test_launch_pins_the_users_choices_cut_to_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "checks.db"
    monkeypatch.setattr(launch, "PRICE_CHECKS_DB", path)
    assert _launched(PointInTimeRepo()).left_out_dates == ()

    repo = PriceChecksRepository(lambda: sqlite3.connect(path))
    repo.ensure_schema()
    monkeypatch.setattr(launch, "open_repository", lambda: repo)
    _decide(
        repo,
        ("sec-aapl", "identity", "2000-01-01", "2026-02-10"),
        ("sec-aapl", "volume", "2026-02-05", "2026-02-20"),  # overlaps: joined
        ("sec-ibm", "identity", "2000-01-01", "2020-01-01"),  # before the run
        ("sec-other", "identity", "2000-01-01", "2030-01-01"),  # not in the run
    )
    assert _launched(PointInTimeRepo()).left_out_dates == (
        LeftOutDatesV1(
            security_id="sec-aapl", start=date(2026, 2, 1), end=date(2026, 2, 20)
        ),
    )
    repo.finish_run([], 1, 1)  # A later check no longer finds anything.
    assert _launched(PointInTimeRepo()).left_out_dates != ()
    for item in repo.overrides():
        repo.switch(item.id, False, "x")
    assert _launched(PointInTimeRepo()).left_out_dates == ()


def test_runs_with_different_left_out_dates_are_not_comparable(tmp_path: Path) -> None:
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
    ) | {"price_corrections": (), "source_prices": ()}
    version = "run_input_manifest.v1"
    plain = SimpleNamespace(**same, manifest_version=version, left_out_dates=())
    cut = SimpleNamespace(
        **same, manifest_version=version, left_out_dates=(_left_out(),)
    )
    assert repo._compare_verified_results(cut, cut).eligible  # type: ignore[arg-type]
    verdict = repo._compare_verified_results(plain, cut)  # type: ignore[arg-type]
    assert verdict.reason is ComparisonIneligibleReason.EVIDENCE_DIGEST_MISMATCH


def test_the_worker_hides_the_range_and_the_result_lists_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker_tests._patch_strategy_resolution(monkeypatch)
    repo = worker_tests._repo(tmp_path / "backtest.db")
    prices = worker_tests._price_repo(tmp_path)
    sessions = worker_tests.TradingCalendar().sessions_in_range(
        "XNYS", date(2026, 6, 1), date(2026, 7, 1)
    )
    security_id = worker_tests.SECURITY_ID
    chosen = LeftOutDatesV1(security_id=security_id, start=sessions[5], end=sessions[8])
    manifest = worker_tests._manifest(
        revision=worker_tests._commit_evidence(
            prices, security_id=security_id, sessions=sessions
        ),
        start_month="2026-06",
        end_month="2026-06",
        parameters={"watch_security_id": security_id, "fixed_shares": 1},
    ).model_copy(update={"left_out_dates": (chosen,)})
    worker_tests._enqueue(repo, manifest)
    claim = repo.claim_next_strategy_job()
    assert claim is not None
    priced: dict[date, set[str]] = {}
    real_view = worker_module.MarketView

    def recording_view(**kwargs):
        priced[kwargs["as_of_session"]] = set(kwargs["security_price_revisions"])
        return real_view(**kwargs)

    monkeypatch.setattr(worker_module, "MarketView", recording_view)
    engine = worker_module.build_backtest_engine(claim.job.id, claim.claim_token, repo)
    engine._prices = prices  # type: ignore[attr-defined]
    engine.run(claim.job.id, claim.claim_token)

    result = repo.backtest_result(claim.job.id)
    assert result.left_out_dates == (chosen,)
    assert {day for day, shown in priced.items() if not shown} == set(sessions[5:9])
    filled = {e.fill_session for e in result.events if isinstance(e, EntryFillEventV1)}
    assert not filled & set(sessions[5:9])
