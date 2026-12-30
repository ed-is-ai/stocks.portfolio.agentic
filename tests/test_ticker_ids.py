"""A ticker that another company takes over is flagged, once per new owner."""

import sqlite3
from collections.abc import Iterator
from concurrent.futures import Future
from dataclasses import replace
from datetime import date
from pathlib import Path
from threading import Event

import pandas as pd
import pytest
import requests
from fastapi.testclient import TestClient

import app.api.routes.price_checks as routes
import app.services.price_checks as checks
import app.services.ticker_ids as ids
from app.api.app import app
from app.repositories.price_checks_repo import PriceChecksRepository, PriceFinding
from app.services.ticker_ids import Listing

JOINED = date(2010, 1, 4)
DAY, SEEN, LATER = date(2026, 12, 30), date(2028, 3, 1), date(2029, 6, 1)
LEFT, FOREVER = date(2028, 6, 1), date(2099, 1, 1)
AAA = Listing("id-a", "AAA", ((JOINED, FOREVER),), "r1")
GONE = Listing("id-a", "AAA", ((JOINED, LEFT),), "r1")


def _member(n: int) -> Listing:
    return Listing(f"id{n}", f"T{n:02}", ((JOINED, FOREVER),), "r1")


@pytest.fixture
def repo(tmp_path: Path) -> PriceChecksRepository:
    store = PriceChecksRepository(lambda: sqlite3.connect(tmp_path / "checks.db"))
    store.ensure_schema()
    store.claim_run()
    return store


@pytest.fixture
def owners(monkeypatch: pytest.MonkeyPatch) -> dict[str, ids.Owners]:
    """Stand in for OpenFIGI; a test edits who has which ticker."""
    now: dict[str, ids.Owners] = {"AAA": {"F1": "A INC"}}
    monkeypatch.setattr(ids, "_PAUSE_SECONDS", 0)
    monkeypatch.setattr(ids, "_ask", lambda batch: [now[t] for t in batch])
    return now


def _check(
    repo: PriceChecksRepository, day: date, *members: Listing
) -> tuple[list[PriceFinding], dict[str, str]]:
    return ids.check_ids(repo, members, day, Event())


def test_a_new_owner_is_flagged_from_the_last_day_the_id_was_right(
    repo: PriceChecksRepository, owners: dict[str, ids.Owners]
) -> None:
    assert _check(repo, DAY, AAA) == ([], {})
    assert _check(repo, SEEN, AAA) == ([], {})
    owners["AAA"] = {}
    assert _check(repo, LATER, GONE) == ([], {})  # Free, which is no fault.
    owners["AAA"] = {"F3": "Z CORP"}
    ((found,), _) = _check(repo, LATER, GONE)
    assert (found.security_id, found.kind) == ("id-a", "reused")
    assert (found.start_date, found.end_date) == (SEEN, LATER)
    assert "Z CORP" in found.summary and found.data_revision == "F3@r1"
    [saved] = repo.ticker_ids()["AAA"]
    assert (saved.figi, saved.saved_on, saved.matched_on) == ("F1", DAY, SEEN)


def test_the_new_owner_joining_the_index_is_not_flagged_itself(
    repo: PriceChecksRepository, owners: dict[str, ids.Owners]
) -> None:
    _check(repo, DAY, AAA)
    owners["AAA"] = {"F3": "Z CORP"}
    joined = Listing("id-z", "AAA", ((LEFT, FOREVER),), "r2")
    for _ in range(2):
        found, _unclear = _check(repo, LATER, GONE, joined)
        assert [f.security_id for f in found] == ["id-a"]


def test_a_member_that_left_before_the_first_look_is_not_looked_up(
    repo: PriceChecksRepository, owners: dict[str, ids.Owners]
) -> None:
    _check(repo, LATER, GONE)
    assert repo.ticker_ids() == {}


def test_a_corrected_member_list_keeps_an_id_with_its_company(
    repo: PriceChecksRepository, owners: dict[str, ids.Owners]
) -> None:
    _check(repo, DAY, AAA)  # The list joins two companies that shared the ticker.
    split = date(2016, 1, 15)
    former = Listing("id-old", "AAA", ((JOINED, split),), "r1")
    current = Listing("id-new", "AAA", ((split, FOREVER),), "r2")
    owners["AAA"] = {"F3": "Z CORP"}
    ((found,), _) = _check(repo, SEEN, former, current)
    assert (found.security_id, found.start_date) == ("id-new", DAY)
    # It had left before the ID was saved, so that ID was never its own.
    before = Listing("id-a", "AAA", ((JOINED, split),), "r1")
    assert _check(repo, SEEN, before) == ([], {})


def test_a_new_owner_marked_fine_moves_the_start_of_the_next_flag(
    repo: PriceChecksRepository, owners: dict[str, ids.Owners]
) -> None:
    _check(repo, DAY, AAA)
    owners["AAA"] = {"F2": "A MERGED"}
    ((merged,), _) = _check(repo, SEEN, AAA)
    repo.finish_run([merged], 1, 0)
    owners["AAA"] = {"F3": "Z CORP"}
    assert _check(repo, LATER, AAA)[0][0].start_date == DAY
    repo.decide(merged, "ok", DAY, SEEN, "a merger")
    ((found,), _) = _check(repo, LATER, AAA)
    assert found.start_date == SEEN and "F2" in found.evidence[0]
    # Marked fine is still listed, so that it can be undone.
    owners["AAA"] = {"F2": "A MERGED"}
    ((again,), _) = _check(repo, LATER, AAA)
    assert (again.data_revision, again.start_date) == (merged.data_revision, DAY)


def test_prices_downloaded_since_may_all_be_the_new_owners(
    repo: PriceChecksRepository, owners: dict[str, ids.Owners]
) -> None:
    _check(repo, DAY, AAA)
    owners["AAA"] = {"F3": "Z CORP"}
    ((old,), _) = _check(repo, SEEN, replace(AAA, downloaded=DAY))
    ((new,), _) = _check(repo, LATER, replace(AAA, downloaded=SEEN, data_revision="r2"))
    assert (old.start_date, new.start_date) == (DAY, JOINED)
    # New prices ask again, whatever was decided about the old ones.
    repo.finish_run([old], 1, 0)
    repo.decide(old, "exclude", DAY, SEEN, "Z CORP")
    repo.finish_run([new], 1, 0)
    assert [f.status for f in repo.findings()] == ["open"]


def test_a_ticker_nobody_had_is_flagged_when_someone_takes_it(
    repo: PriceChecksRepository, owners: dict[str, ids.Owners]
) -> None:
    owners["AAA"] = {}
    assert _check(repo, DAY, AAA) == ([], {})
    assert _check(repo, SEEN, AAA) == ([], {})
    owners["AAA"] = {"F3": "Z CORP"}
    ((found,), _) = _check(repo, LATER, AAA)
    assert "nobody had it" in found.summary and found.start_date == SEEN


@pytest.mark.parametrize("answer", [None, {"F1": "A INC", "F4": "OTHER"}])
def test_an_unusable_answer_is_reported_and_spoils_no_other(
    repo: PriceChecksRepository, owners: dict[str, ids.Owners], answer: ids.Owners
) -> None:
    owners |= {"AAA": answer, "BBB": {"F2": "B"}}
    found = _check(repo, DAY, AAA, replace(AAA, security_id="id-b", ticker="BBB"))
    assert found == ([], {"id-a": "AAA"})
    assert list(repo.ticker_ids()) == ["BBB"]


def test_batches_before_a_failure_are_kept(
    repo: PriceChecksRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    def ask(batch: list[str]) -> list[ids.Owners]:
        if "T10" in batch:
            raise requests.ConnectionError("down")
        return [{f"F{t}": t} for t in batch]

    monkeypatch.setattr(ids, "_PAUSE_SECONDS", 0)
    monkeypatch.setattr(ids, "_ask", ask)
    members = [_member(n) for n in range(12)]
    with pytest.raises(requests.ConnectionError):
        _check(repo, DAY, *members)
    assert len(repo.ticker_ids()) == 10


def test_a_stopped_run_asks_nothing_more(
    repo: PriceChecksRepository, owners: dict[str, ids.Owners]
) -> None:
    stop = Event()
    stop.set()
    assert ids.check_ids(repo, [AAA], DAY, stop) == ([], {})
    assert repo.ticker_ids() == {}


def test_the_request_is_what_openfigi_expects(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict[str, str]] = []

    class Answer:
        def raise_for_status(self) -> None: ...

        def json(self) -> list[dict[str, object]]:
            return [
                {"data": [{"compositeFIGI": "F2"}]},
                {"warning": "No identifier found."},
                {"data": [{"compositeFIGI": None, "name": "C"}]},
                {"error": "Invalid idValue."},
            ]

    def post(url: str, json: list[dict[str, str]], timeout: int) -> Answer:
        sent.extend(json)
        return Answer()

    monkeypatch.setattr(requests, "post", post)
    asked = ["BRK.B", "NONE", "NOID", "BAD"]
    assert ids._ask(asked) == [{"F2": "F2"}, {}, None, None]
    assert [job["idValue"] for job in sent] == ["BRK/B", "NONE", "NOID", "BAD"]


def test_only_members_in_the_index_now_are_looked_up_first(
    repo: PriceChecksRepository,
    owners: dict[str, ids.Owners],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(checks, "_downloads", dict)
    start, end = pd.Timestamp("2010-01-04"), pd.Timestamp("2012-01-04")
    members = [
        checks.Member("id-a", "AAA", "r1", ((start, pd.Timestamp("2099-01-01")),)),
        checks.Member("id-old", "OLD", "r2", ((start, end),)),
    ]
    assert checks._check_owners(repo, members, Event()) == ([], {})
    assert list(repo.ticker_ids()) == ["AAA"]


def test_a_database_already_in_use_gains_the_table(
    repo: PriceChecksRepository, tmp_path: Path
) -> None:
    with sqlite3.connect(tmp_path / "checks.db") as conn:
        conn.execute("DROP TABLE ticker_ids")
    repo.ensure_schema()
    assert repo.ticker_ids() == {}


def _flag(figi: str, ticker: str = "AAA") -> PriceFinding:
    return PriceFinding(
        security_id=f"id-{ticker}",
        kind="reused",
        ticker=ticker,
        data_revision=f"{figi}@prices-1",
        start_date=DAY,
        end_date=LATER,
        summary=f"{ticker} now belongs to Z CORP.",
    )


@pytest.fixture
def client(repo: PriceChecksRepository) -> Iterator[TestClient]:
    app.dependency_overrides[routes.open_repository] = lambda: repo
    yield TestClient(app, client=("127.0.0.1", 50000))
    del app.dependency_overrides[routes.open_repository]


def test_an_unclear_answer_keeps_only_that_companys_flag(
    repo: PriceChecksRepository,
) -> None:
    """Two companies can share a ticker: one is flagged, the other unclear."""
    lookup: Future[tuple[list[PriceFinding], dict[str, str]]] = Future()
    lookup.set_result(([_flag("F3")], {"id-z": "AAA"}))
    repo.finish_run([_flag("F3")], 1, 0)
    checks._finish(repo, lookup, [], [], 0)
    assert [f.security_id for f in repo.findings()] == ["id-AAA"]


def test_ctrl_c_ends_the_run_and_stops_the_lookup(
    repo: PriceChecksRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    stops: list[Event] = []

    def look(_repo: object, _members: object, stop: Event) -> tuple[list, dict]:
        stops.append(stop)
        assert stop.wait(10)
        return [], {}

    def interrupt(*_: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(checks, "read_only", lambda _: sqlite3.connect(":memory:"))
    monkeypatch.setattr(checks, "snapshot_members", lambda _: [None])
    monkeypatch.setattr(checks, "index_exits", lambda _: {})
    monkeypatch.setattr(checks, "_check_owners", look)
    monkeypatch.setattr(checks, "_load", interrupt)
    with pytest.raises(KeyboardInterrupt):
        checks.run_checks(repo)
    run = repo.run()
    assert run is not None and not run.running and run.error == "KeyboardInterrupt"
    assert all(stop.is_set() for stop in stops)


def test_flags_of_tickers_not_looked_up_are_kept_and_the_run_says_so(
    repo: PriceChecksRepository, client: TestClient
) -> None:
    failed: Future[tuple[list[PriceFinding], dict[str, str]]] = Future()
    failed.set_exception(requests.ConnectionError("no network"))
    partly: Future[tuple[list[PriceFinding], dict[str, str]]] = Future()
    partly.set_result(([_flag("F6", "CCC")], {"id-AAA": "AAA", "id-2": "AAA"}))
    for lookup, kept, said, partial in (
        (failed, ["AAA", "BBB"], "no network", False),
        (partly, ["AAA", "CCC"], "for AAA", True),
    ):
        repo.finish_run([_flag("F3"), _flag("F4", "BBB")], 2, 0)
        repo.claim_run()
        checks._finish(repo, lookup, [], [], 0)
        run = repo.run()
        assert run is not None and run.error and said in run.error
        assert not run.running and run.checked_at is not None
        assert run.partial is partial
        shown = client.get("/partials/data-quality/prices").text
        assert ("The last check failed" in shown) is not partial
        assert ("Note: no clear owner was found for AAA." in shown) is partial
        assert [f.ticker for f in repo.findings()] == kept


def test_decisions_last_until_the_next_new_owner(
    repo: PriceChecksRepository, client: TestClient
) -> None:
    repo.finish_run([_flag("F3"), _flag("F4", "BBB")], 2, 0)
    assert "new owner" in client.get("/partials/data-quality/prices").text
    url = "/data-quality/prices/decide"
    form = {"finding_kind": "reused", "security_id": "id-AAA", "verdict": "ok"}
    client.post(url, data=form | {"data_revision": "F3@prices-1"})
    form |= {"security_id": "id-BBB", "note": "Z CORP", "verdict": "exclude"}
    client.post(url, data=form | {"data_revision": "F4@prices-1"})
    (left_out,) = repo.overrides()
    assert (left_out.ticker, left_out.data_revision) == ("BBB", "prices-1")
    # The next run knows the override is for the prices still in use.
    revisions = {"id-BBB": "prices-1"}
    repo.finish_run([_flag("F3"), _flag("F4", "BBB")], 2, 0, revisions)
    assert sorted(f.status for f in repo.findings()) == ["exclude", "ok"]
    assert not repo.overrides()[0].outdated
    repo.finish_run([_flag("F5")], 1, 0)
    assert [f.status for f in repo.findings()] == ["open"]
