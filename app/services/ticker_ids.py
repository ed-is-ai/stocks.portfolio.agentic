"""Notice when a ticker the backtests use is given to another company.

OpenFIGI gives each US share a permanent ID. The ID of every current index member
is saved the first time it is seen, and later checks compare it with the ID the
ticker has then. OpenFIGI only knows who has a ticker now, so this finds future
reuse; companies that shared a ticker in the past are in ``ticker_companies.csv``.

Only index members are looked up. Never pass the user's holdings: the tickers go
to an outside service.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from threading import Event

import requests
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_fixed

from app.repositories.price_checks_repo import (
    PriceChecksRepository,
    PriceFinding,
    SavedId,
)

_URL = "https://api.openfigi.com/v3/mapping"
#: What OpenFIGI allows without an account: 10 tickers a request, 25 a minute.
_BATCH = 10
_PAUSE_SECONDS = 2.6
_TIMEOUT_SECONDS = 20

#: A ticker's owners now as ID -> name, or ``None`` when the answer is unusable.
Owners = dict[str, str] | None


@dataclass(frozen=True)
class Listing:
    """One index member and the prices the backtests hold for it."""

    security_id: str
    ticker: str
    #: When it was in the index: each first day, and the day after the last.
    spans: tuple[tuple[date, date], ...]
    data_revision: str
    #: When the prices were downloaded by ticker, if they were.
    downloaded: date | None = None

    def had(self, day: date) -> bool:
        """Whether the ticker was this member's that day."""
        return any(start <= day < end for start, end in self.spans)


def _owners(answer: dict) -> Owners:
    found = answer.get("data", [])
    owners = {
        item["compositeFIGI"]: item.get("name") or item["compositeFIGI"]
        for item in found
        if item.get("compositeFIGI")
    }
    # An owner without an ID is not the same as no owner.
    return None if "error" in answer or (found and not owners) else owners


@retry(
    retry=retry_if_exception_type(requests.RequestException),
    stop=stop_after_attempt(3),
    wait=wait_fixed(20),
    reraise=True,
)
def _ask(tickers: list[str]) -> list[Owners]:
    """Return who has each ticker now."""
    jobs = [
        # OpenFIGI writes share classes with a slash: BRK/B.
        {
            "idType": "TICKER",
            "idValue": ticker.replace(".", "/").replace("-", "/"),
            "exchCode": "US",
        }
        for ticker in tickers
    ]
    response = requests.post(_URL, json=jobs, timeout=_TIMEOUT_SECONDS)
    response.raise_for_status()
    answers = response.json()
    if len(answers) != len(tickers):
        raise ValueError("OpenFIGI did not answer for every ticker")
    return [_owners(answer) for answer in answers]


def _finding(
    member: Listing,
    saved: SavedId,
    owners: dict[str, str],
    accepted: set[str],
    today: date,
) -> PriceFinding:
    """Flag the days since the ticker last had an ID known to be the member's."""
    known = [(saved.matched_on, saved.figi)]
    known += [(d, i) for i, d in saved.later.items() if i in accepted - owners.keys()]
    start, figi = max(known)
    summary = f"{member.ticker} now belongs to {' or '.join(sorted(owners.values()))}."
    summary += f" On {start} "
    summary += "it had another permanent ID." if figi else "nobody had it."
    if member.downloaded and member.downloaded > start:
        start = member.spans[0][0]
        summary += (
            f" Its prices were downloaded later, on {member.downloaded}, so all of"
            " them may be the new owner's."
        )
    links = [("Then", figi)] if figi else []
    links += [("Now", owner) for owner in sorted(owners)]
    return PriceFinding(
        security_id=member.security_id,
        kind="reused",
        ticker=member.ticker,
        # A decision is about this owner and these prices: others are asked about.
        data_revision=f"{','.join(sorted(owners))}@{member.data_revision}",
        start_date=start,
        end_date=today,
        summary=summary,
        evidence=(
            *(f"{when}: https://www.openfigi.com/id/{item}" for when, item in links),
            "A merger or a move to a new parent company can also change the ID.",
        ),
    )


def check_ids(
    repo: PriceChecksRepository,
    members: Iterable[Listing],
    today: date,
    stop: Event,
) -> tuple[list[PriceFinding], dict[str, str]]:
    """Flag tickers with a new owner.

    Also returns the ticker of each stock that got no usable answer. The ID of each
    new index member is saved. A member that left the index is still checked if its
    ID was saved before: that is when a ticker becomes free for someone else. A
    ticker nobody has now is no fault. Each batch is saved as it arrives, so a later
    failure loses nothing.
    """
    saved, accepted = repo.ticker_ids(), repo.accepted_owners()
    wanted: dict[str, list[tuple[Listing, SavedId | None]]] = {}
    for member in members:
        own = [s for s in saved.get(member.ticker, ()) if member.had(s.saved_on)]
        if own or member.had(today):
            known = own[-1] if own else None
            wanted.setdefault(member.ticker, []).append((member, known))
    tickers = sorted(wanted)
    findings: list[PriceFinding] = []
    unclear: dict[str, str] = {}
    for start in range(0, len(tickers), _BATCH):
        if stop.wait(_PAUSE_SECONDS if start else 0):
            break
        batch = tickers[start : start + _BATCH]
        seen: list[tuple[str, date, str]] = []
        for ticker, owners in zip(batch, _ask(batch), strict=True):
            for member, known in wanted[ticker]:
                if owners is None or (known is None and len(owners) > 1):
                    unclear[member.security_id] = ticker
                elif known is None:
                    seen.append((ticker, today, next(iter(owners), "")))
                elif known.figi in (owners or {""}):
                    seen.append((ticker, known.saved_on, known.figi))
                elif owners:
                    seen += [(ticker, known.saved_on, owner) for owner in owners]
                    fine = accepted.get(member.security_id, set())
                    findings.append(_finding(member, known, owners, fine, today))
        repo.save_ticker_ids(seen, today)
    return findings, unclear
