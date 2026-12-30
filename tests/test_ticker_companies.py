"""Companies that shared a ticker become securities of their own (gh-151)."""

import gzip
import json
from datetime import date
from pathlib import Path

import pytest

from app.services.backtest.point_in_time_roster import point_in_time_rows
from app.services.index_membership.ticker_companies import (
    COMPANIES_PATH,
    TickerCompany,
    _split_ratios,
    eodhd_rows,
    load_companies,
    load_renames,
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


def test_company_that_trades_on_is_held_until_its_own_prices_stop() -> None:
    spells = [interval("DELL", "1996-09-06", "2010-01-04")]
    spans = {"DELL@20131028": ("1988-06-22", "2013-10-28")}

    def exit_for(events: dict) -> dict:
        rows, _ = point_in_time_rows(spells, events, spans, [], companies=[OLD_DELL])
        return rows[0]["terminal_exit"]

    left = exit_for({})
    assert (left["exit_date"], left["event_type"]) == ("2013-10-29", "delisting")
    key = "DELL@1996-09-06"
    failed = event("DELL", "1996-09-06", "2010-01-04", "bankruptcy", None)
    assert exit_for({key: failed})["exit_date"] == "2013-10-29"
    assert exit_for({key: failed})["event_type"] == "bankruptcy"
    bought = event("DELL", "1996-09-06", "2010-01-04", "acquisition", 13.65)
    assert exit_for({key: bought})["exit_date"] == "2010-01-04"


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
    rows = eodhd_rows(OLD_DELL, [tmp_path])
    assert {row[0] for row in rows} == {"DELL@20131028"}
    assert [(r[1], *r[5:]) for r in rows] == [
        ("2013-10-24", 11.0, 100.0, 0.0, 1.0),
        ("2013-10-25", 11.0, 200.0, 0.0, 2.0),
        ("2013-10-28", 11.0, 200.0, 0.5, 1.0),
    ]


def test_renamed_company_is_one_stock_with_all_its_index_dates() -> None:
    spells = [
        interval("FB", "2013-12-23", "2022-06-09"),
        interval("META", "2022-06-09", None),
        interval("IAC", "2006-12-01", "2008-08-21"),
        interval("MTCH", "2021-09-20", None),
        interval("CPRI", "2016-01-04", "2020-05-12"),
        interval("KORS", "2013-11-13", "2018-09-19"),
    ]
    exits = {
        "FB@2013-12-23": event("FB", "2013-12-23", "2022-06-09", "acquisition", 1.0)
    }

    rows, _ = point_in_time_rows(
        spells, exits, {}, [], renames={"FB": "META", "IAC": "MTCH", "KORS": "CPRI"}
    )

    assert [(r["symbol"], r["membership_intervals"]) for r in rows] == [
        ("CPRI", [["2013-11-13", "2020-05-12"]]),
        ("META", [["2013-12-23", None]]),
        ("MTCH", [["2006-12-01", "2008-08-21"], ["2021-09-20", None]]),
    ]
    assert all(r["terminal_exit"] is None for r in rows)


def test_split_already_in_the_prices_is_not_applied_again() -> None:
    def day(when: str, close: float, adjusted: float) -> dict[str, object]:
        return {"date": when, "close": close, "adjusted_close": adjusted}

    real = [day("2001-05-10", 40.0, 20.0), day("2001-05-14", 20.0, 20.0)]
    already = [day("2001-05-10", 20.0, 20.0), day("2001-05-14", 20.2, 20.2)]
    split = [{"date": "2001-05-14", "split": "2.000000/1.000000"}]
    assert _split_ratios("ANY", real, split) == {"2001-05-14": 2.0}
    assert _split_ratios("ANY", already, split) == {}

    # The split day itself has no price, so the next day carries it.
    weekend = [{"date": "2001-05-12", "split": "2.000000/1.000000"}]
    assert _split_ratios("ANY", real, weekend) == {"2001-05-14": 2.0}
    assert _split_ratios("RTN", already, split) == {"2001-05-14": 1.0}


def test_rename_list_loads_and_refuses_a_chain(tmp_path: Path) -> None:
    assert load_renames()["FB"] == "META"
    chain = tmp_path / "renames.csv"
    chain.write_text("old_ticker,new_ticker\nHCP,PEAK\nPEAK,DOC\n")
    with pytest.raises(ValueError, match="more than once"):
        load_renames(chain)


def test_company_list_loads_and_refuses_overlaps(tmp_path: Path) -> None:
    names = [c.archive_ticker for c in load_companies()]
    assert len(names) == len(set(names)) > 0

    header, first, *_ = COMPANIES_PATH.read_text().splitlines()
    clash = tmp_path / "companies.csv"
    clash.write_text("\n".join((header, first, first)))
    with pytest.raises(ValueError, match="overlaps"):
        load_companies(clash)


def test_temple_inland_does_not_use_another_securitys_prices() -> None:
    """EODHD's TIN_old is another security from 22 March 2007."""
    found = [c for c in load_companies() if c.ticker == "TIN"]
    assert [(c.price_source, c.price_ticker) for c in found] == [
        ("SP500_DATA", "TIN-201202")
    ]
