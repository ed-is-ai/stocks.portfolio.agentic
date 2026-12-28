"""Repository for ``price_checks.db``: past-price findings and decisions on them.

The price evidence itself is immutable and is never written here. A decision
belongs to one price revision, so new prices for a stock reopen its findings.
"""

import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.repositories.db import Connect, session

Kind = Literal["identity", "disagree", "jump", "volume", "gap", "duplicate"]
Verdict = Literal["ok", "exclude"]
Status = Literal["open", "ok", "exclude"]
Source = Literal["App", "EODHD", "WIKI"]
FixKind = Literal["split", "payout"]

#: A run that has not reported progress for this long has died.
STALE_AFTER = timedelta(minutes=5)

_SCHEMA = """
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
    PRIMARY KEY (security_id, kind, data_revision)
);
CREATE TABLE IF NOT EXISTS price_fixes (
    security_id   TEXT NOT NULL,
    data_revision TEXT NOT NULL,
    ticker        TEXT NOT NULL,
    source        TEXT NOT NULL CHECK(source IN ('App', 'EODHD', 'WIKI')),
    day           TEXT NOT NULL,
    kind          TEXT NOT NULL CHECK(kind IN ('split', 'payout')),
    amount        REAL NOT NULL CHECK(amount > 0),
    PRIMARY KEY (security_id, data_revision, source, day, kind)
);
"""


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


class ReviewedFinding(PriceFinding):
    """A finding with the user's decision on it, if any."""

    status: Status = "open"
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
        "INSERT INTO price_findings VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
            )
            for f in findings
        ],
    )


class PriceChecksRepository:
    """Typed access to the past-price findings and decisions."""

    def __init__(self, connect: Connect) -> None:
        self._connect = connect

    def ensure_schema(self) -> None:
        """Create the tables if missing (idempotent)."""
        with session(self._connect) as conn:
            conn.executescript(_SCHEMA)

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
        self, findings: list[PriceFinding], checked: int, compared: int
    ) -> None:
        """Replace every finding and end the run, in one transaction."""
        now = _now()
        with session(self._connect) as conn:
            conn.execute("DELETE FROM price_findings")
            _insert(conn, findings)
            conn.execute(
                "UPDATE price_check_run SET finished_at = ?, updated_at = ?,"
                " checked_at = ?, checked = ?, compared = ?, error = NULL",
                (now, now, now, checked, compared),
            )

    def replace_stock(self, security_id: str, findings: list[PriceFinding]) -> None:
        """Replace one stock's findings after it was checked again."""
        with session(self._connect) as conn:
            conn.execute(
                "DELETE FROM price_findings WHERE security_id = ?", (security_id,)
            )
            _insert(conn, findings)

    def fixes(self) -> list[PriceFix]:
        """Return every split and payout the user entered."""
        names = tuple(PriceFix.model_fields)
        with session(self._connect) as conn:
            rows = conn.execute(
                f"SELECT {', '.join(names)} FROM price_fixes ORDER BY ticker, day"
            ).fetchall()
        return [PriceFix.model_validate(dict(zip(names, row))) for row in rows]

    def add_fix(self, fix: PriceFix) -> None:
        """Save (or change) a split or payout."""
        with session(self._connect) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO price_fixes VALUES (?, ?, ?, ?, ?, ?, ?)",
                tuple(fix.model_dump(mode="json").values()),
            )

    def remove_fix(self, fix: PriceFix) -> None:
        """Delete a split or payout the user entered."""
        with session(self._connect) as conn:
            conn.execute(
                "DELETE FROM price_fixes WHERE security_id = ? AND data_revision = ?"
                " AND source = ? AND day = ? AND kind = ?",
                (
                    fix.security_id,
                    fix.data_revision,
                    fix.source,
                    fix.day.isoformat(),
                    fix.kind,
                ),
            )

    def findings(self) -> list[ReviewedFinding]:
        """Return every finding with the decision on its price revision."""
        with session(self._connect) as conn:
            rows = conn.execute(
                "SELECT f.security_id, f.kind, f.ticker, f.data_revision,"
                " f.start_date, f.end_date, f.summary, f.evidence_json,"
                " f.comparisons_json,"
                " COALESCE(d.verdict, 'open'), d.start_date, d.end_date,"
                " COALESCE(d.note, '')"
                " FROM price_findings AS f LEFT JOIN price_decisions AS d"
                " USING (security_id, kind, data_revision)"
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
        self, finding: PriceFinding, verdict: Verdict, start: date, end: date, note: str
    ) -> None:
        """Save (or change) the decision on one finding."""
        with session(self._connect) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO price_decisions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    finding.security_id,
                    finding.kind,
                    finding.data_revision,
                    verdict,
                    start.isoformat(),
                    end.isoformat(),
                    note,
                    _now(),
                ),
            )

    def reopen(self, finding: PriceFinding) -> None:
        """Remove the decision on one finding."""
        with session(self._connect) as conn:
            conn.execute(
                "DELETE FROM price_decisions"
                " WHERE security_id = ? AND kind = ? AND data_revision = ?",
                (finding.security_id, finding.kind, finding.data_revision),
            )
