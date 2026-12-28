"""Data Quality > Past prices: run the checks, review findings, export."""

from datetime import date, timedelta
from typing import Annotated, Literal, get_args

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse

from app.api.routes.views import render_shell
from app.api.templating import templates
from app.core.security import require_local_or_token
from app.repositories.price_checks_repo import (
    FixKind,
    Kind,
    PriceChecksRepository,
    PriceFix,
    ReviewedFinding,
    Source,
    Status,
)
from app.services.price_checks import (
    add_fix,
    open_repository,
    remove_fix,
    start_checks,
)

router = APIRouter()

PAGE_SIZE = 10

#: Finding kind -> what the user reads.
KIND_LABELS: dict[Kind, str] = {
    "identity": "Maybe another company",
    "disagree": "Sources disagree",
    "jump": "Unconfirmed jump",
    "volume": "Hardly trades",
    "gap": "Missing days",
    "duplicate": "Same as another",
}
STATUS_LABELS: dict[Status, str] = {
    "open": "To review",
    "exclude": "Left out",
    "ok": "Fine",
}

RepoDep = Annotated[PriceChecksRepository, Depends(open_repository)]
KindFilter = Kind | Literal["all"]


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
            "fixes": repo.fixes(),
            "sources": get_args(Source),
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
    """Save, change or undo (``open``) the decision on one finding."""
    finding = _find(repo, security_id, finding_kind, data_revision)
    error = None
    if verdict == "open":
        repo.reopen(finding)
    else:
        first, last = start or finding.start_date, end or finding.end_date
        if first > last:
            error = f"{finding.ticker} was not saved: the first day is after the last."
        else:
            repo.decide(finding, verdict, first, last, note.strip())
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
    action: Annotated[Literal["add", "remove"], Form()] = "add",
    status: Status = "open",
    kind: KindFilter = "all",
    page: Annotated[int, Query(ge=1)] = 1,
) -> HTMLResponse:
    """Enter or remove a split or payout, then check that stock again."""
    fix = PriceFix(
        security_id=security_id,
        data_revision=data_revision,
        ticker=ticker,
        source=source,
        day=day,
        kind=fix_kind,
        amount=amount,
    )
    run = repo.run()
    error = None
    if run and run.running:
        error = "Wait for the check to finish, then try again."
    else:
        try:
            (add_fix if action == "add" else remove_fix)(repo, fix)
        except ValueError as problem:
            error = f"{ticker} was not changed: {problem}."
    return _render(request, repo, status, kind, page, error)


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
            f.security_id,
            f.ticker,
            f.exclude_from.isoformat(),
            (f.exclude_to + timedelta(days=1)).isoformat(),
            f.note or KIND_LABELS[f.kind],
        ]
        for f in repo.findings()
        if f.status == "exclude" and f.exclude_from and f.exclude_to
    ]
    return JSONResponse(
        rows, headers={"Content-Disposition": 'attachment; filename="left-out.json"'}
    )
