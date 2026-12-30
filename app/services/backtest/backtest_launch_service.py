"""Backtest launch orchestration boundary (Story 2.7).

``BacktestLaunchService`` is the one place a web submission is turned into
a durably enqueued Backtest attempt. It never recalculates Story 2.1-2.6
logic -- it rediscovers the Strategy (``discover_strategies``), revalidates
parameters (``validate_strategy_parameters``), resolves the full
active-profile roster's pinned evidence, builds/verifies the Story 2.3
manifest (``build_run_input_manifest``), and calls Story 2.6's atomic
``StrategyJobService.enqueue_backtest`` -- never persisting anything before
every validation step has passed.

``securities`` for the manifest is resolved as every member of the active
profile's roster captured for the chosen ``start_month`` (v1 has no
Strategy-declared watchlist parameter type, so the full roster is the only
mechanically supportable universe -- Design Notes, spec-2-7-2-8). FX
evidence is two-stage (#459): the exact-date rate at the chosen period's
first calendar day must still resolve through ``FxQuoteRepository``
(never ``app.services.gbp_valuation_service``, which is Story 1.6's
live-valuation-only tool and explicitly forbidden from any cross-epic
import), and the daily ``GBPUSD=X`` rate series spanning the run window
is ingested into ``HistoricalPriceRepository`` under the
``fx:GBPUSD=X`` pseudo-security -- the series' content-addressed
``data_revision`` is what the manifest pins, because the engine replays
FX through the historical price cache, where a single-day
``fx_quotes`` digest never resolves.
"""

from __future__ import annotations

import logging
import math
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, Mapping, cast, get_args

from app.core.config import PRICE_CHECKS_DB, ROOT_DIR, SKILLS_DIR
from app.integrations.fx_history import (
    BankOfEnglandFxSeriesFetcher,
    ChainedFxQuoteFetcher,
    FxProviderUnavailable,
    FxUnsupportedPair,
)
from app.repositories.backtest_repo import BacktestIntegrityError, BacktestRepository
from app.repositories.fx_quote_repo import (
    FxQuote,
    FxQuoteRepository,
    FxUnavailableAttempt,
)
from app.repositories.historical_price_repo import (
    EvidenceMissingError,
    HistoricalPriceRepository,
)
from app.services.backtest.historical_price_evidence import (
    FX_PAIR,
    FxSeriesFetcher,
    ProviderFailure,
)
from app.services.backtest.benchmark_evidence import (
    BenchmarkEvidenceError,
    BenchmarkEvidenceService,
)
from app.services.backtest.etf_universe import (
    BITCOIN_SLEEVE_PARAM,
    ETF_EVIDENCE_REVISIONS_PARAM,
    ETF_UNIVERSE_HOST_PARAMS,
    ETF_UNIVERSE_VERSION,
    ETF_UNIVERSE_VERSION_PARAM,
    load_etf_universe,
    resolve_etf_universe_pin,
)
from app.services.backtest.point_in_time_membership import (
    POINT_IN_TIME_POLICY_VERSION,
)
from app.services.backtest.price_corrections import resolve as resolve_correction
from app.services.backtest.price_corrections import resolve_dividends
from app.services.backtest.reconstruction_roster import CapturedRosterV1
from app.services.backtest.run_input_manifest import (
    LeftOutDatesV1,
    PinnedSecurityEvidenceV1,
    PriceCorrectionV1,
    RunInputManifestError,
    SettlingExitType,
    SourcePricesV1,
    TerminalExitV1,
    build_run_input_manifest,
)
from app.services.backtest.sector_reference import (
    SECTOR_ASSIGNMENTS_PARAM,
    SECTOR_HOST_PARAMS,
    SECTOR_REFERENCE_VERSION_PARAM,
    build_sector_pin,
    load_sector_reference,
)
from app.services.backtest.skill_discovery import (
    StrategyDescriptorV1,
    StrategyDiscoveryResultV1,
    discover_strategies,
)
from app.services.backtest.snapshot_profile import CoverageSummaryV1, SnapshotProfileV1
from app.services.backtest.strategy_job import (
    BacktestEnqueueResultV1,
    BacktestSubmissionV1,
    PreparationSubmissionV1,
    PreparationEnqueueResultV1,
    RegimeBenchmarkPinV1,
    RunUniverseSelectionV1,
    StrategyJobConflict,
)
from app.services.backtest.strategy_job_service import StrategyJobService
from app.services.backtest.strategy_protocol import (
    JsonValue,
    validate_strategy_parameters,
)
from app.services.backtest.trading_calendar import (
    CalendarContractError,
    TradingCalendar,
)
from app.services.price_checks import open_repository, source_prices

#: The only currency pair v1 needs to resolve -- ``base_currency`` and every
#: evidence ``currency`` are both closed to ``{"GBP", "USD"}`` (the same
#: ``Literal`` ``BacktestSubmissionV1``/``LegitimateExclusionProofV1`` already
#: enforce), so exactly one cross-currency pair can ever exist.
_CURRENCY_PAIR: dict[frozenset[str], str] = {frozenset({"GBP", "USD"}): "GBPUSD=X"}

logger = logging.getLogger(__name__)

#: Provider key under which a definitive all-providers-miss is negatively
#: cached in ``fx_unavailable_attempts`` -- one key per chain, so a repeat
#: preparation after a definitive miss never re-walks the providers.
_FX_BACKFILL_CHAIN_PROVIDER = "backfill_chain"

#: Log/summary caps so a huge roster can neither produce an unbounded log
#: line nor overflow the worker's 500-char failure_detail budget.
_MAX_LOGGED_PROBLEMS = 100
_MAX_SUMMARIES = 3

#: Calendar-day buffer prepended to the ingested FX series window so the
#: first run session always has an on-or-before close even when the
#: provider's first row lands mid-week (#459).
_FX_SERIES_WINDOW_BUFFER_DAYS = 7


def _benchmark_in_universe(
    benchmark: object, command: "BacktestLaunchCommandV1"
) -> bool:
    """Whether ``benchmark`` is a security in the prepared trade universe."""
    selection = command.universe_selection
    if selection is None or not isinstance(benchmark, str) or not benchmark:
        return False
    return benchmark in selection.canonical_security_ids


def _month_start(month: str) -> date:
    """Return the first calendar day of a ``YYYY-MM`` month string."""
    return date.fromisoformat(f"{month}-01")


def _month_after(month: str) -> date:
    """Return the first calendar day of the month after ``YYYY-MM``."""
    year, value = (int(part) for part in month.split("-"))
    return date(year + (value == 12), value % 12 + 1, 1)


@dataclass(frozen=True)
class LaunchFieldError:
    """One structured, per-field launch validation failure.

    ``field`` is either a stable form field id (``strategy_id``,
    ``start_month``, ``end_month``, ``base_currency``, ``starting_capital``,
    or a ``param__<name>`` dynamic parameter id) or ``"form"`` for a
    whole-submission failure with no single associated control.
    """

    field: str
    message: str


class BacktestLaunchValidationError(ValueError):
    """Raised for any correctable launch failure -- no job is ever created.

    Carries every field-level error at once (never just the first) so the
    route can render one linked, focused error summary.
    """

    def __init__(self, errors: tuple[LaunchFieldError, ...]) -> None:
        if not errors:
            raise ValueError("a validation error requires at least one field error")
        self.errors = errors
        super().__init__("; ".join(f"{e.field}: {e.message}" for e in errors))


class _RosterEvidenceError(ValueError):
    """Internal: a roster-evidence resolution problem, always converted to
    a :class:`BacktestLaunchValidationError` before leaving this module."""

    code = "required_data_missing"

    #: The message is composed entirely by this module (never raw
    #: exception text), so the worker may surface it verbatim.
    user_safe_message = True


_SETTLING_EXIT_TYPES = frozenset(get_args(SettlingExitType))


def point_in_time_roster(
    repo: BacktestRepository, profile_hash: str
) -> CapturedRosterV1 | None:
    """Return the profile's captured roster when it is point-in-time (#82)."""
    try:
        profile = repo.snapshot_profile(profile_hash)
        if (
            profile is None
            or profile.roster_policy_version != POINT_IN_TIME_POLICY_VERSION
        ):
            return None
        raw = repo.roster_manifest_json(profile.roster_digest)
        if raw is None:
            raise _RosterEvidenceError("The active profile's roster is missing.")
        return CapturedRosterV1.from_json(profile.roster_digest, raw)
    except (BacktestIntegrityError, KeyError, TypeError, ValueError) as exc:
        raise _RosterEvidenceError(str(exc)) from exc


def pinned_terminal_exits(
    roster: CapturedRosterV1 | None,
    security_ids: tuple[str, ...],
    start_month: str,
    end_month: str,
) -> tuple[TerminalExitV1, ...]:
    """Pin each run security's settling roster exit inside the run window (#82).

    Values are copied from the captured roster, so a run never reads
    ``index_membership.db``. A V1 roster (``None``) pins nothing; a
    malformed exit raises :class:`_RosterEvidenceError`.
    """
    if roster is None:
        return ()
    window_start, window_end = _month_start(start_month), _month_after(end_month)
    pinned = set(security_ids)
    exits: list[TerminalExitV1] = []
    for member in roster.members:
        item = member.terminal_exit
        if (
            item is None
            or member.security_id not in pinned
            or item.event_type not in _SETTLING_EXIT_TYPES
        ):
            continue
        price = item.terminal_price
        try:
            if price is not None and not math.isfinite(price):
                raise ValueError("terminal price is not finite")
            exit_session = date.fromisoformat(item.exit_date)
            if not window_start <= exit_session < window_end:
                continue
            exits.append(
                TerminalExitV1(
                    security_id=member.security_id,
                    exit_session=exit_session,
                    exit_type=cast(SettlingExitType, item.event_type),
                    terminal_price_native=None
                    if price is None
                    else Decimal(repr(price)),
                    source_digest=item.event_digest,
                )
            )
        except (TypeError, ValueError) as exc:
            raise _RosterEvidenceError(
                f"The terminal exit of {member.security_id!r} is malformed."
            ) from exc
    return tuple(exits)


def pinned_left_out_dates(
    security_ids: tuple[str, ...], start_month: str, end_month: str
) -> tuple[LeftOutDatesV1, ...]:
    """Pin the left-out dates that are turned on in Past prices (gh-151).

    They come from the overrides, not the findings, so one keeps working when a
    later price check no longer raises the finding it was made from.

    Ranges are cut to the run window and joined where they overlap, so equal
    effective choices give equal runs.
    """
    if not PRICE_CHECKS_DB.exists():
        return ()
    first = _month_start(start_month)
    last = _month_after(end_month) - timedelta(days=1)
    wanted = set(security_ids)
    chosen = sorted(
        (o.security_id, max(o.start_date, first), min(o.end_date, last))
        for o in open_repository().overrides()
        if o.enabled
        and o.kind == "leave_out"
        and o.security_id in wanted
        and o.start_date <= last
        and o.end_date >= first
    )
    joined: list[LeftOutDatesV1] = []
    for security_id, start, end in chosen:
        previous = joined[-1] if joined else None
        if (
            previous is not None
            and previous.security_id == security_id
            and start <= previous.end + timedelta(days=1)
        ):
            joined.pop()
            start, end = previous.start, max(previous.end, end)
        joined.append(LeftOutDatesV1(security_id=security_id, start=start, end=end))
    return tuple(joined)


def pinned_price_corrections(
    prices: HistoricalPriceRepository,
    securities: tuple[PinnedSecurityEvidenceV1, ...],
    start_month: str,
    end_month: str,
) -> tuple[PriceCorrectionV1, ...]:
    """Pin the user's splits, payouts and dividend corrections (gh-151).

    Entries for another source, or for prices since replaced, do not apply.
    Splits before the run still count: they change the history it looks back on.
    """
    if not PRICE_CHECKS_DB.exists():
        return ()
    first = _month_start(start_month)
    after = _month_after(end_month)
    pinned = {(item.security_id, item.price_revision) for item in securities}
    found: list[PriceCorrectionV1] = []
    repo = open_repository()
    for fix in repo.fixes():
        if (
            fix.source != "App"
            or (fix.security_id, fix.data_revision) not in pinned
            or fix.day >= after
            or (fix.kind == "payout" and fix.day < first)
        ):
            continue
        access = prices.open_read(fix.data_revision)
        try:
            found.append(resolve_correction(access, fix))
        finally:
            access.close()
    for o in repo.overrides():
        start = max(o.start_date, first)
        end = min(o.end_date, after - timedelta(days=1))
        if (
            not o.enabled
            or o.kind != "dividends"
            or o.amount is None
            or (o.security_id, o.data_revision) not in pinned
            or start > end
        ):
            continue
        access = prices.open_read(o.data_revision)
        access.corrections = tuple(
            x for x in found if x.kind == "split" and x.security_id == o.security_id
        )
        try:
            found += resolve_dividends(access, start, end, o.amount)
        finally:
            access.close()
    return tuple(found)


def pinned_source_prices(
    prices: HistoricalPriceRepository,
    securities: tuple[PinnedSecurityEvidenceV1, ...],
    end_month: str,
) -> tuple[SourcePricesV1, ...]:
    """Pin the prices of the sources the user chose for some dates (gh-151).

    Dates before the run count too: they change the history it looks back on.
    Raises ``ValueError`` when a chosen source no longer has those prices, rather
    than quietly using the app's.
    """
    if not PRICE_CHECKS_DB.exists():
        return ()
    last = _month_after(end_month) - timedelta(days=1)
    revisions = {item.security_id: item.price_revision for item in securities}
    repo = open_repository()
    found = (
        source_prices(
            prices.get(revisions[o.security_id]), o, repo.fixes(), through=last
        )
        for o in repo.overrides()
        if o.enabled
        and o.kind == "use_source"
        and o.security_id in revisions
        and o.start_date <= last
    )
    return tuple(item for item in found if item is not None)


@dataclass(frozen=True)
class BacktestConfigurationViewV1:
    """Everything the configuration GET view renders (Story 2.7 AC 1, 3, 4).

    ``coverage``/``coverage_error`` and ``profile`` mirror
    ``strategy_manager.py``'s existing ``_coverage_context``/
    ``_profile_context`` shape -- built fresh on every render, never cached.
    """

    strategies: tuple[StrategyDescriptorV1, ...]
    warnings: tuple[object, ...]
    coverage: CoverageSummaryV1 | None
    coverage_error: str | None
    profile: SnapshotProfileV1 | None


@dataclass(frozen=True)
class BacktestLaunchCommandV1:
    """One form-neutral launch request -- already decoded to exact JSON
    scalar types by the route's codec, but re-verified in full by
    :meth:`BacktestLaunchService.launch` before anything is persisted."""

    strategy_id: str
    rendered_profile_hash: str | None
    start_month: str
    end_month: str
    base_currency: Literal["GBP", "USD"]
    starting_capital: Decimal
    parameters: Mapping[str, JsonValue]
    idempotency_key: str | None = None
    universe_selection: RunUniverseSelectionV1 | None = None
    regime_benchmark: RegimeBenchmarkPinV1 | None = None


def _fx_pair(base_currency: str, security_currency: str) -> str | None:
    if base_currency == security_currency:
        return None
    return _CURRENCY_PAIR.get(frozenset({base_currency, security_currency}))


class BacktestLaunchService:
    """Orchestrates one Backtest launch end to end (Story 2.7 AC 4-8)."""

    def __init__(
        self,
        *,
        backtest_repo: BacktestRepository,
        historical_price_repo: HistoricalPriceRepository,
        fx_quote_repo: FxQuoteRepository,
        jobs: StrategyJobService,
        skills_root: Path = SKILLS_DIR,
        project_root: Path = ROOT_DIR,
        fx_fetcher: ChainedFxQuoteFetcher | None = None,
        fx_series_fetcher: FxSeriesFetcher | None = None,
        benchmark_evidence: BenchmarkEvidenceService | None = None,
    ) -> None:
        self._backtest_repo = backtest_repo
        self._historical_price_repo = historical_price_repo
        self._fx_quote_repo = fx_quote_repo
        self._jobs = jobs
        self._skills_root = skills_root
        self._project_root = project_root
        self._fx_fetcher = fx_fetcher or ChainedFxQuoteFetcher()
        self._fx_series_fetcher = fx_series_fetcher or BankOfEnglandFxSeriesFetcher()
        self._benchmark_evidence = benchmark_evidence or BenchmarkEvidenceService(
            backtest_repository=backtest_repo,
            price_repository=historical_price_repo,
        )

    def discover(self) -> StrategyDiscoveryResultV1:
        """Return one fresh Story 2.2 discovery result -- never cached."""
        return discover_strategies(self._skills_root)

    def configuration(self) -> BacktestConfigurationViewV1:
        """Return everything the configuration GET view needs to render."""
        discovery = self.discover()
        coverage: CoverageSummaryV1 | None = None
        coverage_error: str | None = None
        profile: SnapshotProfileV1 | None = None
        try:
            active = self._backtest_repo.active_snapshot_profile()
            if active is not None:
                coverage = self._backtest_repo.snapshot_coverage(active.profile_hash)
                profile = self._backtest_repo.snapshot_profile(active.profile_hash)
        except BacktestIntegrityError as exc:
            # A later failure (e.g. snapshot_profile()) must not leave an
            # earlier successful read (coverage) visible alongside the
            # error -- callers treat coverage_error as fully replacing
            # coverage, never as an annotation on top of stale data.
            coverage = None
            profile = None
            coverage_error = str(exc)
        return BacktestConfigurationViewV1(
            strategies=discovery.strategies,
            warnings=discovery.warnings,
            coverage=coverage,
            coverage_error=coverage_error,
            profile=profile,
        )

    def launch(
        self, command: BacktestLaunchCommandV1
    ) -> BacktestEnqueueResultV1 | PreparationEnqueueResultV1:
        """Validate ``command`` end to end and enqueue exactly one attempt.

        Raises :class:`BacktestLaunchValidationError` for any correctable
        problem (unknown/stale Strategy, active-profile change, an
        out-of-coverage period, invalid capital/currency, invalid
        parameters, or missing roster/FX evidence) -- no job is ever
        created on that path. Re-raises :class:`StrategyJobConflict`
        verbatim for a race Story 2.6's own atomic transaction catches
        (e.g. the profile deactivated between this method's read and the
        write), wrapped as a single ``"form"`` field error.
        """
        errors: list[LaunchFieldError] = []

        strategy = self._resolve_strategy(command.strategy_id)
        if strategy is None:
            raise BacktestLaunchValidationError(
                (
                    LaunchFieldError(
                        "strategy_id", "Choose a currently available Strategy."
                    ),
                )
            )

        active = self._backtest_repo.active_snapshot_profile()
        if active is None:
            raise BacktestLaunchValidationError(
                (LaunchFieldError("form", "No active scanner-data version is set."),)
            )
        if (
            command.rendered_profile_hash is not None
            and command.rendered_profile_hash != active.profile_hash
        ):
            raise BacktestLaunchValidationError(
                (
                    LaunchFieldError(
                        "form",
                        "The active scanner-data version changed since this "
                        "form was loaded. Choose a period again.",
                    ),
                )
            )
        profile_hash = active.profile_hash

        errors.extend(
            self._validate_period(profile_hash, command.start_month, command.end_month)
        )

        if not command.starting_capital.is_finite() or command.starting_capital <= 0:
            errors.append(
                LaunchFieldError(
                    "starting_capital", "Enter a positive, finite starting capital."
                )
            )

        # ``strategy.universe.parameter`` is a host-owned runtime input, not
        # a Strategy-authored tuning parameter.  The Strategy Manager binds
        # it only after validating the roster selection, so do not hand it
        # to the strict user-parameter validator (which correctly rejects
        # every name absent from ``strategy.parameters``).
        universe_parameter = strategy.universe.parameter
        submitted_parameters = dict(command.parameters)
        bound_universe = submitted_parameters.pop(universe_parameter, None)
        # ``regime_filter_enabled`` is a host-owned V3 switch.  The six
        # runtimes also retain the older ``block_buy_on_downtrend_enabled``
        # parameter for backwards-compatible manifests, but V3 preparation
        # contracts use this explicit switch to bind the reference pin.
        regime_filter_enabled = submitted_parameters.pop(
            "regime_filter_enabled", None
        )
        for host_param in (*SECTOR_HOST_PARAMS, *ETF_UNIVERSE_HOST_PARAMS):
            submitted_parameters.pop(host_param, None)
        if regime_filter_enabled is not None and not isinstance(
            regime_filter_enabled, bool
        ):
            errors.append(
                LaunchFieldError(
                    "param__regime_filter_enabled",
                    "regime_filter_enabled must be a boolean.",
                )
            )
        if bound_universe is not None and command.universe_selection is None:
            errors.append(
                LaunchFieldError(
                    f"param__{universe_parameter}",
                    f"unknown parameter {universe_parameter!r}",
                )
            )
        validated_parameters = validate_strategy_parameters(
            strategy.parameters, submitted_parameters, apply_defaults=True
        )
        if isinstance(validated_parameters, tuple):
            errors.extend(
                LaunchFieldError(f"param__{error.parameter_name}", error.message)
                for error in validated_parameters
            )
        elif command.universe_selection is not None:
            expected_universe = list(command.universe_selection.canonical_security_ids)
            if bound_universe != expected_universe:
                errors.append(
                    LaunchFieldError(
                        f"param__{universe_parameter}",
                        "The selected securities do not match the prepared universe.",
                    )
                )
            else:
                validated_parameters = {
                    **validated_parameters,
                    universe_parameter: bound_universe,
                }

        # gh-127: the form only sends ``block_buy_on_downtrend_enabled``; it
        # switches the regime gate on, so it must bind the pin the same way.
        # A benchmark inside the trade universe keeps the unpinned path.
        if (
            not isinstance(validated_parameters, tuple)
            and validated_parameters.get("block_buy_on_downtrend_enabled") is True
            and not _benchmark_in_universe(
                validated_parameters.get("regime_filter_benchmark_security_id"),
                command,
            )
        ):
            if regime_filter_enabled is None:
                regime_filter_enabled = True
            elif regime_filter_enabled is False:
                errors.append(
                    LaunchFieldError(
                        "param__regime_filter_enabled",
                        "regime_filter_enabled=false contradicts "
                        "block_buy_on_downtrend_enabled=true.",
                    )
                )

        if regime_filter_enabled is not None and not isinstance(
            validated_parameters, tuple
        ):
            validated_parameters = {
                **validated_parameters,
                "regime_filter_enabled": regime_filter_enabled,
            }

        if not isinstance(validated_parameters, tuple):
            validated_parameters = self._bind_sector_pin(
                strategy, command, validated_parameters, errors
            )
            validated_parameters = self._bind_etf_universe_pin(
                strategy, command, validated_parameters, errors
            )

        regime_benchmark = command.regime_benchmark
        # True while the gate is on and no failure has been reported yet.
        pin_required = False
        if (
            not isinstance(validated_parameters, tuple)
            and validated_parameters.get("regime_filter_enabled") is True
        ):
            pin_required = True
            benchmark_id = validated_parameters.get("regime_filter_benchmark_security_id")
            if command.universe_selection is None:
                # Only a preparation submission carries the regime pin.
                pin_required = False
                errors.append(
                    LaunchFieldError(
                        "param__regime_filter_benchmark_security_id",
                        "Regime-filtered launches need a prepared universe so the "
                        "SPY pin can be carried.",
                    )
                )
            if pin_required and (not isinstance(benchmark_id, str) or not benchmark_id):
                references = [
                    security_id
                    for security_id, mic, symbol, _evidence in self._backtest_repo.reference_identity_rows()
                    if mic == "ARCX" and symbol == "SPY"
                ]
                if len(references) != 1:
                    pin_required = False
                    errors.append(
                        LaunchFieldError(
                            "param__regime_filter_benchmark_security_id",
                            "A single validated SPY benchmark reference is required.",
                        )
                    )
                else:
                    benchmark_id = references[0]
                    validated_parameters = {
                        **validated_parameters,
                        "regime_filter_benchmark_security_id": benchmark_id,
                    }
                    if _benchmark_in_universe(benchmark_id, command):
                        pin_required = False
                        errors.append(
                            LaunchFieldError(
                                "param__regime_filter_benchmark_security_id",
                                "The SPY reference must stay outside the trade "
                                "universe.",
                            )
                        )
            if pin_required and isinstance(benchmark_id, str) and benchmark_id:
                if regime_benchmark is None:
                    try:
                        regime_benchmark = self._benchmark_evidence.resolve_existing(
                            benchmark_id,
                            start=_month_start(command.start_month),
                            end=_month_after(command.end_month),
                            ma_length=int(
                                validated_parameters.get("regime_filter_ma_length", 200)
                            ),
                        )
                    except (BenchmarkEvidenceError, ValueError) as exc:
                        pin_required = False
                        errors.append(
                            LaunchFieldError(
                                "param__regime_filter_benchmark_security_id", str(exc)
                            )
                        )
                elif regime_benchmark.security_id != benchmark_id:
                    pin_required = False
                    errors.append(
                        LaunchFieldError(
                            "param__regime_filter_benchmark_security_id",
                            "The selected benchmark does not match the validated SPY reference.",
                        )
                    )
        # A gate-on run without a pin fails closed and never trades.
        if pin_required and regime_benchmark is None:
            errors.append(
                LaunchFieldError(
                    "param__regime_filter_benchmark_security_id",
                    "The regime filter requires a bound SPY benchmark pin.",
                )
            )

        if errors:
            raise BacktestLaunchValidationError(tuple(errors))

        if command.universe_selection is not None:
            if command.idempotency_key is None:
                raise BacktestLaunchValidationError(
                    (
                        LaunchFieldError(
                            "form", "Preparation request identity is missing."
                        ),
                    )
                )
            try:
                return self._jobs.enqueue_preparation(
                    PreparationSubmissionV1(
                        selection=command.universe_selection,
                        strategy_id=strategy.strategy_id,
                        strategy_api_version=strategy.api_version,
                        strategy_source_digest=strategy.source_digest,
                        parameters=dict(validated_parameters),
                        start_month=command.start_month,
                        end_month=command.end_month,
                        base_currency=command.base_currency,
                        starting_capital=command.starting_capital,
                        idempotency_key=command.idempotency_key,
                        regime_benchmark=regime_benchmark,
                    )
                )
            except (StrategyJobConflict, ValueError) as exc:
                raise BacktestLaunchValidationError(
                    (LaunchFieldError("form", str(exc)),)
                ) from exc

        try:
            roster = point_in_time_roster(self._backtest_repo, profile_hash)
            securities = self._resolve_roster_evidence(
                profile_hash=profile_hash,
                snapshot_month=command.start_month,
                base_currency=command.base_currency,
                start_month=command.start_month,
                end_month=command.end_month,
                selected_security_ids=None
                if roster is None
                else self._union_member_ids(
                    profile_hash, command.start_month, command.end_month
                ),
            )
            terminal_exits = pinned_terminal_exits(
                roster,
                tuple(item.security_id for item in securities),
                command.start_month,
                command.end_month,
            )
        except _RosterEvidenceError as exc:
            raise BacktestLaunchValidationError(
                (LaunchFieldError("form", str(exc)),)
            ) from exc

        try:
            manifest = build_run_input_manifest(
                project_root=self._project_root,
                backtest_repo=self._backtest_repo,
                historical_price_repo=self._historical_price_repo,
                strategy=strategy,
                submitted_parameters=cast(
                    Mapping[str, JsonValue], validated_parameters
                ),
                profile_hash=profile_hash,
                start_month=command.start_month,
                end_month=command.end_month,
                base_currency=command.base_currency,
                starting_capital=command.starting_capital,
                securities=securities,
                terminal_exits=terminal_exits,
                left_out_dates=pinned_left_out_dates(
                    tuple(item.security_id for item in securities),
                    command.start_month,
                    command.end_month,
                ),
                price_corrections=pinned_price_corrections(
                    self._historical_price_repo,
                    securities,
                    command.start_month,
                    command.end_month,
                ),
                source_prices=pinned_source_prices(
                    self._historical_price_repo, securities, command.end_month
                ),
            )
        except (RunInputManifestError, EvidenceMissingError, ValueError) as exc:
            raise BacktestLaunchValidationError(
                (LaunchFieldError("form", str(exc)),)
            ) from exc

        submission = BacktestSubmissionV1(
            strategy_id=strategy.strategy_id,
            strategy_api_version=strategy.api_version,
            strategy_source_digest=strategy.source_digest,
            parameters=dict(manifest.parameters),
            profile_hash=profile_hash,
            start_month=command.start_month,
            end_month=command.end_month,
            base_currency=command.base_currency,
            starting_capital=command.starting_capital,
            run_input_manifest_digest=manifest.digest(),
            execution_contract_digest=manifest.execution_contract_digest(),
            canonical_manifest_json=manifest.canonical_json(),
            idempotency_key=command.idempotency_key,
        )
        try:
            return self._jobs.enqueue_backtest(submission)
        except StrategyJobConflict as exc:
            raise BacktestLaunchValidationError(
                (LaunchFieldError("form", str(exc)),)
            ) from exc

    def _bind_sector_pin(
        self,
        strategy: StrategyDescriptorV1,
        command: BacktestLaunchCommandV1,
        parameters: Mapping[str, Any],
        errors: list[LaunchFieldError],
    ) -> dict[str, Any]:
        """Seal the resolved sector assignments for a sector-aware Strategy."""
        declared = {p.name for p in strategy.parameters}
        if SECTOR_REFERENCE_VERSION_PARAM not in declared:
            return dict(parameters)
        selection = command.universe_selection
        if selection is None:
            errors.append(
                LaunchFieldError("form", "This Strategy requires a prepared universe.")
            )
            return dict(parameters)
        try:
            reference = load_sector_reference()
        except ValueError as exc:
            errors.append(
                LaunchFieldError("form", f"Sector reference is unusable: {exc}")
            )
            return dict(parameters)
        symbols = {
            security_id: symbol
            for security_id, _mic, symbol, _evidence in (
                self._backtest_repo.identity_rows()
            )
            if isinstance(symbol, str) and symbol
        }
        selected = selection.canonical_security_ids
        pin = build_sector_pin(selected, symbols, reference)
        assignments = cast(Mapping[str, str], pin[SECTOR_ASSIGNMENTS_PARAM])
        min_members = parameters.get("min_sector_members", 1)
        largest = max(Counter(assignments.values()).values(), default=0)
        if largest < min_members:
            errors.append(
                LaunchFieldError(
                    "form",
                    f"No sector reaches {min_members} mapped members: "
                    f"{len(assignments)} of {len(selected)} selected securities "
                    "have a pinned sector assignment.",
                )
            )
        return {**parameters, **pin}

    def _bind_etf_universe_pin(
        self,
        strategy: StrategyDescriptorV1,
        command: BacktestLaunchCommandV1,
        parameters: Mapping[str, Any],
        errors: list[LaunchFieldError],
    ) -> dict[str, Any]:
        """Seal the ETF list digest and per-symbol evidence revisions."""
        if ETF_UNIVERSE_VERSION_PARAM not in {p.name for p in strategy.parameters}:
            return dict(parameters)
        if parameters.get(ETF_UNIVERSE_VERSION_PARAM) != ETF_UNIVERSE_VERSION:
            errors.append(LaunchFieldError("form", "Unsupported ETF universe version."))
            return dict(parameters)
        try:
            universe = load_etf_universe()
        except ValueError as exc:
            errors.append(LaunchFieldError("form", str(exc)))
            return dict(parameters)
        pin, problems = resolve_etf_universe_pin(
            universe,
            self._historical_price_repo,
            start=_month_start(command.start_month),
            end=_month_after(command.end_month),
            include_optional=parameters.get(BITCOIN_SLEEVE_PARAM) is True,
        )
        errors.extend(
            LaunchFieldError("form", f"ETF evidence unavailable: {problem}")
            for problem in problems
        )
        if not problems and not pin[ETF_EVIDENCE_REVISIONS_PARAM]:
            errors.append(
                LaunchFieldError("form", "No pinned ETF is listed in the run period.")
            )
        return {**parameters, **pin}

    def _resolve_strategy(self, strategy_id: str) -> StrategyDescriptorV1 | None:
        for strategy in self.discover().strategies:
            if strategy.strategy_id == strategy_id:
                return strategy
        return None

    def _validate_period(
        self, profile_hash: str, start_month: str, end_month: str
    ) -> tuple[LaunchFieldError, ...]:
        errors: list[LaunchFieldError] = []
        for field, value in (("start_month", start_month), ("end_month", end_month)):
            try:
                TradingCalendar.months_inclusive(value, value)
            except CalendarContractError:
                errors.append(
                    LaunchFieldError(field, "Use a valid calendar month in YYYY-MM.")
                )
        if errors:
            return tuple(errors)
        if start_month > end_month:
            return (
                LaunchFieldError(
                    "end_month", "End month must be on or after start month."
                ),
            )
        try:
            coverage = self._backtest_repo.snapshot_coverage(profile_hash)
        except BacktestIntegrityError as exc:
            return (LaunchFieldError("form", str(exc)),)
        in_one_interval = any(
            interval.start_month <= start_month and end_month <= interval.end_month
            for interval in coverage.intervals
        )
        if not in_one_interval:
            return (
                LaunchFieldError(
                    "form",
                    "Choose a period inside one contiguous Ready interval.",
                ),
            )
        return ()

    def _union_member_ids(
        self, profile_hash: str, start_month: str, end_month: str
    ) -> tuple[str, ...]:
        """Every security with a valid scan in any month of the run (#82)."""
        try:
            union = {
                security_id
                for month in TradingCalendar.months_inclusive(start_month, end_month)
                for security_id, _ in self._backtest_repo.snapshot_member_revisions(
                    profile_hash, month
                )
            }
        except BacktestIntegrityError as exc:
            raise _RosterEvidenceError(str(exc)) from exc
        if not union:
            raise _RosterEvidenceError(
                "The active profile's roster has no members for the chosen period."
            )
        return tuple(sorted(union))

    def _resolve_roster_evidence(
        self,
        *,
        profile_hash: str,
        snapshot_month: str,
        base_currency: Literal["GBP", "USD"],
        start_month: str,
        end_month: str,
        selected_security_ids: tuple[str, ...] | None = None,
        pin_fx: bool = True,
    ) -> tuple[PinnedSecurityEvidenceV1, ...]:
        """Pin every active-profile roster member's price/action/FX
        evidence for ``snapshot_month`` -- the chosen period's start month,
        a deterministic (if necessarily approximate, per Design Notes)
        choice of which month's committed roster represents "the full
        active-profile roster" for the whole Run.

        ``start_month``/``end_month`` bound the Run window the ingested FX
        series must span (#459). Whenever any security needs FX, the daily
        ``GBPUSD=X`` series over that window is ingested into the
        historical price cache and its content-addressed revision is
        pinned as every FX-needing security's ``fx_revision`` -- the
        engine replays FX through the historical price cache, where a
        single-day ``fx_quotes`` digest never resolves. Re-ingesting the
        same window converges to the same ``data_revision`` (content
        addressing), so repeated preparations stay consistent.
        """
        try:
            if selected_security_ids is None:
                members = self._backtest_repo.snapshot_member_revisions(
                    profile_hash, snapshot_month
                )
            else:
                resolver = getattr(self._backtest_repo, "selected_member_revisions", None)
                members = (
                    resolver(profile_hash, snapshot_month, selected_security_ids)
                    if resolver is not None
                    else self._backtest_repo.snapshot_member_revisions(
                        profile_hash, snapshot_month
                    )
                )
        except BacktestIntegrityError as exc:
            raise _RosterEvidenceError(str(exc)) from exc
        if not members and selected_security_ids is None:
            raise _RosterEvidenceError(
                "The active profile's roster has no members for the chosen period."
            )
        if selected_security_ids is not None:
            selected_order = tuple(dict.fromkeys(selected_security_ids))
            selected = set(selected_order)
            members = tuple(item for item in members if item[0] in selected)
            resolved_ids = {item[0] for item in members}
            missing = tuple(
                security_id
                for security_id in selected_order
                if security_id not in resolved_ids
            )
            if missing:
                fallback = getattr(
                    self._historical_price_repo,
                    "latest_revisions_for_securities",
                    None,
                )
                identities = {
                    security_id: (symbol, currency)
                    for security_id, symbol, _mic, currency in getattr(
                        self._backtest_repo, "roster_member_identities", lambda _profile: ()
                    )(profile_hash)
                }
                if fallback is not None:
                    for security_id, revision in fallback(missing):
                        expected = identities.get(security_id)
                        try:
                            evidence = self._historical_price_repo.get(revision)
                        except EvidenceMissingError:
                            continue
                        if (
                            expected is not None
                            and evidence.security_id == security_id
                            and evidence.provider in {"yfinance", "wiki"}
                            and evidence.requested_symbol == expected[0]
                            and evidence.observed_symbol == expected[0]
                            and evidence.currency == expected[1]
                        ):
                            members += ((security_id, revision),)
                members = tuple(item for item in members if item[0] in selected)
            member_by_security = dict(members)
            members = tuple(
                (security_id, member_by_security[security_id])
                for security_id in selected_order
                if security_id in member_by_security
            )
            if {item[0] for item in members} != selected:
                raise _RosterEvidenceError("Selected evidence is unavailable.")
        fx_as_of = f"{snapshot_month}-01"
        revision_by_security = dict(members)
        # Evidence is emitted in the roster's own order regardless of
        # which securities needed a backfill -- a cold cache must produce
        # the same manifest identity as a warm one.
        evidence_by_security: dict[str, PinnedSecurityEvidenceV1] = {}
        # Roster-order ids of every security whose evidence currency
        # differs from the base -- they all share the one ingested daily
        # series revision pinned below (#459).
        fx_security_ids: list[str] = []
        # Collect every problem across the whole roster (never just the
        # first) -- matching BacktestLaunchValidationError's own documented
        # "carries every field-level error at once" contract, so an
        # operator sees every missing security's evidence gap in one pass
        # instead of fixing and resubmitting one security at a time.
        problems: list[str] = []
        # Unique (pair, as_of) cache misses -> the securities waiting on
        # each. Backfilled once per miss (never per security); the fetched
        # quote proves the exact-date rate exists, while the pinned
        # revision comes from the ingested daily series below.
        fx_misses: dict[tuple[str, str], list[str]] = {}
        for security_id, revision in members:
            try:
                evidence = self._historical_price_repo.get(revision)
            except EvidenceMissingError:
                problems.append(
                    f"Pinned historical evidence is missing for {security_id!r}."
                )
                continue
            if pin_fx and evidence.currency != base_currency:
                pair = _fx_pair(base_currency, evidence.currency)
                if pair is None:
                    problems.append(
                        f"No supported FX pair for {security_id!r}'s currency "
                        f"({evidence.currency}) against {base_currency}."
                    )
                    continue
                quote = self._fx_quote_repo.get_for_pair_and_date(pair, fx_as_of)
                if quote is None:
                    fx_misses.setdefault((pair, fx_as_of), []).append(security_id)
                    continue
                fx_security_ids.append(security_id)
            evidence_by_security[security_id] = PinnedSecurityEvidenceV1(
                security_id=security_id,
                price_revision=revision,
                action_revision=revision,
                fx_revision=None,
            )
        if fx_misses:
            backfilled_ids, fx_problems, fx_summaries = self._resolve_fx_misses(
                fx_misses
            )
            fx_security_ids.extend(backfilled_ids)
            # The full per-security list is for the log only; the raised
            # error carries one actionable summary per distinct miss.
            if fx_problems:
                if len(fx_problems) > _MAX_LOGGED_PROBLEMS:
                    fx_problems = fx_problems[:_MAX_LOGGED_PROBLEMS] + [
                        f"... and {len(fx_problems) - _MAX_LOGGED_PROBLEMS} more."
                    ]
                logger.warning(
                    "FX evidence resolution problems: %s", " ".join(fx_problems)
                )
            problems.extend(fx_summaries)
        if fx_security_ids and not problems:
            series_revision = self._ingest_fx_series_revision(start_month, end_month)
            for security_id in fx_security_ids:
                revision = revision_by_security[security_id]
                evidence_by_security[security_id] = PinnedSecurityEvidenceV1(
                    security_id=security_id,
                    price_revision=revision,
                    action_revision=revision,
                    fx_revision=series_revision,
                )
        if problems:
            raise _RosterEvidenceError(" ".join(problems))
        return tuple(evidence_by_security[security_id] for security_id, _ in members)

    def _ingest_fx_series_revision(self, start_month: str, end_month: str) -> str:
        """Ingest the daily ``GBPUSD=X`` series over the Run window (#459).

        Fetches the series spanning ``start_month``'s first day (minus a
        small buffer) through ``end_month``'s boundary via the injectable
        series fetcher and commits it into the historical price cache
        under the ``fx:GBPUSD=X`` pseudo-security. ``commit`` is
        content-addressed, so re-preparing the same window converges to
        the identical revision. A provider failure degrades to a
        preparation failure whose message names the pair and window;
        anything else (e.g. a repository integrity error) propagates so
        the worker classifies it on its own merits -- never a silent
        misclassification.
        """
        window_start = _month_start(start_month) - timedelta(
            days=_FX_SERIES_WINDOW_BUFFER_DAYS
        )
        window_end = _month_after(end_month)
        try:
            payload = self._fx_series_fetcher.fetch(start=window_start, end=window_end)
            return self._historical_price_repo.commit(payload)
        except ProviderFailure as exc:
            logger.warning(
                "FX series ingestion failed for %s (%s..%s): %s",
                FX_PAIR,
                window_start.isoformat(),
                window_end.isoformat(),
                exc,
            )
            raise _RosterEvidenceError(
                f"Historical FX rate series for {FX_PAIR} covering "
                f"{start_month} to {end_month} could not be ingested -- "
                f"retry preparation, or choose a later start month if the "
                f"pair is unavailable for this window."
            ) from exc

    def _resolve_fx_misses(
        self,
        fx_misses: Mapping[tuple[str, str], list[str]],
    ) -> tuple[list[str], list[str], list[str]]:
        """Backfill each unique FX cache miss through the provider chain.

        Returns the successfully backfilled security ids (the caller pins
        the ingested daily series revision for them, #459 -- the fetched
        quote itself only proves the exact-date rate exists),
        per-security problem strings (log only), and one summary message
        per distinct miss for the raised error -- naming the date, pair,
        affected-security count, and the mode-specific remedy: (a)
        fetchable but the fetch failed ("retry preparation"), or (b) no
        provider has the rate ("choose a later start month").
        """
        backfilled: list[str] = []
        per_security: list[str] = []
        summaries: list[str] = []
        for (pair, as_of), security_ids in fx_misses.items():
            outcome, quote = self._fetch_or_classify(pair, as_of)
            if outcome == "fetched" and quote is not None:
                # The quote is persisted and its exact-date rate proven;
                # the pinned revision still comes from the ingested daily
                # series, never from the quote's own digest (#459).
                backfilled.extend(security_ids)
                continue
            for security_id in security_ids:
                per_security.append(
                    f"Pinned historical FX evidence is unavailable for "
                    f"{security_id!r} as of {as_of}."
                )
            count = len(security_ids)
            if outcome == "transient":
                summaries.append(
                    f"Historical FX evidence for {as_of} ({pair}) could not be "
                    f"fetched for {count} securities — retry preparation."
                )
            elif outcome == "unsupported":
                summaries.append(
                    f"Currency pair {pair} is not supported by any configured "
                    f"FX provider — remove affected securities or extend the "
                    f"provider mapping."
                )
            else:
                summaries.append(
                    f"No FX rate is available for {as_of} ({pair}) for {count} "
                    f"securities — choose a later start month."
                )
        # The worker truncates failure_detail at 500 chars -- keep the
        # remedy-bearing summaries inside that budget.
        if len(summaries) > _MAX_SUMMARIES:
            summaries = summaries[:_MAX_SUMMARIES] + [
                f"... and {len(summaries) - _MAX_SUMMARIES} more distinct FX gaps."
            ]
        return backfilled, per_security, summaries

    def _fetch_or_classify(self, pair: str, as_of: str) -> tuple[str, FxQuote | None]:
        """Fetch one missed (pair, as_of) and classify the outcome.

        Returns ``(outcome, quote)`` where outcome is ``"fetched"`` (the
        persisted quote is returned -- it proves the exact-date rate
        exists, while the pinned revision comes from the ingested daily
        series, #459), ``"transient"``
        (the chain raised -- never negatively cached), ``"unsupported"`
        (no provider series for the pair), or ``"definitive"`` (no
        provider has the rate; negatively cached under the
        ``backfill_chain`` provider key so a repeat preparation fails
        immediately without any network fetch).
        """
        attempt = self._fx_quote_repo.get_unavailable_attempt(
            _FX_BACKFILL_CHAIN_PROVIDER, pair, as_of
        )
        try:
            requested = date.fromisoformat(as_of)
            lookup_date = (
                (requested - timedelta(days=1)).isoformat()
                if attempt is not None and attempt.reason == "no_rate"
                else as_of
            )
            quote = self._fx_fetcher.fetch_on_or_before(pair, lookup_date)
        except FxUnsupportedPair as exc:
            logger.warning("FX pair unsupported: %s", exc)
            return "unsupported", None
        except FxProviderUnavailable as exc:
            logger.warning(
                "FX backfill chain failed for %s as of %s: %s", pair, as_of, exc
            )
            return "transient", None
        except Exception as exc:  # never let a fetch bug crash the worker
            logger.warning(
                "FX backfill chain raised unexpectedly for %s as of %s: %s",
                pair,
                as_of,
                exc,
            )
            return "transient", None
        if quote is None:
            self._fx_quote_repo.record_unavailable_attempt(
                FxUnavailableAttempt(
                    provider=_FX_BACKFILL_CHAIN_PROVIDER,
                    pair=pair,
                    requested_date=as_of,
                    reason="no_rate",
                )
            )
            return "definitive", None
        self._fx_quote_repo.insert_or_get(quote)
        return "fetched", quote


__all__ = [
    "BacktestConfigurationViewV1",
    "BacktestLaunchCommandV1",
    "BacktestLaunchService",
    "BacktestLaunchValidationError",
    "LaunchFieldError",
]
