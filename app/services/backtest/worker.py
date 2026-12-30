"""Claimed Strategy Manager worker module entry point."""

from __future__ import annotations

import argparse
import gc
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import TYPE_CHECKING, Mapping, Protocol, cast
from types import MappingProxyType

from app.core import config
from app.integrations.fx_history import (
    BankOfEnglandFxSeriesFetcher,
    ChainedFxQuoteFetcher,
)
from app.repositories import db
from app.repositories.backtest_repo import BacktestRepository
from app.repositories.historical_price_repo import (
    EvidenceMissingError,
    HistoricalEvidenceReadHandle,
    HistoricalPriceRepository,
    StoredHistoricalEvidence,
)
from app.repositories.fx_quote_repo import FxQuoteRepository
from app.services.backtest.backtest_launch_service import (
    BacktestLaunchService,
    pinned_left_out_dates,
    pinned_price_corrections,
    pinned_source_prices,
    pinned_terminal_exits,
    point_in_time_roster,
)
from app.services.backtest.backtest_engine import (
    CandidateAuditV1,
    EquityCurvePointV1,
    EntryFillEventV1,
    MarketDataAccessV1,
    ExitFillEventV1,
    OpenPositionMarkEventV1,
    SecurityMarketDataV1,
    SimulationError,
    SimulationErrorCode,
    SplitAppliedEventV1,
    TerminalSettlementEventV1,
    TradeLogEvent,
    run_simulation,
)
from app.services.backtest.historical_price_evidence import FxSeriesFetcher
from app.services.backtest.historical_scan_record import HistoricalScanRecordV1
from app.services.backtest.historical_initialization_engine import (
    CanonicalSnapshotMonthProcessor,
    HistoricalInitializationEngine,
)
from app.services.backtest.market_view import MarketView
from app.services.backtest.market_planes import HistoricalMarketPlanes
from app.services.backtest.currency import (
    CurrencyPolicyError,
    PreparedFxCloses,
    prepare_fx_closes,
)
from app.services.backtest.reconstruction_roster import CapturedRosterV1
from app.services.backtest.run_input_manifest import (
    ENGINE_VERSION,
    PinnedSecurityEvidenceV1,
    PROTOCOL_SCHEMA_VERSION,
    RunInputManifestV1,
    RunInputManifestV3,
    current_execution_contract_digest,
    read_run_input_manifest,
    build_run_input_manifest,
    build_run_input_manifest_v2,
    build_run_input_manifest_v3,
)
from app.services.backtest.etf_universe import ETF_UNIVERSE_HOST_PARAMS
from app.services.backtest.sector_reference import SECTOR_HOST_PARAMS
from app.services.backtest.skill_discovery import (
    StrategyDescriptorV1,
    discover_strategies,
)
from app.services.backtest.strategy_job import (
    BacktestRunV1,
    BacktestSubmissionV1,
    BootstrapStage,
    JobFailureCode,
    RegimeBenchmarkPinV1,
    STAGE_SEQUENCES,
    StrategyJobConflict,
    StrategyJobStatus,
    StrategyJobType,
    StrategyJobV1,
    WorkerLeaseFenceV1,
)
from app.services.backtest.strategy_protocol import (
    InitialEntrySelectionV1,
    JsonValue,
    StrategyParameterV1,
    StrategyProtocolV1,
)
from app.services.backtest.strategy_job_service import StrategyJobService
from app.services.backtest.trading_calendar import TradingCalendar
from app.services.backtest.wiki_historical_evidence import (
    WIKI_PROVIDER,
    WikiHistoricalEvidenceAdapter,
)


logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from app.services.backtest.strategy_bootstrap_service import (
        StrategyProviderBundleV1,
    )


class WorkerResult(Protocol):
    @property
    def status(self) -> StrategyJobStatus: ...


class WorkerEngine(Protocol):
    def run(self, job_id: str, claim_token: str) -> WorkerResult: ...


def build_worker_repository() -> BacktestRepository:
    repository = BacktestRepository(db.make_connect(lambda: str(config.BACKTEST_DB)))
    repository.ensure_schema()
    return repository


def build_initialization_engine(
    job_id: str,
    claim_token: str,
    backtest: BacktestRepository,
    *,
    lease: WorkerLeaseFenceV1 | None = None,
) -> HistoricalInitializationEngine:
    """Build independent schema-ready repositories for one claimed child."""
    prices = HistoricalPriceRepository(
        db.make_connect(lambda: str(config.HISTORICAL_PRICE_CACHE))
    )
    prices.ensure_schema()
    initialization = backtest.initialization_run(job_id)
    profile = backtest.snapshot_profile(initialization.profile_hash)
    if profile is None:
        raise RuntimeError("Pinned snapshot profile is unavailable")
    roster_json = backtest.roster_manifest_json(profile.roster_digest)
    if roster_json is None:
        raise RuntimeError("Pinned reconstruction roster is unavailable")
    roster = CapturedRosterV1.from_json(profile.roster_digest, roster_json)
    processor = CanonicalSnapshotMonthProcessor(
        job_id=job_id,
        claim_token=claim_token,
        profile=profile,
        roster=roster,
        backtest_repository=backtest,
        price_repository=prices,
        evidence_adapters={
            WIKI_PROVIDER: WikiHistoricalEvidenceAdapter(config.WIKI_PRICES_DB)
        },
        lease=lease,
        mode=initialization.mode,
    )

    def qualified() -> bool:
        return (
            backtest.current_qualification_contract_digest()
            == initialization.qualification_contract_digest
        )

    def profile_is_current(profile_hash: str) -> bool:
        try:
            current = backtest.snapshot_profile(profile_hash)
            return (
                current is not None
                and current.calendar_dataset_version
                == initialization.calendar_dataset_version
            )
        except Exception:
            return False

    return HistoricalInitializationEngine(
        backtest,
        processor,
        qualification_check=qualified,
        profile_check=profile_is_current,
        lease=lease,
        security_count=len(roster.members),
    )


# ---------------------------------------------------------------------------
# Story 4.1: stage-walking Bootstrap/Preparation workers.
# ---------------------------------------------------------------------------


class StageWalkEngine:
    """Walk one claimed ``bootstrap``/``preparation`` job's stage sequence.

    Deliberately a stub: every stage transition is a no-op that only
    advances ``current_stage``, and the final stage marks the job
    complete. Bootstrap's real qualification / roster-identity-capture /
    profile-activation logic (Story 4.3) and Preparation's real
    evidence-selection / historical-FX-pinning / manifest-sealing logic
    (Story 4.6) layer onto this already-proven lifecycle rather than being
    invented alongside it.

    Each stage boundary is the activity's one declared *safe step*:
    cancellation is honored only there, so a cancellation requested
    mid-stage leaves the job ``running`` until the next boundary, and a
    completion that commits first wins outright.
    """

    def __init__(
        self,
        repository: BacktestRepository,
        job_type: StrategyJobType,
        *,
        lease: WorkerLeaseFenceV1 | None = None,
    ) -> None:
        self._repository = repository
        self._job_type = job_type
        self._lease = lease

    def run(self, job_id: str, claim_token: str) -> StrategyJobV1:
        job = self._repository.strategy_job(job_id)
        if not _owns(job, claim_token):
            return job
        if job.job_type is not self._job_type:
            return self._fail(job, claim_token, "Worker job type does not match")
        for stage in STAGE_SEQUENCES[self._job_type]:
            job = self._repository.strategy_job(job_id)
            if not _owns(job, claim_token):
                return job
            if job.cancel_requested_at is not None:
                return self._cancel(job_id, claim_token)
            try:
                job = self._repository.set_strategy_job_current_stage(
                    job_id,
                    claim_token,
                    expected_version=job.status_version,
                    stage=stage,
                    lease=self._lease,
                )
            except StrategyJobConflict:
                return self._repository.strategy_job(job_id)
        try:
            return self._repository.complete_claimed_stage_job(
                job_id,
                claim_token,
                expected_version=job.status_version,
                lease=self._lease,
            )
        except StrategyJobConflict:
            current = self._repository.strategy_job(job_id)
            if current.status is StrategyJobStatus.COMPLETE:
                return current
            if _owns(current, claim_token) and current.cancel_requested_at is not None:
                return self._cancel(job_id, claim_token)
            return current

    def _cancel(self, job_id: str, claim_token: str) -> StrategyJobV1:
        current = self._repository.strategy_job(job_id)
        if not _owns(current, claim_token):
            return current
        try:
            return self._repository.cancel_claimed_strategy_job(
                job_id,
                claim_token,
                expected_version=current.status_version,
                lease=self._lease,
            )
        except StrategyJobConflict:
            return self._repository.strategy_job(job_id)

    def _fail(self, job: StrategyJobV1, claim_token: str, detail: str) -> StrategyJobV1:
        try:
            return self._repository.fail_claimed_strategy_job(
                job.id,
                claim_token,
                expected_version=job.status_version,
                failure_code=JobFailureCode.INTEGRITY_ERROR,
                failed_month=None,
                detail=detail,
                lease=self._lease,
            )
        except StrategyJobConflict:
            return self._repository.strategy_job(job.id)


class PreparationStageEngine(StageWalkEngine):
    def __init__(
        self,
        repository: BacktestRepository,
        *,
        prices: HistoricalPriceRepository,
        fx: FxQuoteRepository,
        skills_root: Path = config.SKILLS_DIR,
        project_root: Path = config.ROOT_DIR,
        lease: WorkerLeaseFenceV1 | None = None,
        fx_series_fetcher: FxSeriesFetcher | None = None,
    ) -> None:
        super().__init__(repository, StrategyJobType.PREPARATION, lease=lease)
        self._prices = prices
        self._fx = fx
        self._skills_root = skills_root
        self._project_root = project_root
        self._fx_series_fetcher = fx_series_fetcher

    def run(self, job_id: str, claim_token: str) -> StrategyJobV1:
        job = self._repository.strategy_job(job_id)
        prep = self._repository.preparation_run(job_id)
        if not _owns(job, claim_token) or prep.selection is None:
            return job
        if prep.base_currency is None or prep.starting_capital is None:
            return self._fail(job, claim_token, "Preparation input is incomplete")
        try:
            desc = next(
                x
                for x in discover_strategies(self._skills_root).strategies
                if x.strategy_id == prep.strategy_id
            )
            s = prep.selection
            if (
                desc.api_version != prep.strategy_api_version
                or prep.strategy_source_digest is None
                or not desc.accepts_source_digest(prep.strategy_source_digest)
            ) or (
                desc.universe.schema_version,
                desc.universe.mode,
                desc.universe.parameter,
            ) != (s.universe_schema, s.universe_mode, s.universe_parameter):
                raise ValueError
            resolver = BacktestLaunchService(
                backtest_repo=self._repository,
                historical_price_repo=self._prices,
                fx_quote_repo=self._fx,
                jobs=StrategyJobService(self._repository),
                skills_root=self._skills_root,
                project_root=self._project_root,
                # The worker is a subprocess with no DI container, so the
                # chained historical FX backfill fetcher is built inline.
                fx_fetcher=ChainedFxQuoteFetcher(),
                fx_series_fetcher=(
                    self._fx_series_fetcher or BankOfEnglandFxSeriesFetcher()
                ),
            )
            evidence: tuple[PinnedSecurityEvidenceV1, ...] | None = None
            for stage in STAGE_SEQUENCES[StrategyJobType.PREPARATION]:
                job = self._repository.strategy_job(job_id)
                if not _owns(job, claim_token):
                    return job
                if job.cancel_requested_at is not None and stage != "manifest_sealing":
                    return self._cancel(job_id, claim_token)
                try:
                    job = self._repository.set_strategy_job_current_stage(
                        job_id,
                        claim_token,
                        expected_version=job.status_version,
                        stage=stage,
                        lease=self._lease,
                    )
                except StrategyJobConflict:
                    current = self._repository.strategy_job(job_id)
                    if _owns(current, claim_token) and current.cancel_requested_at:
                        return self._cancel(job_id, claim_token)
                    return current
                if stage == "evidence_selection":
                    evidence = resolver._resolve_roster_evidence(
                        profile_hash=prep.selection.profile_hash,
                        snapshot_month=str(prep.start_month),
                        base_currency=prep.base_currency,
                        selected_security_ids=prep.selection.canonical_security_ids,
                        start_month=str(prep.start_month),
                        end_month=str(prep.end_month),
                        pin_fx=False,
                    )
                elif stage == "fx_pinning":
                    # Price/action revisions are already pinned; add only
                    # the conditional FX revisions at the matching visible
                    # stage so progress accurately reflects the work. The
                    # full run window is passed so the ingested GBPUSD=X
                    # daily series spans every engine valuation session
                    # (#459).
                    if evidence is None:
                        raise ValueError("selected evidence was not resolved")
                    evidence = resolver._resolve_roster_evidence(
                        profile_hash=s.profile_hash,
                        snapshot_month=str(prep.start_month),
                        base_currency=prep.base_currency,
                        selected_security_ids=s.canonical_security_ids,
                        start_month=str(prep.start_month),
                        end_month=str(prep.end_month),
                    )
                else:
                    # Once this stage is persisted, cancellation requests are
                    # rejected by the repository and the atomic seal owns the
                    # final outcome.
                    if evidence is None:
                        raise ValueError("selected evidence was not resolved")
            if evidence is None:
                raise ValueError("selected evidence was not resolved")
            generic = dict(prep.parameters)
            generic.pop(s.universe_parameter, None)
            for host_param in (*SECTOR_HOST_PARAMS, *ETF_UNIVERSE_HOST_PARAMS):
                generic.pop(host_param, None)
            base = build_run_input_manifest(
                project_root=self._project_root,
                backtest_repo=self._repository,
                historical_price_repo=self._prices,
                strategy=desc,
                submitted_parameters=cast(Mapping[str, JsonValue], generic),
                profile_hash=s.profile_hash,
                start_month=str(prep.start_month),
                end_month=str(prep.end_month),
                base_currency=prep.base_currency,
                starting_capital=prep.starting_capital,
                securities=evidence,
            )
            exits = pinned_terminal_exits(
                point_in_time_roster(self._repository, s.profile_hash),
                tuple(item.security_id for item in evidence),
                str(prep.start_month),
                str(prep.end_month),
            )
            base = RunInputManifestV1.model_validate(
                {
                    **base.model_dump(mode="python"),
                    "parameters": prep.parameters,
                    "terminal_exits": exits,
                    "left_out_dates": pinned_left_out_dates(
                        tuple(item.security_id for item in evidence),
                        str(prep.start_month),
                        str(prep.end_month),
                    ),
                    "price_corrections": pinned_price_corrections(
                        self._prices,
                        evidence,
                        str(prep.start_month),
                        str(prep.end_month),
                    ),
                    "source_prices": pinned_source_prices(
                        self._prices, evidence, str(prep.end_month)
                    ),
                }
            )
            if prep.regime_benchmark is None:
                manifest = build_run_input_manifest_v2(
                    base, selection=s, source_preparation_job_id=job_id
                )
                manifest_version = "run_input_manifest.v2"
            else:
                manifest = build_run_input_manifest_v3(
                    base,
                    selection=s,
                    source_preparation_job_id=job_id,
                    regime_benchmark=prep.regime_benchmark,
                )
                manifest_version = "run_input_manifest.v3"
            self._repository.seal_preparation_and_create_backtest(
                job_id,
                claim_token,
                expected_version=job.status_version,
                lease=self._lease,
                submission=BacktestSubmissionV1(
                    strategy_id=desc.strategy_id,
                    strategy_api_version=desc.api_version,
                    strategy_source_digest=desc.source_digest,
                    parameters=dict(manifest.parameters),
                    profile_hash=s.profile_hash,
                    start_month=str(prep.start_month),
                    end_month=str(prep.end_month),
                    base_currency=prep.base_currency,
                    starting_capital=prep.starting_capital,
                    run_input_manifest_digest=manifest.digest(),
                    execution_contract_digest=manifest.execution_contract_digest(),
                    canonical_manifest_json=manifest.canonical_json(),
                    manifest_version=manifest_version,
                    universe_selection=s,
                    source_preparation_job_id=job_id,
                    regime_benchmark=prep.regime_benchmark,
                ),
                historical_price_repository=self._prices,
            )
            return self._repository.strategy_job(job_id)
        except Exception as exc:
            logger.exception("Preparation job %s failed", job_id)
            current = self._repository.strategy_job(job_id)
            if not _owns(current, claim_token):
                return current
            if current.cancel_requested_at:
                return self._cancel(job_id, claim_token)
            code = (
                JobFailureCode.REQUIRED_DATA_MISSING
                if getattr(exc, "code", None)
                in {"required_data_missing", "evidence_missing"}
                else JobFailureCode.INTEGRITY_ERROR
            )
            detail = (
                str(exc)[:500]
                if code is JobFailureCode.REQUIRED_DATA_MISSING
                and getattr(exc, "user_safe_message", False)
                # Only module-composed messages are surfaced verbatim;
                # raw exception text (repo errors, paths) stays generic.
                else "Required selected evidence is unavailable"
                if code is JobFailureCode.REQUIRED_DATA_MISSING
                else "Selected evidence could not be sealed"
            )
            try:
                return self._repository.fail_claimed_strategy_job(
                    job_id,
                    claim_token,
                    expected_version=current.status_version,
                    failure_code=code,
                    failed_month=None,
                    detail=db.sqlite_failure_detail(
                        exc, "preparation.seal_evidence", detail
                    ),
                    lease=self._lease,
                )
            except StrategyJobConflict:
                return self._repository.strategy_job(job_id)


class BootstrapStageEngine:
    """Walk one claimed ``bootstrap`` job's stage sequence with real logic.

    Each stage boundary calls the corresponding
    :class:`StrategyBootstrapService` method. The final stage
    (``PROFILE_ACTIVATION``) is non-cancellable: cancellation is
    honored only at the preceding boundaries.
    """

    def __init__(
        self,
        repository: BacktestRepository,
        *,
        lease: WorkerLeaseFenceV1 | None = None,
        providers: "StrategyProviderBundleV1 | None" = None,
    ) -> None:
        self._repository = repository
        self._lease = lease
        self._providers = providers

    def run(self, job_id: str, claim_token: str) -> StrategyJobV1:
        from app.services.backtest.strategy_bootstrap_service import (
            BootstrapStageFailure,
            StrategyBootstrapService,
        )

        service = StrategyBootstrapService(
            self._repository,
            jobs=None,
            providers=self._providers,
        )
        job = self._repository.strategy_job(job_id)
        if not _owns(job, claim_token):
            return job
        if job.job_type is not StrategyJobType.BOOTSTRAP:
            return self._fail(job, claim_token, "Worker job type does not match")
        stage_methods = {
            BootstrapStage.QUALIFICATION: service._run_qualification,
            BootstrapStage.ROSTER_CAPTURE: lambda: service._capture_roster(
                job_id,
                claim_token,
                expected_version=job.status_version,
                lease=self._lease,
            ),
        }
        for stage in STAGE_SEQUENCES[StrategyJobType.BOOTSTRAP]:
            job = self._repository.strategy_job(job_id)
            if not _owns(job, claim_token):
                return job
            # PROFILE_ACTIVATION is non-cancellable
            if (
                stage != BootstrapStage.PROFILE_ACTIVATION.value
                and job.cancel_requested_at is not None
            ):
                return self._cancel(job_id, claim_token)
            try:
                job = self._repository.set_strategy_job_current_stage(
                    job_id,
                    claim_token,
                    expected_version=job.status_version,
                    stage=stage,
                    lease=self._lease,
                )
            except StrategyJobConflict:
                current = self._repository.strategy_job(job_id)
                if (
                    _owns(current, claim_token)
                    and current.cancel_requested_at is not None
                ):
                    return self._cancel(job_id, claim_token)
                return current
            # Run the real stage logic
            if stage == BootstrapStage.PROFILE_ACTIVATION.value:
                try:
                    return service._activate_profile(
                        job_id,
                        claim_token,
                        expected_version=job.status_version,
                        lease=self._lease,
                    )
                except BootstrapStageFailure as exc:
                    return self._fail_with_code(
                        job,
                        claim_token,
                        exc.code,
                        db.sqlite_failure_detail(exc, "bootstrap.stage", exc.detail),
                    )
                except StrategyJobConflict:
                    current = self._repository.strategy_job(job_id)
                    if (
                        _owns(current, claim_token)
                        and current.cancel_requested_at is not None
                    ):
                        return self._cancel(job_id, claim_token)
                    return current
            method = stage_methods.get(BootstrapStage(stage))
            if method is not None:
                try:
                    method()
                except BootstrapStageFailure as exc:
                    return self._fail_with_code(
                        job,
                        claim_token,
                        exc.code,
                        db.sqlite_failure_detail(exc, "bootstrap.stage", exc.detail),
                    )
                except StrategyJobConflict:
                    return self._repository.strategy_job(job_id)
        return self._repository.strategy_job(job_id)

    def _cancel(self, job_id: str, claim_token: str) -> StrategyJobV1:
        current = self._repository.strategy_job(job_id)
        if not _owns(current, claim_token):
            return current
        try:
            return self._repository.cancel_claimed_strategy_job(
                job_id,
                claim_token,
                expected_version=current.status_version,
                lease=self._lease,
            )
        except StrategyJobConflict:
            return self._repository.strategy_job(job_id)

    def _fail(self, job: StrategyJobV1, claim_token: str, detail: str) -> StrategyJobV1:
        try:
            return self._repository.fail_claimed_strategy_job(
                job.id,
                claim_token,
                expected_version=job.status_version,
                failure_code=JobFailureCode.INTEGRITY_ERROR,
                failed_month=None,
                detail=detail,
                lease=self._lease,
            )
        except StrategyJobConflict:
            return self._repository.strategy_job(job.id)

    def _fail_with_code(
        self,
        job: StrategyJobV1,
        claim_token: str,
        code: JobFailureCode,
        detail: str,
    ) -> StrategyJobV1:
        try:
            return self._repository.fail_claimed_strategy_job(
                job.id,
                claim_token,
                expected_version=job.status_version,
                failure_code=code,
                failed_month=None,
                detail=detail,
                lease=self._lease,
            )
        except StrategyJobConflict:
            return self._repository.strategy_job(job.id)


def _owns(job: StrategyJobV1, claim_token: str) -> bool:
    return job.status is StrategyJobStatus.RUNNING and job.claim_token == claim_token


#: Per security: the inclusive sessions its prices may be shown on, or
#: ``None`` when its evidence has no rows (#82).
PriceWindows = Mapping[str, tuple[date, date] | None]


def _shows_prices(windows: PriceWindows, security_id: str, session: date) -> bool:
    """Whether a run's market view may expose ``security_id``'s prices."""
    if security_id not in windows:
        return True
    window = windows[security_id]
    return window is not None and window[0] <= session <= window[1]


def build_stage_walk_engine(
    job_id: str,
    backtest: BacktestRepository,
    job_type: StrategyJobType,
    *,
    lease: WorkerLeaseFenceV1 | None = None,
    bootstrap_providers: "StrategyProviderBundleV1 | None" = None,
) -> StageWalkEngine | BootstrapStageEngine | PreparationStageEngine:
    """Build one claimed stage-walking activity's engine.

    Loads the job's subtype identity row eagerly so a subtype-inconsistent
    job fails through ``main``'s construction guard with the stable
    ``integrity_error`` code rather than stage-walking against nothing.

    Bootstrap jobs use :class:`BootstrapStageEngine` (Story 4.3) with
    real stage logic; Preparation jobs keep the stub
    :class:`StageWalkEngine` (Story 4.6's scope).
    """
    if job_type is StrategyJobType.BOOTSTRAP:
        backtest.bootstrap_run(job_id)
        return BootstrapStageEngine(
            backtest, lease=lease, providers=bootstrap_providers
        )
    prep = backtest.preparation_run(job_id)
    if prep.selection is None:
        return StageWalkEngine(backtest, job_type, lease=lease)
    prices = HistoricalPriceRepository(
        db.make_connect(lambda: str(config.HISTORICAL_PRICE_CACHE))
    )
    prices.ensure_schema()
    return PreparationStageEngine(
        backtest,
        prices=prices,
        fx=FxQuoteRepository(db.make_connect(lambda: str(config.TRADES_DB))),
        lease=lease,
    )


# ---------------------------------------------------------------------------
# Story 2.6: Backtest engine factory, staging-sink adapter, and progress/
# cancellation orchestration.
# ---------------------------------------------------------------------------

#: The presentational (non-canonical, not digest-covered) portfolio-state
#: schema version staged alongside each session's events/curve -- purely
#: for a future in-progress view (Story 2.8); ``complete_claimed_backtest_
#: job`` never reads it back.
_PORTFOLIO_STATE_SCHEMA_VERSION = "backtest_portfolio_state.v1"

#: Maps ``SimulationErrorCode``/reused policy-module codes to the closed
#: ``JobFailureCode`` taxonomy (Story 2.4/2.5 triage precedent, see the
#: spec's Design Notes): structurally "tampered or missing pinned
#: evidence" or "arithmetic/invariant failure" -> ``integrity_error``; a
#: genuinely missing required data point -> ``required_data_missing``; an
#: evidence/runtime shape the engine does not support -> ``provider_
#: contract_error``. Never invents an eighth code -- anything unmapped
#: falls back to ``integrity_error``, with the original code/message
#: always preserved verbatim in ``failure_detail``.
_SIMULATION_FAILURE_CODES: dict[str, JobFailureCode] = {
    SimulationErrorCode.MISSING_REQUIRED_OPEN.value: JobFailureCode.REQUIRED_DATA_MISSING,
    SimulationErrorCode.MISSING_REQUIRED_CLOSE.value: JobFailureCode.REQUIRED_DATA_MISSING,
    "fx_missing": JobFailureCode.REQUIRED_DATA_MISSING,
    SimulationErrorCode.UNSUPPORTED_EXCHANGE_TIMEZONE.value: (
        JobFailureCode.PROVIDER_CONTRACT_ERROR
    ),
    "unsupported_corporate_action": JobFailureCode.PROVIDER_CONTRACT_ERROR,
    "unsupported_quote_unit": JobFailureCode.PROVIDER_CONTRACT_ERROR,
    "unsupported_currency": JobFailureCode.PROVIDER_CONTRACT_ERROR,
}


def _map_simulation_failure_code(code: str) -> JobFailureCode:
    return _SIMULATION_FAILURE_CODES.get(code, JobFailureCode.INTEGRITY_ERROR)


def _safe_detail(code: str, message: str) -> str:
    """Losslessly preserve the original engine error's own code/message
    (Design Notes) inside the 1-500 character ``failure_detail`` bound."""
    if not code and not message:
        return "backtest simulation failed"
    return f"{code}: {message}".strip()[:500]


class BacktestResolutionError(Exception):
    """One safe, closed, pre-staging resolution failure (AC 2, 3)."""

    def __init__(self, code: JobFailureCode, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(detail)


class _BacktestCancelled(Exception):
    """Raised by the progress observer to unwind ``run_simulation`` the
    instant a running cancellation is detected at a month boundary --
    never caught inside the engine itself, only by the orchestrator
    below, which performs the actual atomic cancel transition."""


class _BacktestOwnershipLost(Exception):
    """Raised by the progress observer/sink when this attempt no longer
    owns its claim (stale token/version) -- the orchestrator re-reads and
    returns authoritative state rather than attempting any further write."""


class _BacktestEngineDefect(Exception):
    """Raised by the progress observer when the engine reports a month
    outside the Strategy Run's own pinned ``start_month``/``end_month``
    range -- the manifest's normalized range is pinned to match that
    range exactly, so this is only reachable via a genuine engine defect,
    never a legitimate CAS race. Caught by the orchestrator as a real,
    diagnosable failure rather than silently stranding the job via
    ``_BacktestOwnershipLost``."""


@dataclass
class _ClaimState:
    """Mutable claim-token/status-version cell the sink and progress
    observer share -- ``set_strategy_job_current_month``'s own CAS write
    bumps ``status_version`` at each month boundary, and every staging
    write after that must use the bumped value (Design Notes)."""

    job_id: str
    claim_token: str
    status_version: int


@dataclass
class _StagingSink:
    """Persist one bounded, attempt-owned session batch at a time."""

    repository: BacktestRepository
    state: _ClaimState
    lease: WorkerLeaseFenceV1 | None = None
    batch_sequence: int = 1
    open_positions: dict[str, Decimal] = field(default_factory=dict)
    initial_entry_selection: InitialEntrySelectionV1 | None = None

    def publish_session(
        self,
        *,
        session: date,
        events: tuple[TradeLogEvent, ...],
        equity_point: EquityCurvePointV1,
        candidate_audits: tuple[CandidateAuditV1, ...] = (),
        initial_entry_selection: InitialEntrySelectionV1 | None = None,
    ) -> None:
        published_selection = initial_entry_selection
        if initial_entry_selection is not None:
            if self.initial_entry_selection is not None:
                raise _BacktestEngineDefect("initial selection was published twice")
            self.initial_entry_selection = initial_entry_selection
        for event in events:
            if isinstance(event, EntryFillEventV1):
                self.open_positions[event.security_id] = Decimal(event.shares)
            elif isinstance(event, (ExitFillEventV1, TerminalSettlementEventV1)):
                self.open_positions.pop(event.security_id, None)
            elif isinstance(event, SplitAppliedEventV1):
                self.open_positions[event.security_id] = event.shares_after
            elif isinstance(event, OpenPositionMarkEventV1):
                self.open_positions[event.security_id] = event.shares
        portfolio_state = {
            "cash": str(equity_point.cash_base),
            "positions": [
                {"security_id": security_id, "shares": str(shares)}
                for security_id, shares in sorted(self.open_positions.items())
            ],
        }
        try:
            self.repository.append_backtest_staging_batch(
                self.state.job_id,
                claim_token=self.state.claim_token,
                expected_version=self.state.status_version,
                batch_sequence=self.batch_sequence,
                session=session,
                state_schema_version=_PORTFOLIO_STATE_SCHEMA_VERSION,
                portfolio_state=portfolio_state,
                events=events,
                equity_point=equity_point,
                candidate_audits=candidate_audits,
                final_cash_base=equity_point.cash_base,
                initial_entry_selection=published_selection,
                lease=self.lease,
            )
            self.batch_sequence += 1
        except StrategyJobConflict as exc:
            # ``append_backtest_staging_batch``'s own CAS predicate rejects any
            # write once ``cancel_requested_at`` is set -- even mid-month,
            # before the next month-boundary check would otherwise notice
            # it. Distinguish that from a genuine ownership loss (a stale
            # token/version because another worker/attempt now owns this
            # job) so a mid-month cancellation still reaches the atomic
            # cancel transition rather than silently stranding the job.
            current = self.repository.strategy_job(self.state.job_id)
            if (
                current.status is StrategyJobStatus.RUNNING
                and current.claim_token == self.state.claim_token
                and current.cancel_requested_at is not None
            ):
                raise _BacktestCancelled(str(exc)) from exc
            raise _BacktestOwnershipLost(str(exc)) from exc


@dataclass
class _ProgressObserver:
    """Satisfies ``backtest_engine.MonthBoundaryObserver`` -- before the
    engine simulates any session in a new month, re-reads authoritative
    job state, unwinds via a running cancellation if requested (never
    publishing that later month), and otherwise CAS-records the new
    current month (AC 4, 5)."""

    repository: BacktestRepository
    state: _ClaimState
    backtest: BacktestRunV1
    lease: WorkerLeaseFenceV1 | None = None

    def on_month_boundary(self, *, month: str) -> None:
        current = self.repository.strategy_job(self.state.job_id)
        if (
            current.status is not StrategyJobStatus.RUNNING
            or current.claim_token != self.state.claim_token
        ):
            raise _BacktestOwnershipLost("worker no longer owns this claim")
        if current.cancel_requested_at is not None:
            raise _BacktestCancelled("cancellation requested at a month boundary")
        if not (self.backtest.start_month <= month <= self.backtest.end_month):
            raise _BacktestEngineDefect(
                f"engine reported month {month!r} outside pinned range "
                f"{self.backtest.start_month}..{self.backtest.end_month}"
            )
        try:
            updated = self.repository.set_strategy_job_current_month(
                self.state.job_id,
                self.state.claim_token,
                expected_version=current.status_version,
                month=month,
                lease=self.lease,
            )
        except StrategyJobConflict as exc:
            raise _BacktestOwnershipLost(str(exc)) from exc
        self.state.status_version = updated.status_version


def _resolve_strategy_descriptor(strategy_id: str) -> StrategyDescriptorV1:
    result = discover_strategies(config.SKILLS_DIR)
    for descriptor in result.strategies:
        if descriptor.strategy_id == strategy_id:
            return descriptor
    raise BacktestResolutionError(
        JobFailureCode.INTEGRITY_ERROR,
        f"Strategy is no longer discoverable: {strategy_id}",
    )


def _restore_legacy_float_parameters(
    manifest: RunInputManifestV1,
    schema: Sequence[StrategyParameterV1],
) -> RunInputManifestV1:
    """Restore floats written by the pre-fix manifest canonicalizer.

    Historical manifests remain immutable and are digest-checked before this
    compatibility projection. Only a currently declared ``number`` parameter
    whose stored string is exactly Python's canonical ``float.hex`` spelling
    is restored; ordinary string/enum parameters and host-bound values are
    untouched.
    """
    parameters = dict(manifest.parameters)
    changed = False
    for declaration in schema:
        value = parameters.get(declaration.name)
        if declaration.type != "number" or not isinstance(value, str):
            continue
        try:
            restored = float.fromhex(value)
        except ValueError:
            continue
        if restored.hex() != value:
            continue
        parameters[declaration.name] = restored
        changed = True
    if not changed:
        return manifest
    return manifest.model_copy(update={"parameters": parameters})


def _load_strategy_instance(runtime_path: Path) -> StrategyProtocolV1:
    """Dynamically import and instantiate one Strategy's runtime module.

    Story 2.2's ``skill_discovery.py`` never imports a Strategy's
    ``scripts/strategy.py`` (discovery is metadata-only); this is the
    worker's own, deliberately minimal loading convention -- mirroring
    ``detectors.py``'s existing ``spec_from_file_location`` pattern -- for
    the one genuinely new integration surface this story owns: turning a
    resolved, pinned Strategy identity into a live ``StrategyProtocolV1``
    instance. Requires the module to define exactly one top-level class
    implementing the three-method protocol; no naming convention is
    otherwise assumed.
    """
    spec = spec_from_file_location(
        f"_strategy_runtime_{abs(hash(str(runtime_path)))}", runtime_path
    )
    if spec is None or spec.loader is None:
        raise BacktestResolutionError(
            JobFailureCode.INTEGRITY_ERROR,
            f"Strategy runtime entrypoint is unavailable: {runtime_path}",
        )
    module = module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        raise BacktestResolutionError(
            JobFailureCode.INTEGRITY_ERROR,
            f"Strategy runtime entrypoint failed to load: {exc}",
        ) from exc
    candidates = [
        obj
        for obj in vars(module).values()
        if isinstance(obj, type)
        and obj.__module__ == module.__name__
        and hasattr(obj, "entry_signals")
        and hasattr(obj, "exit_signals")
        and hasattr(obj, "position_size")
    ]
    if len(candidates) != 1:
        raise BacktestResolutionError(
            JobFailureCode.INTEGRITY_ERROR,
            "Strategy runtime must define exactly one StrategyProtocolV1 "
            f"implementation, found {len(candidates)}",
        )
    try:
        instance = candidates[0]()
    except Exception as exc:
        raise BacktestResolutionError(
            JobFailureCode.INTEGRITY_ERROR,
            f"Strategy runtime could not be instantiated: {exc}",
        ) from exc
    if not isinstance(instance, StrategyProtocolV1):
        raise BacktestResolutionError(
            JobFailureCode.INTEGRITY_ERROR,
            "Strategy runtime does not satisfy StrategyProtocolV1",
        )
    return instance


class BacktestExecutionEngine:
    """Run one claimed Backtest end to end (AC 2-6).

    Resolution (pinned manifest/evidence/Strategy identity) happens
    inside :meth:`run`, not the ``build_backtest_engine`` factory --
    mirroring ``HistoricalInitializationEngine``'s own
    qualification/profile checks -- so every "expected" launch-time
    failure (missing/tampered evidence, a Strategy no longer
    discoverable) maps to a specific, safe ``JobFailureCode`` rather than
    the generic construction-failure fallback ``worker.main()`` uses for
    genuinely unexpected configuration bugs.
    """

    def __init__(
        self,
        repository: BacktestRepository,
        backtest: BacktestRunV1,
        prices: HistoricalPriceRepository,
        project_root: Path,
        lease: WorkerLeaseFenceV1 | None = None,
    ) -> None:
        self._repository = repository
        self._backtest = backtest
        self._prices = prices
        self._project_root = project_root
        self._lease = lease
        self._regime_benchmark_access: HistoricalEvidenceReadHandle | None = None

    def run(self, job_id: str, claim_token: str) -> StrategyJobV1:
        try:
            result = self._run_once(job_id, claim_token)
        except Exception:
            self._reconcile_terminal_experiment(job_id)
            raise
        if result.status in {
            StrategyJobStatus.COMPLETE,
            StrategyJobStatus.FAILED,
            StrategyJobStatus.CANCELLED,
        }:
            self._reconcile_terminal_experiment(job_id)
        return result

    def _reconcile_terminal_experiment(self, job_id: str) -> None:
        """Reconcile experiment evidence on the worker path, never on a GET."""
        _reconcile_terminal_experiment(self._repository, job_id)

    def _run_once(self, job_id: str, claim_token: str) -> StrategyJobV1:
        job = self._repository.strategy_job(job_id)
        if not self._owns(job, claim_token):
            return job
        if job.job_type is not StrategyJobType.BACKTEST:
            return self._fail_or_cancel(
                job,
                claim_token,
                JobFailureCode.INTEGRITY_ERROR,
                None,
                "Worker job type does not match backtest",
            )

        try:
            manifest, strategy, security_market_data, fx_evidence = self._resolve()
            price_windows = self._price_windows(manifest, security_market_data)
        except BacktestResolutionError as exc:
            current = self._repository.strategy_job(job_id)
            if not self._owns(current, claim_token):
                return current
            return self._fail_or_cancel(
                current,
                claim_token,
                exc.code,
                None,
                db.sqlite_failure_detail(exc, "backtest.resolve", exc.detail),
            )
        except EvidenceMissingError as exc:
            current = self._repository.strategy_job(job_id)
            if not self._owns(current, claim_token):
                return current
            return self._fail_or_cancel(
                current,
                claim_token,
                JobFailureCode.REQUIRED_DATA_MISSING,
                None,
                _safe_detail("evidence_missing", str(exc)),
            )
        except Exception as exc:
            current = self._repository.strategy_job(job_id)
            if not self._owns(current, claim_token):
                return current
            return self._fail_or_cancel(
                current,
                claim_token,
                JobFailureCode.INTEGRITY_ERROR,
                None,
                db.sqlite_failure_detail(
                    exc, "backtest.resolve", "Backtest worker configuration is invalid"
                ),
            )

        job = self._repository.strategy_job(job_id)
        if not self._owns(job, claim_token):
            for item in security_market_data:
                if item.price_access is not None:
                    item.price_access.close()
            self._close_regime_benchmark_access()
            return job
        if job.cancel_requested_at is not None:
            for item in security_market_data:
                if item.price_access is not None:
                    item.price_access.close()
            self._close_regime_benchmark_access()
            return self._repository.cancel_claimed_strategy_job(
                job_id,
                claim_token,
                expected_version=job.status_version,
                lease=self._lease,
            )

        state = _ClaimState(
            job_id=job_id, claim_token=claim_token, status_version=job.status_version
        )
        sink = _StagingSink(repository=self._repository, state=state, lease=self._lease)
        observer = _ProgressObserver(
            repository=self._repository,
            state=state,
            backtest=self._backtest,
            lease=self._lease,
        )
        prepared_planes: dict[str, HistoricalMarketPlanes] = {}
        prepared_planes_view = MappingProxyType(prepared_planes)
        prepared_fx: PreparedFxCloses | None = None
        scan_cache: dict[tuple[str, str], HistoricalScanRecordV1 | None] = {}
        scan_cache_month: dict[str, str] = {}

        def market_view_factory(session: date) -> MarketView:
            left_out = {
                item.security_id
                for item in manifest.left_out_dates
                if item.start <= session <= item.end
            }
            return MarketView(
                as_of_session=session,
                profile_hash=manifest.profile_hash,
                security_price_revisions={
                    item.security_id: item.price_revision
                    for item in manifest.securities
                    if _shows_prices(price_windows, item.security_id, session)
                    and item.security_id not in left_out
                },
                selected_universe=tuple(
                    item.security_id for item in manifest.securities
                ),
                backtest_repo=self._repository,
                historical_price_repo=self._prices,
                base_currency=manifest.base_currency,
                fx_evidence=fx_evidence,
                prepared_fx=prepared_fx,
                regime_benchmark=manifest.regime_benchmark
                if isinstance(manifest, RunInputManifestV3)
                else None,
                regime_benchmark_access=self._regime_benchmark_access,
                prepared_planes=prepared_planes_view,
                prepared_plane_cache=prepared_planes,
                price_accesses=cast(
                    Mapping[str, HistoricalEvidenceReadHandle],
                    {
                        item.security_id: item.price_access
                        for item in security_market_data
                        if item.price_access is not None
                    },
                ),
                scan_cache=scan_cache,
                scan_cache_month=scan_cache_month,
            )

        try:
            if fx_evidence is not None:
                try:
                    prepared_fx = prepare_fx_closes(fx_evidence)
                except CurrencyPolicyError as exc:
                    raise SimulationError(
                        code=exc.code,
                        session=date.fromisoformat(f"{manifest.start_month}-01"),
                        message=exc.detail,
                    ) from exc
            run_simulation(
                manifest=manifest,
                strategy=strategy,
                market_view_factory=market_view_factory,
                security_market_data=security_market_data,
                fx_evidence=fx_evidence,
                prepared_fx=prepared_fx,
                sink=sink,
                month_boundary_observer=observer,
                prepared_planes=prepared_planes,
                terminal_exits=manifest.terminal_exits,
            )
        except _BacktestCancelled:
            return self._cancel(job_id, claim_token)
        except _BacktestEngineDefect as exc:
            current = self._repository.strategy_job(job_id)
            if not self._owns(current, claim_token):
                return current
            return self._fail_or_cancel(
                current,
                claim_token,
                JobFailureCode.INTEGRITY_ERROR,
                None,
                _safe_detail(
                    "engine_defect",
                    f"engine reported a month outside the pinned range: {exc}",
                ),
            )
        except _BacktestOwnershipLost:
            return self._repository.strategy_job(job_id)
        except SimulationError as exc:
            current = self._repository.strategy_job(job_id)
            if not self._owns(current, claim_token):
                return current
            return self._fail_or_cancel(
                current,
                claim_token,
                _map_simulation_failure_code(exc.code),
                exc.month,
                db.sqlite_failure_detail(
                    exc, "backtest.simulate", _safe_detail(exc.code, str(exc))
                ),
            )
        except Exception as exc:
            current = self._repository.strategy_job(job_id)
            if not self._owns(current, claim_token):
                return current
            return self._fail_or_cancel(
                current,
                claim_token,
                JobFailureCode.INTEGRITY_ERROR,
                None,
                db.sqlite_failure_detail(
                    exc,
                    "backtest.simulate",
                    "Backtest simulation failed integrity validation",
                ),
            )
        finally:
            # The context belongs to this attempt only. Explicitly clear the
            # shared maps on success, cancellation, ownership loss, and all
            # failure paths before the worker returns.
            prepared_planes.clear()
            scan_cache.clear()
            scan_cache_month.clear()
            for item in security_market_data:
                if item.price_access is not None:
                    item.price_access.close()
            self._close_regime_benchmark_access()

        job = self._repository.strategy_job(job_id)
        if not self._owns(job, claim_token):
            return job
        if job.cancel_requested_at is not None:
            return self._cancel(job_id, claim_token)
        try:
            return self._repository.complete_claimed_backtest_job(
                job_id,
                claim_token,
                expected_version=job.status_version,
                lease=self._lease,
            )
        except StrategyJobConflict:
            # Ambiguous completion: re-read authoritative state rather
            # than assume the write failed -- never mark an already-
            # complete job failed, and never convert a pending
            # cancellation into an ordinary failure.
            current = self._repository.strategy_job(job_id)
            if current.status is StrategyJobStatus.COMPLETE:
                return current
            if self._owns(current, claim_token) and current.cancel_requested_at:
                return self._cancel(job_id, claim_token)
            return current

    def _price_windows(
        self,
        manifest: RunInputManifestV1,
        security_market_data: tuple[SecurityMarketDataV1, ...],
    ) -> PriceWindows:
        """Sessions each security's price history may be shown on (#82).

        From its evidence start -- or, in a point-in-time run, its first
        index join, so a joiner is not seen early -- through its last
        observed row, the engine's evidence end. A leaver's prices stay
        visible after it leaves the index, so a held position is managed.
        """
        try:
            roster = point_in_time_roster(self._repository, manifest.profile_hash)
        except ValueError as exc:
            raise BacktestResolutionError(
                JobFailureCode.REQUIRED_DATA_MISSING, str(exc)
            ) from exc
        joins = {
            member.security_id: min(
                date.fromisoformat(start) for start, _ in member.membership_intervals
            )
            for member in (() if roster is None else roster.members)
            if member.membership_intervals
        }
        windows: dict[str, tuple[date, date] | None] = {}
        for item in security_market_data:
            access = item.price_access
            if access is None:
                continue
            last = access.as_traded_row_on_or_before(access.end - timedelta(days=1))
            first = max(access.start, joins.get(item.security_id, access.start))
            windows[item.security_id] = None if last is None else (first, last.session)
        return windows

    def _resolve(
        self,
    ) -> tuple[
        RunInputManifestV1,
        StrategyProtocolV1,
        tuple[SecurityMarketDataV1, ...],
        StoredHistoricalEvidence | None,
    ]:
        manifest_json = self._repository.run_input_manifest_json(
            self._backtest.run_input_manifest_digest
        )
        if manifest_json is None:
            raise BacktestResolutionError(
                JobFailureCode.INTEGRITY_ERROR,
                "Pinned run input manifest is unavailable",
            )
        try:
            manifest = read_run_input_manifest(manifest_json)
        except Exception as exc:
            raise BacktestResolutionError(
                JobFailureCode.INTEGRITY_ERROR,
                f"Pinned run input manifest is invalid: {exc}",
            ) from exc
        if not manifest.accepts_stored_digest(self._backtest.run_input_manifest_digest):
            raise BacktestResolutionError(
                JobFailureCode.INTEGRITY_ERROR,
                "Pinned run input manifest does not match its own digest",
            )
        if (
            manifest.schema_version != self._backtest.manifest_version
            or getattr(manifest, "universe_selection", None)
            != self._backtest.universe_selection
        ):
            raise BacktestResolutionError(
                JobFailureCode.INTEGRITY_ERROR, "Pinned manifest provenance is invalid"
            )
        if (
            manifest.engine_version != ENGINE_VERSION
            or manifest.protocol_schema_version != PROTOCOL_SCHEMA_VERSION
        ):
            raise BacktestResolutionError(
                JobFailureCode.INTEGRITY_ERROR,
                "Pinned run input manifest uses an incompatible engine or protocol identity",
            )
        if manifest.execution_contract_digest() != current_execution_contract_digest(
            self._project_root
        ):
            raise BacktestResolutionError(
                JobFailureCode.INTEGRITY_ERROR,
                "Pinned run input manifest does not match the current execution contract",
            )
        if self._repository.snapshot_profile(self._backtest.profile_hash) is None:
            raise BacktestResolutionError(
                JobFailureCode.INTEGRITY_ERROR,
                "Pinned snapshot profile is unavailable",
            )

        descriptor = _resolve_strategy_descriptor(self._backtest.strategy_id)
        if (
            descriptor.api_version != self._backtest.strategy_api_version
            or not descriptor.accepts_source_digest(
                self._backtest.strategy_source_digest
            )
        ):
            raise BacktestResolutionError(
                JobFailureCode.INTEGRITY_ERROR,
                "Pinned Strategy identity no longer matches the discovered Skill",
            )
        manifest = _restore_legacy_float_parameters(manifest, descriptor.parameters)
        runtime_path = config.SKILLS_DIR / descriptor.runtime_path
        strategy = _load_strategy_instance(runtime_path)

        resolved_security_data: list[SecurityMarketDataV1] = []
        try:
            resolved_security_data.extend(
                self._resolve_security(item, manifest)
                for item in manifest.securities
            )
        except Exception:
            for item in resolved_security_data:
                if item.price_access is not None:
                    item.price_access.close()
            raise
        security_market_data = tuple(resolved_security_data)
        try:
            fx_evidence = self._resolve_fx_evidence(manifest)
        except Exception:
            for item in security_market_data:
                if item.price_access is not None:
                    item.price_access.close()
            raise
        if isinstance(manifest, RunInputManifestV3):
            try:
                self._regime_benchmark_access = self._resolve_regime_benchmark(
                    manifest.regime_benchmark
                )
            except Exception:
                for item in security_market_data:
                    if item.price_access is not None:
                        item.price_access.close()
                raise
        return manifest, strategy, security_market_data, fx_evidence

    def _resolve_regime_benchmark(
        self, pin: "RegimeBenchmarkPinV1"
    ) -> HistoricalEvidenceReadHandle:
        access = self._prices.open_read(pin.price_revision)
        try:
            metadata = access.metadata
            valid = (
                access.data_revision == pin.price_revision == pin.evidence_digest
                and access.security_id == pin.security_id
                and metadata.alias_revision == pin.alias_revision
                and metadata.provider == "yfinance"
                and metadata.requested_symbol == "SPY"
                and metadata.observed_symbol == "SPY"
                and metadata.currency == "USD"
                and metadata.quote_unit == "USD"
                and metadata.exchange_timezone == "America/New_York"
                and metadata.start == pin.request_start.isoformat()
                and metadata.end == pin.request_end.isoformat()
                and pin.calendar_session_table_digest
                == TradingCalendar().session_table_digest()
                and pin.price_plane_policy_version == "HistoricalMarketPlanesV1"
            )
            rows = access.bounded(through=pin.request_end - timedelta(days=1)).rows
            sessions = tuple(date.fromisoformat(str(row["session"])) for row in rows)
            expected_sessions = TradingCalendar().sessions_in_range(
                pin.calendar_mic, pin.request_start, pin.request_end
            )
            valid = valid and sessions == expected_sessions and len(sessions) >= 200
        except Exception:
            access.close()
            raise
        if not valid:
            access.close()
            raise BacktestResolutionError(
                JobFailureCode.INTEGRITY_ERROR,
                "Pinned regime benchmark evidence does not match its reference pin",
            )
        return access

    def _close_regime_benchmark_access(self) -> None:
        access = self._regime_benchmark_access
        self._regime_benchmark_access = None
        if access is not None:
            access.close()

    def _resolve_security(
        self,
        item: PinnedSecurityEvidenceV1,
        manifest: RunInputManifestV1,
    ) -> SecurityMarketDataV1:
        access = self._prices.open_read(item.price_revision)
        if access.security_id != item.security_id:
            access.close()
            raise BacktestResolutionError(
                JobFailureCode.INTEGRITY_ERROR,
                f"Pinned price evidence does not match {item.security_id!r}",
            )
        access.corrections = tuple(
            x for x in manifest.price_corrections if x.security_id == item.security_id
        )
        access.source_prices = tuple(
            x for x in manifest.source_prices if x.security_id == item.security_id
        )
        return SecurityMarketDataV1(
            security_id=item.security_id,
            price_access=cast(MarketDataAccessV1, access),
        )

    def _resolve_fx_evidence(
        self, manifest: RunInputManifestV1
    ) -> StoredHistoricalEvidence | None:
        revisions = {
            item.fx_revision for item in manifest.securities if item.fx_revision
        }
        if not revisions:
            return None
        if len(revisions) > 1:
            raise BacktestResolutionError(
                JobFailureCode.INTEGRITY_ERROR,
                "Backtest pins more than one distinct FX revision",
            )
        (revision,) = revisions
        return self._prices.get(revision)

    def _cancel(self, job_id: str, claim_token: str) -> StrategyJobV1:
        current = self._repository.strategy_job(job_id)
        if not self._owns(current, claim_token):
            return current
        try:
            return self._repository.cancel_claimed_strategy_job(
                job_id,
                claim_token,
                expected_version=current.status_version,
                lease=self._lease,
            )
        except StrategyJobConflict:
            return self._repository.strategy_job(job_id)

    def _fail_or_cancel(
        self,
        job: StrategyJobV1,
        claim_token: str,
        code: JobFailureCode,
        failed_month: str | None,
        detail: str,
    ) -> StrategyJobV1:
        try:
            if job.cancel_requested_at is not None:
                return self._repository.cancel_claimed_strategy_job(
                    job.id,
                    claim_token,
                    expected_version=job.status_version,
                    lease=self._lease,
                )
            return self._repository.fail_claimed_strategy_job(
                job.id,
                claim_token,
                expected_version=job.status_version,
                failure_code=code,
                failed_month=failed_month,
                detail=detail,
                lease=self._lease,
            )
        except StrategyJobConflict:
            current = self._repository.strategy_job(job.id)
            if (
                self._owns(current, claim_token)
                and current.cancel_requested_at is not None
            ):
                return self._cancel(job.id, claim_token)
            return current

    @staticmethod
    def _owns(job: StrategyJobV1, claim_token: str) -> bool:
        return (
            job.status is StrategyJobStatus.RUNNING and job.claim_token == claim_token
        )


def _reconcile_terminal_experiment(
    repository: BacktestRepository, job_id: str
) -> None:
    """Reconcile terminal candidate state from every worker exit path."""
    try:
        job = repository.strategy_job(job_id)
        if (
            job.job_type is not StrategyJobType.BACKTEST
            or job.status
            not in {
                StrategyJobStatus.COMPLETE,
                StrategyJobStatus.FAILED,
                StrategyJobStatus.CANCELLED,
            }
        ):
            return
        from app.services.backtest.strategy_experiment_service import (
            StrategyExperimentService,
        )

        StrategyExperimentService(repository).reconcile_candidate(job_id)
    except Exception:
        logger.warning(
            "strategy experiment reconciliation failed for %s",
            job_id,
            exc_info=True,
        )


def build_backtest_engine(
    job_id: str,
    claim_token: str,
    backtest: BacktestRepository,
    *,
    lease: WorkerLeaseFenceV1 | None = None,
) -> BacktestExecutionEngine:
    """Build one claimed Backtest's execution engine (AC 2, 3).

    Deliberately minimal: only wires independent schema-ready
    repositories and loads the pinned ``strategy_runs`` identity --
    every "expected" launch-time failure (missing/tampered evidence, a
    Strategy no longer discoverable, an incompatible pinned version) is
    resolved and safely mapped inside ``BacktestExecutionEngine.run``
    itself, not here, mirroring ``build_initialization_engine``'s own
    minimal-construction convention.
    """
    prices = HistoricalPriceRepository(
        db.make_connect(lambda: str(config.HISTORICAL_PRICE_CACHE))
    )
    prices.ensure_schema()
    strategy_run = backtest.strategy_run(job_id)
    return BacktestExecutionEngine(
        repository=backtest,
        backtest=strategy_run,
        prices=prices,
        project_root=config.ROOT_DIR,
        lease=lease,
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    engine_factory: Callable[[str], WorkerEngine] | None = None,
    repository_factory: Callable[[], BacktestRepository] = build_worker_repository,
) -> int:
    parser = argparse.ArgumentParser(description="Run one claimed Strategy job")
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--claim-token", required=True)
    parser.add_argument("--owner-instance-id", default=None)
    parser.add_argument("--lease-generation", type=int, default=None)
    args = parser.parse_args(argv)
    lease = (
        WorkerLeaseFenceV1(
            instance_id=args.owner_instance_id, generation=args.lease_generation
        )
        if args.owner_instance_id is not None and args.lease_generation is not None
        else None
    )
    if engine_factory is not None:
        engine = engine_factory(args.job_id)
        result = engine.run(args.job_id, args.claim_token)
        return (
            0
            if result.status
            in {StrategyJobStatus.COMPLETE, StrategyJobStatus.CANCELLED}
            else 1
        )

    repository = repository_factory()
    job = repository.strategy_job(args.job_id)
    if (
        job.status is not StrategyJobStatus.RUNNING
        or job.claim_token != args.claim_token
    ):
        return 1
    try:
        if job.job_type is StrategyJobType.INITIALIZATION:
            engine: WorkerEngine = build_initialization_engine(
                args.job_id, args.claim_token, repository, lease=lease
            )
        elif job.job_type is StrategyJobType.BACKTEST:
            engine = build_backtest_engine(
                args.job_id, args.claim_token, repository, lease=lease
            )
        elif job.job_type in STAGE_SEQUENCES:
            engine = build_stage_walk_engine(
                args.job_id, repository, job.job_type, lease=lease
            )
        else:
            raise RuntimeError("Unsupported Strategy job type")
    except Exception as exc:
        logger.exception("Strategy worker construction failed for %s", args.job_id)
        current = repository.strategy_job(args.job_id)
        if (
            current.status is StrategyJobStatus.RUNNING
            and current.claim_token == args.claim_token
        ):
            if current.cancel_requested_at is not None:
                repository.cancel_claimed_strategy_job(
                    current.id,
                    args.claim_token,
                    expected_version=current.status_version,
                    lease=lease,
                )
            else:
                repository.fail_claimed_strategy_job(
                    current.id,
                    args.claim_token,
                    expected_version=current.status_version,
                    failure_code=JobFailureCode.INTEGRITY_ERROR,
                    failed_month=None,
                    detail=db.sqlite_failure_detail(
                        exc,
                        "worker.construct",
                        "Strategy worker configuration is invalid: "
                        f"{type(exc).__name__}: {exc}",
                    ),
                    lease=lease,
                )
        _reconcile_terminal_experiment(repository, args.job_id)
        return 1
    gc_was_enabled = gc.isenabled()
    if job.job_type is StrategyJobType.INITIALIZATION:
        # A historical run retains verified full-history evidence for reuse.
        # Those large, acyclic JSON-derived graphs otherwise trigger repeated
        # whole-heap cyclic-GC traversals and can dominate the worker's CPU.
        gc.disable()
    try:
        try:
            result = engine.run(args.job_id, args.claim_token)
        except Exception as exc:
            logger.exception("Strategy worker execution failed for %s", args.job_id)
            current = repository.strategy_job(args.job_id)
            if (
                current.status is StrategyJobStatus.RUNNING
                and current.claim_token == args.claim_token
            ):
                if current.cancel_requested_at is not None:
                    repository.cancel_claimed_strategy_job(
                        current.id,
                        args.claim_token,
                        expected_version=current.status_version,
                        lease=lease,
                    )
                else:
                    detail = (
                        f"Strategy worker execution failed: {type(exc).__name__}: {exc}"
                    )
                    repository.fail_claimed_strategy_job(
                        current.id,
                        args.claim_token,
                        expected_version=current.status_version,
                        failure_code=JobFailureCode.INTEGRITY_ERROR,
                        failed_month=current.current_month,
                        detail=db.sqlite_failure_detail(exc, "worker.execute", detail),
                        lease=lease,
                    )
            _reconcile_terminal_experiment(repository, args.job_id)
            return 1
    finally:
        if job.job_type is StrategyJobType.INITIALIZATION and gc_was_enabled:
            gc.enable()
    return (
        0
        if result.status
        in {
            StrategyJobStatus.COMPLETE,
            StrategyJobStatus.CANCELLED,
        }
        else 1
    )


if __name__ == "__main__":
    raise SystemExit(main())
