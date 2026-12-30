"""Data Quality > Past prices: run the checks, review findings, export."""

from collections.abc import Callable
from datetime import date, timedelta
from typing import Annotated, Literal, get_args

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse

from app.api.routes.views import render_shell
from app.api.templating import templates
from app.core.security import require_local_or_token
from app.repositories.price_checks_repo import (
    AuditEntry,
    FixKind,
    Kind,
    PriceChecksRepository,
    PriceFix,
    ReviewedFinding,
    Source,
    Status,
)
from app.services.price_checks import (
    Change,
    add_fix,
    add_override,
    choose_source,
    edit_override,
    open_repository,
    start_checks,
    switch_override,
    used_prices,
)
from app.services.index_membership.unify_prices import (
    SOURCE_NAMES,
    NotJoinedError,
    day_sources,
    is_match,
)

router = APIRouter()

PAGE_SIZE = 10

#: Finding kind -> what the user reads.
KIND_LABELS: dict[Kind, str] = {
    "identity": "Maybe another company",
    "disagree": "Sources disagree",
    "jump": "Unconfirmed jump",
    "dividends": "Dividends look wrong",
    "volume": "Hardly trades",
    "gap": "Missing days",
    "duplicate": "Same as another",
    "reused": "Ticker has a new owner",
    "matching": "Match in doubt",
}
STATUS_LABELS: dict[Status, str] = {
    "open": "To review",
    "exclude": "Left out",
    "ok": "Fine",
}

RepoDep = Annotated[PriceChecksRepository, Depends(open_repository)]
KindFilter = Kind | Literal["all"]


def _history(repo: PriceChecksRepository) -> dict[int, list[AuditEntry]]:
    """Group the audit by override, newest first."""
    found: dict[int, list[AuditEntry]] = {}
    for entry in repo.audit():
        if entry.override_id is not None:
            found.setdefault(entry.override_id, []).append(entry)
    return found


def _render(
    request: Request,
    repo: PriceChecksRepository,
    status: Status = "open",
    kind: KindFilter = "all",
    page: int = 1,
    error: str | None = None,
) -> HTMLResponse:
    """Render one page of findings, or the progress of a run."""
    every = repo.findings()
    overrides, history = repo.overrides(), _history(repo)
    in_status = [f for f in every if f.status == status]
    shown = [f for f in in_status if kind in ("all", f.kind)]
    pages = max(1, -(-len(shown) // PAGE_SIZE))
    page = min(page, pages)
    return templates.TemplateResponse(
        request,
        "_price_checks.html",
        context={
            "run": repo.run(),
            "findings": shown[(page - 1) * PAGE_SIZE : page * PAGE_SIZE],
            "status": status,
            "kind": kind,
            "page": page,
            "pages": pages,
            "status_counts": {
                s: sum(f.status == s for f in every) for s in STATUS_LABELS
            },
            "kind_counts": {
                k: sum(f.kind == k for f in in_status) for k in KIND_LABELS
            },
            "kind_labels": KIND_LABELS,
            "status_labels": STATUS_LABELS,
            "overrides": overrides,
            "history": history,
            "sources": get_args(Source),
            "source_labels": SOURCE_NAMES,
            "error": error,
        },
    )


@router.get("/data-quality/prices", response_class=HTMLResponse)
def price_checks_page(request: Request) -> HTMLResponse:
    """Past prices, a sub-view of Data Quality, in the full shell."""
    return render_shell(request, "data-quality", "prices")


@router.get("/partials/data-quality/prices", response_class=HTMLResponse)
def partial_price_checks(
    request: Request,
    repo: RepoDep,
    status: Status = "open",
    kind: KindFilter = "all",
    page: Annotated[int, Query(ge=1)] = 1,
) -> HTMLResponse:
    """Render the findings of the last check."""
    return _render(request, repo, status, kind, page)


@router.get("/partials/data-quality/prices/sources", response_class=HTMLResponse)
def partial_price_sources(
    request: Request,
    repo: RepoDep,
    ticker: Annotated[str, Query(max_length=20)],
    day: str = "",
) -> HTMLResponse:
    """Show which source each day of a stock's prices came from."""
    ticker = ticker.strip().upper()
    try:
        picked = date.fromisoformat(day) if day else None
    except ValueError as problem:
        raise HTTPException(status_code=422, detail="Not a date.") from problem
    return templates.TemplateResponse(
        request,
        "_price_sources.html",
        context={
            "ticker": ticker,
            "day": picked,
            "listed": day_sources(ticker, picked),
            "used": used_prices(repo, ticker),
            "source_labels": SOURCE_NAMES,
        },
    )


@router.post(
    "/data-quality/prices/run",
    response_class=HTMLResponse,
    dependencies=[Depends(require_local_or_token)],
)
def run_price_checks(request: Request, repo: RepoDep) -> HTMLResponse:
    """Start the checks in the background (a no-op while they run)."""
    start_checks(repo)
    return _render(request, repo)


@router.post(
    "/data-quality/prices/decide",
    response_class=HTMLResponse,
    dependencies=[Depends(require_local_or_token)],
)
def decide_price_finding(
    request: Request,
    repo: RepoDep,
    security_id: Annotated[str, Form(max_length=200)],
    finding_kind: Annotated[Kind, Form()],
    data_revision: Annotated[str, Form(max_length=200)],
    verdict: Annotated[Status, Form()],
    start: Annotated[date | None, Form()] = None,
    end: Annotated[date | None, Form()] = None,
    note: Annotated[str, Form(max_length=500)] = "",
    status: Status = "open",
    kind: KindFilter = "all",
    page: Annotated[int, Query(ge=1)] = 1,
) -> HTMLResponse:
    """Mark a finding fine, leave dates out, or undo "Fine" (``open``)."""
    finding = _find(repo, security_id, finding_kind, data_revision)
    error = None
    if verdict == "open":
        repo.reopen(finding)
    else:
        first, last = start or finding.start_date, end or finding.end_date
        try:
            if first > last:
                raise ValueError("the first day is after the last")
            if verdict == "exclude" and is_match(security_id):
                raise ValueError("choose a source for those dates instead")
            if verdict == "ok" and is_match(security_id) and not note.strip():
                raise ValueError("say why, so the history makes sense later")
            repo.decide(finding, verdict, first, last, note.strip())
        except ValueError as problem:
            error = f"{finding.ticker} was not saved: {problem}."
    return _render(request, repo, status, kind, page, error)


@router.post(
    "/data-quality/prices/fix",
    response_class=HTMLResponse,
    dependencies=[Depends(require_local_or_token)],
)
def fix_price_source(
    request: Request,
    repo: RepoDep,
    security_id: Annotated[str, Form(max_length=200)],
    data_revision: Annotated[str, Form(max_length=200)],
    ticker: Annotated[str, Form(max_length=20)],
    source: Annotated[Source, Form()],
    day: Annotated[date, Form()],
    fix_kind: Annotated[FixKind, Form()],
    amount: Annotated[float, Form(gt=0, le=1000, allow_inf_nan=False)],
    note: Annotated[str, Form(max_length=500)] = "",
    status: Status = "open",
    kind: KindFilter = "all",
    page: Annotated[int, Query(ge=1)] = 1,
) -> HTMLResponse:
    """Enter a split or payout, then check that stock again."""
    fix = PriceFix(
        security_id=security_id,
        data_revision=data_revision,
        ticker=ticker,
        source=source,
        day=day,
        kind=fix_kind,
        amount=amount,
    )
    error = _attempt(repo, ticker, lambda: add_fix(repo, fix, note))
    return _render(request, repo, status, kind, page, error)


@router.post(
    "/data-quality/prices/source",
    response_class=HTMLResponse,
    dependencies=[Depends(require_local_or_token)],
)
def choose_price_source(
    request: Request,
    repo: RepoDep,
    security_id: Annotated[str, Form(max_length=200)],
    finding_kind: Annotated[Kind, Form()],
    data_revision: Annotated[str, Form(max_length=200)],
    source: Annotated[Source, Form()],
    start: Annotated[date, Form()],
    end: Annotated[date, Form()],
    note: Annotated[str, Form(max_length=500)] = "",
    status: Status = "open",
    kind: KindFilter = "all",
    page: Annotated[int, Query(ge=1)] = 1,
) -> HTMLResponse:
    """Choose the source to use for some dates; the app's own means "Fine"."""
    finding = _find(repo, security_id, finding_kind, data_revision)

    def choose() -> None:
        if source != "App":
            choose_source(repo, finding, source, (start, end), note)
        elif not note.strip():
            raise ValueError("say why, so the history makes sense later")
        else:
            repo.decide(finding, "ok", start, end, f"Use the app's: {note.strip()}")

    error = _attempt(repo, finding.ticker, choose)
    return _render(request, repo, status, kind, page, error)


@router.post(
    "/data-quality/prices/add",
    response_class=HTMLResponse,
    dependencies=[Depends(require_local_or_token)],
)
def add_price_override(
    request: Request,
    repo: RepoDep,
    ticker: Annotated[str, Form(max_length=20)],
    change: Annotated[Change, Form()],
    start: Annotated[date, Form()],
    end: Annotated[date | None, Form()] = None,
    amount: Annotated[float | None, Form(ge=0, le=1000, allow_inf_nan=False)] = None,
    note: Annotated[str, Form(max_length=500)] = "",
    status: Status = "open",
    kind: KindFilter = "all",
    page: Annotated[int, Query(ge=1)] = 1,
) -> HTMLResponse:
    """Add an override for any stock, whether or not it was flagged."""
    ticker, dates = ticker.strip().upper(), (start, end or start)
    error = _attempt(
        repo,
        ticker,
        lambda: add_override(repo, ticker, change, dates, amount, note),
    )
    return _render(request, repo, status, kind, page, error)


@router.post(
    "/data-quality/prices/override",
    response_class=HTMLResponse,
    dependencies=[Depends(require_local_or_token)],
)
def switch_price_override(
    request: Request,
    repo: RepoDep,
    override_id: Annotated[int, Form(ge=1)],
    enabled: Annotated[bool, Form()],
    note: Annotated[str, Form(max_length=500)] = "",
    status: Status = "open",
    kind: KindFilter = "all",
    page: Annotated[int, Query(ge=1)] = 1,
) -> HTMLResponse:
    """Turn one override on or off."""
    error = _attempt(
        repo,
        "The override",
        lambda: switch_override(repo, override_id, enabled, note),
    )
    return _render(request, repo, status, kind, page, error)


@router.post(
    "/data-quality/prices/override/edit",
    response_class=HTMLResponse,
    dependencies=[Depends(require_local_or_token)],
)
def edit_price_override(
    request: Request,
    repo: RepoDep,
    override_id: Annotated[int, Form(ge=1)],
    start: Annotated[date | None, Form()] = None,
    end: Annotated[date | None, Form()] = None,
    note: Annotated[str, Form(max_length=500)] = "",
    status: Status = "open",
    kind: KindFilter = "all",
    page: Annotated[int, Query(ge=1)] = 1,
) -> HTMLResponse:
    """Change one override's reason and, unless it has one day, its start and end."""
    dates = None if start is None or end is None else (start, end)
    error = _attempt(
        repo, "The override", lambda: edit_override(repo, override_id, note, dates)
    )
    return _render(request, repo, status, kind, page, error)


def _attempt(
    repo: PriceChecksRepository, subject: str, change: Callable[[], None]
) -> str | None:
    """Make a change unless a check is running; return what went wrong."""
    run = repo.run()
    if run and run.running:
        return "Wait for the check to finish, then try again."
    try:
        change()
    except ValueError as problem:
        return f"{subject} was not changed: {problem}."
    except NotJoinedError as problem:
        return (
            f"The change to {subject} was saved, but its prices were not joined again"
            f" ({problem}). Run app.services.index_membership.unify_prices."
        )
    return None


def _find(
    repo: PriceChecksRepository, security_id: str, kind: Kind, data_revision: str
) -> ReviewedFinding:
    for finding in repo.findings():
        if (finding.security_id, finding.kind) == (security_id, kind):
            if finding.data_revision == data_revision:
                return finding
    raise HTTPException(status_code=404, detail="That finding is out of date.")


@router.get("/data-quality/prices/left-out.json")
def left_out_prices(repo: RepoDep) -> JSONResponse:
    """Download the left-out dates in the format the research replays read.

    Each row is ``[security_id, ticker, from, until, reason]``; ``until`` is
    the first day the prices may be used again.
    """
    rows = [
        [
            o.security_id,
            o.ticker,
            o.start_date.isoformat(),
            (o.end_date + timedelta(days=1)).isoformat(),
            o.reason or "Left out",
        ]
        for o in repo.overrides()
        if o.enabled and o.kind == "leave_out"
    ]
    return JSONResponse(
        rows, headers={"Content-Disposition": 'attachment; filename="left-out.json"'}
    )
