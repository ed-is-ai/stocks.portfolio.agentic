"""Strategy Manager HTML routes over the durable backtest ledger.

GET routes only render repository state.  All lifecycle changes stay behind
``StrategyJobService`` so browser navigation and polling cannot start work.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
import logging
import math
import re
import threading
from time import perf_counter
from collections.abc import Mapping, Sequence
from typing import Annotated, Literal, cast
from urllib.parse import quote
from uuid import uuid4

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.datastructures import FormData
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError

from app.agents.strategy_manager import StrategyManagerAgent
from app.api.dependencies import (
    get_backtest_launch_service,
    get_backtest_repository,
    get_bootstrap_service,
    get_read_only_historical_price_repository,
    get_readiness_service,
    get_strategy_job_service,
    get_strategy_experiment_service,
    get_strategy_manager_agent,
    get_strategy_manager_insights_service,
)
from app.api.params import request_form
from app.api.routes.views import render_shell
from app.api.templating import is_htmx_request, template_response, templates
from app.core import config
from app.core.security import require_local_or_token
from app.repositories.backtest_repo import (
    BacktestActivitySummaryV1,
    BacktestIntegrityError,
    BacktestRepository,
    BacktestResultV1,
    ComparisonEligibilityV1,
    tuning_parameters,
)
from app.repositories.historical_price_repo import HistoricalPriceRepository
from app.services.backtest.backtest_launch_service import (
    BacktestLaunchCommandV1,
    BacktestLaunchService,
    BacktestLaunchValidationError,
)
from app.services.backtest.result_presenter import (
    resolve_security_label,
    BacktestMetricsDisplayV1,
    UniverseViewV1,
    backtest_metrics_view,
    build_universe_view,
    candidate_audit_view,
    comparison_equity_payload,
    equity_curve_payload,
    initial_basket_view,
    metrics_view,
    multi_comparison_equity_payload,
    note_view,
    performance_summary_view,
    provenance_view,
    result_financials_view,
    trade_log_view,
)
from app.services.backtest.run_universe import (
    RunUniverseError,
    canonical_run_universe,
    run_universe_digest,
)
from app.services.backtest.skill_discovery import StrategyDescriptorV1
from app.services.backtest.snapshot_profile import (
    ActiveSnapshotProfileV1,
    SnapshotProfileV1,
)
from app.services.backtest.strategy_bootstrap_service import (
    StrategyBootstrapAlreadySetUp,
    StrategyBootstrapService,
)
from app.services.backtest.strategy_job import (
    STAGE_JOB_TYPES,
    STAGE_SEQUENCES,
    BootstrapSubmissionV1,
    InitializationSubmissionV1,
    StrategyJobCancellationV1,
    StrategyJobConflict,
    StrategyJobDeletionV1,
    StrategyJobNotFound,
    StrategyJobRestartV1,
    StrategyJobStatus,
    StrategyJobType,
    StrategyJobV1,
    PrerequisiteState,
    RunUniverseSelectionV1,
    StrategyReadinessV1,
)
from app.services.backtest.strategy_job_service import StrategyJobService
from app.services.backtest.strategy_experiment_service import StrategyExperimentService
from app.services.backtest.strategy_outcomes import StrategyOutcomeService
from app.services.backtest.strategy_insight_handoff import handoff_url
from app.services.backtest.strategy_insights import (
    StrategyManagerAgentOutcomeV1,
    StrategyManagerInsightsService,
    is_shareable_strategy_parameter,
)
from app.schemas.strategy_outcomes import OutcomeRunV1, StrategyOutcomeSummaryV1
from app.schemas.strategy_insights import (
    StrategyInsightParameterV1,
    StrategyQuestionContextV1,
)
from app.services.backtest.strategy_protocol import JsonValue, StrategyParameterV1
from app.services.backtest.strategy_protocol import validate_strategy_parameters
from app.services.backtest.strategy_readiness_service import (
    StrategyReadinessService,
    profile_delta_projection,
)
from app.services.backtest.trading_calendar import (
    CalendarContractError,
    TradingCalendar,
)

router = APIRouter()
logger = logging.getLogger(__name__)
_MAX_COMPARISON_PEERS = 7
_BACKTEST_PAGE_SIZE = 10
#: Keeps the SQL OFFSET inside SQLite's integer range.
_MAX_BACKTEST_PAGE = 100_000
BacktestDep = Annotated[BacktestRepository, Depends(get_backtest_repository)]
PricesDep = Annotated[
    HistoricalPriceRepository, Depends(get_read_only_historical_price_repository)
]
JobsDep = Annotated[StrategyJobService, Depends(get_strategy_job_service)]
LaunchDep = Annotated[BacktestLaunchService, Depends(get_backtest_launch_service)]
StrategyManagerDep = Annotated[
    StrategyManagerAgent, Depends(get_strategy_manager_agent)
]
BootstrapDep = Annotated[StrategyBootstrapService, Depends(get_bootstrap_service)]
ReadinessDep = Annotated[StrategyReadinessService, Depends(get_readiness_service)]
ExperimentDep = Annotated[
    StrategyExperimentService, Depends(get_strategy_experiment_service)
]
AgentInsightsDep = Annotated[
    StrategyManagerInsightsService, Depends(get_strategy_manager_insights_service)
]

_TERMINAL = {
    StrategyJobStatus.COMPLETE,
    StrategyJobStatus.FAILED,
    StrategyJobStatus.CANCELLED,
}


class _ActiveProfileUnset:
    """Sentinel distinguishing "caller passed no active profile" from a real
    ``ActiveSnapshotProfileV1 | None`` value.
    """


_ACTIVE_PROFILE_UNSET = _ActiveProfileUnset()

#: gh-396: the landing screen's one adaptive primary CTA follows the
#: Setup -> Initialize -> Configure pipeline stage.
_SETUP_CTA: dict[str, str] = {
    "label": "Set up Strategy Manager",
    "href": "/strategy-manager/setup",
}
_INITIALIZE_CTA: dict[str, str] = {
    "label": "Prepare historical data",
    "href": "/strategy-manager/initialization",
}
_READINESS_CTA: dict[str, str] = {
    "label": "Review readiness",
    "href": "/strategy-manager/readiness",
}
_CONFIGURE_CTA: dict[str, str] = {
    "label": "New backtest",
    "href": "/strategy-manager/configuration",
}
_SETUP_NOTICES = frozenset({"already"})

#: gh-397: the setup GET hands a returning user to the running job's own
#: activity page instead of the static explainer for these statuses. A
#: ``complete`` job deliberately falls through to the gh-396 gate so setup
#: can be re-run when the active profile later goes stale.
_BOOTSTRAP_ACTIVITY_STATUSES = frozenset(
    {
        StrategyJobStatus.QUEUED,
        StrategyJobStatus.RUNNING,
    }
)
#: gh-397: labels mirror the copy already shown in ``_strategy_setup.html``.
#: gh-593 extends the map to Preparation, whose activity previously showed
#: no progress at all.
_STAGE_LABELS: dict[str, str] = {
    "qualification": "Verifying historical data",
    "roster_capture": "Capturing securities",
    "profile_activation": "Activating setup",
    "evidence_selection": "Selecting evidence",
    "fx_pinning": "Pinning FX rates",
    "manifest_sealing": "Sealing manifest",
}


def _stage_label(stage: str) -> str:
    """Human label for a job stage, tolerant of unmapped enum values."""
    return _STAGE_LABELS.get(stage, stage.replace("_", " ").title())


def _stage_progress(job: StrategyJobV1) -> list[dict[str, str]]:
    """Return a stage-walking job's stages with a per-stage lifecycle state.

    ``state`` uses the shared status-bar vocabulary -- ``complete``/
    ``running``/``pending``/``failed``/``skipped`` (#593) -- derived only
    from ``STAGE_SEQUENCES``, ``job.current_stage`` and ``job.status``; no
    new persisted progress field is involved. A ``queued`` job has started
    no work, so every stage reads ``pending``. Serves both stage-walking
    job types, so Preparation gets the same strip Bootstrap has.
    """
    stages = STAGE_SEQUENCES[job.job_type]
    current = job.current_stage
    idx = stages.index(current) if current in stages else 0
    progress: list[dict[str, str]] = []
    for position, stage in enumerate(stages):
        if job.status is StrategyJobStatus.QUEUED:
            state = "pending"
        elif job.status is StrategyJobStatus.COMPLETE or position < idx:
            state = "complete"
        elif position == idx and job.status is StrategyJobStatus.FAILED:
            state = "failed"
        elif position == idx and job.status is StrategyJobStatus.CANCELLED:
            state = "skipped"
        elif position == idx:
            state = "running"
        else:
            state = "pending"
        progress.append({"key": stage, "label": _stage_label(stage), "state": state})
    return progress


def _readiness_progress(readiness: StrategyReadinessV1) -> tuple[int, bool]:
    """Return ``(ready_count, coverage_ready)`` over the same five
    prerequisites the Readiness screen counts (gh-396)."""
    items = (
        readiness.qualification,
        readiness.roster,
        readiness.active_profile,
        readiness.coverage,
        readiness.discovery,
    )
    ready_count = sum(1 for item in items if item.state is PrerequisiteState.READY)
    return ready_count, readiness.coverage.state is PrerequisiteState.READY


def _primary_cta(
    *, setup_required: bool, coverage_ready: bool, ready_count: int
) -> dict[str, str]:
    """Pick the landing CTA by pipeline stage (gh-396).

    ``setup_required`` -> Set up; historical coverage not ready -> Prepare
    historical data; any remaining prerequisite still not READY (roster,
    qualification, discovery) -> Review readiness so the user is never
    sent to Configure while a prerequisite is unmet; all five READY ->
    New backtest.
    """
    if setup_required:
        return _SETUP_CTA
    if not coverage_ready:
        return _INITIALIZE_CTA
    if ready_count < 5:
        return _READINESS_CTA
    return _CONFIGURE_CTA


def _coverage_context(repo: BacktestRepository) -> dict[str, object]:
    """Return a visible setup error for missing/corrupt profile evidence."""
    try:
        coverage = repo.snapshot_coverage()
        return {"coverage": coverage, "coverage_error": None}
    except BacktestIntegrityError as exc:
        return {"coverage": None, "coverage_error": str(exc)}


def _profile_context(
    repo: BacktestRepository,
    *,
    active: ActiveSnapshotProfileV1 | None | _ActiveProfileUnset = (
        _ACTIVE_PROFILE_UNSET
    ),
) -> dict[str, object]:
    try:
        if isinstance(active, _ActiveProfileUnset):
            active = repo.active_snapshot_profile()
        if active is None:
            return {
                "profile": None,
                "qualification_available": False,
                "qualification_reason": "No active scanner-data version is configured.",
            }
        profile = repo.snapshot_profile(active.profile_hash)
        qualified = repo.current_qualification_contract_digest() is not None
        return {
            "profile": profile,
            "qualification_available": qualified,
            "qualification_reason": None
            if qualified
            else "Historical data providers have not passed certification.",
        }
    except BacktestIntegrityError as exc:
        return {
            "profile": None,
            "qualification_available": False,
            "qualification_reason": str(exc),
        }


@dataclass(frozen=True)
class _BacktestActivityView:
    """A list row plus its presentation-only metrics and universe view,
    never persisted."""

    activity: object
    metrics: BacktestMetricsDisplayV1 | None
    universe: UniverseViewV1


@dataclass(frozen=True)
class _InitializationHistoryView:
    """One displayable preparation attempt and its persisted request range."""

    job: object
    initialization: object


def _initialization_history(
    repo: BacktestRepository,
) -> tuple[_InitializationHistoryView, ...]:
    """Return only initialization jobs whose immutable request can be read.

    The initialization subtype owns the requested range.  A dangling legacy
    job is therefore not useful history and must not fall back to displaying
    its opaque job identifier.
    """
    history: list[_InitializationHistoryView] = []
    for job in repo.list_strategy_jobs():
        if job.job_type is not StrategyJobType.INITIALIZATION:
            continue
        try:
            initialization = repo.initialization_run(job.id)
        except (BacktestIntegrityError, StrategyJobNotFound):
            continue
        history.append(
            _InitializationHistoryView(job=job, initialization=initialization)
        )
    return tuple(history)


def _backtest_activities_context(
    repo: BacktestRepository, page: int = 1
) -> dict[str, object]:
    """Return one page of the Backtest results list, or an explicit
    integrity alert (Story 2.8 AC 1, 7) -- a repository/integrity error is
    not an empty list, so the list template must be able to tell the two
    apart. gh-133: one extra row is read only to know whether a next page
    exists."""
    paging = {"backtest_page": page, "backtest_has_next": False}
    try:
        activities = repo.list_backtest_activities(
            limit=_BACKTEST_PAGE_SIZE + 1, offset=(page - 1) * _BACKTEST_PAGE_SIZE
        )
    except BacktestIntegrityError as exc:
        return {
            "backtest_activities": (),
            "backtest_activities_error": str(exc),
            **paging,
        }
    paging["backtest_has_next"] = len(activities) > _BACKTEST_PAGE_SIZE
    activities = activities[:_BACKTEST_PAGE_SIZE]
    failed_count = _failed_result_count(repo)
    # gh-434: universe resolution is memoised per distinct key within this
    # request -- one roster read per profile_hash, one runnable-universe
    # read per (profile_hash, start_month). A missing snapshot month only
    # suppresses the whole-universe claim (count-only label), never the
    # render.
    identity_cache: dict[str, dict[str, tuple[str, str]]] = {}
    runnable_cache: dict[tuple[str, str], tuple[str, ...] | None] = {}

    def _identities(profile_hash: str) -> dict[str, tuple[str, str]]:
        if profile_hash not in identity_cache:
            try:
                identity_cache[profile_hash] = _roster_identity_map(repo, profile_hash)
            except BacktestIntegrityError:
                identity_cache[profile_hash] = {}
        return identity_cache[profile_hash]

    def _runnable_ids(profile_hash: str, start_month: str) -> tuple[str, ...] | None:
        key = (profile_hash, start_month)
        if key not in runnable_cache:
            try:
                runnable_cache[key] = tuple(
                    security_id
                    for security_id, _revision in repo.snapshot_member_revisions(
                        profile_hash, start_month
                    )
                )
            except BacktestIntegrityError:
                runnable_cache[key] = None
        return runnable_cache[key]

    def _universe_view(activity: BacktestActivitySummaryV1) -> UniverseViewV1:
        security_ids = activity.universe_security_ids
        if not security_ids or not activity.profile_hash:
            return build_universe_view(None, {})
        return build_universe_view(
            security_ids,
            _identities(activity.profile_hash),
            runnable_ids=_runnable_ids(activity.profile_hash, activity.start_month),
        )

    return {
        "backtest_activities": tuple(
            _BacktestActivityView(
                activity=activity,
                metrics=(
                    backtest_metrics_view(
                        activity.metrics, activity.metric_availability
                    )
                    if activity.metrics is not None
                    and activity.metric_availability is not None
                    else None
                ),
                universe=_universe_view(activity),
            )
            for activity in activities
        ),
        "backtest_activities_error": None,
        "backtest_failed_count": failed_count,
        **paging,
    }


def _page_number(raw: str | None) -> int:
    """Parse a 1-based ``?page=`` value, falling back to 1 when invalid."""
    try:
        page = int(raw or "1")
    except ValueError:
        return 1
    return page if 1 <= page <= _MAX_BACKTEST_PAGE else 1


def _initialization_context(
    repo: BacktestRepository, **extra: object
) -> dict[str, object]:
    context: dict[str, object] = {
        **_coverage_context(repo),
        **_profile_context(repo),
        "initialization_history": _initialization_history(repo),
        "max_month": (date.today().replace(day=1) - timedelta(days=1)).strftime(
            "%Y-%m"
        ),
        "values": {"start_month": "", "end_month": ""},
        "errors": {},
        "message": None,
        "profile_delta": None,
        **extra,
    }
    profile = context.get("profile")
    if isinstance(profile, SnapshotProfileV1):
        try:
            context["profile_delta"] = profile_delta_projection(
                repo, profile.profile_hash
            )
        except BacktestIntegrityError:
            context["profile_delta"] = None
    return context


def _strategy_manager_context(
    repo: BacktestRepository,
    *,
    prices: HistoricalPriceRepository,
    experiments: StrategyExperimentService,
    setup_required: bool,
    ready_count: int,
    coverage_ready: bool,
    setup_notice: str | None,
    activated_at: datetime | None,
) -> dict[str, object]:
    """Context for the main Strategy Manager view only -- unlike
    ``_initialization_context``, this never queries ``list_strategy_jobs()``
    or ``list_backtest_activities()``'s verified-complete Metrics rebuild
    for the unrelated Historical Initialization sub-view/submit handler,
    which render neither."""
    try:
        active = repo.active_snapshot_profile()
    except BacktestIntegrityError as exc:
        active = None
        profile_context = {
            "profile": None,
            "qualification_available": False,
            "qualification_reason": str(exc),
        }
    else:
        profile_context = _profile_context(repo, active=active)
    active_profile_configured = active is not None
    try:
        outcome_summary = StrategyOutcomeService(repo, prices).build_summary()
    except Exception:  # noqa: BLE001
        logger.warning("Strategy outcome summary unavailable", exc_info=True)
        outcome_summary = None
    try:
        pending_experiments = experiments.pending_details(limit=1)
    except Exception:  # noqa: BLE001
        logger.warning("Pending Strategy experiment unavailable", exc_info=True)
        pending_experiments = ()
    return {
        **_coverage_context(repo),
        **profile_context,
        "backtest_failed_count": _failed_result_count(repo),
        "outcome_summary": outcome_summary,
        "agent_outcome": None,
        "selected_evidence_handle": "",
        "selected_result_id": "",
        "pending_experiment_detail": (
            pending_experiments[0] if pending_experiments else None
        ),
        "setup_required": setup_required,
        "active_profile_configured": active_profile_configured,
        "ready_count": ready_count,
        "primary_cta": _primary_cta(
            setup_required=setup_required,
            coverage_ready=coverage_ready,
            ready_count=ready_count,
        ),
        "setup_notice": setup_notice,
        "activated_at": activated_at,
    }


def _failed_result_count(repo: BacktestRepository) -> int:
    """Count Results with a current failed verdict for the landing link
    (gh-131); a read failure hides the link rather than the landing."""
    try:
        return repo.failed_backtest_result_count()
    except Exception:  # noqa: BLE001 - the link is decoration
        logger.warning("Failed Result count unavailable", exc_info=True)
        return 0


def _validate_months(start_month: str, end_month: str) -> dict[str, str]:
    errors: dict[str, str] = {}
    for field, value in (("start_month", start_month), ("end_month", end_month)):
        if (
            len(value) != 7
            or not value.isascii()
            or value[4:5] != "-"
            or not value[:4].isdigit()
            or not value[5:].isdigit()
        ):
            errors[field] = "Use a fully closed month in YYYY-MM format."
            continue
        try:
            TradingCalendar.months_inclusive(value, value)
        except ValueError:
            errors[field] = "Use a valid calendar month in YYYY-MM format."
    if not errors:
        current_month = date.today().strftime("%Y-%m")
        if start_month >= current_month:
            errors["start_month"] = "Choose a completed historical month."
        if end_month >= current_month:
            errors["end_month"] = "Choose a completed historical month."
        if start_month > end_month:
            errors["end_month"] = "End month must be on or after start month."
    return errors


def _reset_warning_context(
    backtest: BacktestRepository, bootstrap: StrategyBootstrapService
) -> dict[str, object]:
    """Reset-pending warning details for the setup confirmation page.

    Setup silently reactivates a new snapshot profile (discarding the old
    one's built snapshots) whenever code/detector versions have drifted from
    the active profile. Surface that up front so confirming setup isn't a
    surprise data-loss step.
    """
    if not bootstrap.reset_pending():
        return {"reset_pending": False}
    active = backtest.active_snapshot_profile()
    coverage = None
    if active is not None:
        try:
            coverage = backtest.snapshot_coverage(active.profile_hash)
        except BacktestIntegrityError:
            coverage = None
    return {
        "reset_pending": True,
        "reset_snapshot_count": coverage.snapshot_count if coverage else 0,
        "reset_earliest_month": coverage.earliest_month if coverage else None,
        "reset_latest_month": coverage.latest_month if coverage else None,
    }


def _form_error_status(request: Request) -> int:
    """Let HTMX swap validation fragments while preserving HTTP semantics."""
    return 200 if is_htmx_request(request) else 422


@router.get("/partials/strategies", response_class=HTMLResponse)
@router.get("/strategy-manager", response_class=HTMLResponse)
def strategy_manager(
    request: Request,
    backtest: BacktestDep,
    prices: PricesDep,
    experiments: ExperimentDep,
    readiness: ReadinessDep,
    bootstrap: BootstrapDep,
    setup: str | None = None,
) -> HTMLResponse:
    started = perf_counter()
    if getattr(request.app.state, "strategy_preparation", "ready") == "failed":
        error = (
            "Startup verification could not validate snapshot coverage. "
            "Strategy actions are paused until the historical evidence is repaired."
        )
        return template_response(
            request,
            "_strategies.html",
            {
                "coverage": None,
                "coverage_error": error,
                "profile": None,
                "qualification_available": False,
                "qualification_reason": error,
                "backtest_failed_count": 0,
                "outcome_summary": None,
                "agent_outcome": None,
                "selected_evidence_handle": "",
                "selected_result_id": "",
                "pending_experiment_detail": None,
                "setup_required": False,
                "active_profile_configured": True,
                "ready_count": 0,
                "primary_cta": _READINESS_CTA,
                "setup_notice": None,
                "activated_at": None,
            },
        )
    try:
        ready_count, coverage_ready = _readiness_progress(readiness.evaluate())
        setup_required = bootstrap.is_setup_required()
    except Exception:  # noqa: BLE001
        # gh-396: the landing must still render when a prerequisite is in
        # integrity_error or a readiness/bootstrap read raises -- mirror
        # the pre-gh-396 setup gate and show no progress.
        logger.warning(
            "Strategy Manager readiness/bootstrap state unavailable", exc_info=True
        )
        ready_count, coverage_ready = 0, False
        try:
            setup_required = backtest.active_snapshot_profile() is None
        except BacktestIntegrityError:
            setup_required = True
    setup_notice: str | None = None
    activated_at: datetime | None = None
    if setup in _SETUP_NOTICES and not setup_required:
        try:
            already, activated_at = bootstrap.is_already_set_up()
        except Exception:  # noqa: BLE001
            already, activated_at = False, None
        if already:
            setup_notice = "already"
        else:
            activated_at = None
    context = _strategy_manager_context(
        backtest,
        prices=prices,
        experiments=experiments,
        setup_required=setup_required,
        ready_count=ready_count,
        coverage_ready=coverage_ready,
        setup_notice=setup_notice,
        activated_at=activated_at,
    )
    response = template_response(request, "_strategies.html", context)
    logger.info(
        "Strategy Manager tab rendered in %.1fms",
        (perf_counter() - started) * 1_000,
    )
    return response


_ASK_PANEL = "_strategy_ask.html"


@router.post(
    "/strategy-manager/insights",
    response_class=HTMLResponse,
    dependencies=[Depends(require_local_or_token)],
)
def strategy_manager_insights(
    request: Request,
    backtest: BacktestDep,
    service: AgentInsightsDep,
    launch: LaunchDep,
    refresh: bool = Form(False),
) -> HTMLResponse:
    """Generate cited insights only after an explicit user submission."""
    return template_response(
        request,
        _ASK_PANEL,
        _insights_panel_context(backtest, service, launch, refresh=refresh),
    )


def _insights_panel_context(
    backtest: BacktestRepository,
    service: StrategyManagerInsightsService,
    launch: BacktestLaunchService,
    *,
    refresh: bool,
) -> dict[str, object]:
    """Run the existing insights prompt over all latest results."""
    summary = StrategyOutcomeService(backtest).build_summary()
    outcome = service.generate_insights(summary, refresh=refresh)
    handoffs, handoffs_unavailable = _experiment_handoffs(
        backtest, launch, summary, outcome
    )
    return {
        "outcome_summary": summary,
        "agent_outcome": outcome,
        "experiment_handoffs": handoffs,
        "experiment_handoffs_unavailable": handoffs_unavailable,
        "selected_result_id": "",
        "submitted_question": "",
    }


def _experiment_handoffs(
    backtest: BacktestRepository,
    launch: BacktestLaunchService,
    summary: StrategyOutcomeSummaryV1,
    outcome: StrategyManagerAgentOutcomeV1,
) -> tuple[dict[int, str], bool]:
    """Map hypothesis index to a GH-15 draft-form link; read-only, never drafts.

    The flag is True when eligibility could not be decided for some hypothesis,
    so the panel says the link is unavailable rather than calling it research-only.
    """
    if outcome.report is None or not outcome.report.hypotheses:
        return {}, False
    try:
        baseline_ids = frozenset(o.id for o in backtest.strategy_experiment_baselines())
        strategies = {s.strategy_id: s for s in launch.discover().strategies}
    except Exception:  # noqa: BLE001 - no handoff offered when state is unknown
        logger.warning("Strategy experiment handoff unavailable", exc_info=True)
        return {}, True
    links: dict[int, str] = {}
    unavailable = False
    for index, claim in enumerate(outcome.report.hypotheses):
        try:
            url = handoff_url(
                claim,
                summary.runs,
                baseline_ids=baseline_ids,
                strategies=strategies,
                declared=_strategy_question_context,
            )
        except Exception:  # noqa: BLE001 - one bad claim must not fail the panel
            logger.warning("Strategy experiment handoff failed", exc_info=True)
            unavailable = True
            continue
        if url:
            links[index] = url
    return links, unavailable


def _strategy_question_context(
    row: OutcomeRunV1, strategy: StrategyDescriptorV1
) -> StrategyQuestionContextV1 | None:
    """Bind Q&A to the latest verified parameters accepted by current code."""
    if (
        row.strategy_id != strategy.strategy_id
        or row.strategy_api_version != strategy.api_version
        or not strategy.accepts_source_digest(row.strategy_source_digest)
    ):
        return None
    raw_parameters = row.parameters
    declared: list[StrategyInsightParameterV1] = []
    values: dict[str, JsonValue] = {}
    for parameter in strategy.parameters:
        if (
            parameter.name == strategy.universe.parameter
            or not is_shareable_strategy_parameter(parameter.name)
        ):
            continue
        value = raw_parameters.get(parameter.name)
        if (
            type(value) not in (str, int, float, bool)
            or (isinstance(value, str) and len(value) > 256)
            or (isinstance(value, float) and not math.isfinite(value))
        ):
            continue
        declared.append(StrategyInsightParameterV1(name=parameter.name, value=value))
        values[parameter.name] = cast(JsonValue, value)
    validated = validate_strategy_parameters(
        strategy.parameters, values, apply_defaults=False
    )
    if isinstance(validated, tuple):
        return None
    return StrategyQuestionContextV1(
        strategy_id=strategy.strategy_id,
        strategy_api_version=strategy.api_version,
        declared_parameters=tuple(declared[:64]),
    )


@router.post(
    "/strategy-manager/copilot/ask",
    response_class=HTMLResponse,
    dependencies=[Depends(require_local_or_token)],
)
def strategy_manager_copilot_ask(
    request: Request,
    backtest: BacktestDep,
    launch: LaunchDep,
    service: AgentInsightsDep,
    question: str = Form(..., max_length=500),
    result_id: str = Form(..., min_length=1, max_length=200),
) -> HTMLResponse:
    """Answer one bounded question about one locally selected verified Strategy."""
    if not question.strip():
        raise HTTPException(status_code=422, detail="question is required")
    return template_response(
        request,
        _ASK_PANEL,
        _question_panel_context(backtest, launch, service, question, result_id),
    )


@router.post(
    "/strategy-manager/ask",
    response_class=HTMLResponse,
    dependencies=[Depends(require_local_or_token)],
)
def strategy_manager_ask(
    request: Request,
    backtest: BacktestDep,
    launch: LaunchDep,
    service: AgentInsightsDep,
    question: str = Form("", max_length=500),
    result_id: str = Form("", max_length=200),
    refresh: bool = Form(False),
) -> HTMLResponse:
    """The one Ask Claude box (gh-131), routed to the existing prompts.

    No selected result means "all latest results" and runs the insights
    prompt, which takes no question, so a typed question there sends
    nothing. Refresh always re-runs the insights prompt. A selected result
    runs the question prompt; a blank question there sends nothing. Every
    outcome renders the panel (200) so htmx always swaps it.
    """
    if refresh or (not result_id and not question.strip()):
        context = _insights_panel_context(backtest, service, launch, refresh=refresh)
    elif not result_id or not question.strip():
        context = _ask_notice(
            backtest,
            result_id,
            question,
            "Choose one strategy under About to ask a question."
            if question.strip()
            else "Type a question about the selected strategy.",
        )
    else:
        try:
            context = _question_panel_context(
                backtest, launch, service, question, result_id
            )
        except HTTPException as exc:
            if exc.status_code != 409:
                raise
            context = _ask_notice(
                backtest,
                "",
                question,
                "The selected result is no longer available; choose another.",
            )
    return template_response(request, _ASK_PANEL, context)


def _ask_notice(
    backtest: BacktestRepository, result_id: str, question: str, notice: str
) -> dict[str, object]:
    """Re-render the Ask box with a notice and no model request."""
    return {
        "outcome_summary": StrategyOutcomeService(backtest).build_summary(),
        "agent_outcome": None,
        "selected_result_id": result_id,
        "submitted_question": question,
        "copilot_unavailable": f"{notice} No model request was sent.",
    }


def _question_panel_context(
    backtest: BacktestRepository,
    launch: BacktestLaunchService,
    service: StrategyManagerInsightsService,
    question: str,
    result_id: str,
) -> dict[str, object]:
    """Run the existing question prompt about one verified result.

    Raises 409 when the selected result left the outcome summary.
    """
    summary = StrategyOutcomeService(backtest).build_summary()
    row = next((item for item in summary.runs if item.run_id == result_id), None)
    if row is None:
        service.record_unavailable_question(
            summary,
            question=question,
            reason="evidence_unavailable",
        )
        raise HTTPException(
            status_code=409, detail="selected Strategy evidence is no longer available"
        )
    context: dict[str, object] = {
        "outcome_summary": summary,
        "agent_outcome": None,
        "selected_result_id": row.run_id,
        "submitted_question": question,
        "copilot_unavailable": None,
    }
    try:
        discovery = launch.discover()
    except Exception:  # noqa: BLE001 - catalog failure must never trigger a model call
        logger.warning("Strategy catalog unavailable for evidence Q&A", exc_info=True)
        service.record_unavailable_question(
            summary,
            question=question,
            reason="strategy_discovery_unavailable",
        )
        context["copilot_unavailable"] = (
            "The current Strategy catalog is unavailable, so no model request was sent."
        )
        return context
    strategy = next(
        (item for item in discovery.strategies if item.strategy_id == row.strategy_id),
        None,
    )
    strategy_context = (
        None if strategy is None else _strategy_question_context(row, strategy)
    )
    if strategy_context is None:
        service.record_unavailable_question(
            summary,
            question=question,
            reason="strategy_source_mismatch",
        )
        context["copilot_unavailable"] = (
            "The current Strategy definition does not match this verified "
            "result, so no model request was sent."
        )
        return context
    context["agent_outcome"] = service.ask(
        summary,
        question=question,
        strategy=strategy_context,
    )
    return context


# ---------------------------------------------------------------------------
# Story 4.3: Bootstrap setup
# ---------------------------------------------------------------------------


@router.get("/strategy-manager/setup", response_class=HTMLResponse)
def strategy_setup(
    request: Request,
    backtest: BacktestDep,
    bootstrap: BootstrapDep,
) -> Response:
    """Show the setup confirmation form, or redirect to the landing banner
    when setup is not required (gh-396 -- no standalone dead-end page).

    ``is_already_set_up()`` is the exact logical negation of
    ``is_setup_required()`` for an active profile, so "not required"
    always means "already set up" here."""
    try:
        bootstrap_jobs = [
            job
            for job in backtest.list_strategy_jobs()
            if job.job_type is StrategyJobType.BOOTSTRAP and job.deleted_at is None
        ]
    except BacktestIntegrityError:
        logger.warning("Bootstrap job scan unavailable for setup GET", exc_info=True)
        bootstrap_jobs = []
    if bootstrap_jobs:
        newest = max(bootstrap_jobs, key=lambda job: job.enqueue_seq)
        if newest.status in _BOOTSTRAP_ACTIVITY_STATUSES:
            return RedirectResponse(
                f"/strategy-manager/activities/{newest.id}", status_code=303
            )
    if not bootstrap.is_setup_required():
        return RedirectResponse("/strategy-manager?setup=already", status_code=303)
    return template_response(
        request,
        "_strategy_setup.html",
        {
            "setup_required": True,
            "is_fixture": bootstrap.is_fixture,
            "idempotency_key": str(uuid4()),
            **_reset_warning_context(backtest, bootstrap),
        },
    )


@router.post(
    "/strategy-manager/setup",
    dependencies=[Depends(require_local_or_token)],
)
def submit_strategy_setup(
    request: Request,
    backtest: BacktestDep,
    bootstrap: BootstrapDep,
    idempotency_key: Annotated[str | None, Form()] = None,
    confirm_reset: Annotated[bool, Form()] = False,
) -> Response:
    """Enqueue one bootstrap job, redirect to activity."""
    if idempotency_key is None:
        return template_response(
            request,
            "_strategy_setup.html",
            {
                "setup_required": True,
                "already_set_up": False,
                "is_fixture": bootstrap.is_fixture,
                "idempotency_key": str(uuid4()),
                "error": "Enter a valid setup submission.",
                **_reset_warning_context(backtest, bootstrap),
            },
            status_code=422,
        )
    if bootstrap.reset_pending() and not confirm_reset:
        return template_response(
            request,
            "_strategy_setup.html",
            {
                "setup_required": True,
                "already_set_up": False,
                "is_fixture": bootstrap.is_fixture,
                "idempotency_key": idempotency_key,
                "error": "Confirm the reset before setup can discard the "
                "existing snapshots.",
                **_reset_warning_context(backtest, bootstrap),
            },
            status_code=422,
        )
    try:
        job = bootstrap.start_setup(
            BootstrapSubmissionV1(idempotency_key=idempotency_key)
        )
    except ValidationError:
        return template_response(
            request,
            "_strategy_setup.html",
            {
                "setup_required": True,
                "already_set_up": False,
                "is_fixture": bootstrap.is_fixture,
                "idempotency_key": str(uuid4()),
                "error": "Enter a valid setup submission.",
                **_reset_warning_context(backtest, bootstrap),
            },
            status_code=422,
        )
    except StrategyBootstrapAlreadySetUp:
        return RedirectResponse("/strategy-manager?setup=already", status_code=303)
    except StrategyJobConflict:
        return template_response(
            request,
            "_strategy_setup.html",
            {
                "setup_required": True,
                "already_set_up": False,
                "is_fixture": bootstrap.is_fixture,
                "idempotency_key": idempotency_key,
                "error": "Unable to submit setup. Please try again.",
                **_reset_warning_context(backtest, bootstrap),
            },
            status_code=422,
        )
    return RedirectResponse(f"/strategy-manager/activities/{job.id}", status_code=303)


# ---------------------------------------------------------------------------
# Story 4.4: Readiness & diagnostics
# ---------------------------------------------------------------------------


@router.get("/strategy-manager/readiness", response_class=HTMLResponse)
def strategy_readiness(
    request: Request,
    backtest: BacktestDep,
    readiness: ReadinessDep,
    section: str | None = None,
) -> HTMLResponse:
    """Show readiness prerequisite rows (read-only).

    ``section=advanced`` (the diagnostics deep link) expands the
    Advanced / troubleshooting disclosure on load."""
    result = readiness.evaluate()
    return template_response(
        request,
        "_strategy_readiness.html",
        {
            "readiness": result,
            "regime_benchmark": readiness.regime_benchmark_status(),
            "profile_delta": readiness.profile_delta(),
            "open_advanced": section == "advanced",
        },
    )


@router.get("/strategy-manager/diagnostics", response_class=HTMLResponse)
def strategy_diagnostics(request: Request) -> Response:
    """Diagnostics folded into Readiness (gh-396); keep the deep link alive
    so recovery links and bookmarks never 404."""
    return RedirectResponse(
        "/strategy-manager/readiness?section=advanced", status_code=303
    )


# ---------------------------------------------------------------------------
# Story 4.5: Universe selection
# ---------------------------------------------------------------------------


@router.get(
    "/strategy-manager/configuration/universe",
    response_class=HTMLResponse,
)
def universe_selector(
    request: Request,
    backtest: BacktestDep,
    q: str = "",
    security_ids: list[str] | None = None,
    whole_universe: str | None = None,
) -> HTMLResponse:
    """Return universe selector partial with roster securities.

    ``whole_universe`` reflects the caller's *current* toggle state so
    search-as-you-type re-renders preserve it rather than resetting to
    the fresh-load default.
    """
    active = backtest.active_snapshot_profile()
    securities: list[tuple[str, str, str, str]] = []
    if active is not None:
        securities = backtest.roster_member_identities(active.profile_hash)
    return template_response(
        request,
        "_universe_selector.html",
        {
            "securities": securities,
            "search_query": q,
            "selected_security_ids": frozenset(security_ids or ()),
            "whole_universe": _is_truthy_flag(whole_universe),
            "profile_hash": (active.profile_hash if active is not None else ""),
            "activation_seq": (active.activation_seq if active is not None else 0),
        },
    )


@router.get("/strategy-manager/initialization", response_class=HTMLResponse)
def historical_initialization(request: Request, backtest: BacktestDep) -> Response:
    return template_response(
        request, "_historical_initialization.html", _initialization_context(backtest)
    )


@router.post(
    "/strategy-manager/initialization",
    response_class=HTMLResponse,
    dependencies=[Depends(require_local_or_token)],
)
def submit_initialization(
    request: Request,
    backtest: BacktestDep,
    jobs: JobsDep,
    start_month: Annotated[str, Form()] = "",
    end_month: Annotated[str, Form()] = "",
    mode: Annotated[str, Form()] = "update",
) -> Response:
    if mode not in {"update", "rebuild"}:
        context = _initialization_context(
            backtest, values={"start_month": start_month, "end_month": end_month}
        )
        return template_response(
            request,
            "_historical_initialization.html",
            {**context, "errors": {"form": "Unknown preparation mode."}},
            status_code=_form_error_status(request),
        )
    context = _initialization_context(
        backtest, values={"start_month": start_month, "end_month": end_month}
    )
    errors = _validate_months(start_month, end_month)
    profile = context["profile"]
    if profile is None:
        errors["form"] = str(context["qualification_reason"])
    elif not context["qualification_available"]:
        errors["form"] = str(context["qualification_reason"])
    if errors:
        return template_response(
            request,
            "_historical_initialization.html",
            {**context, "errors": errors},
            status_code=_form_error_status(request),
        )
    try:
        active_profile = cast(SnapshotProfileV1, profile)
        readiness = backtest.interval_readiness(
            active_profile.profile_hash, start_month, end_month
        )
        if readiness.no_op:
            return template_response(
                request,
                "_historical_initialization.html",
                {
                    **context,
                    "message": "Coverage is already Ready for the requested period.",
                },
            )
        result = jobs.enqueue_initialization(
            InitializationSubmissionV1(
                profile_hash=active_profile.profile_hash,
                requested_start=start_month,
                requested_end=end_month,
                calendar_dataset_version=active_profile.calendar_dataset_version,
                mode=mode,
            )
        )
    except (BacktestIntegrityError, StrategyJobConflict, ValueError) as exc:
        return template_response(
            request,
            "_historical_initialization.html",
            {**context, "errors": {"form": str(exc)}},
            status_code=_form_error_status(request),
        )
    if result.no_op:
        return template_response(
            request,
            "_historical_initialization.html",
            {
                **context,
                "message": "Coverage is already Ready for the requested period.",
            },
        )
    return RedirectResponse(
        f"/strategy-manager/activities/{result.job.id}", status_code=303
    )


# ---------------------------------------------------------------------------
# Story 2.7: Strategy configuration + launch
# ---------------------------------------------------------------------------

_PARAM_FIELD_PREFIX = "param__"
_INTEGER_RE = re.compile(r"-?[0-9]+")
_NUMBER_RE = re.compile(r"-?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)")
_INDEX_RE = re.compile(r"[0-9]+")
_FALSY_FLAG_VALUES = frozenset({"false", "0", "off", "no"})


def _is_truthy_flag(raw: str | None) -> bool:
    """Parse a submitted boolean-flag string, not just its presence.

    A checked HTML checkbox only ever sends its ``value`` (never a
    literal ``"false"``), but ``bool(raw)`` is still wrong for any raw
    string input -- ``bool("false")`` is ``True`` in Python. Treat a
    present-but-falsy-looking value as off so hand-built query strings
    or a future hidden-fallback-input pattern behave correctly.
    """
    return raw is not None and raw.strip().lower() not in _FALSY_FLAG_VALUES | {""}


_FIXED_FORM_FIELDS = frozenset(
    {
        "strategy_id",
        "profile_hash",
        "activation_seq",
        "start_month",
        "end_month",
        "base_currency",
        "starting_capital",
        "idempotency_key",
        "security_ids",
        "whole_universe",
        # Search-only UI state from the universe selector. It is submitted
        # because the selector lives inside the launch form, but it is not
        # part of the durable backtest command.
        "q",
    }
)


def _configuration_context(
    launch: BacktestLaunchService,
    backtest_repo: BacktestRepository,
    **extra: object,
) -> dict[str, object]:
    recall = bool(extra.pop("recall", False))
    view = launch.configuration()
    selected_id = cast(str | None, extra.get("selected_strategy_id"))
    if selected_id is None and view.strategies:
        selected_id = view.strategies[0].strategy_id
    selected = next(
        (item for item in view.strategies if item.strategy_id == selected_id), None
    )
    extra.setdefault("idempotency_key", str(uuid4()))
    # Default the "whole universe" toggle to on for a genuinely fresh
    # render; the POST-error re-render path passes the submitted state
    # explicitly via ``extra`` so it round-trips instead of resetting.
    extra.setdefault("whole_universe", True)
    enum_options, enum_default_tokens = _enum_form_context(selected)
    period_options: tuple[tuple[object, tuple[str, ...]], ...] = ()
    if view.coverage is not None:
        period_options = tuple(
            (
                interval,
                TradingCalendar.months_inclusive(
                    interval.start_month, interval.end_month
                ),
            )
            for interval in view.coverage.intervals
        )
    # Story 4.5: universe selector data
    active = backtest_repo.active_snapshot_profile()
    securities: list[tuple[str, str, str, str]] = []
    if active is not None:
        securities = backtest_repo.roster_member_identities(active.profile_hash)
    reference_rows = getattr(backtest_repo, "reference_identity_rows", None)
    reference_benchmarks = reference_rows() if callable(reference_rows) else []
    context: dict[str, object] = {
        "strategies": view.strategies,
        "warnings": view.warnings,
        "coverage": view.coverage,
        "coverage_error": view.coverage_error,
        "profile": view.profile,
        "selected": selected,
        "period_options": period_options,
        "enum_options": enum_options,
        "enum_default_tokens": enum_default_tokens,
        "securities": securities,
        "reference_benchmarks": reference_benchmarks,
        "active_profile": active,
        "values": {
            "start_month": "",
            "end_month": "",
            "base_currency": "GBP",
            "starting_capital": "",
        },
        "parameter_values": {},
        "errors": {},
        **extra,
    }
    if recall:
        _apply_recalled_configuration(context, backtest_repo)
    return context


def _recall_parameter_values(
    strategy: StrategyDescriptorV1, remembered: dict[str, object]
) -> dict[str, str]:
    """Project only currently valid persisted parameter values to form text."""
    recalled: dict[str, str] = {}
    for parameter in strategy.parameters:
        if parameter.name not in remembered:
            continue
        value = remembered[parameter.name]
        valid = validate_strategy_parameters(
            (parameter,), {parameter.name: cast(JsonValue, value)}, apply_defaults=False
        )
        if isinstance(valid, tuple):
            continue
        if parameter.type == "boolean":
            recalled[parameter.name] = "true" if value else "false"
        elif parameter.type == "enum":
            token = _enum_token(parameter, value)
            if token is not None:
                recalled[parameter.name] = token
        else:
            recalled[parameter.name] = str(value)
    return recalled


def _enum_form_context(
    strategy: StrategyDescriptorV1 | None,
) -> tuple[dict[str, tuple[tuple[str, str], ...]], dict[str, str]]:
    options: dict[str, tuple[tuple[str, str], ...]] = {}
    defaults: dict[str, str] = {}
    if strategy is None:
        return options, defaults
    for parameter in strategy.parameters:
        if parameter.type != "enum":
            continue
        options[parameter.name] = tuple(
            (str(index), str(candidate))
            for index, candidate in enumerate(parameter.enum_values or ())
        )
        token = _enum_token(parameter, parameter.default)
        if token is not None:
            defaults[parameter.name] = token
    return options, defaults


def _apply_recalled_configuration(
    context: dict[str, object], repo: BacktestRepository
) -> None:
    """Safely overlay the newest completed Result onto a fresh form context."""
    result = repo.latest_completed_backtest_result()
    if result is None:
        return

    strategies = cast(tuple[StrategyDescriptorV1, ...], context["strategies"])
    selected = next(
        (item for item in strategies if item.strategy_id == result.strategy_id), None
    )
    values = cast(dict[str, str], context["values"])
    if result.base_currency in {"GBP", "USD"}:
        values["base_currency"] = result.base_currency
    if result.starting_capital > 0:
        values["starting_capital"] = format(result.starting_capital, "f")

    if selected is None:
        context["selected"] = None
        context["selected_strategy_id"] = None
        context["recall_notice"] = (
            "Your previous Strategy is no longer available. Choose a Strategy to continue."
        )
        return

    context["selected"] = selected
    context["selected_strategy_id"] = selected.strategy_id
    context["enum_options"], context["enum_default_tokens"] = _enum_form_context(
        selected
    )
    context["parameter_values"] = _recall_parameter_values(selected, result.parameters)
    coverage = context["coverage"]
    intervals = getattr(coverage, "intervals", ()) if coverage is not None else ()
    if any(
        interval.start_month
        <= result.start_month
        <= result.end_month
        <= interval.end_month
        for interval in intervals
    ):
        values["start_month"] = result.start_month
        values["end_month"] = result.end_month
        context["recall_notice"] = "Previous completed backtest settings restored."
    else:
        context["recall_notice"] = (
            "Previous settings restored, but its period is no longer ready. Choose a new ready period."
        )


def _enum_token(parameter: StrategyParameterV1, value: object) -> str | None:
    """Return the opaque option-index token matching ``value``, if any --
    the inverse of :func:`_decode_parameter`'s enum branch, used only to
    re-render an already-decoded value (e.g. a declared default)."""
    for index, candidate in enumerate(parameter.enum_values or ()):
        if type(value) is type(candidate) and value == candidate:
            return str(index)
    return None


def _decode_parameter(
    parameter: StrategyParameterV1, raw: str
) -> tuple[JsonValue | None, str | None]:
    """Decode one raw form string into ``parameter``'s exact declared JSON
    scalar type (Story 2.7 AC 6) -- never reinterprets constraints, that
    stays exclusively in ``validate_strategy_parameters``. Returns
    ``(value, None)`` or ``(None, error_message)``.
    """
    if parameter.type == "boolean":
        if raw == "true":
            return True, None
        if raw == "false":
            return False, None
        return None, "Choose true or false."
    if parameter.type == "integer":
        if not _INTEGER_RE.fullmatch(raw):
            return None, "Enter a whole number."
        return int(raw), None
    if parameter.type == "number":
        if not _NUMBER_RE.fullmatch(raw):
            return None, "Enter a decimal number."
        return float(raw), None
    if parameter.type == "string":
        return raw, None
    # "enum": raw is an opaque index token into parameter.enum_values --
    # never the raw text, so "true"/"1"/"1.0"/'"1"' can never collide.
    if not _INDEX_RE.fullmatch(raw):
        return None, "Choose one of the listed options."
    values = parameter.enum_values or ()
    index = int(raw)
    if index >= len(values):
        return None, "Choose one of the listed options."
    return values[index], None


def _decode_launch_form(
    form: FormData, strategy: StrategyDescriptorV1 | None
) -> tuple[
    BacktestLaunchCommandV1 | None, dict[str, str], dict[str, str], dict[str, str]
]:
    """Decode a raw submitted form into a typed launch command.

    Returns ``(command_or_None, raw_values, parameter_raw_values,
    field_errors)``. Duplicate or unknown fields (relative to the fixed
    fields plus the currently-selected Strategy's own declared
    parameters) are rejected rather than silently dropped or overwritten.
    """
    expected = set(_FIXED_FORM_FIELDS)
    if strategy is not None:
        expected |= {f"{_PARAM_FIELD_PREFIX}{p.name}" for p in strategy.parameters}

    errors: dict[str, str] = {}
    counts: dict[str, int] = {}
    for key, _value in form.multi_items():
        counts[key] = counts.get(key, 0) + 1
    form_problems: list[str] = []
    for key, count in counts.items():
        if count > 1 and key != "security_ids":
            form_problems.append(f"{key!r} was submitted more than once.")
        if key not in expected:
            form_problems.append(f"Unknown field submitted: {key!r}.")
    if form_problems:
        errors["form"] = " ".join(form_problems)

    def _get(name: str) -> str:
        value = form.get(name)
        return value if isinstance(value, str) else ""

    strategy_id = _get("strategy_id")
    profile_hash = _get("profile_hash") or None
    start_month = _get("start_month")
    end_month = _get("end_month")
    base_currency_raw = _get("base_currency") or "GBP"
    starting_capital_raw = _get("starting_capital")
    idempotency_key = _get("idempotency_key") or None

    raw_values = {
        "start_month": start_month,
        "end_month": end_month,
        "base_currency": base_currency_raw,
        "starting_capital": starting_capital_raw,
    }

    base_currency: Literal["GBP", "USD"] = "GBP"
    if base_currency_raw not in ("GBP", "USD"):
        errors["base_currency"] = "Choose GBP or USD."
    else:
        base_currency = cast(Literal["GBP", "USD"], base_currency_raw)

    capital: Decimal | None = None
    if not _NUMBER_RE.fullmatch(starting_capital_raw or ""):
        errors["starting_capital"] = "Enter a positive amount, e.g. 10000.00."
    else:
        try:
            capital = Decimal(starting_capital_raw)
        except InvalidOperation:
            errors["starting_capital"] = "Enter a positive amount, e.g. 10000.00."

    parameters: dict[str, JsonValue] = {}
    parameter_raw: dict[str, str] = {}
    if strategy is not None:
        for parameter in strategy.parameters:
            field = f"{_PARAM_FIELD_PREFIX}{parameter.name}"
            if field not in form:
                continue
            submitted = _get(field)
            parameter_raw[parameter.name] = submitted
            value, error = _decode_parameter(parameter, submitted)
            if error is not None:
                errors[field] = error
            else:
                parameters[parameter.name] = cast(JsonValue, value)

    if not strategy_id:
        errors.setdefault("strategy_id", "Choose a Strategy.")
    elif strategy is None:
        # The rendered Strategy is no longer discoverable (e.g. its Skill
        # was removed between form render and submit) -- say so directly
        # rather than letting its now-orphaned param__* fields surface as
        # a confusing pile of "Unknown field submitted" errors instead.
        errors.setdefault(
            "strategy_id",
            "This Strategy is no longer available. Choose a Strategy again.",
        )

    if errors or strategy is None or capital is None:
        return None, raw_values, parameter_raw, errors

    command = BacktestLaunchCommandV1(
        strategy_id=strategy_id,
        rendered_profile_hash=profile_hash,
        start_month=start_month,
        end_month=end_month,
        base_currency=base_currency,
        starting_capital=capital,
        parameters=parameters,
        idempotency_key=idempotency_key,
    )
    return command, raw_values, parameter_raw, errors


@router.get("/strategy-manager/configuration", response_class=HTMLResponse)
def strategy_configuration(
    request: Request,
    launch: LaunchDep,
    backtest: BacktestDep,
    strategy_id: str | None = None,
    reset: str | None = None,
) -> HTMLResponse:
    """Render the launch form: one fresh discovery + coverage projection
    (Story 2.7 AC 1)."""
    context = _configuration_context(
        launch,
        backtest,
        selected_strategy_id=strategy_id,
        recall=reset != "defaults" and strategy_id is None,
    )
    return template_response(request, "_strategy_configuration.html", context)


@router.get("/strategy-manager/configuration/fields", response_class=HTMLResponse)
def strategy_configuration_fields(
    request: Request,
    launch: LaunchDep,
    backtest: BacktestDep,
    strategy_id: str | None = None,
    start_month: str = "",
    end_month: str = "",
    base_currency: str = "GBP",
    starting_capital: str = "",
) -> HTMLResponse:
    """Re-render only the parameter/period section for the selected
    Strategy (htmx partial swap on radio change) -- metadata-driven, no
    Strategy-ID branches (Story 2.7 AC 2).

    The Period/Capital/Currency fields are unrelated to which Strategy is
    selected, so the triggering radio's ``hx-include`` carries their
    currently-entered values through this swap rather than discarding
    them back to blank defaults.
    """
    context = _configuration_context(
        launch,
        backtest,
        selected_strategy_id=strategy_id,
        values={
            "start_month": start_month,
            "end_month": end_month,
            "base_currency": base_currency or "GBP",
            "starting_capital": starting_capital,
        },
        recall=False,
    )
    return template_response(request, "_strategy_configuration_fields.html", context)


@router.post(
    "/strategy-manager/configuration",
    response_class=HTMLResponse,
    dependencies=[Depends(require_local_or_token)],
)
def submit_strategy_configuration(
    request: Request,
    launch: LaunchDep,
    backtest: BacktestDep,
    agent: StrategyManagerDep,
    form: Annotated[FormData, Depends(request_form)],
) -> Response:
    """Validate and launch a Backtest (Story 2.7 AC 6-8).

    422 with a focused, linked error summary on any correctable failure
    (preserving submitted safe values and the selected Strategy); 303 to
    the durable Activity URL only after an accepted enqueue. Never
    persists anything before every validation step has passed.
    """
    submitted_strategy_id = form.get("strategy_id")
    strategy = None
    if isinstance(submitted_strategy_id, str) and submitted_strategy_id:
        strategy = next(
            (
                item
                for item in launch.discover().strategies
                if item.strategy_id == submitted_strategy_id
            ),
            None,
        )
    command, raw_values, parameter_raw, errors = _decode_launch_form(form, strategy)
    # "whole universe" toggle -- rendered back on every response
    # (success or error) so it round-trips through htmx partial swaps.
    submitted_whole_universe = form.get("whole_universe")
    whole_universe = _is_truthy_flag(
        submitted_whole_universe if isinstance(submitted_whole_universe, str) else None
    )

    def submitted_context() -> dict[str, object]:
        """Build the expensive full coverage view only for a re-render.

        A successful submit does not need the configuration page again. In
        particular, it must not verify every historical snapshot once here
        and then verify the requested interval again in ``launch``.
        """
        return _configuration_context(
            launch,
            backtest,
            selected_strategy_id=submitted_strategy_id
            if isinstance(submitted_strategy_id, str)
            else None,
            values=raw_values,
            parameter_values=parameter_raw,
            idempotency_key=form.get("idempotency_key") or str(uuid4()),
            whole_universe=whole_universe,
            recall=False,
        )

    # Story 4.5: validate universe selection
    raw_security_ids: list[str] = [
        v if isinstance(v, str) else v.filename or ""
        for v in form.getlist("security_ids")
    ]
    submitted_profile_hash_raw = form.get("profile_hash")
    submitted_profile_hash = (
        submitted_profile_hash_raw
        if isinstance(submitted_profile_hash_raw, str)
        else ""
    )
    submitted_activation_seq_raw = form.get("activation_seq")
    try:
        submitted_activation_seq = int(
            submitted_activation_seq_raw
            if isinstance(submitted_activation_seq_raw, str)
            else "0"
        )
    except ValueError:
        submitted_activation_seq = 0
    active = backtest.active_snapshot_profile()
    if active is None:
        errors.setdefault("security_ids", "No active profile is configured.")
    else:
        # Stale profile detection
        if (
            active.profile_hash != submitted_profile_hash
            or active.activation_seq != submitted_activation_seq
        ):
            errors.setdefault(
                "security_ids",
                "The active profile has changed. Please reselect securities.",
            )
        elif whole_universe and command is not None:
            # Never trust a client-submitted list of security IDs for
            # whole-universe mode.  A historical snapshot can contain a
            # documented exclusion (for example a newly listed security
            # without the required history), which is a roster member but
            # cannot be sealed as price/action evidence. Resolve runnable
            # members from every month in the requested interval so later
            # point-in-time entrants are included in the selected universe.
            requested_months: tuple[str, ...] = ()
            for field, month in (
                ("start_month", command.start_month),
                ("end_month", command.end_month),
            ):
                try:
                    TradingCalendar.months_inclusive(month, month)
                except CalendarContractError:
                    errors.setdefault(field, "Use a valid calendar month in YYYY-MM.")
            if not ("start_month" in errors or "end_month" in errors):
                if command.start_month > command.end_month:
                    errors.setdefault(
                        "end_month", "End month must be on or after start month."
                    )
                else:
                    requested_months = TradingCalendar.months_inclusive(
                        command.start_month, command.end_month
                    )
            if requested_months:
                try:
                    raw_security_ids = sorted(
                        {
                            security_id
                            for month in requested_months
                            for security_id, _revision in backtest.snapshot_member_revisions(
                                active.profile_hash, month
                            )
                        }
                    )
                except BacktestIntegrityError as exc:
                    errors.setdefault("security_ids", str(exc))
            if (
                not raw_security_ids
                and "start_month" not in errors
                and "end_month" not in errors
            ):
                errors.setdefault(
                    "security_ids",
                    "The selected period has no runnable securities.",
                )
        elif raw_security_ids:
            # Validate all submitted IDs are in the roster
            roster_ids = {
                sid
                for sid, _ps, _mic, _cur in (
                    backtest.roster_member_identities(active.profile_hash)
                )
            }
            unknown = [sid for sid in raw_security_ids if sid not in roster_ids]
            if unknown:
                errors.setdefault(
                    "security_ids",
                    f"Unknown securities: {', '.join(unknown[:5])}",
                )
    if not raw_security_ids and "security_ids" not in errors:
        errors.setdefault("security_ids", "Select at least one security.")
    if errors or command is None:
        return template_response(
            request,
            "_strategy_configuration.html",
            {**submitted_context(), "errors": errors},
            status_code=422,
        )
    # Canonicalize the universe
    try:
        canonical = canonical_run_universe(raw_security_ids)
    except RunUniverseError as exc:
        return template_response(
            request,
            "_strategy_configuration.html",
            {**submitted_context(), "errors": {"security_ids": str(exc)}},
            status_code=422,
        )
    # Bind the universe into the strategy's host-bound parameter
    if strategy is not None and command is not None:
        universe_binding = strategy.bind_universe(canonical)
        merged_params = dict(command.parameters)
        merged_params.update(universe_binding)
        selection = RunUniverseSelectionV1(
            profile_hash=submitted_profile_hash,
            activation_seq=submitted_activation_seq,
            universe_schema=strategy.universe.schema_version,
            universe_mode=strategy.universe.mode,
            universe_parameter=strategy.universe.parameter,
            canonical_security_ids=canonical,
            run_universe_digest=run_universe_digest(
                canonical,
                universe_schema=strategy.universe.schema_version,
                mode=strategy.universe.mode,
                parameter=strategy.universe.parameter,
                profile_hash=submitted_profile_hash,
            ),
        )
        command = replace(
            command, parameters=merged_params, universe_selection=selection
        )
    try:
        result = agent.run(command)
    except BacktestLaunchValidationError as exc:
        field_errors = {error.field: error.message for error in exc.errors}
        return template_response(
            request,
            "_strategy_configuration.html",
            {**submitted_context(), "errors": field_errors},
            status_code=422,
        )
    return RedirectResponse(
        f"/strategy-manager/activities/{result.job.id}", status_code=303
    )


@router.get("/strategy-manager/backtests", response_class=HTMLResponse)
def strategy_backtests(request: Request, backtest: BacktestDep) -> HTMLResponse:
    """Render the standalone Backtest results list (Story 2.8 AC 2, 7)."""
    page = _page_number(request.query_params.get("page"))
    return template_response(
        request,
        "_backtest_results_list.html",
        _backtest_activities_context(backtest, page),
    )


@router.get("/strategies/runs", response_class=HTMLResponse)
def strategies_runs_page(request: Request) -> HTMLResponse:
    """The All runs sub-view of Strategies in the full shell (gh-131, AD-3)."""
    return render_shell(request, "strategies", "runs")


@router.get("/partials/strategies/runs", response_class=HTMLResponse)
def strategies_runs(request: Request, backtest: BacktestDep) -> HTMLResponse:
    """Every Backtest run, 10 per page, from the summary query (AD-9)."""
    page = _page_number(request.query_params.get("page"))
    return templates.TemplateResponse(
        request,
        "_strategies_runs.html",
        _backtest_activities_context(backtest, page),
    )


def _experiment_list_context(
    backtest: BacktestRepository,
    experiments: StrategyExperimentService,
    *,
    baseline_run_id: str = "",
    hypothesis: str = "",
    outcome: object | None = None,
) -> dict[str, object]:
    return {
        "experiments": experiments.list(),
        "baselines": backtest.strategy_experiment_baselines(),
        "attempt_audit": experiments.attempt_audit(),
        "baseline_run_id": baseline_run_id,
        "hypothesis": hypothesis,
        "outcome": outcome,
        "baseline_limit": 25,
    }


@router.get("/strategy-manager/experiments", response_class=HTMLResponse)
def strategy_experiments(
    request: Request,
    backtest: BacktestDep,
    experiments: ExperimentDep,
    baseline_run_id: str = "",
    hypothesis: str = "",
) -> HTMLResponse:
    """Read-only list and draft form; optional query values only prefill it."""
    baseline_run_id = _bounded_prefill(baseline_run_id.strip(), 200)
    return template_response(
        request,
        "_strategy_experiments.html",
        _experiment_list_context(
            backtest,
            experiments,
            baseline_run_id=baseline_run_id,
            hypothesis=_bounded_prefill(hypothesis, 2000),
        ),
    )


def _bounded_prefill(value: str, limit: int) -> str:
    """Drop, rather than truncate, an over-long prefill value."""
    return value if len(value) <= limit else ""


@router.post(
    "/strategy-manager/experiments/draft",
    dependencies=[Depends(require_local_or_token)],
)
def create_strategy_experiment_draft(
    request: Request,
    backtest: BacktestDep,
    experiments: ExperimentDep,
    baseline_run_id: Annotated[str, Form()] = "",
    hypothesis: Annotated[str, Form()] = "",
) -> Response:
    outcome = experiments.draft(baseline_run_id=baseline_run_id, hypothesis=hypothesis)
    if outcome.experiment is not None:
        return RedirectResponse(
            f"/strategy-manager/experiments/{outcome.experiment.id}", status_code=303
        )
    return template_response(
        request,
        "_strategy_experiments.html",
        _experiment_list_context(
            backtest,
            experiments,
            baseline_run_id=baseline_run_id,
            hypothesis=hypothesis,
            outcome=outcome,
        ),
        status_code=_form_error_status(request),
    )


def _experiment_detail_context(
    experiments: StrategyExperimentService,
    experiment_id: str,
    *,
    error: str | None = None,
) -> dict[str, object]:
    return {"detail": experiments.detail(experiment_id), "error": error}


def _experiment_approval_actor(request: Request) -> Literal["local_user", "api_token"]:
    token = config.APP_AUTH_TOKEN()
    if token and request.headers.get("X-Auth-Token") == token:
        return "api_token"
    return "local_user"


@router.get(
    "/strategy-manager/experiments/{experiment_id}", response_class=HTMLResponse
)
def strategy_experiment_detail(
    request: Request, experiments: ExperimentDep, experiment_id: str
) -> Response:
    try:
        context = _experiment_detail_context(experiments, experiment_id)
    except StrategyJobNotFound:
        return Response(status_code=404)
    return template_response(request, "_strategy_experiment_detail.html", context)


@router.post(
    "/strategy-manager/experiments/{experiment_id}/approve",
    dependencies=[Depends(require_local_or_token)],
)
def approve_strategy_experiment(
    request: Request,
    experiments: ExperimentDep,
    experiment_id: str,
    draft_digest: Annotated[str, Form()] = "",
    confirm_approval: Annotated[str | None, Form()] = None,
) -> Response:
    if confirm_approval != "yes":
        try:
            context = _experiment_detail_context(
                experiments,
                experiment_id,
                error="Check the explicit approval box before enqueuing the candidate.",
            )
        except StrategyJobNotFound:
            return Response(status_code=404)
        return template_response(
            request, "_strategy_experiment_detail.html", context, status_code=422
        )
    try:
        experiments.approve(
            experiment_id,
            draft_digest,
            actor=_experiment_approval_actor(request),
        )
    except StrategyJobNotFound:
        return Response(status_code=404)
    except (StrategyJobConflict, ValueError) as exc:
        try:
            context = _experiment_detail_context(
                experiments, experiment_id, error=str(exc)
            )
        except StrategyJobNotFound:
            return Response(status_code=404)
        return template_response(
            request, "_strategy_experiment_detail.html", context, status_code=409
        )
    return RedirectResponse(
        f"/strategy-manager/experiments/{experiment_id}", status_code=303
    )


@router.post(
    "/strategy-manager/experiments/{experiment_id}/discard",
    dependencies=[Depends(require_local_or_token)],
)
def discard_strategy_experiment(
    request: Request,
    experiments: ExperimentDep,
    experiment_id: str,
    draft_digest: Annotated[str, Form()] = "",
) -> Response:
    try:
        experiments.discard(experiment_id, draft_digest)
    except StrategyJobNotFound:
        return Response(status_code=404)
    except StrategyJobConflict as exc:
        try:
            context = _experiment_detail_context(
                experiments, experiment_id, error=str(exc)
            )
        except StrategyJobNotFound:
            return Response(status_code=404)
        return template_response(
            request, "_strategy_experiment_detail.html", context, status_code=409
        )
    return RedirectResponse(
        f"/strategy-manager/experiments/{experiment_id}", status_code=303
    )


#: Story 2.6 AC 9: the Activity route renders a minimal, correct status
#: shell for either job type (no initialization-specific fields leak into
#: a backtest view, and vice versa) -- Stories 2.8/2.9 own list/polling/
#: Result presentation.
_ACTIVITY_TEMPLATES: dict[StrategyJobType, str] = {
    StrategyJobType.BOOTSTRAP: "_bootstrap_activity.html",
    StrategyJobType.PREPARATION: "_preparation_activity.html",
    StrategyJobType.INITIALIZATION: "_initialization_activity.html",
    StrategyJobType.BACKTEST: "_backtest_activity.html",
}


def _backtest_progress(
    run: object, current_month: str | None
) -> dict[str, int | float] | None:
    """Return a safe, one-based view of a running backtest's calendar progress."""
    if current_month is None:
        return None
    start_month = getattr(run, "start_month", None)
    end_month = getattr(run, "end_month", None)
    if not isinstance(start_month, str) or not isinstance(end_month, str):
        return None
    try:
        months = TradingCalendar.months_inclusive(start_month, end_month)
        position = months.index(current_month) + 1
    except (ValueError, IndexError):
        return None
    return {
        "position": position,
        "total": len(months),
        "percentage": position / len(months) * 100,
    }


def _initialization_progress(
    run: object, progress: object | None, created_at: object
) -> dict[str, object] | None:
    start, end = (
        getattr(run, "requested_start", None),
        getattr(run, "requested_end", None),
    )
    if not isinstance(start, str) or not isinstance(end, str):
        return None
    try:
        total = len(TradingCalendar.months_inclusive(start, end))
    except ValueError:
        return None
    committed = int(getattr(progress, "committed_months", 0))
    last_at = getattr(progress, "last_committed_at", None) or created_at
    age = None
    if isinstance(last_at, datetime):
        age = max(0, int((datetime.now(timezone.utc) - last_at).total_seconds()))
    fresh_months = int(getattr(progress, "fresh_months", 0))
    fresh_seconds = float(getattr(progress, "fresh_elapsed_seconds", 0))
    eta = (
        None
        if not fresh_months
        else int(fresh_seconds / fresh_months * max(0, total - committed))
    )
    return {
        "committed": min(committed, total),
        "total": total,
        "percentage": min(committed, total) / total * 100,
        "last_month": getattr(progress, "last_committed_month", None),
        "last_age": age if age is not None else 0,
        "eta": eta,
        "reused_months": int(getattr(progress, "reused_months", 0)),
        "fetched_months": int(getattr(progress, "fetched_months", 0)),
        "partial_months": int(getattr(progress, "partial_months", 0)),
        "reused_securities": int(getattr(progress, "reused_securities", 0)),
        "fetched_securities": int(getattr(progress, "fetched_securities", 0)),
    }


#: gh-593: one label per job type, so every Strategy Manager activity reads
#: the same way in the shared status bar as the scanner and portfolio runs.
_ACTIVITY_LABELS: dict[StrategyJobType, str] = {
    StrategyJobType.BOOTSTRAP: "Strategy Manager setup",
    StrategyJobType.INITIALIZATION: "Preparing historical data",
    StrategyJobType.PREPARATION: "Preparing evidence",
    StrategyJobType.BACKTEST: "Backtest",
}
_ACTIVITY_BAR_STATES: dict[StrategyJobStatus, str] = {
    StrategyJobStatus.QUEUED: "running",
    StrategyJobStatus.RUNNING: "running",
    StrategyJobStatus.COMPLETE: "complete",
    StrategyJobStatus.FAILED: "failed",
    StrategyJobStatus.CANCELLED: "skipped",
}
_ACTIVITY_BAR_ICONS: dict[str, str] = {
    "running": "arrow-repeat",
    "complete": "check-circle-fill",
    "failed": "x-circle-fill",
    "skipped": "dash-circle",
}


def _activity_bar(
    job: StrategyJobV1,
    stage_progress: Sequence[Mapping[str, str]] | None,
    backtest_progress: Mapping[str, object] | None,
    initialization_progress: Mapping[str, object] | None,
) -> dict[str, object]:
    """Build the shared status-bar context for one Strategy Manager job (#593).

    Every activity renders through the same ``.pipeline-status`` component
    the scanner and the portfolio backfill use, so the four bespoke progress
    treatments collapse into one. Month-walking jobs contribute a single
    stage carrying an ``n/total`` count; stage-walking jobs contribute their
    stage strip.
    """
    state = _ACTIVITY_BAR_STATES[job.status]
    suffix = {"complete": " complete", "failed": " failed", "skipped": " cancelled"}
    stages: list[Mapping[str, object]] = []
    if stage_progress is not None:
        stages = list(stage_progress)
    elif initialization_progress is not None:
        stages = [
            {
                "state": state,
                "label": "Months prepared",
                "count": (
                    f"{initialization_progress['committed']}"
                    f"/{initialization_progress['total']}"
                ),
            }
        ]
    elif backtest_progress is not None:
        stages = [
            {
                "state": state,
                "label": "Months",
                "count": (
                    f"{backtest_progress['position']}/{backtest_progress['total']}"
                ),
            }
        ]
    #: Elapsed is decoration, not data: a job shape without usable
    #: timestamps still gets a bar, just without the seconds counter.
    started = getattr(job, "created_at", None)
    updated = getattr(job, "updated_at", None)
    elapsed: float | None = None
    if isinstance(started, datetime) and isinstance(updated, datetime):
        finished = updated if job.status.terminal else datetime.now(timezone.utc)
        elapsed = max(0.0, (finished - started).total_seconds())
    if job.job_type is StrategyJobType.BACKTEST:
        suffix["running"] = " running"  # gh-131: "Backtest running"
    return {
        "state": state,
        "icon": _ACTIVITY_BAR_ICONS[state],
        "label": _ACTIVITY_LABELS[job.job_type] + suffix.get(state, ""),
        "stages": stages,
        "elapsed_seconds": elapsed,
        "error": job.failure_detail if job.status is StrategyJobStatus.FAILED else None,
        "href": f"/strategy-manager/activities/{job.id}",
        "running": not job.status.terminal,
    }


def _activity_context(
    repo: BacktestRepository, service: StrategyJobService, job_id: str
) -> dict[str, object]:
    job = repo.strategy_job(job_id)
    if job.job_type is StrategyJobType.INITIALIZATION:
        run: object = repo.initialization_run(job_id)
    elif job.job_type is StrategyJobType.BOOTSTRAP:
        run = repo.bootstrap_run(job_id)
    elif job.job_type is StrategyJobType.BACKTEST:
        run = repo.strategy_run(job_id)
    elif job.job_type is StrategyJobType.PREPARATION:
        run = repo.preparation_run(job_id)
    else:
        raise StrategyJobNotFound("activity not found")
    #: Story 2.8 AC 3 / Story 2.9: a completed Backtest exposes a named
    #: review destination -- the real standalone Result URL this story
    #: adds, never the Activity shell (which Story 2.9 now redirects away
    #: from for a complete job).
    review_url = (
        f"/strategy-manager/results/{job_id}"
        if job.job_type is StrategyJobType.BACKTEST
        and job.status is StrategyJobStatus.COMPLETE
        else None
    )
    child_id = (
        repo.preparation_child_backtest_id(job_id)
        if job.job_type is StrategyJobType.PREPARATION
        else None
    )
    initialization_progress = (
        _initialization_progress(
            run, repo.initialization_progress(job_id), job.created_at
        )
        if job.job_type is StrategyJobType.INITIALIZATION
        and hasattr(repo, "initialization_progress")
        else None
    )
    #: Progress itself belongs to the pinned status bar (#593); the page
    #: keeps only the detail lines that read alongside it.
    backtest_progress = (
        _backtest_progress(run, job.current_month)
        if job.job_type is StrategyJobType.BACKTEST
        and job.status is StrategyJobStatus.RUNNING
        else None
    )
    return {
        "job": job,
        "run": run,
        "actions": service.legal_actions(job_id).legal_actions,
        "terminal": job.status in _TERMINAL,
        "retry_setup_idempotency_key": (
            str(uuid4())
            if job.job_type is StrategyJobType.BOOTSTRAP
            and job.status is StrategyJobStatus.FAILED
            else None
        ),
        "review_url": review_url,
        "child_url": f"/strategy-manager/activities/{child_id}" if child_id else None,
        "backtest_progress": backtest_progress,
        "initialization_progress": initialization_progress,
    }


def _activity_template(job_type: StrategyJobType) -> str:
    return _ACTIVITY_TEMPLATES[job_type]


#: How long a finished job stays in the tab status bar before the bar clears
#: itself -- long enough to notice an outcome after navigating back, short
#: enough that a stale run never squats at the page foot.
_ACTIVITY_BAR_LINGER = timedelta(seconds=60)


def _live_activity_bar(repo: BacktestRepository) -> dict[str, object] | None:
    """Return the status-bar context for the newest live Strategy job (#593).

    "Live" means still working, or finished within ``_ACTIVITY_BAR_LINGER``
    so its outcome is visible to someone who navigated away mid-run. Deleted
    jobs never surface.
    """
    # ponytail: scans every job row; strategy_jobs is a handful of rows per
    # install. Add a `WHERE deleted_at IS NULL ORDER BY enqueue_seq DESC
    # LIMIT 1` repository query if it ever grows.
    jobs = [job for job in repo.list_strategy_jobs() if job.deleted_at is None]
    if not jobs:
        return None
    job = jobs[-1]
    if (
        job.status.terminal
        and datetime.now(timezone.utc) - job.updated_at > _ACTIVITY_BAR_LINGER
    ):
        return None
    context = _activity_context_for_bar(repo, job)
    return context


def _activity_context_for_bar(
    repo: BacktestRepository, job: StrategyJobV1
) -> dict[str, object]:
    """Assemble one job's bar context without the full activity page load."""
    stage_progress = _stage_progress(job) if job.job_type in STAGE_JOB_TYPES else None
    backtest_progress, initialization_progress = _cached_bar_progress(repo, job)
    return _activity_bar(
        job, stage_progress, backtest_progress, initialization_progress
    )


#: Single-slot ``((job.id, status_version), progress pair)`` cache so the
#: 2 s bar poll does not re-read the run tables while the job is unchanged
#: (#132, AD-2/AD-14). ``_activity_bar`` still runs every poll so elapsed
#: time stays live.
_BarProgress = tuple[Mapping[str, object] | None, Mapping[str, object] | None]
_ACTIVITY_BAR_CACHE: tuple[tuple[str, int], _BarProgress] | None = None
_ACTIVITY_BAR_CACHE_LOCK = threading.Lock()


def _cached_bar_progress(repo: BacktestRepository, job: StrategyJobV1) -> _BarProgress:
    """Return the bar's progress pair, re-read only when the job revision moves.

    A running initialization is never cached: its progress advances without
    a ``status_version`` bump. A failed read is ``(None, None)``, not cached.
    """
    global _ACTIVITY_BAR_CACHE
    bypass = (
        job.job_type is StrategyJobType.INITIALIZATION
        and job.status is StrategyJobStatus.RUNNING
    )
    key = (job.id, job.status_version)
    with _ACTIVITY_BAR_CACHE_LOCK:
        cached = _ACTIVITY_BAR_CACHE
    if not bypass and cached is not None and cached[0] == key:
        return cached[1]
    #: The n/total count is decoration; the run's own state is the point.
    #: A detail row that is missing or unreadable must cost the count, never
    #: the whole bar -- blanking it would read as "nothing is running".
    try:
        pair = _read_bar_progress(repo, job)
    except Exception:  # noqa: BLE001 -- see above; the bar still renders
        logger.warning("activity bar progress unavailable", exc_info=True)
        return None, None
    if not bypass:
        with _ACTIVITY_BAR_CACHE_LOCK:
            _ACTIVITY_BAR_CACHE = (key, pair)
    return pair


def _read_bar_progress(repo: BacktestRepository, job: StrategyJobV1) -> _BarProgress:
    """Read the bar's ``(backtest, initialization)`` progress pair."""
    if job.job_type is StrategyJobType.BACKTEST and job.current_month:
        return _backtest_progress(repo.strategy_run(job.id), job.current_month), None
    if job.job_type is StrategyJobType.INITIALIZATION:
        return None, _initialization_progress(
            repo.initialization_run(job.id),
            repo.initialization_progress(job.id),
            job.created_at,
        )
    return None, None


@router.get("/strategy-manager/activity-status", response_class=HTMLResponse)
def strategy_activity_status_bar(
    request: Request, backtest: BacktestDep
) -> HTMLResponse:
    """Render the Strategy Manager tab's fixed status bar (#593).

    Always renders a root element that owns its own polling cadence, so an
    idle tab picks a newly started run up without the page needing to know
    a job was enqueued.
    """
    try:
        bar = _live_activity_bar(backtest)
    except Exception:  # noqa: BLE001 -- a status bar never breaks the page
        bar = None
    #: Never page-wrapped: this is bar chrome swapped into a fixed
    #: container, not a navigable fragment -- same as /pipeline-status.
    return templates.TemplateResponse(
        request, "_strategy_activity_bar.html", {"activity_bar": bar}
    )


@router.get("/strategy-manager/activities/{job_id}", response_class=HTMLResponse)
def strategy_activity(
    request: Request, job_id: str, backtest: BacktestDep, jobs: JobsDep
) -> Response:
    try:
        context = _activity_context(backtest, jobs, job_id)
        job = cast(StrategyJobV1, context["job"])
        return template_response(request, _activity_template(job.job_type), context)
    except StrategyJobNotFound:
        return HTMLResponse("Run no longer available.", status_code=404)


@router.get("/strategy-manager/activities/{job_id}/status", response_class=HTMLResponse)
def strategy_activity_status(
    request: Request,
    job_id: str,
    backtest: BacktestDep,
    jobs: JobsDep,
    last_seen_version: int = 0,
) -> HTMLResponse:
    try:
        context = _activity_context(backtest, jobs, job_id)
    except StrategyJobNotFound:
        return HTMLResponse("Run no longer available.", status_code=404)
    job = cast(StrategyJobV1, context["job"])
    if (
        not (
            job.job_type is StrategyJobType.INITIALIZATION
            and job.status is StrategyJobStatus.RUNNING
        )
        and job.status_version <= last_seen_version
    ):
        return HTMLResponse("", status_code=204)
    return template_response(request, _activity_template(job.job_type), context)


@router.post(
    "/strategy-manager/activities/{job_id}/cancel",
    response_class=HTMLResponse,
    dependencies=[Depends(require_local_or_token)],
)
def cancel_strategy_job(
    request: Request,
    job_id: str,
    backtest: BacktestDep,
    jobs: JobsDep,
    expected_version: Annotated[int, Form()],
) -> HTMLResponse:
    try:
        jobs.request_cancellation(
            StrategyJobCancellationV1(job_id=job_id, expected_version=expected_version)
        )
        context = _activity_context(backtest, jobs, job_id)
        job = cast(StrategyJobV1, context["job"])
        return template_response(request, _activity_template(job.job_type), context)
    except (StrategyJobConflict, StrategyJobNotFound, ValueError) as exc:
        return HTMLResponse(str(exc), status_code=409)


@router.post(
    "/strategy-manager/activities/{job_id}/restart",
    response_class=HTMLResponse,
    dependencies=[Depends(require_local_or_token)],
)
def restart_strategy_job(
    request: Request,
    job_id: str,
    backtest: BacktestDep,
    jobs: JobsDep,
    expected_version: Annotated[int, Form()],
) -> Response:
    try:
        source = backtest.strategy_job(job_id)
        restart_request = StrategyJobRestartV1(
            source_job_id=job_id,
            expected_version=expected_version,
            idempotency_key=str(uuid4()),
        )
        result = (
            jobs.restart_backtest(restart_request)
            if source.job_type is StrategyJobType.BACKTEST
            else jobs.restart_initialization(restart_request)
        )
        return RedirectResponse(
            f"/strategy-manager/activities/{result.job.id}", status_code=303
        )
    except (StrategyJobConflict, StrategyJobNotFound, ValueError) as exc:
        return HTMLResponse(str(exc), status_code=409)


@router.post(
    "/strategy-manager/activities/{job_id}/delete",
    response_class=HTMLResponse,
    dependencies=[Depends(require_local_or_token)],
)
def delete_initialization(
    request: Request,
    job_id: str,
    backtest: BacktestDep,
    jobs: JobsDep,
    expected_version: Annotated[int, Form()],
) -> HTMLResponse:
    try:
        job_type = backtest.strategy_job(job_id).job_type
        jobs.delete_job(
            StrategyJobDeletionV1(job_id=job_id, expected_version=expected_version)
        )
    except (StrategyJobConflict, StrategyJobNotFound, ValueError) as exc:
        return HTMLResponse(str(exc), status_code=409)
    if job_type is StrategyJobType.BOOTSTRAP:
        return HTMLResponse(
            '<h2 id="setup-history" tabindex="-1">Setup history</h2><p>Run deleted.</p><a href="/strategy-manager/setup" hx-get="/strategy-manager/setup" hx-target="#tab-content" hx-swap="innerHTML">Set up Strategy Manager</a>'
        )
    return HTMLResponse(
        '<h2 id="initialization-history" tabindex="-1">Initialization history</h2><p>Run deleted.</p>'
    )


# ---------------------------------------------------------------------------
# Story 2.9: standalone completed-Backtest Result review + note CAS
# ---------------------------------------------------------------------------


def _roster_identity_map(
    repo: BacktestRepository, profile_hash: str
) -> dict[str, tuple[str, str]]:
    """Return the run's pinned ``security_id -> (provider_symbol, mic)`` map
    for Trade Log label resolution (gh-367), projecting away the currency
    column ``result_presenter`` does not need."""
    return {
        sid: (sym, mic)
        for sid, sym, mic, _ccy in repo.roster_member_identities(profile_hash)
    }


def _corrected_dividends(
    result: BacktestResultV1, identities: Mapping[str, tuple[str, str]]
) -> dict[str, list[date]]:
    """Group the days of corrected dividends by stock."""
    found: dict[str, list[date]] = {}
    for x in result.price_corrections:
        if x.kind == "dividend":
            label = resolve_security_label(x.security_id, identities)
            found.setdefault(label, []).append(x.session)
    return found


def _regime_benchmark_context(result: BacktestResultV1) -> dict[str, object] | None:
    pin = result.regime_benchmark
    if pin is None:
        return None
    return {
        "security_id": pin.security_id,
        "identity_registry_revision": pin.identity_registry_revision,
        "alias_revision": pin.alias_revision,
        "price_revision": pin.price_revision,
        "action_revision": pin.action_revision,
        "evidence_digest": pin.evidence_digest,
        "request_start": pin.request_start,
        "request_end": pin.request_end,
        "session_policy": pin.session_policy,
        "calendar_mic": pin.calendar_mic,
        "calendar_session_table_digest": pin.calendar_session_table_digest,
        "price_plane_policy_version": pin.price_plane_policy_version,
    }


def _result_context(repo: BacktestRepository, run_id: str) -> dict[str, object]:
    """Build the Result page's full context from Story 2.5's aggregate
    alone -- every Metrics/Equity-Curve/Trade-Log/provenance value is
    formatted, never recomputed, by ``result_presenter.py``."""
    try:
        result = repo.backtest_result(run_id, include_candidate_audit_summary=False)
    except StrategyJobNotFound as exc:
        # The caller already confirmed job.status is COMPLETE, so a
        # missing Result row here is a genuine integrity defect (Story
        # 2.8's own "complete job with missing Result is an integrity
        # error" boundary), never a 404/partial render.
        raise BacktestIntegrityError(
            f"backtest result evidence is missing for a complete job: {exc}"
        ) from exc
    coverage = repo.snapshot_coverage(profile_hash=result.profile_hash)
    identities = _roster_identity_map(repo, result.profile_hash)
    # gh-434: the whole-universe flag was never persisted -- reconstruct it
    # by comparing the selection against the runnable universe for the
    # run's own (profile_hash, start_month). A missing snapshot month only
    # degrades the label to count-only; it never fails the render.
    selection = result.universe_selection
    try:
        runnable_ids = tuple(
            security_id
            for security_id, _revision in repo.snapshot_member_revisions(
                result.profile_hash, result.start_month
            )
        )
    except BacktestIntegrityError:
        runnable_ids = None
    universe = build_universe_view(
        None if selection is None else selection.canonical_security_ids,
        identities,
        runnable_ids=runnable_ids,
    )
    candidate_audit_page = None
    candidate_audit_integrity_error = None
    try:
        candidate_audit_page = repo.backtest_result_candidate_audit_page(run_id, page=1)
    except BacktestIntegrityError as exc:
        candidate_audit_integrity_error = str(exc)
    return {
        "run_id": run_id,
        "integrity_error": None,
        "result": result,
        "metrics": metrics_view(result),
        "performance": performance_summary_view(result),
        "metric_display": backtest_metrics_view(
            result.metrics, result.metric_availability
        ),
        "financials": result_financials_view(result),
        "equity_curve_payload": equity_curve_payload(result),
        "initial_basket": initial_basket_view(result, identities),
        "candidate_audit": (
            None
            if candidate_audit_page is None
            else candidate_audit_view(
                candidate_audit_page, identities, result.base_currency
            )
        ),
        "candidate_audit_integrity_error": candidate_audit_integrity_error,
        "trade_log": trade_log_view(result, identities),
        "provenance": provenance_view(result, coverage),
        "regime_benchmark": _regime_benchmark_context(result),
        "note": note_view(result),
        "universe": universe,
        "left_out": [
            (resolve_security_label(x.security_id, identities), x.start, x.end)
            for x in result.left_out_dates
        ],
        "corrections": [
            (resolve_security_label(x.security_id, identities), x)
            for x in result.price_corrections
            if x.kind != "dividend"
        ],
        "dividends": [
            (label, len(days), min(days), max(days))
            for label, days in _corrected_dividends(result, identities).items()
        ],
        "chosen_sources": [
            (resolve_security_label(x.security_id, identities), x)
            for x in result.source_prices
        ],
        "tuning_parameters": tuning_parameters(
            result.parameters,
            None if selection is None else selection.universe_parameter,
        ),
        "submitted_note_text": None,
        "note_error": None,
        "note_conflict": False,
        "note_saved": False,
    }


def _note_context(
    repo: BacktestRepository,
    run_id: str,
    *,
    result: BacktestResultV1 | None = None,
    submitted_text: str | None = None,
    error: str | None = None,
    conflict: bool = False,
    saved: bool = False,
) -> dict[str, object]:
    """Build ``_backtest_note.html``'s context for the guarded POST route.

    ``submitted_text`` -- this request's own just-submitted (unescaped,
    not-yet-persisted) text -- is what the textarea always renders on a
    422/409 retry. The read-state line and hidden expected-version field,
    by contrast, always reflect a fresh read of the current persisted
    Result (never the failed submission), so a Retry naturally carries the
    correct ``expected_note_version`` forward.

    ``result`` lets a caller that already holds a freshly-verified
    ``BacktestResultV1`` (e.g. the successful CAS write's own return
    value) pass it straight through instead of triggering a redundant
    ``backtest_result()`` re-read/re-verification.
    """
    try:
        current = note_view(
            result if result is not None else repo.backtest_result(run_id)
        )
    except (BacktestIntegrityError, StrategyJobNotFound):
        current = None
    return {
        "run_id": run_id,
        "note": current,
        "submitted_note_text": submitted_text,
        "note_error": error,
        "note_conflict": conflict,
        "note_saved": saved,
    }


@router.get("/strategy-manager/results/{run_id}", response_class=HTMLResponse)
def backtest_result_view(
    request: Request, run_id: str, backtest: BacktestDep
) -> Response:
    """Render a completed Backtest's standalone Result page (AC 1).

    Non-complete/non-Backtest jobs redirect to the existing Activity
    shell (never a partial Result render); an unknown ``run_id`` 404s;
    missing/corrupt Result evidence renders an explicit integrity-error
    state with no partial data.
    """
    try:
        job = backtest.strategy_job(run_id)
    except StrategyJobNotFound:
        return HTMLResponse("Backtest result not found.", status_code=404)
    if (
        job.job_type is not StrategyJobType.BACKTEST
        or job.status is not StrategyJobStatus.COMPLETE
    ):
        return RedirectResponse(
            f"/strategy-manager/activities/{run_id}", status_code=303
        )
    try:
        context = _result_context(backtest, run_id)
    except BacktestIntegrityError as exc:
        return template_response(
            request,
            "_backtest_result.html",
            {"run_id": run_id, "integrity_error": str(exc)},
        )
    return template_response(request, "_backtest_result.html", context)


@router.get(
    "/strategy-manager/results/{run_id}/candidate-audit",
    response_class=HTMLResponse,
)
def backtest_candidate_audit_page_view(
    request: Request, run_id: str, backtest: BacktestDep, page: int = 1
) -> Response:
    """Return one bounded candidate-audit page from persisted evidence."""
    try:
        job = backtest.strategy_job(run_id)
    except StrategyJobNotFound:
        return HTMLResponse("Backtest result not found.", status_code=404)
    if (
        job.job_type is not StrategyJobType.BACKTEST
        or job.status is not StrategyJobStatus.COMPLETE
    ):
        return RedirectResponse(
            f"/strategy-manager/activities/{run_id}", status_code=303
        )
    try:
        run = backtest.strategy_run(run_id)
        identities = _roster_identity_map(backtest, run.profile_hash)
        page_data = backtest.backtest_result_candidate_audit_page(run_id, page=page)
        context = {
            "run_id": run_id,
            "candidate_audit": candidate_audit_view(
                page_data, identities, run.base_currency
            ),
            "integrity_error": None,
        }
    except BacktestIntegrityError as exc:
        context = {
            "run_id": run_id,
            "candidate_audit": None,
            "integrity_error": str(exc),
        }
    except StrategyJobNotFound:
        return HTMLResponse("Backtest result not found.", status_code=404)
    except ValueError as exc:
        return HTMLResponse(str(exc), status_code=422)
    return template_response(request, "_backtest_candidate_audit.html", context)


@router.post(
    "/strategy-manager/results/{run_id}/note",
    response_class=HTMLResponse,
    dependencies=[Depends(require_local_or_token)],
)
def submit_backtest_result_note(
    request: Request,
    run_id: str,
    backtest: BacktestDep,
    note: Annotated[str, Form()] = "",
    expected_note_version: Annotated[int, Form()] = 0,
) -> HTMLResponse:
    """Guarded note compare-and-swap (AC 7, 8) -- calls Story 2.5's
    ``update_backtest_result_note`` exactly, retaining the submitted text
    and an explicit error/conflict + Retry on 422/409, never announcing a
    false Saved.
    """
    try:
        result = backtest.update_backtest_result_note(
            run_id, expected_note_version=expected_note_version, note=note
        )
    except ValueError as exc:
        return template_response(
            request,
            "_backtest_note.html",
            _note_context(backtest, run_id, submitted_text=note, error=str(exc)),
            status_code=422,
        )
    except StrategyJobConflict:
        return template_response(
            request,
            "_backtest_note.html",
            _note_context(
                backtest,
                run_id,
                submitted_text=note,
                error=(
                    "This note changed since you loaded it. Retry to save "
                    "your text against the current version."
                ),
                conflict=True,
            ),
            status_code=409,
        )
    except StrategyJobNotFound:
        return template_response(
            request,
            "_backtest_note.html",
            _note_context(
                backtest,
                run_id,
                submitted_text=note,
                error="Backtest result not found.",
            ),
            status_code=404,
        )
    except BacktestIntegrityError as exc:
        # The CAS write itself succeeded, but the post-write re-read
        # (``update_backtest_result_note``'s own ``backtest_result()``
        # call) detected pre-existing corrupt evidence unrelated to the
        # note. Report it explicitly rather than letting it propagate as
        # an unhandled 500 -- the story's own "explicit error, never a
        # false Saved" contract applies here too.
        return template_response(
            request,
            "_backtest_note.html",
            _note_context(
                backtest,
                run_id,
                submitted_text=note,
                error=f"Result evidence needs attention: {exc}",
            ),
            status_code=500,
        )
    return template_response(
        request,
        "_backtest_note.html",
        _note_context(backtest, run_id, result=result, saved=True),
    )


# ---------------------------------------------------------------------------
# Story 3.2: Compare picker -- choose an eligible Result to compare against
# ---------------------------------------------------------------------------


def _reraise_vanished_evidence(exc: StrategyJobNotFound) -> BacktestIntegrityError:
    """Wrap a complete job's vanished Result exactly like ``_result_context``
    does -- a missing Result row for a job already confirmed complete is a
    genuine integrity defect, never a 404/partial render."""
    return BacktestIntegrityError(
        f"backtest result evidence is missing for a complete job: {exc}"
    )


def _compare_integrity_response(
    request: Request, run_id: str, exc: BacktestIntegrityError
) -> HTMLResponse:
    """Render the Compare picker's explicit integrity-error branch --
    the single call site every corrupt-evidence path in this section
    routes through, so none of them can silently diverge."""
    return template_response(
        request,
        "_compare_picker.html",
        {"run_id": run_id, "integrity_error": str(exc)},
    )


def _compare_context(
    repo: BacktestRepository,
    run_id: str,
    *,
    picker_error: str | None = None,
    selected_run_ids: Sequence[str] = (),
) -> dict[str, object]:
    """Build the Compare picker's context: the anchor Result's own
    display fields plus Story 3.1's ``comparison_candidates(run_id)`` --
    a pure read, never a mutation, and the sole candidate-listing call
    (AC 1, 2, 3). No candidate is ever preselected/defaulted here."""
    try:
        anchor = repo.backtest_result(run_id)
    except StrategyJobNotFound as exc:
        raise _reraise_vanished_evidence(exc) from exc
    return {
        "run_id": run_id,
        "integrity_error": None,
        "anchor": anchor,
        "candidates": repo.comparison_candidates(run_id, anchor_result=anchor),
        "picker_error": picker_error,
        "selected_run_ids": frozenset(selected_run_ids),
    }


class _ComparisonSelectionError(ValueError):
    """A user-selected comparison peer failed fresh eligibility checks."""


def _multi_comparison_results(
    repo: BacktestRepository, run_id: str, candidate_run_ids: Sequence[str]
) -> tuple[BacktestResultV1, ...]:
    """Load and revalidate the selected compatible Results for this request.

    The picker candidate list is not trusted as authorization: this request
    reloads each Result and runs the canonical comparison predicate again.
    """
    try:
        anchor = repo.backtest_result(run_id)
    except StrategyJobNotFound as exc:
        raise _reraise_vanished_evidence(exc) from exc

    results = [anchor]
    for candidate_id in candidate_run_ids:
        try:
            candidate = repo.backtest_result(candidate_id)
        except StrategyJobNotFound as exc:
            raise _reraise_vanished_evidence(exc) from exc
        eligibility = _revalidate_eligibility(
            repo,
            run_id,
            candidate_id,
            left_result=anchor,
            right_result=candidate,
        )
        if not eligibility.eligible:
            raise _ComparisonSelectionError(eligibility.detail)
        results.append(candidate)
    return tuple(results)


def _multi_comparison_context(
    repo: BacktestRepository, run_id: str, candidate_run_ids: Sequence[str]
) -> dict[str, object]:
    """Build the chart and metric view-models for verified Results."""
    results = _multi_comparison_results(repo, run_id, candidate_run_ids)
    equity = multi_comparison_equity_payload(results)
    run_views = tuple(
        {
            "result": result,
            "metrics": metrics_view(result),
            "performance": performance_summary_view(result),
            "financials": result_financials_view(result),
            "result_url": f"/strategy-manager/results/{quote(result.run_id)}",
        }
        for result in results
    )
    return {
        "run_id": run_id,
        "candidate_run_ids": tuple(candidate_run_ids),
        "base_currency": results[0].base_currency,
        "runs": run_views,
        "equity_payload": equity,
        "integrity_error": None,
    }


def _revalidate_eligibility(
    repo: BacktestRepository,
    run_id: str,
    candidate_run_id: str,
    *,
    left_result: BacktestResultV1 | None = None,
    right_result: BacktestResultV1 | None = None,
) -> ComparisonEligibilityV1:
    """Revalidate eligibility at submit time (AC 4, 5) -- the sole call
    site for ``is_comparable``; a rendered candidate must never be
    trusted as still-eligible. Mirrors ``_compare_context``'s wrapping
    of a vanished/corrupt Result into an explicit integrity error."""
    try:
        return repo.is_comparable(
            run_id,
            candidate_run_id,
            left_result=left_result,
            right_result=right_result,
        )
    except StrategyJobNotFound as exc:
        raise _reraise_vanished_evidence(exc) from exc


@router.get("/strategy-manager/compare", response_class=HTMLResponse)
def compare_picker(
    request: Request,
    backtest: BacktestDep,
    run_id: str,
    reason: str | None = None,
) -> Response:
    """Render the Compare picker for a completed Backtest Result (Story
    3.2 AC 1-3).

    A non-existent/non-complete/non-Backtest anchor redirects to the
    existing Activity shell, matching the read-only redirect pattern
    Story 2.9's ``backtest_result_view`` already established; corrupt
    anchor evidence (a malformed job row, or a vanished/corrupt Result)
    renders the explicit integrity-error branch instead of raising.

    ``reason`` (Story 3.3) is the optional query param the Comparison
    route's ``303`` redirects an ineligible/stale pair back through --
    when present it populates ``picker_error`` exactly like a failed
    submit's re-render does, so the existing ``role="alert"
    tabindex="-1"`` template branch needs no change.
    """
    try:
        job = backtest.strategy_job(run_id)
        anchor_ready = (
            job.job_type is StrategyJobType.BACKTEST
            and job.status is StrategyJobStatus.COMPLETE
        )
    except StrategyJobNotFound:
        anchor_ready = False
    except BacktestIntegrityError as exc:
        return _compare_integrity_response(request, run_id, exc)
    if not anchor_ready:
        return RedirectResponse(
            f"/strategy-manager/activities/{run_id}", status_code=303
        )
    try:
        context = _compare_context(backtest, run_id)
    except BacktestIntegrityError as exc:
        return _compare_integrity_response(request, run_id, exc)
    if reason:
        context = {**context, "picker_error": reason}
    return template_response(request, "_compare_picker.html", context)


@router.post(
    "/strategy-manager/compare",
    response_class=HTMLResponse,
    dependencies=[Depends(require_local_or_token)],
)
def submit_compare(
    request: Request,
    backtest: BacktestDep,
    run_id: Annotated[str, Form()],
    form: Annotated[FormData, Depends(request_form)],
) -> Response:
    """Guarded Compare submit (AC 4, 5) -- revalidates eligibility via
    ``is_comparable`` on every submit (never trusting a rendered
    candidate), redirecting to Story 3.3's Comparison URL only when
    ``eligible=True``. A missing/malformed/stale/ineligible
    ``candidate_run_ids`` re-renders the picker with a linked error and a
    freshly re-fetched candidate list at 422; a broken anchor surfaces
    the same explicit integrity-error branch the GET route uses. Neither
    the Result, its note, nor its evidence manifest is ever mutated
    here.
    """
    candidate_run_ids = [str(value) for value in form.getlist("candidate_run_ids")]
    if not candidate_run_ids:
        legacy_candidate = form.get("candidate_run_id")
        if legacy_candidate:
            candidate_run_ids = [str(legacy_candidate)]

    duplicate_selection = len(set(candidate_run_ids)) != len(candidate_run_ids)
    if (
        not candidate_run_ids
        or len(candidate_run_ids) > _MAX_COMPARISON_PEERS
        or duplicate_selection
    ):
        if not candidate_run_ids:
            message = "Choose between one and seven compatible Results."
        elif len(candidate_run_ids) > _MAX_COMPARISON_PEERS:
            message = "Choose no more than seven distinct compatible Results."
        else:
            message = "Each selected Result must be different."
        try:
            context = _compare_context(
                backtest,
                run_id,
                picker_error=message,
                selected_run_ids=candidate_run_ids,
            )
        except BacktestIntegrityError as exc:
            return _compare_integrity_response(request, run_id, exc)
        return template_response(
            request, "_compare_picker.html", context, status_code=422
        )

    try:
        _multi_comparison_results(backtest, run_id, candidate_run_ids)
    except BacktestIntegrityError as exc:
        return _compare_integrity_response(request, run_id, exc)
    except _ComparisonSelectionError as exc:
        try:
            context = _compare_context(
                backtest,
                run_id,
                picker_error=str(exc),
                selected_run_ids=candidate_run_ids,
            )
        except BacktestIntegrityError as integrity_exc:
            return _compare_integrity_response(request, run_id, integrity_exc)
        return template_response(
            request, "_compare_picker.html", context, status_code=422
        )
    query = "&".join(
        f"candidate_run_ids={quote(candidate_id, safe='')}"
        for candidate_id in candidate_run_ids
    )
    return RedirectResponse(
        f"/strategy-manager/comparisons?run_id={quote(run_id, safe='')}&{query}",
        status_code=303,
    )


# ---------------------------------------------------------------------------
# Story 3.3: Comparison -- review two eligible Results side by side
# ---------------------------------------------------------------------------


def _multi_comparison_integrity_response(
    request: Request,
    run_id: str,
    candidate_run_ids: Sequence[str],
    exc: BacktestIntegrityError,
) -> HTMLResponse:
    return template_response(
        request,
        "_multi_comparison.html",
        {
            "run_id": run_id,
            "candidate_run_ids": tuple(candidate_run_ids),
            "integrity_error": str(exc),
        },
    )


@router.get("/strategy-manager/comparisons", response_class=HTMLResponse)
def multi_comparison_view(
    request: Request,
    backtest: BacktestDep,
    run_id: str,
    candidate_run_ids: Annotated[list[str] | None, Query()] = None,
) -> Response:
    """Render an indexed growth and drawdown comparison for two to eight
    freshly verified, compatible Results."""
    candidate_run_ids = candidate_run_ids or []
    if (
        not 1 <= len(candidate_run_ids) <= _MAX_COMPARISON_PEERS
        or any(not candidate_id.strip() for candidate_id in candidate_run_ids)
        or len(set(candidate_run_ids)) != len(candidate_run_ids)
        or run_id in candidate_run_ids
    ):
        try:
            context = _compare_context(
                backtest,
                run_id,
                picker_error="Choose between one and seven distinct peer Results.",
                selected_run_ids=candidate_run_ids,
            )
        except BacktestIntegrityError as exc:
            return _compare_integrity_response(request, run_id, exc)
        return template_response(
            request, "_compare_picker.html", context, status_code=422
        )

    try:
        job = backtest.strategy_job(run_id)
        anchor_ready = (
            job.job_type is StrategyJobType.BACKTEST
            and job.status is StrategyJobStatus.COMPLETE
        )
    except StrategyJobNotFound:
        anchor_ready = False
    except BacktestIntegrityError as exc:
        return _multi_comparison_integrity_response(
            request, run_id, candidate_run_ids, exc
        )
    if not anchor_ready:
        return RedirectResponse(
            f"/strategy-manager/activities/{run_id}", status_code=303
        )

    try:
        context = _multi_comparison_context(backtest, run_id, candidate_run_ids)
    except _ComparisonSelectionError as exc:
        return RedirectResponse(
            f"/strategy-manager/compare?run_id={quote(run_id, safe='')}"
            f"&reason={quote(str(exc), safe='')}",
            status_code=303,
        )
    except BacktestIntegrityError as exc:
        return _multi_comparison_integrity_response(
            request, run_id, candidate_run_ids, exc
        )
    return template_response(request, "_multi_comparison.html", context)


def _comparison_integrity_response(
    request: Request, run_id_a: str, run_id_b: str, exc: BacktestIntegrityError
) -> HTMLResponse:
    """Render the Comparison page's explicit integrity-error branch --
    the single call site every corrupt-evidence path in this section
    routes through, mirroring ``_compare_integrity_response``'s shape."""
    return template_response(
        request,
        "_comparison.html",
        {
            "run_id_a": run_id_a,
            "run_id_b": run_id_b,
            "integrity_error": str(exc),
        },
    )


def _comparison_side_context(
    repo: BacktestRepository, run_id: str, *, result: BacktestResultV1 | None = None
) -> dict[str, object]:
    """Build one side of the Comparison page's context: the same Story
    2.9 Metrics/Trade-Log/Provenance formatting ``_result_context`` uses,
    called once per side -- reusing ``result_presenter.py``, never a
    second formatter. Notes stay a standalone-Result (Story 2.9) concern,
    so ``note_view`` is never called here."""
    try:
        result = result if result is not None else repo.backtest_result(run_id)
    except StrategyJobNotFound as exc:
        raise _reraise_vanished_evidence(exc) from exc
    coverage = repo.snapshot_coverage(profile_hash=result.profile_hash)
    identities = _roster_identity_map(repo, result.profile_hash)
    return {
        "run_id": run_id,
        "result": result,
        "metrics": metrics_view(result),
        "performance": performance_summary_view(result),
        "financials": result_financials_view(result),
        "trade_log": trade_log_view(result, identities),
        "provenance": provenance_view(result, coverage),
        "regime_benchmark": _regime_benchmark_context(result),
    }


def _comparison_context(
    repo: BacktestRepository,
    run_id_a: str,
    run_id_b: str,
    *,
    result_a: BacktestResultV1 | None = None,
    result_b: BacktestResultV1 | None = None,
) -> dict[str, object]:
    """Build the Comparison page's full context: both sides' independent
    presenter context (AC 1-4) plus the shared-timeline
    ``comparison_equity_payload`` (AC 3) -- a pure read, never a
    mutation of either Result, its note, or its manifest."""
    side_a = _comparison_side_context(repo, run_id_a, result=result_a)
    side_b = _comparison_side_context(repo, run_id_b, result=result_b)
    equity = comparison_equity_payload(
        cast(BacktestResultV1, side_a["result"]),
        cast(BacktestResultV1, side_b["result"]),
    )
    return {
        "run_id_a": run_id_a,
        "run_id_b": run_id_b,
        "integrity_error": None,
        "a": side_a,
        "b": side_b,
        "comparison_equity_payload": equity,
    }


@router.get(
    "/strategy-manager/comparisons/{run_id_a}/{run_id_b}",
    response_class=HTMLResponse,
)
def comparison_view(
    request: Request, run_id_a: str, run_id_b: str, backtest: BacktestDep
) -> Response:
    """Render two eligible Backtest Results side by side (Story 3.3).

    Eligibility is revalidated fresh via ``is_comparable`` on every load
    -- this route is reachable directly/bookmarked after either Result's
    state has changed, so a stale referring picker/session is never
    trusted. An ineligible pair (including a self-comparison, which
    ``is_comparable`` already rejects) redirects back to the Compare
    picker with the reason. Corrupt/vanished evidence on either side, or
    a divergent shared-timeline equity-curve date sequence, renders this
    page's own explicit integrity-error branch with no partial data --
    read-only end to end, so neither original Result is ever touched and
    both remain independently accessible.
    """
    try:
        eligibility, result_a, result_b = backtest.comparison_results_if_eligible(
            run_id_a, run_id_b
        )
    except StrategyJobNotFound as exc:
        return _comparison_integrity_response(
            request, run_id_a, run_id_b, _reraise_vanished_evidence(exc)
        )
    except BacktestIntegrityError as exc:
        return _comparison_integrity_response(request, run_id_a, run_id_b, exc)
    if not eligibility.eligible:
        return RedirectResponse(
            f"/strategy-manager/compare?run_id={quote(run_id_a)}"
            f"&reason={quote(eligibility.detail)}",
            status_code=303,
        )
    try:
        assert result_a is not None and result_b is not None
        context = _comparison_context(
            backtest,
            run_id_a,
            run_id_b,
            result_a=result_a,
            result_b=result_b,
        )
    except BacktestIntegrityError as exc:
        return _comparison_integrity_response(request, run_id_a, run_id_b, exc)
    return template_response(request, "_comparison.html", context)
