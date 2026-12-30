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
    """One index member. Its first day tells it from others with its ticker."""

    security_id: str
    ticker: str
    since: date
    in_index: bool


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
    member: Listing, saved: SavedId, owners: dict[str, str], today: date
) -> PriceFinding:
    then = "it had another permanent ID" if saved.figi else "nobody had it"
    links = [("Then", saved.figi)] if saved.figi else []
    links += [("Now", figi) for figi in sorted(owners)]
    return PriceFinding(
        security_id=member.security_id,
        kind="reused",
        ticker=member.ticker,
        # Marked fine for this owner only: another new one is asked about.
        data_revision=",".join(sorted(owners)),
        start_date=saved.matched_on,
        end_date=today,
        summary=(
            f"{member.ticker} now belongs to {' or '.join(sorted(owners.values()))}."
            f" On {saved.matched_on} {then}."
        ),
        evidence=(
            *(f"{when}: https://www.openfigi.com/id/{figi}" for when, figi in links),
            "A merger or a move to a new parent company can also change the ID.",
        ),
    )


def check_ids(
    repo: PriceChecksRepository,
    members: Iterable[Listing],
    today: date,
    stop: Event,
) -> tuple[list[PriceFinding], list[str]]:
    """Flag tickers with a new owner; also return those with no usable answer.

    The ID of each new index member is saved. A member that left the index is still
    checked if its ID was saved before: that is when a ticker becomes free for
    someone else. A ticker nobody has now is no fault. Each batch is saved as it
    arrives, so a later failure loses nothing.
    """
    saved = repo.ticker_ids()
    wanted: dict[str, list[Listing]] = {}
    for member in members:
        if member.in_index or (member.ticker, member.since) in saved:
            wanted.setdefault(member.ticker, []).append(member)
    tickers = sorted(wanted)
    findings: list[PriceFinding] = []
    unclear: list[str] = []
    for start in range(0, len(tickers), _BATCH):
        if stop.wait(_PAUSE_SECONDS if start else 0):
            break
        batch = tickers[start : start + _BATCH]
        seen: list[tuple[str, date, str]] = []
        for ticker, owners in zip(batch, _ask(batch), strict=True):
            for member in wanted[ticker]:
                known = saved.get((ticker, member.since))
                if owners is None or (known is None and len(owners) > 1):
                    unclear.append(ticker)
                elif known is None:
                    seen.append((ticker, member.since, next(iter(owners), "")))
                elif known.figi in (owners or {""}):
                    seen.append((ticker, member.since, known.figi))
                elif owners:
                    findings.append(_finding(member, known, owners, today))
        repo.save_ticker_ids(seen, today)
    return findings, unclear
