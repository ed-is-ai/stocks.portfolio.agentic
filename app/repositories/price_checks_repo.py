"""Repository for ``price_checks.db``: past-price findings and price overrides.

The price evidence itself is immutable and is never written here. A finding is
a suspicion. An override is what the user decided to change; backtests read it
directly, so it keeps working when its finding goes away. Overrides are turned
off, never deleted, and every change is added to an audit that cannot be edited.
"""

import json
import sqlite3
from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
from itertools import groupby
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.repositories.db import Connect, session

Kind = Literal[
    "identity",
    "disagree",
    "jump",
    "dividends",
    "volume",
    "gap",
    "duplicate",
    "reused",
    "matching",
]
Verdict = Literal["ok", "exclude"]
Status = Literal["open", "ok", "exclude"]
Source = Literal["App", "EODHD", "WIKI", "SP500_DATA"]
FixKind = Literal["split", "payout"]
OverrideKind = Literal["leave_out", "use_source", "dividends", "split", "payout"]
#: Kinds about a range of dates; a split or payout happens on one day.
RANGES: tuple[OverrideKind, ...] = ("leave_out", "use_source", "dividends")

#: A run that has not reported progress for this long has died.
STALE_AFTER = timedelta(minutes=5)

#: Schema version: 1 keeps overrides apart from decisions, with an audit; 2 lets
#: an override choose the source to use; 3 lets one correct dividends; 4 adds the
#: S&P 500 file as a source.
_VERSION = 4

_OVERRIDES = """CREATE TABLE IF NOT EXISTS {name} (
    id            INTEGER PRIMARY KEY,
    security_id   TEXT NOT NULL,
    ticker        TEXT NOT NULL,
    data_revision TEXT NOT NULL,
    kind          TEXT NOT NULL
        CHECK(kind IN ('leave_out', 'use_source', 'dividends', 'split', 'payout')),
    source        TEXT NOT NULL
        CHECK(source IN ('App', 'EODHD', 'WIKI', 'SP500_DATA')),
    start_date    TEXT NOT NULL,
    end_date      TEXT NOT NULL CHECK(end_date >= start_date),
    reason        TEXT NOT NULL,
    amount        REAL CHECK(
        (kind IN ('leave_out', 'use_source')) = (amount IS NULL)
        AND (amount > 0 OR (kind = 'dividends' AND amount = 0))
    ),
    enabled       INTEGER NOT NULL CHECK(enabled IN (0, 1)),
    outdated      INTEGER NOT NULL DEFAULT 0 CHECK(outdated IN (0, 1))
)"""
_KEPT = """CREATE TRIGGER IF NOT EXISTS price_overrides_are_kept BEFORE DELETE
ON price_overrides BEGIN
    SELECT RAISE(ABORT, 'turn an override off instead of deleting it');
END"""

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS price_check_run (
    singleton_id INTEGER PRIMARY KEY CHECK(singleton_id = 1),
    started_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    finished_at  TEXT,
    done         INTEGER NOT NULL DEFAULT 0,
    total        INTEGER NOT NULL DEFAULT 0,
    error        TEXT,
    checked_at   TEXT,
    checked      INTEGER NOT NULL DEFAULT 0,
    compared     INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS price_findings (
    security_id   TEXT NOT NULL,
    kind          TEXT NOT NULL,
    ticker        TEXT NOT NULL,
    data_revision TEXT NOT NULL,
    start_date    TEXT NOT NULL,
    end_date      TEXT NOT NULL,
    summary       TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    comparisons_json TEXT NOT NULL,
    factor        REAL,
    PRIMARY KEY (security_id, kind)
);
CREATE TABLE IF NOT EXISTS price_decisions (
    security_id   TEXT NOT NULL,
    kind          TEXT NOT NULL,
    data_revision TEXT NOT NULL,
    verdict       TEXT NOT NULL CHECK(verdict IN ('ok', 'exclude')),
    start_date    TEXT NOT NULL,
    end_date      TEXT NOT NULL,
    note          TEXT NOT NULL,
    decided_at    TEXT NOT NULL,
    override_id   INTEGER REFERENCES price_overrides(id),
    PRIMARY KEY (security_id, kind, data_revision)
);
{_OVERRIDES.format(name="price_overrides")};
CREATE TABLE IF NOT EXISTS price_audit (
    id          INTEGER PRIMARY KEY,
    override_id INTEGER REFERENCES price_overrides(id),
    at          TEXT NOT NULL,
    ticker      TEXT NOT NULL,
    action      TEXT NOT NULL,
    note        TEXT NOT NULL,
    state_json  TEXT NOT NULL
);
{_KEPT};
CREATE TRIGGER IF NOT EXISTS price_audit_no_delete BEFORE DELETE ON price_audit BEGIN
    SELECT RAISE(ABORT, 'the audit cannot be changed');
END;
CREATE TRIGGER IF NOT EXISTS price_audit_no_update BEFORE UPDATE ON price_audit BEGIN
    SELECT RAISE(ABORT, 'the audit cannot be changed');
END;
"""


#: Apart from ``_SCHEMA``, so that adding it needs no new version.
_TICKER_IDS = """CREATE TABLE IF NOT EXISTS ticker_ids (
    ticker     TEXT NOT NULL,
    saved_on   TEXT NOT NULL,
    figi       TEXT NOT NULL,
    matched_on TEXT NOT NULL,
    PRIMARY KEY (ticker, saved_on, figi)
)"""

#: What the user decided, unlike the findings, which a check can work out again.
_KEPT_TABLES = ("price_overrides", "price_decisions", "price_audit")


class SourcePrices(BaseModel):
    """One source's as-traded closes on two days and the return between them."""

    model_config = ConfigDict(frozen=True)

    before: float | None
    after: float | None
    change: float | None


class PriceComparison(BaseModel):
    """What every source shows between two days."""

    model_config = ConfigDict(frozen=True)

    start: date
    end: date
    #: Where the app's own prices came from.
    provider: str
    sources: dict[Source, SourcePrices]


class PriceFix(BaseModel):
    """A split or payout one source gets wrong, entered by the user."""

    model_config = ConfigDict(frozen=True)

    security_id: str
    data_revision: str
    ticker: str
    source: Source
    day: date
    kind: FixKind
    #: New shares per old share, or dollars per share.
    amount: float = Field(gt=0, le=1000, allow_inf_nan=False)


class PriceOverride(BaseModel):
    """One change the user made on top of the stored prices."""

    model_config = ConfigDict(frozen=True)

    id: int
    security_id: str
    ticker: str
    #: The price revision it was made for.
    data_revision: str
    kind: OverrideKind
    source: Source
    #: Both days are included; a split or payout has one day.
    start_date: date
    end_date: date
    #: A split's or payout's size, or what to multiply dividends by.
    amount: float | None
    #: Why it was made. Blank only on some moved from the first version.
    reason: str
    enabled: bool
    #: The last price check found that the stock's prices were replaced since.
    outdated: bool

    @property
    def fix(self) -> PriceFix | None:
        """The split or payout, or ``None`` for one about a range of dates."""
        if self.kind not in ("split", "payout") or self.amount is None:
            return None
        return PriceFix(
            security_id=self.security_id,
            data_revision=self.data_revision,
            ticker=self.ticker,
            source=self.source,
            day=self.start_date,
            kind=self.kind,
            amount=self.amount,
        )


class AuditEntry(BaseModel):
    """One line of the permanent record of what was changed, and why."""

    model_config = ConfigDict(frozen=True)

    override_id: int | None
    at: datetime
    ticker: str
    action: str
    note: str
    #: The override (or the finding, for "Fine") as it was after the change.
    state: dict[str, Any]


class SavedId(BaseModel):
    """The permanent ID a ticker had when it was first looked up.

    It is blank when nobody had the ticker, so that any later owner is flagged. The
    day it was saved tells whose it is: only a current index member's is saved.
    """

    model_config = ConfigDict(frozen=True)

    figi: str
    saved_on: date
    #: The last day the ticker still had this ID.
    matched_on: date
    #: Other IDs it had after that, with the last day of each.
    later: dict[str, date] = {}


class PriceFinding(BaseModel):
    """One suspected fault in one stock's stored past prices."""

    model_config = ConfigDict(frozen=True)

    security_id: str
    kind: Kind
    ticker: str
    data_revision: str
    start_date: date
    end_date: date
    summary: str
    evidence: tuple[str, ...] = ()
    comparisons: tuple[PriceComparison, ...] = ()
    #: What to multiply the app's dividends by to match the other sources.
    factor: float | None = None

    @property
    def prices(self) -> str:
        """The price revision; a finding on a new owner names that owner first."""
        return self.data_revision.rpartition("@")[2]


class ReviewedFinding(PriceFinding):
    """A finding with the user's decision on it, if any."""

    status: Status = "open"
    override_id: int | None = None
    exclude_from: date | None = None
    exclude_to: date | None = None
    note: str = ""


class PriceCheckRun(BaseModel):
    """The latest run's progress and the last completed run's totals."""

    model_config = ConfigDict(frozen=True)

    started_at: datetime
    updated_at: datetime
    finished_at: datetime | None
    done: int
    total: int
    error: str | None
    checked_at: datetime | None
    checked: int
    compared: int

    @property
    def partial(self) -> bool:
        """Whether it finished, and ``error`` only says what it could not check."""
        return self.error is not None and self.finished_at == self.checked_at

    @property
    def running(self) -> bool:
        """Whether the run is still reporting progress."""
        return self.finished_at is None and not self.stalled

    @property
    def stalled(self) -> bool:
        """Whether the run died without finishing."""
        silent = datetime.now(timezone.utc) - self.updated_at
        return self.finished_at is None and silent > STALE_AFTER


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _insert(conn: sqlite3.Connection, findings: list[PriceFinding]) -> None:
    conn.executemany(
        "INSERT INTO price_findings VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                f.security_id,
                f.kind,
                f.ticker,
                f.data_revision,
                f.start_date.isoformat(),
                f.end_date.isoformat(),
                f.summary,
                json.dumps(f.evidence),
                json.dumps([c.model_dump(mode="json") for c in f.comparisons]),
                f.factor,
            )
            for f in findings
        ],
    )


def _given(reason: str) -> str:
    """Return the reason, or raise ``ValueError`` when there is none."""
    if not reason.strip():
        raise ValueError("say why, so the history makes sense later")
    return reason.strip()


def _audit(
    conn: sqlite3.Connection,
    override_id: int | None,
    ticker: str,
    action: str,
    note: str,
    state: Mapping[str, object],
    at: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO price_audit (override_id, at, ticker, action, note, state_json)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (override_id, at or _now(), ticker, action, note, json.dumps(state)),
    )


def _override(conn: sqlite3.Connection, override_id: int) -> PriceOverride | None:
    names = tuple(PriceOverride.model_fields)
    row = conn.execute(
        f"SELECT {', '.join(names)} FROM price_overrides WHERE id = ?", (override_id,)
    ).fetchone()
    return None if row is None else PriceOverride.model_validate(dict(zip(names, row)))


def _change(
    conn: sqlite3.Connection, override_id: int, note: str, action: str, **values: object
) -> None:
    """Update one override and audit it; a change to nothing leaves no trace."""
    before = _override(conn, override_id)
    if before is None:
        raise ValueError("that override does not exist")
    conn.execute(
        f"UPDATE price_overrides SET {', '.join(f'{name} = ?' for name in values)}"
        " WHERE id = ?",
        (*values.values(), override_id),
    )
    after = _override(conn, override_id)
    assert after is not None
    if after != before:
        state = after.model_dump(mode="json")
        _audit(conn, override_id, after.ticker, action, note, state)


def _check_clash(conn: sqlite3.Connection, override_id: int) -> None:
    """Refuse an override that disagrees with another that is on.

    One day has one source and one dividend correction, and a change to the app's
    own prices says nothing on days that use another source's.
    """
    for one, two in (("mine", "other"), ("other", "mine")):
        found = conn.execute(
            "SELECT other.kind, other.source, other.start_date, other.end_date"
            " FROM price_overrides AS mine JOIN price_overrides AS other"
            " ON other.security_id = mine.security_id AND other.id <> mine.id"
            " WHERE mine.id = ? AND mine.enabled AND other.enabled"
            f" AND (({one}.kind = 'use_source' AND ({two}.kind = 'use_source'"
            f" OR ({two}.kind <> 'leave_out' AND {two}.source = 'App')))"
            " OR (mine.kind = 'dividends' AND other.kind = 'dividends'))"
            " AND mine.start_date <= other.end_date"
            " AND other.start_date <= mine.end_date",
            (override_id,),
        ).fetchone()
        if found is not None:
            kind, source, start, end = found
            what = {"use_source": source, "dividends": "a dividend correction"}
            what = f"{what.get(kind, f'an added {kind}')} is"
            when = start if start == end else f"{start} to {end}"
            raise ValueError(f"{what} already used on {when}; turn that off first")


def _save(
    conn: sqlite3.Connection,
    values: dict[str, object],
    reason: str,
    action: str = "Added",
    at: str | None = None,
) -> int:
    """Add an override, or turn on and update the one already there."""
    values = values | {"reason": reason}
    same = ["security_id", "kind", "source", "start_date"]
    # Another range is another override; another amount changes the same one.
    same += ["end_date"] if values["kind"] in RANGES else ["data_revision"]
    found = conn.execute(
        "SELECT id, enabled FROM price_overrides WHERE "
        + " AND ".join(f"{name} = ?" for name in same),
        [values[name] for name in same],
    ).fetchone()
    if found is not None:
        change = "Changed" if found[1] else "Turned on"
        _change(conn, found[0], reason, change, **values, enabled=1, outdated=0)
        _check_clash(conn, found[0])
        return found[0]
    cursor = conn.execute(
        f"INSERT INTO price_overrides ({', '.join(values)}, enabled)"
        f" VALUES ({', '.join('?' * len(values))}, 1)",
        tuple(values.values()),
    )
    assert cursor.lastrowid is not None
    after = _override(conn, cursor.lastrowid)
    assert after is not None
    state = after.model_dump(mode="json")
    _audit(conn, after.id, after.ticker, action, reason, state, at)
    _check_clash(conn, after.id)
    return after.id


def _leave_out(finding: PriceFinding, start: str, end: str) -> dict[str, object]:
    return {
        "security_id": finding.security_id,
        "ticker": finding.ticker,
        "data_revision": finding.prices,
        "kind": "leave_out",
        "source": "App",
        "start_date": start,
        "end_date": end,
        "amount": None,
    }


def _fix_values(fix: PriceFix) -> dict[str, object]:
    values = fix.model_dump(mode="json")
    day = values.pop("day")
    return values | {"start_date": day, "end_date": day}


def _rebuild_overrides(conn: sqlite3.Connection) -> None:
    """Give the overrides table today's rules; SQLite cannot change them in place."""
    conn.execute(_OVERRIDES.format(name="price_overrides_new"))
    names = ", ".join(PriceOverride.model_fields)
    conn.execute(
        f"INSERT INTO price_overrides_new ({names}) SELECT {names} FROM price_overrides"
    )
    conn.execute("DROP TABLE price_overrides")
    conn.execute("ALTER TABLE price_overrides_new RENAME TO price_overrides")
    conn.execute(_KEPT)


def _move_old_choices(conn: sqlite3.Connection) -> None:
    """Turn the left-out decisions and fixes of the first version into overrides."""
    moved = "Moved from the first version"
    columns = [row[1] for row in conn.execute("PRAGMA table_info(price_decisions)")]
    if "override_id" not in columns:
        conn.execute("ALTER TABLE price_decisions ADD COLUMN override_id INTEGER")
    tickers = dict(conn.execute("SELECT security_id, ticker FROM price_findings"))
    rows = conn.execute(
        "SELECT rowid, security_id, data_revision, start_date, end_date, note,"
        " decided_at FROM price_decisions"
        " WHERE verdict = 'exclude' AND override_id IS NULL ORDER BY decided_at"
    ).fetchall()
    for rowid, security_id, revision, start, end, note, at in rows:
        values: dict[str, object] = {
            "security_id": security_id,
            "ticker": tickers.get(security_id, security_id),
            "data_revision": revision,
            "kind": "leave_out",
            "source": "App",
            "start_date": start,
            "end_date": end,
            "amount": None,
        }
        conn.execute(
            "UPDATE price_decisions SET override_id = ? WHERE rowid = ?",
            (_save(conn, values, note, moved, at), rowid),
        )
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name = 'price_fixes'"
    ).fetchone():
        names = tuple(PriceFix.model_fields)
        for row in conn.execute(f"SELECT {', '.join(names)} FROM price_fixes"):
            fix = PriceFix.model_validate(dict(zip(names, row)))
            _save(conn, _fix_values(fix), "", moved)
        conn.execute("DROP TABLE price_fixes")


class PriceChecksRepository:
    """Typed access to the past-price findings and decisions."""

    def __init__(self, connect: Connect) -> None:
        self._connect = connect

    def ensure_schema(self) -> None:
        """Create the tables, and bring an earlier version's up to date, once."""
        with session(self._connect) as conn:
            conn.execute(_TICKER_IDS)
            if conn.execute("PRAGMA user_version").fetchone()[0] >= _VERSION:
                return
            conn.executescript(_SCHEMA)
            conn.execute("BEGIN IMMEDIATE")
            # Another process may have moved them while this one waited.
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version < _VERSION:
                if version < 1:
                    _move_old_choices(conn)
                else:
                    _rebuild_overrides(conn)
                found = conn.execute("PRAGMA table_info(price_findings)")
                if "factor" not in [row[1] for row in found]:
                    conn.execute("ALTER TABLE price_findings ADD COLUMN factor REAL")
                conn.execute(f"PRAGMA user_version = {_VERSION}")

    def run(self) -> PriceCheckRun | None:
        """Return the latest run, if the checks ever ran."""
        with session(self._connect) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM price_check_run").fetchone()
        return None if row is None else PriceCheckRun.model_validate(dict(row))

    def claim_run(self) -> bool:
        """Start a run; ``False`` when one is already going."""
        now = datetime.now(timezone.utc)
        with session(self._connect) as conn:
            return (
                conn.execute(
                    "INSERT INTO price_check_run (singleton_id, started_at, updated_at)"
                    " VALUES (1, ?, ?) ON CONFLICT(singleton_id) DO UPDATE SET"
                    " started_at = excluded.started_at,"
                    " updated_at = excluded.updated_at,"
                    " finished_at = NULL, error = NULL, done = 0, total = 0"
                    " WHERE finished_at IS NOT NULL OR updated_at < ?",
                    (now.isoformat(), now.isoformat(), (now - STALE_AFTER).isoformat()),
                ).rowcount
                == 1
            )

    def progress(self, done: int, total: int) -> None:
        """Record how many stocks the run has read."""
        with session(self._connect) as conn:
            conn.execute(
                "UPDATE price_check_run SET done = ?, total = ?, updated_at = ?",
                (done, total, _now()),
            )

    def fail_run(self, error: str) -> None:
        """End the run with an error; the previous findings stay."""
        with session(self._connect) as conn:
            conn.execute(
                "UPDATE price_check_run SET finished_at = ?, error = ?", (_now(), error)
            )

    def finish_run(
        self,
        findings: list[PriceFinding],
        checked: int,
        compared: int,
        revisions: Mapping[str, str] | None = None,
        error: str | None = None,
    ) -> None:
        """Replace every finding and end the run, in one transaction.

        ``error`` says what could not be checked, if the rest is worth keeping.

        ``revisions`` maps each checked stock to its current price revision, to
        mark the overrides that were made for prices since replaced.
        """
        now = _now()
        with session(self._connect) as conn:
            conn.execute("DELETE FROM price_findings WHERE kind <> 'matching'")
            _insert(conn, findings)
            conn.executemany(
                "UPDATE price_overrides SET outdated = data_revision <> ?"
                " WHERE security_id = ?",
                [(revision, key) for key, revision in (revisions or {}).items()],
            )
            conn.execute(
                "UPDATE price_check_run SET finished_at = ?, updated_at = ?,"
                " checked_at = ?, checked = ?, compared = ?, error = ?",
                (now, now, now, checked, compared, error),
            )

    def mark_unlisted(self, listed: list[str]) -> None:
        """Mark choices about companies that are not in the list any more."""
        with session(self._connect) as conn:
            conn.execute(
                "UPDATE price_overrides SET outdated = security_id NOT IN"
                " (SELECT value FROM json_each(?)) WHERE security_id LIKE 'company:%'",
                (json.dumps(listed),),
            )

    def replace_matching(
        self, findings: list[PriceFinding], security_id: str | None = None
    ) -> None:
        """Replace the flags about matching sources, for one company or for all."""
        with session(self._connect) as conn:
            conn.execute(
                "DELETE FROM price_findings WHERE kind = 'matching'"
                " AND security_id = COALESCE(?, security_id)",
                (security_id,),
            )
            _insert(conn, findings)

    def replace_stock(self, security_id: str, findings: list[PriceFinding]) -> None:
        """Replace one stock's findings after it was checked again."""
        with session(self._connect) as conn:
            conn.execute(
                "DELETE FROM price_findings WHERE security_id = ?", (security_id,)
            )
            _insert(conn, findings)

    def ticker_ids(self) -> dict[str, list[SavedId]]:
        """Return the IDs saved for each ticker, oldest first."""
        with session(self._connect) as conn:
            rows = conn.execute(
                "SELECT ticker, saved_on, figi, matched_on FROM ticker_ids"
                " ORDER BY saved_on, rowid"
            ).fetchall()
        found: dict[str, list[SavedId]] = {}
        for (ticker, saved), group in groupby(rows, key=lambda row: row[:2]):
            (_, _, figi, matched), *later = group
            item = SavedId(
                figi=figi,
                saved_on=saved,
                matched_on=matched,
                later={other: day for _, _, other, day in later},
            )
            found.setdefault(ticker, []).append(item)
        return found

    def save_ticker_ids(self, seen: list[tuple[str, date, str]], day: date) -> None:
        """Record the ID each ticker has, under the day its first one was saved."""
        with session(self._connect) as conn:
            conn.executemany(
                "INSERT INTO ticker_ids VALUES (?, ?, ?, ?)"
                " ON CONFLICT DO UPDATE SET matched_on = excluded.matched_on",
                [(t, f"{saved}", figi, f"{day}") for t, saved, figi in seen],
            )

    def accepted_owners(self) -> dict[str, set[str]]:
        """Return the new IDs the user marked fine, by stock."""
        with session(self._connect) as conn:
            rows = conn.execute(
                "SELECT security_id, data_revision FROM price_decisions"
                " WHERE kind = 'reused' AND verdict = 'ok'"
            ).fetchall()
        found: dict[str, set[str]] = {}
        for security_id, revision in rows:
            owners = revision.partition("@")[0].split(",")
            found.setdefault(security_id, set()).update(owners)
        return found

    def export(self) -> dict[str, list[dict[str, Any]]]:
        """Return every override, decision and audit line, to keep elsewhere."""
        found = {}
        with session(self._connect) as conn:
            conn.row_factory = sqlite3.Row
            for table in _KEPT_TABLES:
                rows = conn.execute(f"SELECT * FROM {table} ORDER BY rowid")
                found[table] = [dict(row) for row in rows]
        return found

    def restore(self, saved: Mapping[str, list[dict[str, Any]]]) -> None:
        """Load what ``export`` returned into a database without any overrides.

        Raises ``ValueError`` when there is something to overwrite or the rows are
        not an export; nothing is loaded then.
        """
        if set(saved) != set(_KEPT_TABLES):
            raise ValueError("that is not an export of the overrides")
        with session(self._connect) as conn:
            for table in _KEPT_TABLES:
                if conn.execute(f"SELECT 1 FROM {table}").fetchone():
                    raise ValueError("this database already has overrides or decisions")
                info = conn.execute(f"PRAGMA table_info({table})")
                columns = [str(row[1]) for row in info]
                if any(set(row) != set(columns) for row in saved[table]):
                    raise ValueError(f"{table} has other columns in this version")
                conn.executemany(
                    f"INSERT INTO {table} ({', '.join(columns)})"
                    f" VALUES ({', '.join('?' * len(columns))})",
                    [[row[name] for name in columns] for row in saved[table]],
                )

    def overrides(self) -> list[PriceOverride]:
        """Return every override, on or off."""
        names = tuple(PriceOverride.model_fields)
        with session(self._connect) as conn:
            rows = conn.execute(
                f"SELECT {', '.join(names)} FROM price_overrides"
                " ORDER BY ticker, start_date, id"
            ).fetchall()
        return [PriceOverride.model_validate(dict(zip(names, row))) for row in rows]

    def audit(self) -> list[AuditEntry]:
        """Return the whole audit, newest first."""
        with session(self._connect) as conn:
            rows = conn.execute(
                "SELECT override_id, at, ticker, action, note, state_json"
                " FROM price_audit ORDER BY id DESC"
            ).fetchall()
        names = tuple(AuditEntry.model_fields)
        return [
            AuditEntry.model_validate(dict(zip(names, (*row[:5], json.loads(row[5])))))
            for row in rows
        ]

    def fixes(self) -> list[PriceFix]:
        """Return the splits and payouts that are turned on."""
        return [o.fix for o in self.overrides() if o.enabled and o.fix is not None]

    def add_fix(self, fix: PriceFix, reason: str) -> None:
        """Save, change or turn back on a split or payout."""
        with session(self._connect) as conn:
            _save(conn, _fix_values(fix), _given(reason))

    def add_range(
        self,
        finding: PriceFinding,
        kind: OverrideKind,
        dates: tuple[date, date],
        reason: str,
        source: Source = "App",
        amount: float | None = None,
    ) -> None:
        """Save, change or turn back on an override of one stock's dates.

        ``finding`` names the stock and the prices it is for.
        """
        if kind not in RANGES or (kind == "use_source") == (source == "App"):
            raise ValueError("choose another source")
        if dates[0] > dates[1]:
            raise ValueError("the first day is after the last")
        values = _leave_out(finding, dates[0].isoformat(), dates[1].isoformat())
        values |= {"kind": kind, "source": source, "amount": amount}
        with session(self._connect) as conn:
            _save(conn, values, _given(reason))

    def switch(self, override_id: int, enabled: bool, note: str) -> None:
        """Turn one override on or off, saying why; its own reason stays."""
        action = "Turned on" if enabled else "Turned off"
        with session(self._connect) as conn:
            _change(conn, override_id, _given(note), action, enabled=int(enabled))
            _check_clash(conn, override_id)

    def edit(
        self,
        override_id: int,
        reason: str,
        dates: tuple[date, date] | None = None,
        data_revision: str | None = None,
    ) -> None:
        """Change an override's reason and, unless it has one day, its range.

        ``data_revision`` confirms it for the stock's current prices.
        """
        reason = _given(reason)
        values: dict[str, object] = {"reason": reason}
        if data_revision is not None:
            values |= {"data_revision": data_revision, "outdated": 0}
        with session(self._connect) as conn:
            item = _override(conn, override_id)
            if item is None:
                raise ValueError("that override does not exist")
            if dates is not None:
                if item.fix is not None:
                    raise ValueError("a split or payout happens on one day")
                if dates[0] > dates[1]:
                    raise ValueError("the first day is after the last")
                start, end = (day.isoformat() for day in dates)
                if conn.execute(
                    "SELECT 1 FROM price_overrides WHERE security_id = ? AND id <> ?"
                    " AND kind = ? AND source = ? AND start_date = ? AND end_date = ?",
                    (
                        item.security_id,
                        override_id,
                        item.kind,
                        item.source,
                        start,
                        end,
                    ),
                ).fetchone():
                    raise ValueError("another override already has those dates")
                values |= {"start_date": start, "end_date": end}
            _change(conn, override_id, reason, "Changed", **values)
            _check_clash(conn, override_id)

    def findings(self) -> list[ReviewedFinding]:
        """Return every finding with the decision on its price revision."""
        with session(self._connect) as conn:
            rows = conn.execute(
                "SELECT f.security_id, f.kind, f.ticker, f.data_revision,"
                " f.start_date, f.end_date, f.summary, f.evidence_json,"
                " f.comparisons_json, f.factor,"
                " CASE WHEN d.verdict = 'ok' THEN 'ok' WHEN o.enabled THEN 'exclude'"
                " ELSE 'open' END, d.override_id, o.start_date, o.end_date,"
                " COALESCE(d.note, '')"
                " FROM price_findings AS f LEFT JOIN price_decisions AS d"
                " USING (security_id, kind, data_revision)"
                " LEFT JOIN price_overrides AS o ON o.id = d.override_id"
                " ORDER BY f.ticker, f.kind"
            ).fetchall()
        names = tuple(ReviewedFinding.model_fields)
        return [
            ReviewedFinding.model_validate(
                dict(
                    zip(
                        names,
                        (*row[:7], json.loads(row[7]), json.loads(row[8]), *row[9:]),
                    )
                )
            )
            for row in rows
        ]

    def decide(
        self,
        finding: PriceFinding,
        verdict: Verdict,
        start: date,
        end: date,
        note: str,
    ) -> None:
        """Mark one finding fine, or leave dates out with an override.

        Leaving dates out needs a reason. Findings that need the same dates share
        one override.
        """
        first, last = start.isoformat(), end.isoformat()
        with session(self._connect) as conn:
            override_id = None
            if verdict == "exclude":
                values = _leave_out(finding, first, last)
                override_id = _save(conn, values, _given(note))
            else:
                state = finding.model_dump(mode="json", exclude={"comparisons"})
                _audit(conn, None, finding.ticker, "Marked fine", note, state)
            conn.execute(
                "INSERT OR REPLACE INTO price_decisions (security_id, kind,"
                " data_revision, verdict, start_date, end_date, note, decided_at,"
                " override_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    finding.security_id,
                    finding.kind,
                    finding.data_revision,
                    verdict,
                    first,
                    last,
                    note,
                    _now(),
                    override_id,
                ),
            )

    def reopen(self, finding: PriceFinding) -> None:
        """Undo "Fine" on one finding. Dates left out are turned off instead."""
        with session(self._connect) as conn:
            gone = conn.execute(
                "DELETE FROM price_decisions WHERE security_id = ? AND kind = ?"
                " AND data_revision = ? AND verdict = 'ok'",
                (finding.security_id, finding.kind, finding.data_revision),
            ).rowcount
            if gone:
                state = finding.model_dump(mode="json", exclude={"comparisons"})
                _audit(conn, None, finding.ticker, "Reopened", "", state)
