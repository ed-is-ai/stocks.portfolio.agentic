"""Matching and joining the sources of a listed company's prices (gh-167)."""

import sqlite3
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.api.routes.price_checks as routes
import app.services.index_membership.unify_prices as unifier
from app.api.app import app
from app.repositories import db
from app.repositories.price_checks_repo import (
    PriceChecksRepository,
    PriceOverride,
    Source,
)
from app.repositories.wiki_price_repo import WikiPriceRepository
from app.services.index_membership.ticker_companies import TickerCompany
from app.services.index_membership.unify_prices import Code, Day, History

FIRST = date(2003, 1, 1)
LISTED: Code = ("SP500_DATA", "OLD-200312")
OTHER: Code = ("EODHD", "OLD")
COMPANY = TickerCompany(
    ticker="OLD",
    company="Old Co",
    start_date=date(1996, 1, 1),
    end_date=date(2009, 1, 1),
    price_source="SP500_DATA",
    price_ticker="OLD-200312",
)


def _day(n: int) -> str:
    return (FIRST + timedelta(days=n)).isoformat()


def _rows(days: range, volume: float = 0.0, scale: float = 1.0) -> list[Day]:
    """A price that wanders; at another scale it is the same shares."""
    found = []
    for n in days:
        close = (50 + n * 7 % 11) * scale
        found.append(
            Day(_day(n), close, close * 1.1, close * 0.9, close, volume / scale)
        )
    return found


def _choice(source: Source, first: int, last: int, **changes: object) -> PriceOverride:
    return PriceOverride(
        id=1,
        security_id=unifier.company_key(COMPANY),
        ticker="OLD",
        data_revision="r",
        kind="use_source",
        source=source,
        start_date=date.fromisoformat(_day(first)),
        end_date=date.fromisoformat(_day(last)),
        amount=None,
        reason="why",
        enabled=True,
        outdated=False,
    ).model_copy(update=changes)


def test_moves_not_prices_decide_whether_shares_are_the_same() -> None:
    ours = _rows(range(200))
    assert unifier.compare(OTHER, ours, _rows(range(200), scale=0.1)).verdict == "same"

    doubtful = _rows(range(200))
    for n in (50, 90, 130):  # Each wrong day spoils the move into and out of it.
        doubtful[n] = doubtful[n]._replace(close=doubtful[n].close * 1.2)
    found = unifier.compare(OTHER, ours, doubtful)
    assert (found.verdict, found.differ) == ("unsure", 0.03)
    assert set(found.worst) <= {_day(n) for n in (50, 51, 90, 91, 130, 131)}

    flat = [r._replace(close=50.0) for r in _rows(range(200))]
    assert unifier.compare(OTHER, ours, flat).verdict == "different"
    assert unifier.compare(OTHER, ours, _rows(range(20))).verdict == "too short"


def test_volume_is_filled_at_the_right_scale_and_every_day_is_accounted_for() -> None:
    found = unifier.unify(
        COMPANY,
        {LISTED: _rows(range(300)), OTHER: _rows(range(100, 300), 1000.0, 0.1)},
    )
    assert found.rows[150] == pytest.approx(_rows(range(300), 1000.0)[150])
    # Usual volume before the stretch, so its first day does not look busy.
    assert [found.rows[n].volume for n in (49, 50, 99)] == pytest.approx(
        [0, 1000, 1000]
    )
    assert [(s.days, s.volume) for s in unifier.stretches(found)] == [
        (50, None),
        (50, "estimated"),
        (200, "EODHD OLD"),
    ]
    assert {s.price for s in unifier.stretches(found)} == {"S&P 500 file OLD-200312"}


def test_a_short_stretch_or_another_company_supplies_no_volume() -> None:
    ours = _rows(range(300))
    short = unifier.unify(COMPANY, {LISTED: ours, OTHER: _rows(range(40), 9.0)})
    drifting = [
        r._replace(close=r.close * 1.05**n)
        for n, r in enumerate(_rows(range(300), 9.0))
    ]
    other = unifier.unify(COMPANY, {LISTED: ours, OTHER: drifting})
    assert not any(r.volume for r in short.rows + other.rows)


def test_missing_dividends_come_from_the_same_shares_at_our_scale() -> None:
    listed = COMPANY.model_copy(update={"price_source": "EODHD", "price_ticker": "OLD"})
    paying = _rows(range(100), scale=0.5)
    paying[40] = paying[40]._replace(dividend=0.25)
    found = unifier.unify(listed, {OTHER: _rows(range(100), 9.0), LISTED: paying})
    assert found.rows[40].dividend == pytest.approx(0.5)
    assert found.origins[40].dividends == "S&P 500 file OLD-200312"


def test_a_chosen_source_replaces_its_dates_at_our_scale() -> None:
    ours = _rows(range(300))
    ours[15] = ours[15]._replace(close=ours[15].close * 3)  # A wrong price.
    other = _rows(range(200), 9.0, scale=2.0)
    other[12] = other[12]._replace(dividend=0.5)
    histories: dict[Code, History] = {LISTED: ours, OTHER: other}
    found = unifier.unify(COMPANY, histories, [_choice("EODHD", 10, 20)])
    # No jump at either end, and the wrong price is gone.
    right = _rows(range(300), 9.0)
    assert found.rows[10] == pytest.approx(right[10])
    assert [r.close for r in found.rows] == pytest.approx([r.close for r in right])
    assert found.rows[12].dividend == pytest.approx(0.25)
    assert [found.origins[n].price for n in (9, 10, 20, 21)] == [
        "S&P 500 file OLD-200312",
        "EODHD OLD",
        "EODHD OLD",
        "S&P 500 file OLD-200312",
    ]
    # What is left in doubt is about the prices as they are now.
    assert found.matches[0].jumps == ()


def test_a_chosen_source_that_does_not_fit_is_refused() -> None:
    drifting = [
        r._replace(close=r.close * 1.05**n) for n, r in enumerate(_rows(range(300)))
    ]
    histories: dict[Code, History] = {
        LISTED: _rows(range(300)),
        OTHER: _rows(range(200), 9.0),
        ("WIKI", "OLD"): drifting,
    }
    for source, first, last, why in (
        ("EODHD", 190, 210, "EODHD OLD has no price"),
        ("WIKI", 10, 20, "WIKI has no history that matches"),  # Another company.
        ("SP500_DATA", 10, 20, "already the source"),
    ):
        choice = _choice(source, first, last)
        with pytest.raises(ValueError, match=why):
            unifier.unify(COMPANY, histories, [choice], strict=choice)
    # An older choice that stopped fitting does not stop a new one.
    good = _choice("EODHD", 10, 20)
    old = _choice("EODHD", 190, 210, id=2)
    found = unifier.unify(COMPANY, histories, [old, good], strict=good)
    assert found.origins[15].price == "EODHD OLD"
    assert "not used" in found.doubts[0].text


def test_a_chosen_source_that_does_not_line_up_is_flagged_and_not_used() -> None:
    days = [_day(n) for n in range(300)]
    ours = _rows(range(300))
    ours[15:] = [r._replace(close=r.close * 3) for r in ours[15:]]
    ours[5] = ours[5]._replace(close=ours[5].close * 2)
    histories: dict[Code, History] = {LISTED: ours, OTHER: _rows(range(300), 9.0)}
    good = _choice("EODHD", 4, 6)
    found = unifier.unify(COMPANY, histories, [_choice("EODHD", 10, 20), good])
    assert found.rows[20].close == ours[20].close
    # Another choice for the same company still counts.
    assert found.rows[5].close == pytest.approx(_rows(range(300))[5].close)
    flag = unifier.check_match(found, histories, days)
    assert flag is not None
    assert f"not used for {_day(10)} to {_day(20)}" in flag.summary
    assert "+200%" in flag.summary
    assert [str(c.end) for c in flag.comparisons] == [_day(21)]


def test_the_same_split_on_different_days_does_not_line_up() -> None:
    def history(day: int, volume: float) -> list[Day]:
        rows = _rows(range(300), volume)
        rows[day:] = [r._replace(close=r.close / 2) for r in rows[day:]]
        rows[day] = rows[day]._replace(split=2.0)
        return rows

    # Outside those days both sources have the same prices.
    early: dict[Code, History] = {LISTED: history(121, 0), OTHER: history(100, 9)}
    late: dict[Code, History] = {LISTED: history(100, 0), OTHER: history(121, 9)}
    late_gap = {**late, OTHER: [r for r in late[OTHER] if r.day != _day(99)]}
    for histories, first, last, step in (
        (early, 100, 120, "+100%"),
        (late, 101, 121, "+100%"),
        (late_gap, 101, 121, "+100%"),
    ):
        found = unifier.unify(COMPANY, histories, [_choice("EODHD", first, last)])
        assert found.rows[110].close == histories[LISTED][110].close
        assert step in found.doubts[0].text
    # Dates that take in both days are fine.
    found = unifier.unify(COMPANY, early, [_choice("EODHD", 95, 130)])
    assert found.doubts == () and found.origins[110].price == "EODHD OLD"


def test_a_spin_off_listed_as_a_split_or_a_payout_lines_up() -> None:
    ours, other = _rows(range(300)), _rows(range(300), 9.0)
    for rows in (ours, other):
        rows[121:] = [r._replace(close=r.close / 2) for r in rows[121:]]
    ours[121] = ours[121]._replace(split=2.0)
    other[121] = other[121]._replace(dividend=other[121].close)
    histories: dict[Code, History] = {LISTED: ours, OTHER: other}
    assert not unifier.unify(COMPANY, histories, [_choice("EODHD", 100, 120)]).doubts


def test_bare_closes_replace_the_whole_day_and_keep_the_volume() -> None:
    listed = COMPANY.model_copy(update={"price_source": "EODHD", "price_ticker": "OLD"})
    wrong = _rows(range(200), 9.0)
    bad = wrong[90].close * 3
    wrong[90] = Day(wrong[90].day, bad, bad, bad, bad, 9.0)
    histories: dict[Code, History] = {OTHER: wrong, LISTED: _rows(range(200))}
    choice = _choice("SP500_DATA", 85, 95)
    row = unifier.unify(listed, histories, [choice]).rows[90]
    close = _rows(range(200))[90].close
    assert row[1:6] == (close, close, close, close, 9.0)


def test_a_choice_for_dates_without_prices_is_flagged() -> None:
    histories: dict[Code, History] = {
        LISTED: _rows(range(300)),
        OTHER: _rows(range(300), 9.0),
    }
    found = unifier.unify(COMPANY, histories, [_choice("EODHD", 400, 410)])
    assert "no prices are held" in found.doubts[0].text


def test_a_chosen_source_with_nothing_on_one_side_is_used_and_flagged() -> None:
    days = [_day(n) for n in range(300)]
    late = _rows(range(100, 300), 9.0, scale=2.0)
    histories: dict[Code, History] = {LISTED: _rows(range(300)), OTHER: late}
    found = unifier.unify(COMPANY, histories, [_choice("EODHD", 100, 120)])
    assert [r.close for r in found.rows] == pytest.approx(
        [r.close for r in _rows(range(300))]
    )
    flag = unifier.check_match(found, histories, days)
    assert flag is not None and f"check the move on {_day(100)}" in flag.summary
    # All of a history has nothing beside it to line up with.
    whole = unifier.unify(
        COMPANY,
        histories | {OTHER: _rows(range(300), 9.0, 2.0)},
        [_choice("EODHD", 0, 299)],
    )
    assert whole.doubts == ()


def test_choosing_some_dates_keeps_volume_and_dividends_elsewhere() -> None:
    listed = COMPANY.model_copy(update={"price_source": "EODHD", "price_ticker": "OLD"})
    paying = _rows(range(200))
    for n in (40, 90, 140):
        paying[n] = paying[n]._replace(dividend=0.25)
    histories: dict[Code, History] = {OTHER: _rows(range(200), 9.0), LISTED: paying}
    found = unifier.unify(listed, histories, [_choice("SP500_DATA", 85, 95)])
    assert [n for n, r in enumerate(found.rows) if r.dividend] == [40, 90, 140]
    # The chosen source has bare closes, so the volume there was is kept.
    assert {r.volume for r in found.rows} == {9.0}


def test_flags_say_what_is_in_doubt() -> None:
    days = [_day(n) for n in range(300)]
    good: dict[Code, History] = {
        LISTED: _rows(range(300)),
        OTHER: _rows(range(300), 9.0),
    }
    assert unifier.check_match(unifier.unify(COMPANY, good), good, days) is None

    alone: dict[Code, History] = {LISTED: _rows(range(200))}
    flag = unifier.check_match(unifier.unify(COMPANY, alone), alone, days)
    assert flag is not None
    assert "No second source" in flag.summary
    assert flag.evidence[0].startswith("100 days in the index have no price")
    assert flag.evidence[1].startswith("200 days in the index have no volume")


def test_one_missed_split_is_flagged_unless_another_source_agrees_with_us() -> None:
    days = [_day(n) for n in range(300)]
    split = _rows(range(300), 9.0)
    split[150:] = [r._replace(close=r.close * 0.75) for r in split[150:]]
    split[150] = split[150]._replace(split=4 / 3)
    missed = [r._replace(split=1.0) for r in split]
    histories: dict[Code, History] = {LISTED: missed, OTHER: split}
    flag = unifier.check_match(unifier.unify(COMPANY, histories), histories, days)
    assert flag is not None and "very differently on 1 day" in flag.summary
    assert [str(c.end) for c in flag.comparisons] == [_day(150)]

    fixed = unifier.unify(COMPANY, histories, [_choice("EODHD", 145, 155)])
    assert unifier.check_match(fixed, histories, days) is None

    agreeing: dict[Code, History] = {**histories, ("WIKI", "OLD"): missed}
    found = unifier.unify(COMPANY, agreeing)
    assert unifier.check_match(found, agreeing, days) is None

    # A source that starts on that day saw no move, so it confirms nothing.
    starting: dict[Code, History] = {**histories, ("WIKI", "OLD"): missed[150:]}
    found = unifier.unify(COMPANY, starting)
    assert unifier.check_match(found, starting, days) is not None


def test_a_new_doubt_reopens_a_decision_even_if_prices_are_unchanged() -> None:
    one: dict[Code, History] = {LISTED: _rows(range(300)), OTHER: _rows(range(300))}
    flat = [r._replace(close=50.0) for r in _rows(range(300))]
    two: dict[Code, History] = {**one, ("WIKI", "OLD"): flat}
    before, after = unifier.unify(COMPANY, one), unifier.unify(COMPANY, two)
    assert before.rows == after.rows
    assert unifier.revision(before) != unifier.revision(after)


def _file() -> list[Day]:
    """The S&P 500 file's prices, one of them wrong."""
    rows = _rows(range(300))
    rows[10] = rows[10]._replace(close=rows[10].close * 2)
    return rows


@pytest.fixture
def place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[TestClient, PriceChecksRepository, Path]]:
    """One listed company with two sources, unified, behind the real screen."""
    archive, sp500 = tmp_path / "wiki.db", tmp_path / "sp500.db"
    WikiPriceRepository(db.make_connect(lambda: archive)).ensure_schema()
    with sqlite3.connect(archive) as conn:
        conn.executemany(
            "INSERT INTO wiki_prices VALUES ('OLD', ?, ?, ?, ?, ?, ?, ?, ?)",
            [tuple(r) for r in _rows(range(100), 9.0, 2.0)],
        )
        conn.execute("INSERT INTO wiki_tickers VALUES ('OLD', '', '', 100)")
    with sqlite3.connect(sp500) as conn:
        conn.execute(
            "CREATE TABLE prices (label, date, open, high, low, close, volume,"
            " dividend, split)"
        )
        conn.executemany(
            "INSERT INTO prices VALUES ('OLD-200312', ?, ?, ?, ?, ?, ?, ?, ?)",
            [tuple(r) for r in _file()],
        )

    class Sources(unifier.PriceSources):
        def __init__(self, wiki: Path = archive) -> None:
            super().__init__(wiki, (), sp500)

    monkeypatch.setattr(unifier, "PriceSources", Sources)
    monkeypatch.setattr(unifier, "WIKI_PRICES_DB", archive)
    monkeypatch.setattr(unifier, "load_companies", lambda: [COMPANY])
    monkeypatch.setattr(
        unifier, "_member_days", lambda *_: [_day(n) for n in range(300)]
    )
    monkeypatch.setattr(unifier, "_membership", lambda: _NoMembership())
    monkeypatch.setattr(
        routes,
        "day_sources",
        lambda ticker, day: unifier.day_sources(ticker, day, archive),
    )
    monkeypatch.setattr(routes, "used_prices", lambda *_: [])
    checks = tmp_path / "checks.db"
    repo = PriceChecksRepository(lambda: sqlite3.connect(checks))
    repo.ensure_schema()
    unifier.unify_all(repo, archive)
    app.dependency_overrides[routes.open_repository] = lambda: repo
    yield TestClient(app, client=("127.0.0.1", 50000)), repo, archive
    app.dependency_overrides.pop(routes.open_repository)


class _NoMembership:
    def intervals_for(self, *_: object) -> list[object]:
        return []


def _price(archive: Path, n: int) -> float:
    with sqlite3.connect(archive) as conn:
        [(close,)] = conn.execute(
            "SELECT close FROM wiki_prices WHERE ticker = 'OLD@20090101' AND date = ?",
            (_day(n),),
        ).fetchall()
    return close


def test_choosing_a_source_on_the_screen_rejoins_the_prices_and_can_be_undone(
    place: tuple[TestClient, PriceChecksRepository, Path],
) -> None:
    client, repo, archive = place
    [flag] = repo.findings()
    assert (flag.kind, flag.status) == ("matching", "open")
    ours = _price(archive, 10)
    form = {
        "security_id": flag.security_id,
        "finding_kind": "matching",
        "data_revision": flag.data_revision,
        "source": "WIKI",
        "start": _day(5),
        "end": _day(15),
        "note": "the file is wrong here",
    }
    page = client.post("/data-quality/prices/source", data=form)
    assert "was not changed" not in page.text
    assert _price(archive, 10) == pytest.approx(ours / 2)
    looked = client.get(
        "/partials/data-quality/prices/sources",
        params={"ticker": "old", "day": _day(10)},
    )
    assert "price from WIKI OLD" in looked.text
    looked = client.get(
        "/partials/data-quality/prices/sources",
        params={"ticker": "old", "day": "2002-01-01"},
    )
    assert "No price is held for 2002-01-01" in looked.text

    [saved] = repo.overrides()
    assert (saved.source, saved.reason) == ("WIKI", "the file is wrong here")
    client.post(
        "/data-quality/prices/override",
        data={"override_id": str(saved.id), "enabled": "false", "note": "it was right"},
    )
    assert _price(archive, 10) == ours
    assert [e.note for e in repo.audit()] == ["it was right", "the file is wrong here"]

    refused = client.post("/data-quality/prices/source", data=form | {"end": _day(150)})
    assert "WIKI OLD has no price" in refused.text
    assert len(repo.overrides()) == 1


def test_a_match_marked_fine_needs_a_reason_and_reopens_when_prices_change(
    place: tuple[TestClient, PriceChecksRepository, Path],
) -> None:
    client, repo, archive = place
    [flag] = repo.findings()
    form = {
        "security_id": flag.security_id,
        "finding_kind": "matching",
        "data_revision": flag.data_revision,
    }
    for verdict, note in (("ok", ""), ("exclude", "no")):
        client.post(
            "/data-quality/prices/decide",
            data=form | {"verdict": verdict, "note": note},
        )
        assert repo.findings()[0].status == "open"
    client.post(
        "/data-quality/prices/decide", data=form | {"verdict": "ok", "note": "checked"}
    )
    unifier.unify_all(repo, archive)
    assert repo.findings()[0].status == "ok"
    repo.finish_run([], 0, 0)  # A price check leaves these flags alone.
    assert len(repo.findings()) == 1

    subject = repo.findings()[0]
    unifier.choose(
        repo,
        subject,
        "WIKI",
        (date.fromisoformat(_day(5)), date.fromisoformat(_day(6))),
        "x",
    )
    assert repo.findings()[0].status == "open"


def test_a_choice_that_is_not_used_reopens_a_match_marked_fine(
    place: tuple[TestClient, PriceChecksRepository, Path],
) -> None:
    _, repo, _ = place
    dates = date.fromisoformat(_day(5)), date.fromisoformat(_day(9))
    # Day 10 is wrong in the file, so the source is matched but does not line up.
    unifier.choose(repo, repo.findings()[0], "WIKI", dates, "x")
    [saved] = repo.overrides()
    repo.switch(saved.id, False, "off")
    unifier.unify_again(repo, saved.security_id)
    repo.decide(repo.findings()[0], "ok", *dates, "checked")
    assert repo.findings()[0].status == "ok"
    repo.switch(saved.id, True, "on")
    unifier.unify_again(repo, saved.security_id)
    [flag] = repo.findings()
    assert flag.status == "open" and "is not used" in flag.summary


@pytest.mark.parametrize("fault", [ValueError("no prices"), OSError("gone")])
def test_a_saved_change_whose_prices_cannot_be_joined_says_it_was_saved(
    place: tuple[TestClient, PriceChecksRepository, Path],
    monkeypatch: pytest.MonkeyPatch,
    fault: Exception,
) -> None:
    client, repo, _ = place
    dates = date.fromisoformat(_day(5)), date.fromisoformat(_day(15))
    unifier.choose(repo, repo.findings()[0], "WIKI", dates, "the file is wrong")

    def fail(*_: object) -> None:
        raise fault

    monkeypatch.setattr(unifier, "_unify_listed", fail)
    [saved] = repo.overrides()
    page = client.post(
        "/data-quality/prices/override",
        data={"override_id": str(saved.id), "enabled": "false", "note": "off"},
    )
    assert "was saved, but its prices were not joined again" in page.text
    assert not repo.overrides()[0].enabled


def test_a_choice_that_stops_fitting_is_flagged_and_can_still_be_turned_off(
    place: tuple[TestClient, PriceChecksRepository, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, repo, archive = place
    dates = date.fromisoformat(_day(5)), date.fromisoformat(_day(15))
    unifier.choose(repo, repo.findings()[0], "WIKI", dates, "the file is wrong")
    with sqlite3.connect(archive) as conn:  # A new download lacks a day of it.
        conn.execute(
            "DELETE FROM wiki_prices WHERE ticker = 'OLD' AND date = ?", (_day(8),)
        )
    unifier.unify_all(repo, archive)
    assert "chosen source is not used" in repo.findings()[0].summary

    monkeypatch.setattr(unifier, "load_companies", lambda: [])
    unifier.unify_all(repo, archive)
    [saved] = repo.overrides()
    assert saved.enabled and saved.outdated
    page = client.post(
        "/data-quality/prices/override",
        data={"override_id": str(saved.id), "enabled": "false", "note": "gone"},
    )
    assert "was not changed" not in page.text
    assert not repo.overrides()[0].enabled
