"""Past-price checks: each finds its own fault, and decisions persist."""

import gzip
import json
import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

import app.api.routes.price_checks as routes
import app.repositories.price_checks_repo as store
import app.services.price_checks as checks
from app.api.app import app
from app.cli.price_overrides import export, restore
from app.repositories.historical_price_repo import StoredHistoricalEvidence
from app.repositories.price_checks_repo import (
    STALE_AFTER,
    PriceChecksRepository,
    PriceFinding,
    PriceFix,
    Source,
)
from app.services.index_membership.ticker_companies import TickerCompany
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


def _paying(ours: Stock, amount: float, spun: float = 1.0) -> Stock:
    """The stock paying ``amount`` every 60 days, before a spin-off if any."""
    paid = pd.Series(0.0, DAYS)
    paid.iloc[10::60] = amount
    return replace(ours, prices=ours.prices.assign(paid=paid, spun=spun))


def test_dividends_are_weighed_between_sources() -> None:
    ours = _paying(_stock(), 1.324, spun=1.324)
    same, less = ours.prices, _paying(_stock(), 1.0).prices
    check = checks.check_dividends
    assert check(ours, {}) is None
    assert check(ours, {"EODHD": same}) is None
    # Any one source agreeing settles an ordinary difference.
    plain = _paying(_stock(), 1.324)
    assert check(plain, {"EODHD": same, "WIKI": less}) is None
    # WIKI off by exactly the spin-off beats EODHD, which copies the mistake.
    found = check(ours, {"EODHD": same, "WIKI": less})
    assert found is not None and found.factor == pytest.approx(1 / 1.324, abs=1e-6)
    assert found.evidence[0] == f"{DAYS[10].date()}: App $1.324, EODHD $1.324, WIKI $1"
    short = check(ours, {"EODHD": same, "WIKI": less.iloc[:400]})
    assert short is not None and short.end_date == found.end_date
    # The other way round, WIKI clears the app, even on days it does not reach.
    until = same.iloc[:400]
    assert check(ours, {"EODHD": less, "WIKI": until}) is None
    # Missing dividends count, unless those dates are left out.
    none = _paying(_stock(), 0.0)
    missing = check(none, {"EODHD": less})
    assert missing is not None and missing.factor is None
    assert "no record of 10 dividends" in missing.summary
    left_out = replace(none, prices=none.prices.assign(paid=np.nan))
    assert check(left_out, {"EODHD": less}) is None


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


def test_joined_prices_are_not_compared_with_their_own_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    company = TickerCompany(
        ticker="AAA",
        company="Old A",
        start_date=date(1996, 1, 1),
        end_date=date(2012, 1, 31),
        price_source="EODHD",
        price_ticker="AAA_old",
    )
    monkeypatch.setattr(checks, "load_companies", lambda: [company])
    prices = _stock().prices["index"]
    monkeypatch.setattr(checks, "eodhd_prices", lambda _: _source(prices))
    monkeypatch.setattr(checks, "wiki_prices", lambda *_: _source(prices))
    monkeypatch.setattr(checks, "_paid", lambda *_: {})
    for name, source in (("AAA@20120131", "eodhd"), ("AAA", "wiki")):
        evidence = SimpleNamespace(provider="wiki", requested_symbol=name)
        assert checks._origin(cast(StoredHistoricalEvidence, evidence)) == source
    conn = sqlite3.connect(":memory:")
    for origin, others in (("eodhd", {"WIKI"}), ("wiki", {"EODHD"})):
        stock = replace(_stock(), provider=origin)
        assert set(checks._second_sources(conn, stock, [])) == others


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
    assert 'aria-label="BBB:' in body and 'aria-label="AAA:' not in body
    assert "Left out 1" in body and "ticker reused" in body
    blank = client.post("/data-quality/prices/decide", data=form | {"note": " "})
    assert "was not saved: say why" in blank.text
    rows = client.get("/data-quality/prices/left-out.json").json()
    # The end is exclusive in the file, inclusive on screen.
    assert rows == [["id-AAA", "AAA", "2010-01-04", "2011-07-01", "ticker reused"]]

    (item,) = repo.overrides()
    switch = {
        "override_id": str(item.id),
        "enabled": "false",
        "note": "right after all",
    }
    undone = client.post("/data-quality/prices/override", data=switch).text
    assert "To review 2" in undone and "right after all" in undone
    assert client.get("/data-quality/prices/left-out.json").json() == []
    again = client.post("/data-quality/prices/override", data=switch | {"enabled": "1"})
    assert "Left out 1" in again.text and "3 changes" in again.text
    missing = client.post(
        "/data-quality/prices/override", data=switch | {"override_id": "9"}
    )
    assert "does not exist" in missing.text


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


def test_switching_a_fix_checks_the_stock_again(
    client: TestClient, repo: PriceChecksRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    ours = _stock()
    wrong = _source(_bumped(ours, 300, 2.0))
    member = checks.Member("id-AAA", "AAA", "rev-AAA", FOREVER)

    def read(
        _: checks.Member, fixes: checks.Fixes, __: object = ()
    ) -> tuple[Stock, checks.Others]:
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
        "note": "missed split",
    }
    url = "/data-quality/prices/fix"
    assert "2-for-1 split" in client.post(url, data=form).text
    assert [f.kind for f in repo.findings()] == ["identity"]

    (item,) = repo.overrides()
    for enabled, kinds in (
        ("false", {"identity", "disagree"}),
        ("true", {"identity"}),
        ("false", {"identity", "disagree"}),
    ):
        data = {"override_id": str(item.id), "enabled": enabled, "note": "x"}
        client.post("/data-quality/prices/override", data=data)
        assert {f.kind for f in repo.findings()} == kinds
    assert repo.fixes() == []

    for bad in ({"source": "WIKI"}, {"day": "2010-01-02"}):
        assert "was not changed" in client.post(url, data=form | bad).text
    assert client.post(url, data=form | {"amount": "0"}).status_code == 422
    assert repo.fixes() == []


def test_an_override_outlives_its_finding_and_its_prices(
    client: TestClient, repo: PriceChecksRepository
) -> None:
    repo.claim_run()
    repo.finish_run([_finding()], 1, 1)
    repo.decide(_finding(), "exclude", date(2010, 1, 4), date(2011, 1, 4), "reused")
    repo.finish_run([], 1, 1, {"id-AAA": "r2"})
    (item,) = repo.overrides()
    assert (item.enabled, item.outdated) == (True, True)
    assert "prices were replaced" in client.get("/partials/data-quality/prices").text
    # Deciding again on the new prices confirms it, and adds no second one.
    renewed = _finding(revision="r2")
    repo.finish_run([renewed], 1, 1, {"id-AAA": "r2"})
    repo.decide(renewed, "exclude", date(2010, 1, 4), date(2011, 1, 4), "still")
    (item,) = repo.overrides()
    assert not item.outdated
    assert [e.action for e in repo.audit()] == ["Changed", "Added"]


def test_two_findings_with_the_same_dates_share_one_override(
    repo: PriceChecksRepository,
) -> None:
    pair = [_finding(), _finding().model_copy(update={"kind": "volume"})]
    repo.claim_run()
    repo.finish_run(pair, 1, 1)
    for finding in pair:
        repo.decide(finding, "exclude", date(2010, 1, 4), date(2011, 1, 4), "x")
    (item,) = repo.overrides()
    repo.switch(item.id, False, "y")
    assert {f.status for f in repo.findings()} == {"open"}


def test_the_audit_records_real_changes_and_cannot_be_edited(
    repo: PriceChecksRepository, tmp_path: Path
) -> None:
    fix = PriceFix(
        security_id="id-AAA",
        data_revision="r1",
        ticker="AAA",
        source="App",
        day=date(2010, 1, 4),
        kind="payout",
        amount=10,
    )
    repo.add_fix(fix, "special dividend")
    repo.add_fix(fix, "saved twice")
    repo.add_fix(fix.model_copy(update={"amount": 12}), "typo")
    (item,) = repo.overrides()
    repo.switch(item.id, False, "not sure")
    repo.switch(item.id, False, "off already")
    for blank in (
        lambda: repo.switch(item.id, True, " "),
        lambda: repo.add_fix(fix, ""),
        lambda: repo.edit(item.id, ""),
    ):
        with pytest.raises(ValueError, match="say why"):
            blank()
    repo.decide(_finding(), "ok", date(2010, 1, 4), date(2012, 1, 4), "real move")
    repo.reopen(_finding())
    repo.reopen(_finding())
    seen = [(e.action, e.note, e.state.get("amount")) for e in reversed(repo.audit())]
    assert seen == [
        ("Added", "special dividend", 10),
        ("Changed", "saved twice", 10),
        ("Changed", "typo", 12),
        ("Turned off", "not sure", 12),
        ("Marked fine", "real move", None),
        ("Reopened", "", None),
    ]
    with sqlite3.connect(tmp_path / "checks.db") as conn:
        for statement in (
            "DELETE FROM price_audit",
            "UPDATE price_audit SET note = ''",
            "DELETE FROM price_overrides",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(statement)


def test_editing_moves_the_dates_and_keeps_the_old_ones_in_the_history(
    client: TestClient, repo: PriceChecksRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    member = checks.Member("id-AAA", "AAA", "r2", FOREVER)
    monkeypatch.setattr(checks, "_member", lambda _: member)
    repo.claim_run()
    repo.finish_run([_finding()], 1, 1)
    for end in (date(2011, 1, 4), date(2011, 6, 1)):
        repo.decide(_finding(), "exclude", date(2010, 1, 4), end, "reused")
    repo.finish_run([], 1, 1, {"id-AAA": "r2"})
    first, second = repo.overrides()
    url = "/data-quality/prices/override/edit"
    data = {"override_id": str(first.id), "note": "starts later"}
    moved = data | {"start": "2010-02-01", "end": "2011-03-01"}
    page = client.post(url, data=moved).text
    assert "2010-01-04 to 2011-01-04" in page and "2010-02-01 to 2011-03-01" in page
    item = next(o for o in repo.overrides() if o.id == first.id)
    assert (item.start_date, item.end_date) == (date(2010, 2, 1), date(2011, 3, 1))
    assert (item.reason, item.outdated) == ("starts later", False)
    for bad, message in (
        ({"start": "2012-01-01"}, "first day is after"),
        ({"note": ""}, "say why"),
        ({"start": "2010-01-04", "end": "2011-06-01"}, "already has those dates"),
        ({"override_id": "9"}, "does not exist"),
    ):
        assert message in client.post(url, data=moved | bad).text
    assert item in repo.overrides() and second in repo.overrides()


def test_the_first_versions_choices_become_overrides_once(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE price_findings (security_id, kind, ticker, data_revision,
                start_date, end_date, summary, evidence_json, comparisons_json);
            CREATE TABLE price_decisions (security_id TEXT, kind TEXT,
                data_revision TEXT, verdict TEXT, start_date TEXT, end_date TEXT,
                note TEXT, decided_at TEXT,
                PRIMARY KEY (security_id, kind, data_revision));
            CREATE TABLE price_fixes (security_id, data_revision, ticker, source,
                day, kind, amount);
            INSERT INTO price_findings VALUES
                ('a', 'identity', 'AAA', 'r', '2010-01-04', '2012-01-04', 's', '[]',
                 '[]');
            INSERT INTO price_decisions VALUES
                ('a', 'identity', 'r', 'exclude', '2010-01-04', '2011-01-04', 'why',
                 '2026-12-28T22:00:00+00:00'),
                ('a', 'volume', 'r', 'exclude', '2010-01-04', '2011-01-04', 'why',
                 '2026-12-28T22:00:01+00:00'),
                ('b', 'jump', 'r', 'ok', '2010-01-04', '2011-01-04', '',
                 '2026-12-28T22:00:02+00:00');
            INSERT INTO price_fixes VALUES
                ('b', 'r', 'BBB', 'App', '2010-10-04', 'payout', 10.0);
            """
        )
    repo = PriceChecksRepository(lambda: sqlite3.connect(path))
    repo.ensure_schema()
    repo.ensure_schema()
    assert [(o.ticker, o.kind, o.enabled) for o in repo.overrides()] == [
        ("AAA", "leave_out", True),
        ("BBB", "payout", True),
    ]
    assert [f.status for f in repo.findings()] == ["exclude"]
    assert [f.amount for f in repo.fixes()] == [10.0]
    first = repo.audit()[-1]
    assert (first.note, first.at.isoformat()) == ("why", "2026-12-28T22:00:00+00:00")
    assert len(repo.audit()) == 2


def test_the_second_version_keeps_its_overrides(
    tmp_path: Path, repo: PriceChecksRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = store._OVERRIDES.replace("'use_source', 'dividends', ", "")
    old = old.replace(", 'use_source'", "")
    path = tmp_path / "checks.db"
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TABLE price_overrides")
        conn.execute(old.format(name="price_overrides"))
        conn.execute("ALTER TABLE price_findings DROP COLUMN factor")
        conn.execute("PRAGMA user_version = 1")
    dates = date(2010, 1, 4), date(2011, 1, 4)
    repo.decide(_finding(), "exclude", *dates, "reused")
    repo.add_fix(_fix(source="App", kind="payout", amount=3.97), "missed")
    before = repo.overrides(), repo.audit()
    with pytest.raises(sqlite3.IntegrityError):
        repo.add_range(_finding("BBB"), "use_source", dates, "right", "EODHD")
    repo.ensure_schema()
    repo.ensure_schema()
    assert (repo.overrides(), repo.audit()) == before
    repo.add_range(_finding("BBB"), "use_source", dates, "right", "EODHD")
    with sqlite3.connect(path) as conn, pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM price_overrides")


def test_an_export_restores_everything_once(
    tmp_path: Path, repo: PriceChecksRepository
) -> None:
    dates = date(2010, 1, 4), date(2011, 1, 4)
    repo.decide(_finding(), "exclude", *dates, "reused, “for sure”")
    repo.decide(_finding("BBB"), "ok", *dates, "fine")
    repo.add_range(_finding("CCC"), "dividends", dates, "x", amount=0.755287)
    repo.switch(repo.overrides()[0].id, False, "not sure")
    path = tmp_path / "export.json"
    assert export(repo, path) == 2
    new = PriceChecksRepository(lambda: sqlite3.connect(tmp_path / "new.db"))
    new.ensure_schema()
    with pytest.raises(ValueError, match="not an export"):
        new.restore({})
    broken = repo.export()
    broken["price_audit"][0]["extra"] = 1
    with pytest.raises(ValueError, match="other columns"):
        new.restore(broken)
    assert new.overrides() == []
    assert restore(new, path) == 2
    assert new.export() == repo.export()
    with pytest.raises(ValueError, match="already has"):
        restore(new, path)


def test_one_day_has_one_source(repo: PriceChecksRepository) -> None:
    def choose(source: Source, first: int, last: int) -> None:
        dates = date(2010, 1, first), date(2010, 1, last)
        repo.add_range(_finding(), "use_source", dates, "right", source)

    january = date(2010, 1, 4), date(2010, 1, 29)
    february = date(2010, 1, 29), date(2010, 2, 26)
    repo.add_range(_finding("BBB"), "dividends", january, "x", amount=0)
    with pytest.raises(ValueError, match="a dividend correction is already used"):
        repo.add_range(_finding("BBB"), "dividends", february, "x", amount=2)
    with pytest.raises(ValueError, match="a dividend correction is already used"):
        repo.add_range(_finding("BBB"), "use_source", february, "x", "WIKI")
    repo.switch(repo.overrides()[0].id, False, "x")

    choose("EODHD", 4, 8)
    choose("EODHD", 4, 8)  # Saying it again changes nothing.
    choose("WIKI", 11, 12)
    one, two = [o for o in repo.overrides() if o.ticker == "AAA"]
    fix = _fix(source="App", kind="payout", day=date(2010, 1, 5))
    for clash in (
        lambda: choose("WIKI", 8, 9),
        lambda: repo.edit(two.id, "x", (date(2010, 1, 8), date(2010, 1, 12))),
        lambda: repo.add_fix(fix, "x"),
    ):
        with pytest.raises(ValueError, match="EODHD is already used on 2010-01-04"):
            clash()
    assert [o for o in repo.overrides() if o.ticker == "AAA"] == [one, two]
    repo.add_fix(fix.model_copy(update={"source": "EODHD"}), "x")

    repo.switch(one.id, False, "x")
    repo.add_fix(fix, "x")
    with pytest.raises(ValueError, match="an added payout is already used on"):
        repo.switch(one.id, True, "x")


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
