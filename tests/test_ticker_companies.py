"""Companies that shared a ticker become securities of their own (gh-151)."""

import gzip
import json
from datetime import date
from pathlib import Path

import pytest

from app.repositories import db
from app.repositories.wiki_price_repo import WikiPriceRepository
from app.services.backtest.point_in_time_roster import point_in_time_rows
from app.services.index_membership.ticker_companies import (
    COMPANIES_PATH,
    TickerCompany,
    copy_histories,
    load_companies,
    split_interval,
)
from tests.backtest.point_in_time_sources import event, interval

OLD_DELL = TickerCompany(
    ticker="DELL",
    company="Old Dell",
    start_date=date(1988, 6, 22),
    end_date=date(2013, 10, 28),
    price_source="EODHD",
    price_ticker="DELL_old",
)


def test_split_interval_keeps_every_day_exactly_once() -> None:
    own, rest = split_interval(interval("DELL", "1996-09-06", None), OLD_DELL)
    assert own is not None
    assert (own.start_date, own.end_date) == ("1996-09-06", "2013-10-29")
    assert [(r.start_date, r.end_date) for r in rest] == [("2013-10-29", None)]

    later = interval("DELL", "2024-09-23", None)
    assert split_interval(later, OLD_DELL) == (None, [later])


def test_listed_company_gets_its_own_row_and_its_own_exit() -> None:
    spells = [
        interval("DELL", "1996-09-06", "2013-10-29"),
        interval("DELL", "2024-09-23", None),
    ]
    exits = {
        "DELL@1996-09-06": event(
            "DELL", "1996-09-06", "2013-10-29", "acquisition", 13.65
        )
    }
    spans = {"DELL@20131028": ("1988-06-22", "2013-10-28")}

    rows, _ = point_in_time_rows(spells, exits, spans, [], companies=[OLD_DELL])

    old, new = sorted(rows, key=lambda r: r["provider_symbol"], reverse=True)
    assert (old["provider"], old["provider_symbol"]) == ("wiki", "DELL@20131028")
    assert old["membership_intervals"] == [["1996-09-06", "2013-10-29"]]
    assert old["terminal_exit"]["terminal_price"] == 13.65
    assert (new["provider"], new["provider_symbol"]) == ("yfinance", "DELL")
    assert new["membership_intervals"] == [["2024-09-23", None]]
    assert new["terminal_exit"] is None

    with pytest.raises(ValueError, match="no archived prices"):
        point_in_time_rows(spells, exits, {}, [], companies=[OLD_DELL])


def test_copied_history_is_as_traded_and_stops_with_the_company(tmp_path: Path) -> None:
    def save(kind: str, rows: list[dict[str, object]]) -> None:
        body = gzip.compress(json.dumps(rows).encode())
        (tmp_path / f"DELL_old.{kind}.json.gz").write_bytes(body)

    price: dict[str, object] = {
        "open": 10.0,
        "high": 12.0,
        "low": 9.0,
        "close": 11.0,
        "volume": 200,
    }
    days = ("2013-10-24", "2013-10-25", "2013-10-28", "2013-10-29")
    save("eod", [price | {"date": day} for day in days])
    save("splits", [{"date": "2013-10-25", "split": "2.000000/1.000000"}])
    save("div", [{"date": "2013-10-28", "unadjustedValue": 0.5}])
    archive = tmp_path / "wiki.db"
    connect = db.make_connect(lambda: archive)
    WikiPriceRepository(connect).ensure_schema()

    for _ in range(2):  # a second copy replaces the first
        assert copy_histories(archive, [OLD_DELL], [tmp_path]) == {"DELL@20131028": 3}
    with db.session(connect) as conn:
        rows = conn.execute(
            "SELECT date, close, volume, ex_dividend, split_ratio FROM wiki_prices"
        ).fetchall()
    assert [tuple(r) for r in rows] == [
        ("2013-10-24", 11.0, 100.0, 0.0, 1.0),
        ("2013-10-25", 11.0, 200.0, 0.0, 2.0),
        ("2013-10-28", 11.0, 200.0, 0.5, 1.0),
    ]


def test_company_list_loads_and_refuses_overlaps(tmp_path: Path) -> None:
    names = [c.archive_ticker for c in load_companies()]
    assert len(names) == len(set(names)) > 0

    header, first, *_ = COMPANIES_PATH.read_text().splitlines()
    clash = tmp_path / "companies.csv"
    clash.write_text("\n".join((header, first, first)))
    with pytest.raises(ValueError, match="overlaps"):
        load_companies(clash)
