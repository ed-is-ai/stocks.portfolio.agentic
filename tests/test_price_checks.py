"""Past-price checks: each finds its own fault, and decisions persist."""

import gzip
import json
import sqlite3
from collections.abc import Iterator
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

import app.api.routes.price_checks as routes
import app.services.price_checks as checks
from app.api.app import app
from app.repositories.price_checks_repo import (
    STALE_AFTER,
    PriceChecksRepository,
    PriceFinding,
    PriceFix,
)
from app.services.price_checks import Exit, Stock

DAYS = pd.bdate_range("2010-01-01", periods=600)
FOREVER = ((DAYS[0], pd.Timestamp("2099-01-01")),)


def _stock(
    seed: int = 1,
    ticker: str = "AAA",
    spans: checks.Spans = FOREVER,
    prices: pd.Series | None = None,
    volume: float = 1e6,
) -> Stock:
    if prices is None:
        moves = np.random.default_rng(seed).normal(0, 0.01, len(DAYS))
        prices = pd.Series(50 * np.exp(np.cumsum(moves)), DAYS)
    frame = pd.DataFrame(
        {"index": prices, "close": prices, "traded": prices, "dollars": prices * volume}
    )
    return Stock(f"id-{ticker}", ticker, f"rev-{ticker}", "yfinance", spans, frame)


def _source(prices: pd.Series) -> pd.DataFrame:
    return pd.DataFrame({"index": prices, "traded": prices})


def _bumped(stock: Stock, day: int, factor: float) -> pd.Series:
    """The stock's prices with everything from ``day`` scaled by ``factor``."""
    prices = stock.prices["index"].copy()
    prices.iloc[day:] *= factor
    return prices


def test_a_sound_history_raises_nothing() -> None:
    stock = _stock()
    found, compared = checks.check_all(
        [stock], {}, lambda s: {"EODHD": _source(s.prices["index"] * 2)}
    )
    assert (found, compared) == ([], 1)


def test_identity_flags_a_late_start_and_life_after_a_takeover() -> None:
    late = _stock(spans=((DAYS[0] - pd.Timedelta(days=400), DAYS[300]),))
    finding = checks.check_identity(late, [Exit(DAYS[300], "acquisition")])
    assert finding is not None
    assert "prices only start" in finding.summary
    assert "taken over" in finding.evidence[0]

    # Leaving the index while still trading is normal.
    left = _stock(spans=((DAYS[0], DAYS[300]),))
    assert checks.check_identity(left, [Exit(DAYS[300], "still_trading")]) is None


def test_gap_flags_only_long_holes_inside_the_index() -> None:
    whole = _stock().prices["index"]
    holed = _stock(prices=whole.drop(DAYS[100:150]))
    finding = checks.check_gap(holed, DAYS)
    assert finding is not None
    assert (finding.start_date, finding.end_date) == (
        DAYS[100].date(),
        DAYS[149].date(),
    )
    assert checks.check_gap(_stock(prices=whole.drop(DAYS[100:105])), DAYS) is None


def test_volume_flags_thin_trading_and_stuck_prices() -> None:
    thin = checks.check_volume(_stock(volume=100))
    assert thin is not None and "shares a day" in thin.evidence[0]

    prices = _stock().prices["index"].copy()
    prices.iloc[200:215] = 42.0
    stuck = checks.check_volume(_stock(prices=prices))
    assert stuck is not None
    assert stuck.evidence == (f"15 days at 42.00 from {DAYS[200]:%Y-%m-%d}",)
    assert stuck.end_date == DAYS[214].date()


def test_returns_need_one_agreeing_source() -> None:
    good = _stock()
    ours = _stock(prices=_bumped(good, 300, 0.7))
    truth = _source(good.prices["index"])

    [finding] = checks.check_returns(ours, {"EODHD": truth})
    assert finding.kind == "disagree"
    assert finding.start_date == DAYS[300].date()
    [day] = finding.comparisons
    assert (day.start, day.end) == (DAYS[299].date(), DAYS[300].date())
    ours_that_day, theirs = day.sources["App"].change, day.sources["EODHD"].change
    assert ours_that_day is not None and theirs is not None
    assert ours_that_day < -0.25 and abs(theirs) < 0.05

    # A real fall another source also shows is not a fault.
    assert (
        checks.check_returns(
            ours, {"EODHD": truth, "WIKI": _source(ours.prices["index"])}
        )
        == []
    )


def test_returns_flag_an_unconfirmed_jump_and_a_different_company() -> None:
    ours = _stock(prices=_bumped(_stock(), 300, 1.6))
    [jump] = checks.check_returns(ours, {})
    assert jump.kind == "jump"

    [other] = checks.check_returns(
        _stock(), {"WIKI": _source(_stock(seed=2).prices["index"])}
    )
    assert other.kind == "disagree" and "another company" in other.summary


def test_duplicates_name_the_twin() -> None:
    twin = _stock(ticker="BBB")
    found = checks.check_duplicates([_stock(), twin, _stock(seed=3, ticker="CCC")])
    assert [(f.ticker, "BBB" in f.summary) for f in found] == [("AAA", True)]


def test_second_sources_read_splits_and_dividends(tmp_path: Path) -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE wiki_prices (ticker, date, close, ex_dividend, split_ratio)"
    )
    conn.executemany(
        "INSERT INTO wiki_prices VALUES ('BRK_B', ?, ?, ?, ?)",
        [("2010-01-04", 100, 0, 1), ("2010-01-05", 50, 0, 2), ("2010-01-06", 49, 1, 1)],
    )
    wiki = checks.wiki_prices(conn, "BRK.B")
    assert wiki is not None and wiki["index"].tolist() == [1.0, 1.0, 1.0]
    assert wiki.traded.tolist() == [100, 50, 49]

    rows = [{"date": "2010-01-04", "adjusted_close": 10, "close": 20}]
    path = tmp_path / "BRK-B.eod.json.gz"
    path.write_bytes(gzip.compress(json.dumps(rows).encode()))
    eodhd = checks.eodhd_prices("BRK.B", (tmp_path,))
    assert eodhd is not None and eodhd.to_numpy().tolist() == [[10.0, 20.0]]
    assert checks.eodhd_prices("NONE", (tmp_path,)) is None


def _fix(**changes: object) -> PriceFix:
    values = {
        "security_id": "id-AAA",
        "data_revision": "rev-AAA",
        "ticker": "AAA",
        "source": "EODHD",
        "day": DAYS[300].date(),
        "kind": "split",
        "amount": 2,
    }
    return PriceFix.model_validate(values | changes)


@pytest.mark.parametrize("factor", [2.0, 0.5])
def test_a_split_fix_works_for_a_split_missed_or_counted_twice(factor: float) -> None:
    ours = _stock()
    wrong = _source(_bumped(ours, 300, factor))
    assert len(checks.check_returns(ours, {"EODHD": wrong})) == 1
    fixed = checks.fix_prices(wrong, _fix())
    assert checks.check_returns(ours, {"EODHD": fixed}) == []


def test_a_payout_fix_adds_the_dollars_to_that_day() -> None:
    prices = _source(pd.Series([30.0, 20.0, 22.0], DAYS[:3]))
    fix = _fix(kind="payout", amount=10, day=DAYS[1].date())
    index = checks.fix_prices(prices, fix)["index"]
    assert index.tolist() == pytest.approx([30, 30, 33])
    for day in (DAYS[0], DAYS[5]):  # No price the day before, or that day.
        with pytest.raises(ValueError):
            checks.fix_prices(prices, _fix(day=day.date()))


def _finding(ticker: str = "AAA", revision: str = "r1") -> PriceFinding:
    return PriceFinding(
        security_id=f"id-{ticker}",
        kind="identity",
        ticker=ticker,
        data_revision=revision,
        start_date=date(2010, 1, 4),
        end_date=date(2012, 1, 4),
        summary="Prices start late.",
    )


@pytest.fixture
def repo(tmp_path: Path) -> PriceChecksRepository:
    store = PriceChecksRepository(lambda: sqlite3.connect(tmp_path / "checks.db"))
    store.ensure_schema()
    return store


@pytest.fixture
def client(repo: PriceChecksRepository) -> Iterator[TestClient]:
    app.dependency_overrides[routes.open_repository] = lambda: repo
    yield TestClient(app, client=("127.0.0.1", 50000))
    del app.dependency_overrides[routes.open_repository]


def test_only_one_run_at_a_time_and_a_dead_run_can_be_replaced(
    repo: PriceChecksRepository, tmp_path: Path
) -> None:
    assert repo.claim_run()
    assert not repo.claim_run()
    old = datetime.now(timezone.utc) - STALE_AFTER - timedelta(seconds=1)
    with sqlite3.connect(tmp_path / "checks.db") as conn:
        conn.execute("UPDATE price_check_run SET updated_at = ?", (old.isoformat(),))
    run = repo.run()
    assert run is not None and run.stalled and not run.running
    assert repo.claim_run()


def test_new_prices_reopen_a_decided_finding(repo: PriceChecksRepository) -> None:
    repo.claim_run()
    repo.finish_run([_finding()], 1, 1)
    repo.decide(_finding(), "ok", date(2010, 1, 4), date(2012, 1, 4), "")
    repo.finish_run([_finding()], 1, 1)
    assert [f.status for f in repo.findings()] == ["ok"]
    repo.finish_run([_finding(revision="r2")], 1, 1)
    assert [f.status for f in repo.findings()] == ["open"]


def test_a_failed_run_keeps_the_last_findings(
    repo: PriceChecksRepository, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo.claim_run()
    repo.finish_run([_finding()], 1, 1)
    repo.claim_run()
    monkeypatch.setattr(checks, "BACKTEST_DB", tmp_path / "absent.db")
    with pytest.raises(sqlite3.OperationalError):
        checks.run_checks(repo)
    run = repo.run()
    assert run is not None and run.error and not run.running
    assert len(repo.findings()) == 1


def test_leave_out_then_download_then_undo(
    client: TestClient, repo: PriceChecksRepository
) -> None:
    repo.claim_run()
    repo.finish_run([_finding(), _finding("BBB")], 2, 1)
    form = {
        "security_id": "id-AAA",
        "finding_kind": "identity",
        "data_revision": "r1",
        "verdict": "exclude",
        "start": "2010-01-04",
        "end": "2011-06-30",
        "note": "ticker reused",
    }
    body = client.post("/data-quality/prices/decide", data=form).text
    assert "BBB" in body and "AAA" not in body and "Left out 1" in body
    rows = client.get("/data-quality/prices/left-out.json").json()
    # The end is exclusive in the file, inclusive on screen.
    assert rows == [["id-AAA", "AAA", "2010-01-04", "2011-07-01", "ticker reused"]]

    undone = client.post("/data-quality/prices/decide", data=form | {"verdict": "open"})
    assert "To review 2" in undone.text


def test_decisions_reject_bad_dates_and_outdated_findings(
    client: TestClient, repo: PriceChecksRepository
) -> None:
    repo.claim_run()
    repo.finish_run([_finding()], 1, 1)
    form = {
        "security_id": "id-AAA",
        "finding_kind": "identity",
        "data_revision": "r1",
        "verdict": "exclude",
        "start": "2012-01-01",
        "end": "2010-01-01",
    }
    assert "was not saved" in client.post("/data-quality/prices/decide", data=form).text
    assert repo.findings()[0].status == "open"
    outdated = client.post(
        "/data-quality/prices/decide", data=form | {"data_revision": "r0"}
    )
    assert outdated.status_code == 404


def test_adding_and_removing_a_fix_checks_the_stock_again(
    client: TestClient, repo: PriceChecksRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    ours = _stock()
    wrong = _source(_bumped(ours, 300, 2.0))
    member = checks.Member("id-AAA", "AAA", "rev-AAA", FOREVER)

    def read(_: checks.Member, fixes: checks.Fixes) -> tuple[Stock, checks.Others]:
        return ours, {
            "EODHD": checks._fixed(wrong, ("id-AAA", "rev-AAA"), "EODHD", fixes)
        }

    monkeypatch.setattr(checks, "_member", lambda _: member)
    monkeypatch.setattr(checks, "_read", read)
    repo.claim_run()
    repo.finish_run(
        [
            *checks.check_returns(ours, read(member, [])[1]),
            _finding(revision="rev-AAA"),
        ],
        1,
        1,
    )
    page = client.get("/partials/data-quality/prices").text
    assert "Which source is wrong?" in page and "dq-off" in page

    form = {
        "security_id": "id-AAA",
        "data_revision": "rev-AAA",
        "ticker": "AAA",
        "source": "EODHD",
        "day": str(DAYS[300].date()),
        "fix_kind": "split",
        "amount": "2",
    }
    url = "/data-quality/prices/fix"
    assert "2-for-1 split" in client.post(url, data=form).text
    assert [f.kind for f in repo.findings()] == ["identity"]

    client.post(url, data=form | {"action": "remove"})
    assert {f.kind for f in repo.findings()} == {"identity", "disagree"}
    assert repo.fixes() == []

    for bad in ({"source": "WIKI"}, {"day": "2010-01-02"}):
        assert "was not changed" in client.post(url, data=form | bad).text
    assert client.post(url, data=form | {"amount": "0"}).status_code == 422
    assert repo.fixes() == []


def test_run_starts_once_and_shows_progress(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[list[str]] = []
    monkeypatch.setattr(
        checks.subprocess, "Popen", lambda argv, **_: started.append(argv)
    )
    assert "Not checked yet" in client.get("/partials/data-quality/prices").text
    assert "every 3s" in client.post("/data-quality/prices/run").text
    client.post("/data-quality/prices/run")
    assert [argv[1:] for argv in started] == [
        ["-m", "app.cli.check_prices", "--claimed"]
    ]


def test_writes_are_refused_from_another_site(client: TestClient) -> None:
    refused = client.post(
        "/data-quality/prices/run", headers={"Sec-Fetch-Site": "cross-site"}
    )
    assert refused.status_code == 403


def test_the_screen_is_reachable_from_data_quality(client: TestClient) -> None:
    assert client.get("/data-quality/prices").status_code == 200
    page = client.get("/partials/data-quality").text
    assert 'href="/data-quality/prices"' in page
