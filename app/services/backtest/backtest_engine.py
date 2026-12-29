"""Deterministic Backtest simulation engine (Story 2.4, AD-3/AD-6/AD-10/
AD-12/AD-13/AD-20).

``run_simulation`` replays one pinned :class:`RunInputManifestV1` through a
simulated, isolated portfolio: it iterates the manifest's canonical session
timeline, calls a resolved ``StrategyProtocolV1`` implementation through
bounded ``MarketViewV1``/``PortfolioView`` objects, applies pinned corporate
actions and FX exactly once per session via the existing
``corporate_actions``/``currency`` policy helpers, executes SELL-before-BUY
next-session-open fills with integer-floor sizing, and emits one
deterministic :class:`SimulationOutputV1` (Trade Log events + Equity Curve +
final open-position marks).

This module is deliberately pure and in-memory. It never imports the live
trading agent (``app.agents.trader.trader_agent``), any other module under
``app.agents``, ``trades_repo``, ``cash_balances_repo``,
``position_state_repo``, any broker/order builder, ``BacktestRepository``,
or ``HistoricalPriceRepository`` -- it consumes only a
:class:`RunInputManifestV1`, a caller-supplied ``MarketView`` factory, a
resolved ``StrategyProtocolV1`` implementation, plain pre-resolved evidence
(:class:`SecurityMarketDataV1`/``StoredHistoricalEvidence``), and immutable
policy constants. Callers (a future Story 2.5/2.6 worker, or a test) own
resolving evidence through the real repositories and handing this module
plain data -- exactly the same seam ``MarketView`` itself is constructed
through.

Design notes
------------
``MarketViewV1.price_history`` intentionally exposes only the bounded
*split-continuous* plane (Story 2.3, AD-6) -- the one plane a Strategy may
see. Fills and valuation must never use that plane or any provider-native/
adjusted close; they use only the exact *as-traded* plane
(``HistoricalMarketPlanes.as_traded()``). Because the as-traded plane is not
reachable through ``MarketViewV1``, direct callers build
``HistoricalMarketPlanes`` from the same pinned evidence a caller already
resolved for ``MarketView`` (via :class:`SecurityMarketDataV1`). The worker
path passes a run-scoped mapping so the Engine and Strategy-facing views share
those immutable planes.

A security's MIC trading calendar is derived from its pinned evidence's own
``exchange_timezone`` (``America/New_York`` -> XNYS, ``Europe/London`` ->
XLON) -- the same mapping already used by
``historical_initialization_engine.py``/``bau_capture_coordinator.py`` --
rather than inventing a new manifest field for it.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, DecimalException, ROUND_CEILING, ROUND_DOWN
from enum import StrEnum
from typing import Any, Literal, MutableMapping, Protocol, cast

from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator

from app.services.backtest.corporate_actions import (
    actions_as_paid,
    PositionState,
    apply_dividend_cash,
    apply_split,
)
from app.services.backtest.currency import (
    CurrencyPolicyError,
    PreparedFxCloses,
    convert_to_base,
    prepare_fx_closes,
)
from app.services.backtest.market_planes import (
    AsTradedRow,
    CorporateAction,
    HistoricalMarketPlanes,
    MarketDataPolicyError,
    deterministic_decimal_context,
    quantize_eight,
)
from app.services.backtest.run_input_manifest import (
    LeftOutDatesV1,
    RunInputManifestV1,
    SettlingExitType,
    TerminalExitV1,
)
from app.services.backtest.strategy_explanation import SignalExplanationV1
from app.services.backtest.strategy_protocol import (
    InitialEntrySelectionProviderV1,
    InitialEntrySelectionV1,
    MarketViewV1,
    PortfolioView,
    PositionSummaryV1,
    Signal,
    SignalSide,
    StrategyParameters,
    StrategyProtocolError,
    StrategyProtocolErrorCode,
    StrategyProtocolV1,
    validate_entry_signals,
    validate_exit_signals,
    validate_initial_entry_selection,
    validate_position_size,
)
from app.services.backtest.trading_calendar import TradingCalendar

# ---------------------------------------------------------------------------
# Fatal errors
# ---------------------------------------------------------------------------


class SimulationErrorCode(StrEnum):
    """Engine-specific stable fatal-failure codes.

    Kept deliberately small: wherever an existing policy module already
    owns a stable code for a failure category (``MarketDataPolicyError``/
    ``CurrencyPolicyError``'s ``"integrity_error"``/``"unsupported_
    corporate_action"``/``"unsupported_quote_unit"``/``"fx_missing"``/
    ``"fx_ambiguous"``/``"fx_stale"``/``"unsupported_currency"``, or
    ``StrategyProtocolErrorCode``'s protocol-container codes),
    :class:`SimulationError` reuses that exact code string unmodified
    rather than remapping it -- there is exactly one stable vocabulary per
    failure origin, never a second translation layer.
    """

    MISSING_PINNED_EVIDENCE = "missing_pinned_evidence"
    MISSING_REQUIRED_OPEN = "missing_required_open"
    MISSING_REQUIRED_CLOSE = "missing_required_close"
    UNSUPPORTED_EXCHANGE_TIMEZONE = "unsupported_exchange_timezone"
    INVALID_STRATEGY_IMPLEMENTATION = "invalid_strategy_implementation"
    INVARIANT_VIOLATION = "invariant_violation"


class SimulationError(Exception):
    """One typed, inspectable fatal simulation failure with session/month
    context (AC 6).

    Raised for an unsupported corporate action, ambiguous/missing/stale
    required FX, tampered/missing pinned evidence, arithmetic failure, or
    an impossible portfolio invariant. Never raised for an ordinary
    business-rule rejection of one signal/fill -- those are recorded as a
    :class:`SkippedSignalEventV1` and processing continues.
    """

    def __init__(self, *, code: str, session: date, message: str) -> None:
        self.code = code
        self.session = session
        self.month = f"{session.year:04d}-{session.month:02d}"
        super().__init__(message)


def _fatal(code: str, session: date, message: str) -> SimulationError:
    return SimulationError(code=code, session=session, message=message)


# ---------------------------------------------------------------------------
# Skipped-event reason codes
# ---------------------------------------------------------------------------


class SkipReasonCode(StrEnum):
    """Stable, machine-readable reasons a signal/fill was skipped rather
    than executed -- business-rule rejections, never fatal (AC 2/3/4)."""

    DUPLICATE_SIGNAL = "duplicate_signal"
    SIGNAL_SESSION_MISMATCH = "signal_session_mismatch"
    INELIGIBLE_SECURITY = "ineligible_security"
    POSITION_CONFLICT = "position_conflict"
    INSUFFICIENT_CASH = "insufficient_cash"
    POSITION_SIZE_ZERO = "position_size_zero"
    ALLOCATION_UNAFFORDABLE = "allocation_unaffordable"
    FILL_BEYOND_END = "fill_beyond_end"
    MAX_CONCURRENT_POSITIONS = "max_concurrent_positions"
    SECURITY_EXITED = "security_exited"
    #: The user left this security's prices out on this session (gh-151).
    PRICES_LEFT_OUT = "prices_left_out"
    #: A fill session after the last observation, or evidence without rows.
    NO_PRICE_AFTER_EVIDENCE_END = "no_price_after_evidence_end"
    #: A fill session before the first observation (a point-in-time joiner).
    NO_PRICE_BEFORE_EVIDENCE_START = "no_price_before_evidence_start"


class CandidateAuditDisposition(StrEnum):
    PREFLIGHT_REJECTED = "preflight_rejected"
    FULL_BOOK_REJECTED = "full_book_rejected"
    COMPETITION_REJECTED = "competition_rejected"
    FILLED = "filled"
    FILL_REJECTED = "fill_rejected"


# ---------------------------------------------------------------------------
# Trade Log event / Equity Curve / output models
# ---------------------------------------------------------------------------


class _EngineModel(BaseModel):
    """Frozen, strict, extra-forbidding base, matching ``_StrategyModel``/
    ``_RunInputModel``'s established immutability convention."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, allow_inf_nan=False
    )


class CandidateAuditOrderV1(_EngineModel):
    """One pending order included in a candidate's allocation snapshot.

    For a pending SELL, ``fill_session`` shows when the slot can be reused;
    the audit retains orders after the candidate's intended fill as well so
    cross-calendar deferrals remain explainable.
    """

    security_id: str
    signal_session: date
    fill_session: date
    side: SignalSide
    reserved_base: Decimal | None = None


class CandidateAuditEvidenceV1(_EngineModel):
    """Opaque Skill input and exact host inputs for one BUY candidate.

    ``host_cohort_position`` is the canonical engine-order position after
    preflight. ``allocator_position`` is the priority-sorted position the
    slot allocator considered; neither replaces the Skill's priority.
    """

    candidate_sequence: int = Field(ge=1)
    signal_session: date
    security_id: str = Field(min_length=1)
    side: SignalSide = SignalSide.BUY
    rule_id: str = Field(min_length=1)
    priority: Decimal | None = None
    explanation: SignalExplanationV1 | None = None
    intended_fill_session: date | None = None
    host_cohort_position: int | None = Field(default=None, ge=1)
    allocator_position: int | None = Field(default=None, ge=1)
    position_cap: int | None = Field(default=None, ge=1)
    held_security_ids: tuple[str, ...] = ()
    pending_buy_orders: tuple[CandidateAuditOrderV1, ...] = ()
    prior_cohort_admitted_security_ids: tuple[str, ...] = ()
    pending_sell_releases: tuple[CandidateAuditOrderV1, ...] = ()
    occupied_slots: int = Field(ge=0)
    available_slots_before_cohort: int | None = Field(default=None, ge=0)
    available_slots_before_candidate: int | None = Field(default=None, ge=0)
    pending_buy_reservation_base: Decimal = Decimal(0)
    allocation_target_base: Decimal | None = None


class CandidateAuditV1(CandidateAuditEvidenceV1):
    """One completed candidate decision linked to its economic event."""

    outcome_session: date
    disposition: CandidateAuditDisposition
    reason_code: str | None = None
    event_sequence: int = Field(ge=1)


def _serialize_share_quantity(value: Decimal) -> int | str:
    """Keep whole-share legacy JSON numeric while preserving fractions exactly."""
    return int(value) if value == value.to_integral_value() else str(value)


class SkippedSignalEventV1(_EngineModel):
    """One signal that was validated but not scheduled/executed."""

    kind: Literal["skipped_signal"] = "skipped_signal"
    security_id: str = Field(min_length=1)
    side: SignalSide
    signal_session: date
    rule_id: str = Field(min_length=1)
    reason: SkipReasonCode
    detail: str = Field(min_length=1)
    sequence: int = Field(ge=1)


class EntryFillEventV1(_EngineModel):
    """One executed BUY fill opening a position."""

    kind: Literal["entry_fill"] = "entry_fill"
    security_id: str = Field(min_length=1)
    signal_session: date
    fill_session: date
    rule_id: str = Field(min_length=1)
    shares: int = Field(gt=0)
    fill_price_native: Decimal
    fill_currency: str = Field(pattern=r"^[A-Z]{3}$")
    fill_quote_unit: str = Field(min_length=1)
    cost_base: Decimal
    fx_rate: Decimal | None = None
    fx_session: date | None = None
    fx_revision: str | None = None
    sequence: int = Field(ge=1)


class ExitFillEventV1(_EngineModel):
    """One executed SELL fill fully closing a position (V1's full-exit
    model -- never a partial close)."""

    kind: Literal["exit_fill"] = "exit_fill"
    security_id: str = Field(min_length=1)
    signal_session: date
    fill_session: date
    rule_id: str = Field(min_length=1)
    shares: Decimal = Field(gt=Decimal(0))
    fill_price_native: Decimal
    fill_currency: str = Field(pattern=r"^[A-Z]{3}$")
    fill_quote_unit: str = Field(min_length=1)
    proceeds_base: Decimal
    cost_basis_base: Decimal
    realized_pnl_base: Decimal
    fx_rate: Decimal | None = None
    fx_session: date | None = None
    fx_revision: str | None = None
    sequence: int = Field(ge=1)

    @field_validator("shares", mode="before")
    @classmethod
    def _coerce_legacy_integer_shares(cls, value: object) -> object:
        """Keep older callers that supplied whole-share ``int`` values valid.

        The stored and emitted value remains an exact ``Decimal``; floats and
        strings are still rejected by the strict engine model.
        """
        return Decimal(value) if type(value) is int else value

    @field_serializer("shares", when_used="json")
    def _serialize_shares(self, value: Decimal) -> int | str:
        return _serialize_share_quantity(value)


class SplitAppliedEventV1(_EngineModel):
    """One pinned split applied exactly once to a position carried into
    its effective session, before that session's signals/fills."""

    kind: Literal["split_applied"] = "split_applied"
    security_id: str = Field(min_length=1)
    session: date
    ratio: Decimal
    shares_before: Decimal
    shares_after: Decimal
    evidence_revision: str = Field(min_length=1)
    policy_version: str = Field(min_length=1)
    sequence: int = Field(ge=1)


class DividendAppliedEventV1(_EngineModel):
    """One pinned dividend credited exactly once to a position carried
    into its effective session, before that session's signals/fills."""

    kind: Literal["dividend_applied"] = "dividend_applied"
    security_id: str = Field(min_length=1)
    session: date
    per_share_amount: Decimal
    shares_carried: Decimal
    cash_credit_native: Decimal
    cash_credit_base: Decimal
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    quote_unit: str = Field(min_length=1)
    evidence_revision: str = Field(min_length=1)
    policy_version: str = Field(min_length=1)
    sequence: int = Field(ge=1)


class OpenPositionMarkEventV1(_EngineModel):
    """One open position marked at the normalized final session's exact
    as-traded close and bounded FX -- never a fabricated exit, never
    counted in Win Rate, but feeding the final Equity Curve/Total
    Return/Drawdown point (AC 7)."""

    kind: Literal["open_position_mark"] = "open_position_mark"
    security_id: str = Field(min_length=1)
    session: date
    shares: Decimal = Field(gt=Decimal(0))
    mark_price_native: Decimal
    market_value_base: Decimal
    cost_basis_base: Decimal
    unrealized_pnl_base: Decimal
    sequence: int = Field(ge=1)

    @field_validator("shares", mode="before")
    @classmethod
    def _coerce_legacy_integer_shares(cls, value: object) -> object:
        return Decimal(value) if type(value) is int else value

    @field_serializer("shares", when_used="json")
    def _serialize_shares(self, value: Decimal) -> int | str:
        return _serialize_share_quantity(value)


class TerminalSettlementEventV1(_EngineModel):
    """One held position cashed out because its company left the market --
    no commission, applied after corporate actions and before fills.

    ``left_out`` is a sale made because the user left the security's prices
    out from ``exit_session`` (gh-151): it uses the last close before then,
    and is applied before that session's corporate actions."""

    kind: Literal["terminal_settlement"] = "terminal_settlement"
    security_id: str = Field(min_length=1)
    session: date
    exit_session: date
    exit_type: SettlingExitType | Literal["left_out"]
    shares: Decimal = Field(gt=Decimal(0))
    settlement_price_native: Decimal = Field(ge=Decimal(0))
    price_basis: Literal["terminal_price", "last_close"]
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    quote_unit: str = Field(min_length=1)
    proceeds_base: Decimal
    cost_basis_base: Decimal
    realized_pnl_base: Decimal
    fx_rate: Decimal | None = None
    fx_session: date | None = None
    fx_revision: str | None = None
    source_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    sequence: int = Field(ge=1)

    @field_serializer("shares", when_used="json")
    def _serialize_shares(self, value: Decimal) -> int | str:
        return _serialize_share_quantity(value)


#: The full closed set of Trade Log work events.
TradeLogEvent = (
    EntryFillEventV1
    | ExitFillEventV1
    | SkippedSignalEventV1
    | SplitAppliedEventV1
    | DividendAppliedEventV1
    | TerminalSettlementEventV1
    | OpenPositionMarkEventV1
)


class EquityCurvePointV1(_EngineModel):
    """One canonical in-range union-calendar valuation date's total
    simulated equity, in base currency, no presentation rounding."""

    session: date
    cash_base: Decimal
    positions_value_base: Decimal
    total_equity_base: Decimal
    sequence: int = Field(ge=1)


class CashSleeveTradeEventV1(_EngineModel):
    """One cash-sleeve trade (#140): idle cash buying the sleeve security,
    or sleeve shares sold to fund a Strategy entry, at a session's open."""

    kind: Literal["cash_sleeve_trade"] = "cash_sleeve_trade"
    security_id: str = Field(min_length=1)
    session: date
    side: SignalSide
    shares: int = Field(gt=0)
    price_native: Decimal
    value_base: Decimal
    fx_rate: Decimal | None = None
    fx_session: date | None = None
    fx_revision: str | None = None
    sequence: int = Field(ge=1)


class CashSleeveValueV1(_EngineModel):
    """The cash sleeve's holding and base-currency value at a session's
    close; ``total_equity_base`` on that session's point includes it."""

    session: date
    shares: Decimal
    value_base: Decimal


#: Everything the cash sleeve records, kept apart from the Strategy's own
#: Trade Log so sleeve activity never counts as a Strategy trade.
CashSleeveEvent = CashSleeveTradeEventV1 | DividendAppliedEventV1 | SplitAppliedEventV1


class SimulationOutputV1(_EngineModel):
    """One deterministic, complete replay's Trade Log + Equity Curve +
    final open-position marks -- never emitted partially (AC 6)."""

    manifest_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    events: tuple[TradeLogEvent, ...]
    equity_curve: tuple[EquityCurvePointV1, ...]
    final_cash_base: Decimal
    final_open_positions: tuple[OpenPositionMarkEventV1, ...]
    initial_entry_selection: InitialEntrySelectionV1 | None = None
    #: Cash-sleeve activity (#140); empty unless a sleeve was supplied.
    cash_sleeve_events: tuple[CashSleeveEvent, ...] = ()
    cash_sleeve_values: tuple[CashSleeveValueV1, ...] = ()


# ---------------------------------------------------------------------------
# Internal (non-output) engine value objects
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PendingOrderV1:
    """One signal's pinned request, scheduled for a future fill.

    At most one pending order may exist per security at a time (V1's
    one-long-position model) -- a second signal for the same security
    while one is already pending is rejected as ``position_conflict``.
    """

    security_id: str
    side: SignalSide
    signal_session: date
    fill_session: date
    rule_id: str
    # BUY quantities are deliberately not strategy-owned.  A BUY carries a
    # base-currency reservation and derives its whole-share quantity at its
    # own fill open.  SELL quantities retain the existing full-exit check.
    requested_shares: int | Decimal | None
    #: Engine-owned base-currency target reserved for a shared BUY cohort.
    #: ``None`` remains the legacy/full-exit path.
    allocation_target_base: Decimal | None = None
    audit_evidence: CandidateAuditEvidenceV1 | None = None


@dataclass(frozen=True)
class SecurityMarketDataV1:
    """One security's exact pinned price/action evidence for the whole Run.

    Deliberately plain data: the caller (never this engine) resolves this
    once via ``HistoricalPriceRepository.get(...)`` for each of the
    manifest's pinned ``PinnedSecurityEvidenceV1.price_revision`` entries.
    Carrying only the already-resolved evidence keeps the engine free of
    any repository import while still letting it build the same
    ``HistoricalMarketPlanes`` ``MarketView`` builds internally -- this
    engine reads only the as-traded plane from it, never the
    split-continuous plane exposed to a Strategy.
    """

    security_id: str
    price_evidence: Any = None
    price_access: "MarketDataAccessV1 | None" = None


class MarketDataAccessV1(Protocol):
    """Plain run-owned price/action access supplied by the worker."""

    security_id: str
    data_revision: str
    currency: str
    quote_unit: str
    exchange_timezone: str
    start: date
    end: date

    def as_traded_row_on_or_before(self, session: date) -> AsTradedRow | None: ...

    def as_traded_row(self, session: date) -> AsTradedRow | None: ...

    def actions_on(self, session: date) -> tuple[CorporateAction, ...]: ...

    def close(self) -> None: ...


@dataclass(frozen=True)
class _EngineSecurityContext:
    security_id: str
    data_revision: str
    currency: str
    quote_unit: str
    exchange_timezone: str
    start: date
    end: date
    plane: HistoricalMarketPlanes | None = None
    access: MarketDataAccessV1 | None = None


#: A caller-supplied, session-bound ``MarketViewV1`` constructor -- the
#: same "MarketView factory" the Code Map/Design Notes describe. The
#: caller (test or a future Story 2.6 worker) closes over whatever
#: repositories it needs; this engine only ever calls it with a session
#: date and receives back a bounded, no-look-ahead view.
MarketViewFactory = Callable[[date], MarketViewV1]


class SessionBatchSink(Protocol):
    """Receive one session's complete, already-committed work output.

    Called exactly once per successfully processed session, only after
    that session's actions/fills/valuation/signals have all committed --
    never for a session that raised :class:`SimulationError` partway
    through, so an implementation never observes a partial batch. Story
    2.5 supplies a SQLite staging sink; this module ships only the default
    in-memory implementation below.
    """

    def publish_session(
        self,
        *,
        session: date,
        events: tuple[TradeLogEvent, ...],
        equity_point: EquityCurvePointV1,
        candidate_audits: tuple[CandidateAuditV1, ...] = (),
        initial_entry_selection: InitialEntrySelectionV1 | None = None,
    ) -> None: ...


@dataclass
class InMemorySessionBatchSink:
    """Default in-memory :class:`SessionBatchSink` -- accumulates every
    published session, for tests and Story 2.5's first integration."""

    events: list[TradeLogEvent] = field(default_factory=list)
    equity_curve: list[EquityCurvePointV1] = field(default_factory=list)
    candidate_audits: list[CandidateAuditV1] = field(default_factory=list)

    def publish_session(
        self,
        *,
        session: date,
        events: tuple[TradeLogEvent, ...],
        equity_point: EquityCurvePointV1,
        candidate_audits: tuple[CandidateAuditV1, ...] = (),
        initial_entry_selection: InitialEntrySelectionV1 | None = None,
    ) -> None:
        del session  # already carried by equity_point.session
        del initial_entry_selection
        self.events.extend(events)
        self.equity_curve.append(equity_point)
        self.candidate_audits.extend(candidate_audits)


class MonthBoundaryObserver(Protocol):
    """A hook invoked once per new calendar month the session loop
    enters. Story 2.6 supplies a real cancellation-checking observer here
    by swapping this in -- never by subclassing the engine."""

    def on_month_boundary(self, *, month: str) -> None: ...


class NoOpMonthBoundaryObserver:
    """The default :class:`MonthBoundaryObserver` -- does nothing."""

    def on_month_boundary(self, *, month: str) -> None:
        return None


# ---------------------------------------------------------------------------
# Module-level pure helpers
# ---------------------------------------------------------------------------

#: SELL executes before BUY for the same session/security, matching
#: ``strategy_protocol.Signal``'s own execution convention -- kept as a
#: private copy here because the engine's cross-signal *combination*
#: order (side rank ahead of security ID) is deliberately different from
#: ``Signal.sort_key``'s own per-call field order (security ID ahead of
#: side rank), see ``_engine_signal_sort_key`` below.
_SIDE_RANK: dict[SignalSide, int] = {SignalSide.SELL: 0, SignalSide.BUY: 1}

#: Maps a pinned security's evidence ``exchange_timezone`` to the MIC
#: whose ``TradingCalendar`` session table governs its fills/marks --
#: mirrors ``historical_initialization_engine.py``'s/
#: ``bau_capture_coordinator.py``'s existing MIC-to-timezone mapping,
#: inverted. XNAS and XNYS already share one XNYS calendar table, so no
#: distinct XNAS entry is needed.
_EXCHANGE_TIMEZONE_TO_MIC: dict[str, str] = {
    "America/New_York": "XNYS",
    "Europe/London": "XLON",
}


def _mic_for_exchange_timezone(exchange_timezone: str, *, session: date) -> str:
    """Resolve a MIC during Run initialization -- ``session`` is the Run's
    own start date, not a simulated session, since MIC resolution happens
    once per pinned security before the session loop begins."""
    try:
        return _EXCHANGE_TIMEZONE_TO_MIC[exchange_timezone]
    except KeyError as exc:
        raise _fatal(
            SimulationErrorCode.UNSUPPORTED_EXCHANGE_TIMEZONE,
            session,
            f"Unsupported exchange timezone at Run initialization: "
            f"{exchange_timezone!r}",
        ) from exc


def _month_range_dates(start_month: str, end_month: str) -> tuple[date, date]:
    """Return ``[start_month, end_month]``'s inclusive/exclusive calendar
    date bounds -- ``(first day of start_month, first day after
    end_month)`` -- independent of any one MIC's own session calendar."""
    start_year, start_number = (int(part) for part in start_month.split("-"))
    end_year, end_number = (int(part) for part in end_month.split("-"))
    start_date = date(start_year, start_number, 1)
    if end_number == 12:
        end_exclusive = date(end_year + 1, 1, 1)
    else:
        end_exclusive = date(end_year, end_number + 1, 1)
    return start_date, end_exclusive


def _engine_signal_sort_key(signal: Signal) -> tuple[date, int, str, str]:
    """The engine's own cross-security combination order: signal session,
    then SELL before BUY, then security ID, then rule ID.

    Deliberately distinct from ``Signal.sort_key`` (which orders security
    ID ahead of side) -- combining a same-session SELL for security "ZZZ"
    with a BUY for security "AAA" using ``Signal.sort_key`` alone would
    process the BUY first purely because "AAA" < "ZZZ", silently
    violating the SELL-before-BUY cash-reuse guarantee. This key restores
    side rank as the dominant tiebreak after session, matching the
    Determinism Guardrails' explicit ``(signal_session, side_rank,
    security_id, deterministic_sort_key)`` materialization order.
    """
    return (signal.session, _SIDE_RANK[signal.side], signal.security_id, signal.rule_id)


def _slot_rank(signal: Signal) -> tuple[bool, Decimal]:
    """Position-slot order (#35): highest priority first, missing last."""
    if signal.priority is None:
        return (True, Decimal(0))
    return (False, -signal.priority)


def _fill_sort_key(order: PendingOrderV1) -> tuple[date, int, str, date, str]:
    """Fills materialize in ``(fill_session, side_rank, security_id,
    signal_session, deterministic_sort_key)`` order per the Determinism
    Guardrails -- distinct from signal-scheduling order above."""
    return (
        order.fill_session,
        _SIDE_RANK[order.side],
        order.security_id,
        order.signal_session,
        order.rule_id,
    )


# ---------------------------------------------------------------------------
# The engine
# ---------------------------------------------------------------------------


class _Engine:
    """Mutable, single-use replay engine. Construct and call ``.run()``
    exactly once via :func:`run_simulation`."""

    def __init__(
        self,
        *,
        manifest: RunInputManifestV1,
        strategy: StrategyProtocolV1,
        market_view_factory: MarketViewFactory,
        security_market_data: tuple[SecurityMarketDataV1, ...],
        fx_evidence: Any,
        prepared_fx: PreparedFxCloses | None,
        sink: SessionBatchSink,
        month_observer: MonthBoundaryObserver,
        prepared_planes: MutableMapping[str, HistoricalMarketPlanes] | None = None,
        terminal_exits: tuple[TerminalExitV1, ...] = (),
        cash_sleeve: SecurityMarketDataV1 | None = None,
    ) -> None:
        self.manifest = manifest
        self.strategy = strategy
        self.market_view_factory = market_view_factory
        self.fx_evidence = fx_evidence
        self.sink = sink
        self.month_observer = month_observer
        self.calendar = TradingCalendar()
        self.manifest_parameters = cast(StrategyParameters, manifest.parameters)

        self.start_date, self.end_exclusive = _month_range_dates(
            manifest.start_month, manifest.end_month
        )

        # Launch validation always supplies the cap; a manifest without the
        # key runs uncapped.
        cap = self.manifest_parameters.get("max_concurrent_positions")
        if cap is not None and (
            isinstance(cap, bool) or not isinstance(cap, int) or cap < 1
        ):
            raise _fatal(
                SimulationErrorCode.INVARIANT_VIOLATION,
                self.start_date,
                "max_concurrent_positions must be a positive integer",
            )
        self.max_concurrent_positions: int | None = cap

        if not isinstance(strategy, StrategyProtocolV1):
            raise _fatal(
                SimulationErrorCode.INVALID_STRATEGY_IMPLEMENTATION,
                self.start_date,
                "strategy does not satisfy StrategyProtocolV1",
            )

        if len({item.security_id for item in security_market_data}) != len(
            security_market_data
        ):
            raise _fatal(
                SimulationErrorCode.MISSING_PINNED_EVIDENCE,
                self.start_date,
                "security_market_data must not repeat a security_id",
            )
        pinned = {item.security_id: item for item in manifest.securities}
        supplied = {item.security_id: item for item in security_market_data}
        if set(pinned) != set(supplied):
            raise _fatal(
                SimulationErrorCode.MISSING_PINNED_EVIDENCE,
                self.start_date,
                "security_market_data does not match the manifest's pinned securities",
            )
        for security_id, item in supplied.items():
            revision = (
                item.price_access.data_revision
                if item.price_access is not None
                else None
                if item.price_evidence is None
                else item.price_evidence.data_revision
            )
            if revision != pinned[security_id].price_revision:
                raise _fatal(
                    SimulationErrorCode.MISSING_PINNED_EVIDENCE,
                    self.start_date,
                    f"{security_id!r} price evidence does not match its pinned revision",
                )
            pinned_fx_revision = pinned[security_id].fx_revision
            if pinned_fx_revision is not None:
                if fx_evidence is None:
                    raise _fatal(
                        SimulationErrorCode.MISSING_PINNED_EVIDENCE,
                        self.start_date,
                        f"{security_id!r} pins an fx_revision but no fx_evidence "
                        "was supplied",
                    )
                if fx_evidence.data_revision != pinned_fx_revision:
                    raise _fatal(
                        SimulationErrorCode.MISSING_PINNED_EVIDENCE,
                        self.start_date,
                        f"{security_id!r} fx evidence does not match its pinned "
                        "fx_revision",
                    )

        self.planes = prepared_planes if prepared_planes is not None else {}
        self.market_data: dict[str, _EngineSecurityContext] = {}
        self.prepared_fx = prepared_fx
        self.mic_by_security: dict[str, str] = {}
        try:
            if prepared_fx is not None and (
                fx_evidence is None
                or prepared_fx.evidence_revision != fx_evidence.data_revision
            ):
                raise CurrencyPolicyError(
                    "fx_ambiguous", "Prepared FX closes do not match FX evidence."
                )
            unexpected_planes = set(self.planes).difference(supplied)
            if unexpected_planes:
                raise _fatal(
                    SimulationErrorCode.MISSING_PINNED_EVIDENCE,
                    self.start_date,
                    "Prepared planes contain securities outside the manifest",
                )
            planes_by_revision: dict[str, HistoricalMarketPlanes] = {}
            for security_id, item in supplied.items():
                access = item.price_access
                evidence = item.price_evidence
                if access is not None:
                    revision = access.data_revision
                    if access.security_id != security_id:
                        raise _fatal(
                            SimulationErrorCode.MISSING_PINNED_EVIDENCE,
                            self.start_date,
                            f"Price access does not match {security_id!r}",
                        )
                    context = _EngineSecurityContext(
                        security_id=security_id,
                        data_revision=revision,
                        currency=access.currency,
                        quote_unit=access.quote_unit,
                        exchange_timezone=access.exchange_timezone,
                        start=access.start,
                        end=access.end,
                        access=access,
                    )
                    if evidence is not None and evidence.data_revision != revision:
                        raise _fatal(
                            SimulationErrorCode.MISSING_PINNED_EVIDENCE,
                            self.start_date,
                            f"Price evidence does not match {security_id!r}",
                        )
                else:
                    if evidence is None:
                        raise _fatal(
                            SimulationErrorCode.MISSING_PINNED_EVIDENCE,
                            self.start_date,
                            f"No price evidence or access for {security_id!r}",
                        )
                    revision = evidence.data_revision
                    plane = self.planes.get(security_id)
                    if plane is None:
                        plane = planes_by_revision.get(revision)
                        if plane is None:
                            plane = HistoricalMarketPlanes.from_evidence(evidence)
                    elif plane.data_revision != revision:
                        raise _fatal(
                            SimulationErrorCode.MISSING_PINNED_EVIDENCE,
                            self.start_date,
                            f"Prepared plane for {security_id!r} does not match its pinned revision",
                        )
                    planes_by_revision[revision] = plane
                    self.planes[security_id] = plane
                    context = _EngineSecurityContext(
                        security_id=security_id,
                        data_revision=revision,
                        currency=plane.currency,
                        quote_unit=plane.quote_unit,
                        exchange_timezone=plane.exchange_timezone,
                        start=plane.start,
                        end=plane.end,
                        plane=plane,
                    )
                if revision != pinned[security_id].price_revision:
                    raise _fatal(
                        SimulationErrorCode.MISSING_PINNED_EVIDENCE,
                        self.start_date,
                        f"{security_id!r} price evidence does not match its pinned revision",
                    )
                self.market_data[security_id] = context
                self.mic_by_security[security_id] = _mic_for_exchange_timezone(
                    context.exchange_timezone, session=self.start_date
                )
            if (
                fx_evidence is not None
                and any(
                    context.currency != self.manifest.base_currency
                    for context in self.market_data.values()
                )
                and self.prepared_fx is None
            ):
                self.prepared_fx = prepare_fx_closes(fx_evidence)
        except MarketDataPolicyError as exc:
            raise _fatal(exc.code, self.start_date, exc.detail) from exc
        except CurrencyPolicyError as exc:
            raise _fatal(exc.code, self.start_date, exc.detail) from exc

        self.terminal_exits: dict[str, TerminalExitV1] = {}
        for item in terminal_exits:
            if item.security_id in self.terminal_exits:
                problem = "has more than one exit"
            elif item.security_id not in self.market_data:
                problem = "is not pinned in this run"
            else:
                self.terminal_exits[item.security_id] = item
                continue
            raise _fatal(
                SimulationErrorCode.INVARIANT_VIOLATION,
                self.start_date,
                f"terminal exit {item.security_id!r} {problem}",
            )

        self.left_out_dates: dict[str, list[LeftOutDatesV1]] = {}
        for item in manifest.left_out_dates:
            self.left_out_dates.setdefault(item.security_id, []).append(item)

        mics = sorted(set(self.mic_by_security.values()))
        union: set[date] = set()
        for mic in mics:
            union.update(
                self.calendar.sessions_in_range(
                    mic, self.start_date, self.end_exclusive
                )
            )
        self.union_sessions: tuple[date, ...] = tuple(sorted(union))
        if not self.union_sessions:
            raise _fatal(
                SimulationErrorCode.INVARIANT_VIOLATION,
                self.start_date,
                "normalized range contains no trading sessions",
            )

        self.cash = quantize_eight(manifest.starting_capital)
        self.positions: dict[str, PositionState] = {}
        self.pending: dict[str, PendingOrderV1] = {}
        self._candidate_audit_sequence = 0
        self.applied_action_keys: set[str] = set()
        self._sequence = 0
        self.output_events: list[TradeLogEvent] = []
        self.equity_curve: list[EquityCurvePointV1] = []
        self.final_open_positions: tuple[OpenPositionMarkEventV1, ...] = ()
        self.initial_entry_selection: InitialEntrySelectionV1 | None = None
        self._last_observations: dict[str, date] = {}

        self.sleeve: _EngineSecurityContext | None = None
        self.sleeve_position: PositionState | None = None
        self.sleeve_value_base = Decimal(0)
        self.sleeve_events: list[CashSleeveEvent] = []
        self.sleeve_values: list[CashSleeveValueV1] = []
        self._sleeve_sequence = 0
        if cash_sleeve is not None:
            self.sleeve = self._sleeve_context(cash_sleeve)

    def _sleeve_context(self, item: SecurityMarketDataV1) -> _EngineSecurityContext:
        """Validate the cash sleeve (#140) and build its price context.

        The sleeve is held by the engine, never by the Strategy: it is not a
        pinned trade security, so no Strategy signal can reach it.
        """
        if item.security_id in self.market_data:
            raise _fatal(
                SimulationErrorCode.INVARIANT_VIOLATION,
                self.start_date,
                "the cash sleeve security must not also be a pinned trade security",
            )
        try:
            if item.price_access is not None:
                access = item.price_access
                context = _EngineSecurityContext(
                    security_id=item.security_id,
                    data_revision=access.data_revision,
                    currency=access.currency,
                    quote_unit=access.quote_unit,
                    exchange_timezone=access.exchange_timezone,
                    start=access.start,
                    end=access.end,
                    access=access,
                )
            elif item.price_evidence is not None:
                plane = HistoricalMarketPlanes.from_evidence(item.price_evidence)
                context = _EngineSecurityContext(
                    security_id=item.security_id,
                    data_revision=plane.data_revision,
                    currency=plane.currency,
                    quote_unit=plane.quote_unit,
                    exchange_timezone=plane.exchange_timezone,
                    start=plane.start,
                    end=plane.end,
                    plane=plane,
                )
            else:
                raise _fatal(
                    SimulationErrorCode.MISSING_PINNED_EVIDENCE,
                    self.start_date,
                    "the cash sleeve has no price evidence or access",
                )
            _mic_for_exchange_timezone(
                context.exchange_timezone, session=self.start_date
            )
            if (
                context.currency != self.manifest.base_currency
                and self.prepared_fx is None
            ):
                if self.fx_evidence is None:
                    raise _fatal(
                        SimulationErrorCode.MISSING_PINNED_EVIDENCE,
                        self.start_date,
                        "the cash sleeve needs FX evidence to value it in base currency",
                    )
                self.prepared_fx = prepare_fx_closes(self.fx_evidence)
        except MarketDataPolicyError as exc:
            raise _fatal(exc.code, self.start_date, exc.detail) from exc
        except CurrencyPolicyError as exc:
            raise _fatal(exc.code, self.start_date, exc.detail) from exc
        return context

    def _context(self, security_id: str) -> _EngineSecurityContext:
        """A pinned security's price context, or the cash sleeve's."""
        context = self.market_data.get(security_id)
        if context is not None:
            return context
        if self.sleeve is not None and security_id == self.sleeve.security_id:
            return self.sleeve
        raise KeyError(security_id)

    # -- sequencing -----------------------------------------------------

    def _next_seq(self) -> int:
        self._sequence += 1
        return self._sequence

    # -- calendar/price lookups ------------------------------------------

    def _next_mic_session(self, security_id: str, signal_session: date) -> date | None:
        mic = self.mic_by_security[security_id]
        next_day = signal_session + timedelta(days=1)
        if next_day >= self.end_exclusive:
            return None
        return self.calendar.first_session_in_range(mic, next_day, self.end_exclusive)

    def _latest_row_on_or_before(
        self, security_id: str, as_of: date
    ) -> AsTradedRow | None:
        context = self._context(security_id)
        if context.access is not None:
            return context.access.as_traded_row_on_or_before(as_of)
        assert context.plane is not None
        rows = context.plane.as_traded()
        index = bisect_right(tuple(row.session for row in rows), as_of) - 1
        return None if index < 0 else rows[index]

    def _past_evidence_end(self, security_id: str, session: date) -> bool:
        """Whether ``session`` follows the security's last observation (#82).

        Point-in-time leavers' evidence ends before the run does; nothing
        past that end is looked up. Evidence without rows covers no session.
        """
        last = self._last_observations.get(security_id)
        if last is None:
            bound = self._context(security_id).end - timedelta(days=1)
            row = self._latest_row_on_or_before(security_id, bound)
            last = date.min if row is None else row.session
            self._last_observations[security_id] = last
        return session > last

    def _row_on(self, security_id: str, session: date) -> AsTradedRow | None:
        context = self._context(security_id)
        if context.access is not None:
            return context.access.as_traded_row(session)
        assert context.plane is not None
        return next(
            (row for row in context.plane.as_traded() if row.session == session),
            None,
        )

    def _actions_on(
        self, security_id: str, session: date
    ) -> tuple[CorporateAction, ...]:
        context = self._context(security_id)
        if context.access is not None:
            return context.access.actions_on(session)
        assert context.plane is not None
        plane = context.plane
        return actions_as_paid(
            plane.actions_as_of(plane.end - timedelta(days=1)), session
        )

    def _convert(
        self,
        native_value: Decimal,
        plane: _EngineSecurityContext,
        *,
        valuation_session: date,
    ):
        try:
            return convert_to_base(
                value=native_value,
                quote_currency=plane.currency,
                quote_unit=plane.quote_unit,
                base_currency=self.manifest.base_currency,
                valuation_session=valuation_session,
                completed_fx_through=valuation_session,
                fx_evidence=self.fx_evidence,
                prepared_fx=self.prepared_fx,
            )
        except CurrencyPolicyError as exc:
            raise _fatal(exc.code, valuation_session, exc.detail) from exc

    # -- portfolio view construction -------------------------------------

    def _portfolio_view(self, as_of_session: date) -> PortfolioView:
        positions = tuple(
            PositionSummaryV1(
                security_id=security_id,
                quantity=position.shares,
                average_cost=position.per_share_basis,
                entry_session=position.entry_session,
            )
            for security_id, position in sorted(self.positions.items())
        )
        return PortfolioView(
            as_of_session=as_of_session,
            base_currency=self.manifest.base_currency,
            cash=self.cash,
            positions=positions,
            volatility_observations=(),
        )

    # -- corporate actions ------------------------------------------------

    def _apply_actions(
        self, session: date, session_events: list[TradeLogEvent]
    ) -> None:
        for security_id in sorted(self.positions):
            if self._past_evidence_end(security_id, session):
                continue
            actions = self._actions_on(security_id, session)
            exit_item = self.terminal_exits.get(security_id)
            for action in actions:
                if exit_item is not None and action.session > exit_item.exit_session:
                    continue  # the company had already left the market
                action_key = (
                    f"{security_id}:{action.evidence_revision}:"
                    f"{action.session.isoformat()}:{action.action_type}"
                )
                if action_key in self.applied_action_keys:
                    continue
                self.applied_action_keys.add(action_key)
                self._apply_one_action(security_id, action, session, session_events)

    def _apply_one_action(
        self,
        security_id: str,
        action: CorporateAction,
        session: date,
        session_events: list[TradeLogEvent],
    ) -> None:
        plane = self.market_data[security_id]
        position = self.positions[security_id]
        try:
            if action.action_type == "split":
                result = apply_split(
                    position,
                    action,
                    quote_currency=plane.currency,
                    quote_unit=plane.quote_unit,
                )
                self.positions[security_id] = result.position
                session_events.append(
                    SplitAppliedEventV1(
                        security_id=security_id,
                        session=session,
                        ratio=action.value,
                        shares_before=position.shares,
                        shares_after=result.position.shares,
                        evidence_revision=action.evidence_revision,
                        policy_version=result.event.policy_version,
                        sequence=self._next_seq(),
                    )
                )
            else:
                credit = apply_dividend_cash(
                    shares_carried_into_open=position.shares,
                    action=action,
                    quote_currency=plane.currency,
                    quote_unit=plane.quote_unit,
                )
                conversion = self._convert(
                    credit.cash_credit, plane, valuation_session=session
                )
                self.cash = quantize_eight(self.cash + conversion.base_amount)
                session_events.append(
                    DividendAppliedEventV1(
                        security_id=security_id,
                        session=session,
                        per_share_amount=action.value,
                        shares_carried=position.shares,
                        cash_credit_native=credit.cash_credit,
                        cash_credit_base=conversion.base_amount,
                        currency=plane.currency,
                        quote_unit=plane.quote_unit,
                        evidence_revision=action.evidence_revision,
                        policy_version=credit.event.policy_version,
                        sequence=self._next_seq(),
                    )
                )
        except MarketDataPolicyError as exc:
            raise _fatal(exc.code, session, exc.detail) from exc

    # -- terminal exits -------------------------------------------------

    def _exited(self, security_id: str, session: date) -> bool:
        item = self.terminal_exits.get(security_id)
        return item is not None and item.exit_session <= session

    def _settle_terminal_exits(
        self, session: date, session_events: list[TradeLogEvent]
    ) -> None:
        for security_id in sorted(self.positions):
            if self._exited(security_id, session):
                session_events.append(self._settle_one(security_id, session))

    def _left_out(self, security_id: str, session: date) -> LeftOutDatesV1 | None:
        """The left-out range of ``security_id`` that covers ``session``."""
        return next(
            (
                item
                for item in self.left_out_dates.get(security_id, ())
                if item.start <= session <= item.end
            ),
            None,
        )

    def _sell_left_out(
        self, session: date, session_events: list[TradeLogEvent]
    ) -> None:
        for security_id in sorted(self.positions):
            item = self._left_out(security_id, session)
            if item is not None:
                session_events.append(
                    self._settle(
                        security_id,
                        session,
                        exit_session=item.start,
                        exit_type="left_out",
                        price_native=None,
                        price_as_of=item.start - timedelta(days=1),
                        source_digest=item.digest(),
                    )
                )

    def _settle_one(self, security_id: str, session: date) -> TradeLogEvent:
        item = self.terminal_exits[security_id]
        return self._settle(
            security_id,
            session,
            exit_session=item.exit_session,
            exit_type=item.exit_type,
            price_native=item.terminal_price_native,
            price_as_of=item.exit_session,
            source_digest=item.source_digest,
        )

    def _settle(
        self,
        security_id: str,
        session: date,
        *,
        exit_session: date,
        exit_type: SettlingExitType | Literal["left_out"],
        price_native: Decimal | None,
        price_as_of: date,
        source_digest: str,
    ) -> TradeLogEvent:
        """Cash out a held position at a given price, or its last close."""
        price_basis: Literal["terminal_price", "last_close"] = "terminal_price"
        if price_native is None:
            row = self._latest_row_on_or_before(security_id, price_as_of)
            if row is None:
                raise _fatal(
                    SimulationErrorCode.MISSING_REQUIRED_CLOSE,
                    session,
                    f"no as-traded close is available to settle {security_id!r}",
                )
            price_native, price_basis = row.close, "last_close"
        plane = self.market_data[security_id]
        position = self.positions.pop(security_id)
        try:
            with deterministic_decimal_context():
                native_proceeds = price_native * position.shares
                cost_basis_base = quantize_eight(
                    position.per_share_basis * position.shares
                )
        except DecimalException as exc:
            raise _fatal(
                "integrity_error", session, "settlement arithmetic failed"
            ) from exc
        conversion = self._convert(native_proceeds, plane, valuation_session=session)
        proceeds_base = conversion.base_amount
        self.cash = quantize_eight(self.cash + proceeds_base)
        return TerminalSettlementEventV1(
            security_id=security_id,
            session=session,
            exit_session=exit_session,
            exit_type=exit_type,
            shares=position.shares,
            settlement_price_native=price_native,
            price_basis=price_basis,
            currency=plane.currency,
            quote_unit=plane.quote_unit,
            proceeds_base=proceeds_base,
            cost_basis_base=cost_basis_base,
            realized_pnl_base=quantize_eight(proceeds_base - cost_basis_base),
            fx_rate=conversion.fx_rate,
            fx_session=conversion.fx_session,
            fx_revision=conversion.fx_revision,
            source_digest=source_digest,
            sequence=self._next_seq(),
        )

    # -- fills --------------------------------------------------------------

    def _execute_fills(
        self,
        session: date,
        session_events: list[TradeLogEvent],
        candidate_audits: list[CandidateAuditV1],
    ) -> None:
        due = [
            order for order in self.pending.values() if order.fill_session == session
        ]
        due.sort(key=_fill_sort_key)
        for order in due:
            del self.pending[order.security_id]
            event = self._execute_fill(order, session)
            session_events.append(event)
            if order.audit_evidence is not None:
                disposition = (
                    CandidateAuditDisposition.FILLED
                    if isinstance(event, EntryFillEventV1)
                    else CandidateAuditDisposition.FILL_REJECTED
                )
                if not isinstance(event, (EntryFillEventV1, SkippedSignalEventV1)):
                    raise RuntimeError("audited BUY fill produced an unsupported event")
                candidate_audits.append(
                    self._finalize_candidate_audit(
                        order.audit_evidence,
                        outcome_session=session,
                        disposition=disposition,
                        reason_code=(
                            None
                            if isinstance(event, EntryFillEventV1)
                            else event.reason.value
                        ),
                        event_sequence=event.sequence,
                    )
                )

    def _execute_fill(self, order: PendingOrderV1, session: date) -> TradeLogEvent:
        if self._exited(order.security_id, session):
            return self._skip_order(
                order,
                session,
                SkipReasonCode.SECURITY_EXITED,
                "security has left the market",
            )
        if self._left_out(order.security_id, session) is not None:
            return self._skip_order(
                order,
                session,
                SkipReasonCode.PRICES_LEFT_OUT,
                "prices are left out on this session",
            )
        if self._past_evidence_end(order.security_id, session):
            return self._skip_order(
                order,
                session,
                SkipReasonCode.NO_PRICE_AFTER_EVIDENCE_END,
                "price evidence ends before this session",
            )
        row = self._row_on(order.security_id, session)
        price_native = row.open if row is not None else None
        if price_native is None:
            # Match valuation/FX weekend behavior: an exchange session with
            # no observation carries the prior as-traded close forward.
            previous = self._latest_row_on_or_before(order.security_id, session)
            if previous is None:
                return self._skip_order(
                    order,
                    session,
                    SkipReasonCode.NO_PRICE_BEFORE_EVIDENCE_START,
                    "price evidence starts after this session",
                )
            price_native = previous.close
        if price_native is None:
            raise _fatal(
                SimulationErrorCode.MISSING_REQUIRED_OPEN,
                session,
                f"{order.security_id!r} has no as-traded open or prior close on "
                f"{session.isoformat()}",
            )
        if price_native <= 0:
            raise _fatal(
                SimulationErrorCode.INVARIANT_VIOLATION,
                session,
                f"{order.security_id!r} as-traded open on {session.isoformat()} "
                "is not a positive price",
            )
        plane = self.market_data[order.security_id]
        if order.side is SignalSide.BUY:
            return self._execute_buy(order, plane, price_native, session)
        return self._execute_sell(order, plane, price_native, session)

    def _execute_buy(
        self,
        order: PendingOrderV1,
        plane: _EngineSecurityContext,
        price_native: Decimal,
        session: date,
    ) -> TradeLogEvent:
        if order.security_id in self.positions:
            return self._skip_order(
                order,
                session,
                SkipReasonCode.POSITION_CONFLICT,
                "position already open at fill time",
            )
        if (
            self.max_concurrent_positions is not None
            and len(self.positions) >= self.max_concurrent_positions
        ):
            # The slot was granted against a same-session SELL that has not
            # (or could not) free it by this open.
            return self._skip_order(
                order,
                session,
                SkipReasonCode.MAX_CONCURRENT_POSITIONS,
                "concurrent position limit reached at fill time",
            )
        if order.allocation_target_base is None:
            raise _fatal(
                SimulationErrorCode.INVARIANT_VIOLATION,
                session,
                "BUY order is missing its equal-capital allocation target",
            )
        # The target is base currency while the as-traded open is native
        # currency.  Convert one share at the exact fill session first, then
        # floor the target divided by that cost.  This is intentionally not a
        # strategy callback: no strategy can make a same-cohort order consume
        # another candidate's reservation.
        one_share = self._convert(price_native, plane, valuation_session=session)
        if one_share.base_amount <= 0:
            raise _fatal(
                SimulationErrorCode.INVARIANT_VIOLATION,
                session,
                "converted per-share BUY cost is not positive",
            )
        try:
            with deterministic_decimal_context():
                fill_shares = int(order.allocation_target_base // one_share.base_amount)
                native_cost = price_native * Decimal(fill_shares)
        except DecimalException as exc:
            raise _fatal(
                "integrity_error", session, "fill cost arithmetic failed"
            ) from exc
        if fill_shares == 0:
            return self._skip_order(
                order,
                session,
                SkipReasonCode.ALLOCATION_UNAFFORDABLE,
                "equal-capital allocation cannot buy one whole share at the fill open",
            )
        conversion = self._convert(native_cost, plane, valuation_session=session)
        cost_base = conversion.base_amount
        if cost_base > order.allocation_target_base:
            raise _fatal(
                SimulationErrorCode.INVARIANT_VIOLATION,
                session,
                "whole-share BUY cost exceeded its reserved allocation target",
            )
        if self.sleeve is not None and cost_base > self.cash:
            self._fund_from_sleeve(cost_base, session)
        if cost_base > self.cash:
            return self._skip_order(
                order,
                session,
                SkipReasonCode.INSUFFICIENT_CASH,
                "insufficient simulated cash at fill time",
            )
        self.cash = quantize_eight(self.cash - cost_base)
        if self.cash < 0:
            raise _fatal(
                SimulationErrorCode.INVARIANT_VIOLATION,
                session,
                "cash balance went negative",
            )
        try:
            with deterministic_decimal_context():
                per_share_basis = quantize_eight(cost_base / Decimal(fill_shares))
        except DecimalException as exc:
            raise _fatal(
                "integrity_error", session, "cost-basis arithmetic failed"
            ) from exc
        self.positions[order.security_id] = PositionState(
            shares=Decimal(fill_shares),
            per_share_basis=per_share_basis,
            entry_session=session,
        )
        return EntryFillEventV1(
            security_id=order.security_id,
            signal_session=order.signal_session,
            fill_session=session,
            rule_id=order.rule_id,
            shares=fill_shares,
            fill_price_native=price_native,
            fill_currency=plane.currency,
            fill_quote_unit=plane.quote_unit,
            cost_base=cost_base,
            fx_rate=conversion.fx_rate,
            fx_session=conversion.fx_session,
            fx_revision=conversion.fx_revision,
            sequence=self._next_seq(),
        )

    def _execute_sell(
        self,
        order: PendingOrderV1,
        plane: _EngineSecurityContext,
        price_native: Decimal,
        session: date,
    ) -> TradeLogEvent:
        position = self.positions.get(order.security_id)
        if position is None:
            return self._skip_order(
                order,
                session,
                SkipReasonCode.POSITION_CONFLICT,
                "no open position to sell at fill time",
            )
        # V1 is full-exit-only: sell whatever is currently held, not the
        # (possibly stale) quantity snapshotted when the signal was
        # scheduled -- a split effective on this fill session already
        # adjusted ``position.shares`` in ``_apply_actions`` above, and the
        # order's original ``requested_shares`` is not re-derived for it.
        fill_shares = position.shares
        try:
            with deterministic_decimal_context():
                native_proceeds = price_native * fill_shares
        except DecimalException as exc:
            raise _fatal(
                "integrity_error", session, "fill proceeds arithmetic failed"
            ) from exc
        conversion = self._convert(native_proceeds, plane, valuation_session=session)
        proceeds_base = conversion.base_amount
        try:
            with deterministic_decimal_context():
                cost_basis_base = quantize_eight(
                    position.per_share_basis * position.shares
                )
                realized_pnl_base = quantize_eight(proceeds_base - cost_basis_base)
        except DecimalException as exc:
            raise _fatal(
                "integrity_error", session, "realized P&L arithmetic failed"
            ) from exc
        self.cash = quantize_eight(self.cash + proceeds_base)
        del self.positions[order.security_id]
        return ExitFillEventV1(
            security_id=order.security_id,
            signal_session=order.signal_session,
            fill_session=session,
            rule_id=order.rule_id,
            shares=fill_shares,
            fill_price_native=price_native,
            fill_currency=plane.currency,
            fill_quote_unit=plane.quote_unit,
            proceeds_base=proceeds_base,
            cost_basis_base=cost_basis_base,
            realized_pnl_base=realized_pnl_base,
            fx_rate=conversion.fx_rate,
            fx_session=conversion.fx_session,
            fx_revision=conversion.fx_revision,
            sequence=self._next_seq(),
        )

    def _skip_order(
        self, order: PendingOrderV1, session: date, reason: SkipReasonCode, detail: str
    ) -> SkippedSignalEventV1:
        return SkippedSignalEventV1(
            security_id=order.security_id,
            side=order.side,
            signal_session=order.signal_session,
            rule_id=order.rule_id,
            reason=reason,
            detail=detail,
            sequence=self._next_seq(),
        )

    # -- cash sleeve (#140) -------------------------------------------------

    def _next_sleeve_seq(self) -> int:
        self._sleeve_sequence += 1
        return self._sleeve_sequence

    def _sleeve_open(self, session: date) -> Decimal | None:
        """The sleeve's as-traded open on ``session``, or ``None`` when its
        own exchange does not trade that session."""
        assert self.sleeve is not None
        row = self._row_on(self.sleeve.security_id, session)
        if row is None or row.open is None or row.open <= 0:
            return None
        return row.open

    def _trade_sleeve(
        self, side: SignalSide, shares: int, price_native: Decimal, session: date
    ) -> Decimal:
        """Buy or sell ``shares`` of the sleeve at ``price_native``; return
        the base-currency value moved."""
        assert self.sleeve is not None
        try:
            with deterministic_decimal_context():
                native_value = price_native * Decimal(shares)
        except DecimalException as exc:
            raise _fatal(
                "integrity_error", session, "cash sleeve arithmetic failed"
            ) from exc
        conversion = self._convert(native_value, self.sleeve, valuation_session=session)
        value = conversion.base_amount
        held = self.sleeve_position
        if side is SignalSide.BUY:
            self.cash = quantize_eight(self.cash - value)
            with deterministic_decimal_context():
                total = Decimal(shares) + (held.shares if held else Decimal(0))
                basis = value + (
                    held.per_share_basis * held.shares if held else Decimal(0)
                )
                per_share = quantize_eight(basis / total)
            self.sleeve_position = PositionState(
                shares=total,
                per_share_basis=per_share,
                entry_session=held.entry_session if held else session,
            )
        else:
            assert held is not None
            self.cash = quantize_eight(self.cash + value)
            remaining = held.shares - Decimal(shares)
            self.sleeve_position = (
                None
                if remaining == 0
                else PositionState(
                    shares=remaining,
                    per_share_basis=held.per_share_basis,
                    entry_session=held.entry_session,
                )
            )
        if self.cash < 0:
            raise _fatal(
                SimulationErrorCode.INVARIANT_VIOLATION,
                session,
                "cash balance went negative in the cash sleeve",
            )
        self.sleeve_events.append(
            CashSleeveTradeEventV1(
                security_id=self.sleeve.security_id,
                session=session,
                side=side,
                shares=shares,
                price_native=price_native,
                value_base=value,
                fx_rate=conversion.fx_rate,
                fx_session=conversion.fx_session,
                fx_revision=conversion.fx_revision,
                sequence=self._next_sleeve_seq(),
            )
        )
        return value

    def _sleeve_share_value(self, price_native: Decimal, session: date) -> Decimal:
        assert self.sleeve is not None
        one_share = self._convert(price_native, self.sleeve, valuation_session=session)
        if one_share.base_amount <= 0:
            raise _fatal(
                SimulationErrorCode.INVARIANT_VIOLATION,
                session,
                "converted cash sleeve share price is not positive",
            )
        return one_share.base_amount

    def _fund_from_sleeve(self, needed_base: Decimal, session: date) -> None:
        """Sell just enough whole sleeve shares at this open to cover a BUY.

        A session the sleeve's exchange does not trade leaves it untouched,
        so the BUY may then be skipped for insufficient cash.
        """
        held = self.sleeve_position
        price = self._sleeve_open(session)
        if held is None or price is None:
            return
        one_share = self._sleeve_share_value(price, session)
        with deterministic_decimal_context():
            wanted = ((needed_base - self.cash) / one_share).to_integral_value(
                rounding=ROUND_CEILING
            )
        shares = int(min(wanted, held.shares))
        if shares > 0:
            self._trade_sleeve(SignalSide.SELL, shares, price, session)

    def _sweep_cash_into_sleeve(self, session: date) -> None:
        """After this open's fills, put idle cash into whole sleeve shares."""
        price = self._sleeve_open(session)
        if price is None:
            return
        one_share = self._sleeve_share_value(price, session)
        with deterministic_decimal_context():
            shares = int(self.cash // one_share)
        # Converting the whole lot can round a cent above shares x one share.
        while shares > 0:
            with deterministic_decimal_context():
                native_value = price * Decimal(shares)
            assert self.sleeve is not None
            cost = self._convert(
                native_value, self.sleeve, valuation_session=session
            ).base_amount
            if cost <= self.cash:
                self._trade_sleeve(SignalSide.BUY, shares, price, session)
                return
            shares -= 1

    def _apply_sleeve_actions(self, session: date) -> None:
        """Apply the sleeve's own pinned splits and dividends exactly once."""
        held = self.sleeve_position
        if held is None:
            return
        assert self.sleeve is not None
        security_id = self.sleeve.security_id
        for action in self._actions_on(security_id, session):
            action_key = (
                f"{security_id}:{action.evidence_revision}:"
                f"{action.session.isoformat()}:{action.action_type}"
            )
            if action_key in self.applied_action_keys:
                continue
            self.applied_action_keys.add(action_key)
            held = self.sleeve_position
            assert held is not None
            try:
                if action.action_type == "split":
                    result = apply_split(
                        held,
                        action,
                        quote_currency=self.sleeve.currency,
                        quote_unit=self.sleeve.quote_unit,
                    )
                    self.sleeve_position = result.position
                    self.sleeve_events.append(
                        SplitAppliedEventV1(
                            security_id=security_id,
                            session=session,
                            ratio=action.value,
                            shares_before=held.shares,
                            shares_after=result.position.shares,
                            evidence_revision=action.evidence_revision,
                            policy_version=result.event.policy_version,
                            sequence=self._next_sleeve_seq(),
                        )
                    )
                    continue
                credit = apply_dividend_cash(
                    shares_carried_into_open=held.shares,
                    action=action,
                    quote_currency=self.sleeve.currency,
                    quote_unit=self.sleeve.quote_unit,
                )
            except MarketDataPolicyError as exc:
                raise _fatal(exc.code, session, exc.detail) from exc
            conversion = self._convert(
                credit.cash_credit, self.sleeve, valuation_session=session
            )
            self.cash = quantize_eight(self.cash + conversion.base_amount)
            self.sleeve_events.append(
                DividendAppliedEventV1(
                    security_id=security_id,
                    session=session,
                    per_share_amount=action.value,
                    shares_carried=held.shares,
                    cash_credit_native=credit.cash_credit,
                    cash_credit_base=conversion.base_amount,
                    currency=self.sleeve.currency,
                    quote_unit=self.sleeve.quote_unit,
                    evidence_revision=action.evidence_revision,
                    policy_version=credit.event.policy_version,
                    sequence=self._next_sleeve_seq(),
                )
            )

    def _value_sleeve(self, session: date) -> Decimal:
        """Mark the sleeve at its latest close and record the reading."""
        held = self.sleeve_position
        value = Decimal(0)
        if held is not None:
            assert self.sleeve is not None
            row = self._latest_row_on_or_before(self.sleeve.security_id, session)
            if row is None:
                raise _fatal(
                    SimulationErrorCode.MISSING_REQUIRED_CLOSE,
                    session,
                    "no as-traded close is available to value the cash sleeve",
                )
            with deterministic_decimal_context():
                native_value = row.close * held.shares
            value = self._convert(
                native_value, self.sleeve, valuation_session=session
            ).base_amount
        self.sleeve_value_base = value
        self.sleeve_values.append(
            CashSleeveValueV1(
                session=session,
                shares=held.shares if held is not None else Decimal(0),
                value_base=value,
            )
        )
        return value

    # -- valuation ------------------------------------------------------

    def _value_state(self, session: date) -> EquityCurvePointV1:
        positions_value = Decimal(0)
        for security_id, position in sorted(self.positions.items()):
            positions_value = quantize_eight(
                positions_value
                + self._mark_position_value(security_id, position, session)
            )
        total = quantize_eight(self.cash + positions_value)
        if self.sleeve is not None:
            total = quantize_eight(total + self._value_sleeve(session))
        return EquityCurvePointV1(
            session=session,
            cash_base=self.cash,
            positions_value_base=positions_value,
            total_equity_base=total,
            sequence=self._next_seq(),
        )

    def _mark_position_value(
        self, security_id: str, position: PositionState, session: date
    ) -> Decimal:
        row = self._latest_row_on_or_before(security_id, session)
        if row is None:
            raise _fatal(
                SimulationErrorCode.MISSING_REQUIRED_CLOSE,
                session,
                f"no as-traded close is available to value {security_id!r} "
                f"on or before {session.isoformat()}",
            )
        plane = self.market_data[security_id]
        try:
            with deterministic_decimal_context():
                native_value = row.close * position.shares
        except DecimalException as exc:
            raise _fatal(
                "integrity_error", session, "position valuation arithmetic failed"
            ) from exc
        conversion = self._convert(native_value, plane, valuation_session=session)
        return conversion.base_amount

    # -- signal processing ------------------------------------------------

    def _process_signals(
        self,
        session: date,
        session_events: list[TradeLogEvent],
        equity_base: Decimal,
        candidate_audits: list[CandidateAuditV1],
    ) -> InitialEntrySelectionV1 | None:
        view = self.market_view_factory(session)
        if view.as_of_session != session:
            raise _fatal(
                SimulationErrorCode.INVARIANT_VIOLATION,
                session,
                "market view factory returned a view bound to the wrong session",
            )
        portfolio = self._portfolio_view(session)
        is_initial_session = session == self.union_sessions[0]
        try:
            exits = validate_exit_signals(
                self.strategy.exit_signals(view, portfolio, self.manifest_parameters)
            )
            selection: InitialEntrySelectionV1 | None = None
            if is_initial_session and isinstance(
                self.strategy, InitialEntrySelectionProviderV1
            ):
                try:
                    raw_selection = self.strategy.initial_entry_selection(
                        view, self.manifest_parameters
                    )
                except StrategyProtocolError:
                    raise
                except Exception as exc:
                    raise StrategyProtocolError(
                        StrategyProtocolErrorCode.INITIAL_SELECTION_PROVIDER_FAILURE,
                        "initial_entry_selection raised an exception",
                    ) from exc
                selection = validate_initial_entry_selection(
                    raw_selection,
                    pinned_security_ids=tuple(
                        item.security_id for item in self.manifest.securities
                    ),
                    expected_session=session,
                )
                entries = selection.signals
            else:
                entries = validate_entry_signals(
                    self.strategy.entry_signals(view, self.manifest_parameters)
                )
            combined = sorted(exits + entries, key=_engine_signal_sort_key)
            pending_before = dict(self.pending)
            sequence_before = self._sequence
            candidate_sequence_before = self._candidate_audit_sequence
            events_before = len(session_events)
            audits_before = len(candidate_audits)
            seen: set[tuple[date, str, SignalSide, str]] = set()
            try:
                buy_candidates: list[tuple[Signal, date]] = []
                candidate_sequences: dict[int, int] = {}
                pending_buy_security_ids: set[str] = set()
                for signal in combined:
                    candidate_sequence: int | None = None
                    if signal.side is SignalSide.BUY:
                        self._candidate_audit_sequence += 1
                        candidate_sequence = self._candidate_audit_sequence
                    identity = (
                        signal.session,
                        signal.security_id,
                        signal.side,
                        signal.rule_id,
                    )
                    if identity in seen:
                        skip = self._skip_signal(
                            signal,
                            session,
                            SkipReasonCode.DUPLICATE_SIGNAL,
                            "duplicate signal instruction",
                        )
                        session_events.append(skip)
                        if candidate_sequence is not None:
                            candidate_audits.append(
                                self._finalize_candidate_audit(
                                    self._candidate_audit_evidence(
                                        signal, candidate_sequence
                                    ),
                                    outcome_session=session,
                                    disposition=CandidateAuditDisposition.PREFLIGHT_REJECTED,
                                    reason_code=skip.reason.value,
                                    event_sequence=skip.sequence,
                                )
                            )
                        continue
                    seen.add(identity)
                    if signal.side is SignalSide.BUY:
                        assert candidate_sequence is not None
                        if signal.security_id in pending_buy_security_ids:
                            skip = self._skip_signal(
                                signal,
                                session,
                                SkipReasonCode.POSITION_CONFLICT,
                                "another BUY for this security is already eligible in this cohort",
                            )
                            session_events.append(skip)
                            candidate_audits.append(
                                self._finalize_candidate_audit(
                                    self._candidate_audit_evidence(
                                        signal, candidate_sequence
                                    ),
                                    outcome_session=session,
                                    disposition=CandidateAuditDisposition.PREFLIGHT_REJECTED,
                                    reason_code=skip.reason.value,
                                    event_sequence=skip.sequence,
                                )
                            )
                            continue
                        fill_session, skip = self._preflight_buy(signal, session)
                        if skip is not None:
                            session_events.append(skip)
                            candidate_audits.append(
                                self._finalize_candidate_audit(
                                    self._candidate_audit_evidence(
                                        signal, candidate_sequence
                                    ),
                                    outcome_session=session,
                                    disposition=CandidateAuditDisposition.PREFLIGHT_REJECTED,
                                    reason_code=skip.reason.value,
                                    event_sequence=skip.sequence,
                                )
                            )
                            continue
                        assert fill_session is not None
                        pending_buy_security_ids.add(signal.security_id)
                        buy_candidates.append((signal, fill_session))
                        candidate_sequences[id(signal)] = candidate_sequence
                        continue
                    skip = self._schedule_signal(signal, session, view, portfolio)
                    if skip is not None:
                        session_events.append(skip)

                buy_candidates, audit_evidence = self._apply_position_slots(
                    buy_candidates,
                    session,
                    session_events,
                    candidate_sequences,
                    candidate_audits,
                )

                # Reserve every eligible candidate's equal target before any
                # of their (potentially different-MIC) opens occur.  Pending
                # targets are never debited early, but they are excluded from
                # later cohorts' cash, preventing calendar/order-dependent
                # overspend.
                if buy_candidates:
                    reserved = sum(
                        (
                            order.allocation_target_base or Decimal(0)
                            for order in self.pending.values()
                            if order.side is SignalSide.BUY
                        ),
                        Decimal(0),
                    )
                    # The cash sleeve (#140) is sold at the fill open to
                    # fund entries, so its close value counts as cash here.
                    available = (
                        self.cash
                        if self.sleeve is None
                        else quantize_eight(self.cash + self.sleeve_value_base)
                    )
                    unreserved = quantize_eight(available - reserved)
                    if unreserved < 0:
                        raise _fatal(
                            SimulationErrorCode.INVARIANT_VIOLATION,
                            session,
                            "BUY reservations exceed simulated cash",
                        )
                    target = unreserved / Decimal(len(buy_candidates))
                    if self.max_concurrent_positions is not None:
                        target = min(
                            target,
                            equity_base / Decimal(self.max_concurrent_positions),
                        )
                    # A per-candidate target must never round up: doing so
                    # could reserve more than the available cash in aggregate.
                    target = target.quantize(Decimal("0.00000001"), rounding=ROUND_DOWN)
                    for signal, fill_session in buy_candidates:
                        candidate_sequence = candidate_sequences[id(signal)]
                        evidence = audit_evidence[candidate_sequence].model_copy(
                            update={"allocation_target_base": target}
                        )
                        self.pending[signal.security_id] = PendingOrderV1(
                            security_id=signal.security_id,
                            side=SignalSide.BUY,
                            signal_session=session,
                            fill_session=fill_session,
                            rule_id=signal.rule_id,
                            requested_shares=None,
                            allocation_target_base=target,
                            audit_evidence=evidence,
                        )
            except Exception:
                self.pending = pending_before
                self._sequence = sequence_before
                self._candidate_audit_sequence = candidate_sequence_before
                del session_events[events_before:]
                del candidate_audits[audits_before:]
                raise
            return selection
        except StrategyProtocolError as exc:
            raise _fatal(exc.code, session, str(exc)) from exc

    def _candidate_audit_evidence(
        self,
        signal: Signal,
        candidate_sequence: int,
        *,
        intended_fill_session: date | None = None,
        host_cohort_position: int | None = None,
        allocator_position: int | None = None,
        available_slots_before_cohort: int | None = None,
        available_slots_before_candidate: int | None = None,
        prior_cohort_admitted_security_ids: tuple[str, ...] = (),
        pending_sell_releases: tuple[CandidateAuditOrderV1, ...] = (),
    ) -> CandidateAuditEvidenceV1:
        pending_buys = tuple(
            CandidateAuditOrderV1(
                security_id=order.security_id,
                signal_session=order.signal_session,
                fill_session=order.fill_session,
                side=order.side,
                reserved_base=order.allocation_target_base,
            )
            for order in sorted(self.pending.values(), key=_fill_sort_key)
            if order.side is SignalSide.BUY
        )
        reserved_base = sum(
            (order.reserved_base or Decimal(0) for order in pending_buys),
            Decimal(0),
        )
        return CandidateAuditEvidenceV1(
            candidate_sequence=candidate_sequence,
            signal_session=signal.session,
            security_id=signal.security_id,
            side=signal.side,
            rule_id=signal.rule_id,
            priority=signal.priority,
            explanation=signal.explanation,
            intended_fill_session=intended_fill_session,
            host_cohort_position=host_cohort_position,
            allocator_position=allocator_position,
            position_cap=self.max_concurrent_positions,
            held_security_ids=tuple(sorted(self.positions)),
            pending_buy_orders=pending_buys,
            prior_cohort_admitted_security_ids=prior_cohort_admitted_security_ids,
            pending_sell_releases=pending_sell_releases,
            occupied_slots=len(self.positions) + len(pending_buys),
            available_slots_before_cohort=available_slots_before_cohort,
            available_slots_before_candidate=available_slots_before_candidate,
            pending_buy_reservation_base=reserved_base,
        )

    @staticmethod
    def _finalize_candidate_audit(
        evidence: CandidateAuditEvidenceV1,
        *,
        outcome_session: date,
        disposition: CandidateAuditDisposition,
        reason_code: str | None,
        event_sequence: int,
    ) -> CandidateAuditV1:
        return CandidateAuditV1(
            **evidence.model_dump(mode="python"),
            outcome_session=outcome_session,
            disposition=disposition,
            reason_code=reason_code,
            event_sequence=event_sequence,
        )

    def _apply_position_slots(
        self,
        buy_candidates: list[tuple[Signal, date]],
        session: date,
        session_events: list[TradeLogEvent],
        candidate_sequences: Mapping[int, int],
        candidate_audits: list[CandidateAuditV1],
    ) -> tuple[list[tuple[Signal, date]], dict[int, CandidateAuditEvidenceV1]]:
        """Keep only the BUY candidates that fit the free position slots.

        Held positions and pending BUYs occupy slots. SELLs scheduled this
        session are already pending, and a pending SELL frees its slot only
        for a candidate filling on or after the SELL's own fill session (fills
        run SELL-first within a session). Slots go to the highest
        ``Signal.priority`` first (#35); a missing priority ranks last and
        ties keep the engine's deterministic signal order. Kept and skipped
        candidates are both returned or recorded in that signal order.
        """
        cap = self.max_concurrent_positions
        audit_evidence: dict[int, CandidateAuditEvidenceV1] = {}
        if cap is None:
            for cohort_position, (signal, fill_session) in enumerate(
                buy_candidates, start=1
            ):
                candidate_sequence = candidate_sequences[id(signal)]
                audit_evidence[candidate_sequence] = self._candidate_audit_evidence(
                    signal,
                    candidate_sequence,
                    intended_fill_session=fill_session,
                    host_cohort_position=cohort_position,
                    allocator_position=None,
                )
            return buy_candidates, audit_evidence
        pending_sells = tuple(
            CandidateAuditOrderV1(
                security_id=order.security_id,
                signal_session=order.signal_session,
                fill_session=order.fill_session,
                side=order.side,
            )
            for order in self.pending.values()
            if order.side is SignalSide.SELL
        )
        occupied = len(self.positions) + sum(
            1 for order in self.pending.values() if order.side is SignalSide.BUY
        )
        by_priority = sorted(
            range(len(buy_candidates)),
            key=lambda index: _slot_rank(buy_candidates[index][0]),
        )
        kept: set[int] = set()
        for allocator_position, index in enumerate(by_priority, start=1):
            fill_session = buy_candidates[index][1]
            signal = buy_candidates[index][0]
            candidate_sequence = candidate_sequences[id(signal)]
            qualifying_releases = tuple(
                order for order in pending_sells if order.fill_session <= fill_session
            )
            freed = len(qualifying_releases)
            available_before_cohort = max(0, cap - occupied + freed)
            available_before_candidate = max(0, cap - occupied + freed - len(kept))
            evidence = self._candidate_audit_evidence(
                signal,
                candidate_sequence,
                intended_fill_session=fill_session,
                host_cohort_position=index + 1,
                allocator_position=allocator_position,
                available_slots_before_cohort=available_before_cohort,
                available_slots_before_candidate=available_before_candidate,
                prior_cohort_admitted_security_ids=tuple(
                    buy_candidates[prior_index][0].security_id
                    for prior_index in by_priority[: allocator_position - 1]
                    if prior_index in kept
                ),
                pending_sell_releases=pending_sells,
            )
            audit_evidence[candidate_sequence] = evidence
            if occupied - freed + len(kept) < cap:
                kept.add(index)
        for index, (signal, _) in enumerate(buy_candidates):
            if index not in kept:
                skip = self._skip_signal(
                    signal,
                    session,
                    SkipReasonCode.MAX_CONCURRENT_POSITIONS,
                    "concurrent position limit reached",
                )
                session_events.append(skip)
                evidence = audit_evidence[candidate_sequences[id(signal)]]
                candidate_audits.append(
                    self._finalize_candidate_audit(
                        evidence,
                        outcome_session=session,
                        disposition=(
                            CandidateAuditDisposition.FULL_BOOK_REJECTED
                            if evidence.available_slots_before_cohort == 0
                            else CandidateAuditDisposition.COMPETITION_REJECTED
                        ),
                        reason_code=skip.reason.value,
                        event_sequence=skip.sequence,
                    )
                )
        return (
            [
                candidate
                for index, candidate in enumerate(buy_candidates)
                if index in kept
            ],
            audit_evidence,
        )

    def _schedule_signal(
        self,
        signal: Signal,
        session: date,
        view: MarketViewV1,
        portfolio: PortfolioView,
    ) -> SkippedSignalEventV1 | None:
        if signal.session != session:
            return self._skip_signal(
                signal,
                session,
                SkipReasonCode.SIGNAL_SESSION_MISMATCH,
                "signal session does not match the invoking session",
            )
        if signal.security_id not in self.market_data:
            return self._skip_signal(
                signal,
                session,
                SkipReasonCode.INELIGIBLE_SECURITY,
                "security is not pinned for this Run",
            )
        if self._exited(signal.security_id, session):
            return self._skip_signal(
                signal,
                session,
                SkipReasonCode.SECURITY_EXITED,
                "security has left the market",
            )
        if self._left_out(signal.security_id, session) is not None:
            return self._skip_signal(
                signal,
                session,
                SkipReasonCode.PRICES_LEFT_OUT,
                "prices are left out on this session",
            )
        if signal.security_id in self.pending:
            return self._skip_signal(
                signal,
                session,
                SkipReasonCode.POSITION_CONFLICT,
                "an order is already pending for this security",
            )
        held = self.positions.get(signal.security_id)
        if signal.side is SignalSide.BUY:
            raise _fatal(
                SimulationErrorCode.INVARIANT_VIOLATION,
                session,
                "BUY scheduling must use the equal-capital cohort allocator",
            )
        if signal.side is SignalSide.SELL and held is None:
            return self._skip_signal(
                signal,
                session,
                SkipReasonCode.POSITION_CONFLICT,
                "no open position to sell",
            )
        assert held is not None
        requested = validate_position_size(
            self.strategy.position_size(
                signal, view, portfolio, self.manifest_parameters
            )
        )
        if requested == 0:
            return self._skip_signal(
                signal,
                session,
                SkipReasonCode.POSITION_SIZE_ZERO,
                "position size is zero",
            )
        if Decimal(requested) != held.shares:
            return self._skip_signal(
                signal,
                session,
                SkipReasonCode.POSITION_CONFLICT,
                "sell quantity does not match the held position -- V1 forbids a partial exit",
            )
        fill_session = self._next_mic_session(signal.security_id, session)
        if fill_session is None:
            return self._skip_signal(
                signal,
                session,
                SkipReasonCode.FILL_BEYOND_END,
                "no fillable session remains before the normalized end",
            )
        self.pending[signal.security_id] = PendingOrderV1(
            security_id=signal.security_id,
            side=signal.side,
            signal_session=session,
            fill_session=fill_session,
            rule_id=signal.rule_id,
            requested_shares=requested,
        )
        return None

    def _preflight_buy(
        self, signal: Signal, session: date
    ) -> tuple[date | None, SkippedSignalEventV1 | None]:
        """Reject a BUY before it enters a same-session allocation cohort.

        The check does not mutate engine state, so the cohort cardinality is
        known before any target is reserved.  That is what makes every
        accepted candidate receive the same base-currency target.
        """
        if signal.session != session:
            return None, self._skip_signal(
                signal,
                session,
                SkipReasonCode.SIGNAL_SESSION_MISMATCH,
                "signal session does not match the invoking session",
            )
        if signal.security_id not in self.market_data:
            return None, self._skip_signal(
                signal,
                session,
                SkipReasonCode.INELIGIBLE_SECURITY,
                "security is not pinned for this Run",
            )
        if self._exited(signal.security_id, session):
            return None, self._skip_signal(
                signal,
                session,
                SkipReasonCode.SECURITY_EXITED,
                "security has left the market",
            )
        if self._left_out(signal.security_id, session) is not None:
            return None, self._skip_signal(
                signal,
                session,
                SkipReasonCode.PRICES_LEFT_OUT,
                "prices are left out on this session",
            )
        if signal.security_id in self.pending:
            return None, self._skip_signal(
                signal,
                session,
                SkipReasonCode.POSITION_CONFLICT,
                "an order is already pending for this security",
            )
        if signal.security_id in self.positions:
            return None, self._skip_signal(
                signal,
                session,
                SkipReasonCode.POSITION_CONFLICT,
                "position already open -- V1 forbids pyramiding a duplicate entry",
            )
        fill_session = self._next_mic_session(signal.security_id, session)
        if fill_session is None:
            return None, self._skip_signal(
                signal,
                session,
                SkipReasonCode.FILL_BEYOND_END,
                "no fillable session remains before the normalized end",
            )
        return fill_session, None

    def _skip_signal(
        self, signal: Signal, session: date, reason: SkipReasonCode, detail: str
    ) -> SkippedSignalEventV1:
        return SkippedSignalEventV1(
            security_id=signal.security_id,
            side=signal.side,
            signal_session=session,
            rule_id=signal.rule_id,
            reason=reason,
            detail=detail,
            sequence=self._next_seq(),
        )

    # -- final marks ------------------------------------------------------

    def _mark_final_positions(
        self, session: date
    ) -> tuple[OpenPositionMarkEventV1, ...]:
        marks: list[OpenPositionMarkEventV1] = []
        for security_id, position in sorted(self.positions.items()):
            row = self._latest_row_on_or_before(security_id, session)
            if row is None:
                raise _fatal(
                    SimulationErrorCode.MISSING_REQUIRED_CLOSE,
                    session,
                    f"no as-traded close is available to mark {security_id!r}",
                )
            plane = self.market_data[security_id]
            try:
                with deterministic_decimal_context():
                    native_value = row.close * position.shares
                    cost_basis_base = quantize_eight(
                        position.per_share_basis * position.shares
                    )
            except DecimalException as exc:
                raise _fatal(
                    "integrity_error", session, "final mark arithmetic failed"
                ) from exc
            conversion = self._convert(native_value, plane, valuation_session=session)
            market_value_base = conversion.base_amount
            unrealized_pnl_base = quantize_eight(market_value_base - cost_basis_base)
            marks.append(
                OpenPositionMarkEventV1(
                    security_id=security_id,
                    session=session,
                    shares=position.shares,
                    mark_price_native=row.close,
                    market_value_base=market_value_base,
                    cost_basis_base=cost_basis_base,
                    unrealized_pnl_base=unrealized_pnl_base,
                    sequence=self._next_seq(),
                )
            )
        return tuple(marks)

    # -- session pipeline ---------------------------------------------------

    def _process_session(
        self, session: date, *, is_final: bool
    ) -> tuple[
        tuple[TradeLogEvent, ...],
        EquityCurvePointV1,
        InitialEntrySelectionV1 | None,
        tuple[CandidateAuditV1, ...],
    ]:
        session_events: list[TradeLogEvent] = []
        candidate_audits: list[CandidateAuditV1] = []
        self._sell_left_out(session, session_events)
        self._apply_actions(session, session_events)
        if self.sleeve is not None:
            self._apply_sleeve_actions(session)
        self._settle_terminal_exits(session, session_events)
        self._execute_fills(session, session_events, candidate_audits)
        if self.sleeve is not None:
            self._sweep_cash_into_sleeve(session)
        equity_point = self._value_state(session)
        selection = self._process_signals(
            session, session_events, equity_point.total_equity_base, candidate_audits
        )
        if is_final:
            final_marks = self._mark_final_positions(session)
            session_events.extend(final_marks)
            self.final_open_positions = final_marks
        return tuple(session_events), equity_point, selection, tuple(candidate_audits)

    def run(self) -> SimulationOutputV1:
        current_month: str | None = None
        last_index = len(self.union_sessions) - 1
        for index, session in enumerate(self.union_sessions):
            month = f"{session.year:04d}-{session.month:02d}"
            if month != current_month:
                current_month = month
                self.month_observer.on_month_boundary(month=month)
            session_events, equity_point, selection, candidate_audits = (
                self._process_session(session, is_final=(index == last_index))
            )
            self.sink.publish_session(
                session=session,
                events=session_events,
                equity_point=equity_point,
                candidate_audits=candidate_audits,
                initial_entry_selection=selection,
            )
            if selection is not None:
                self.initial_entry_selection = selection
            self.output_events.extend(session_events)
            self.equity_curve.append(equity_point)

        return SimulationOutputV1(
            manifest_digest=self.manifest.digest(),
            events=tuple(self.output_events),
            equity_curve=tuple(self.equity_curve),
            final_cash_base=self.cash,
            final_open_positions=self.final_open_positions,
            initial_entry_selection=self.initial_entry_selection,
            cash_sleeve_events=tuple(self.sleeve_events),
            cash_sleeve_values=tuple(self.sleeve_values),
        )


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def run_simulation(
    *,
    manifest: RunInputManifestV1,
    strategy: StrategyProtocolV1,
    market_view_factory: MarketViewFactory,
    security_market_data: tuple[SecurityMarketDataV1, ...],
    fx_evidence: Any = None,
    prepared_fx: PreparedFxCloses | None = None,
    sink: SessionBatchSink | None = None,
    month_boundary_observer: MonthBoundaryObserver | None = None,
    prepared_planes: MutableMapping[str, HistoricalMarketPlanes] | None = None,
    terminal_exits: tuple[TerminalExitV1, ...] = (),
    cash_sleeve: SecurityMarketDataV1 | None = None,
) -> SimulationOutputV1:
    """Deterministically replay ``manifest`` and return its complete
    :class:`SimulationOutputV1` (AC 1-7).

    Pure and in-memory: never imports or touches a repository, job, or
    live-portfolio path. ``market_view_factory`` and
    ``security_market_data``/``fx_evidence`` are the caller's
    responsibility to resolve (typically from ``HistoricalPriceRepository``
    for the same revisions ``manifest.securities`` pins) -- this function
    never re-resolves or substitutes evidence itself.

    Raises :class:`SimulationError` on any fatal failure (unsupported
    corporate action, ambiguous/missing/stale FX, missing/tampered pinned
    evidence, arithmetic failure, or an impossible portfolio invariant);
    no :class:`SimulationOutputV1` is ever returned for a Run that raised.

    ``terminal_exits`` pins company exits (#82); a held position settles in
    cash on the first session on or after its exit. Raises ``ValueError``
    for a non-settling exit type or a repeated security.

    ``cash_sleeve`` (#140, opt-in) holds idle cash in one more security,
    typically the pinned SPY benchmark: after each open's fills, whole shares
    are bought with idle cash at that open, and shares are sold at a fill
    open to fund an entry. Its trades, dividends and daily values are
    reported in ``cash_sleeve_events``/``cash_sleeve_values``, never in the
    Strategy's Trade Log; each Equity Curve total includes it. Omitted, the
    replay is unchanged.
    """
    engine = _Engine(
        manifest=manifest,
        strategy=strategy,
        market_view_factory=market_view_factory,
        security_market_data=security_market_data,
        fx_evidence=fx_evidence,
        prepared_fx=prepared_fx,
        sink=sink if sink is not None else InMemorySessionBatchSink(),
        month_observer=(
            month_boundary_observer
            if month_boundary_observer is not None
            else NoOpMonthBoundaryObserver()
        ),
        prepared_planes=prepared_planes,
        terminal_exits=terminal_exits,
        cash_sleeve=cash_sleeve,
    )
    return engine.run()


__all__ = [
    "CandidateAuditDisposition",
    "CandidateAuditEvidenceV1",
    "CandidateAuditOrderV1",
    "CandidateAuditV1",
    "CashSleeveEvent",
    "CashSleeveTradeEventV1",
    "CashSleeveValueV1",
    "DividendAppliedEventV1",
    "EntryFillEventV1",
    "EquityCurvePointV1",
    "ExitFillEventV1",
    "InMemorySessionBatchSink",
    "MarketViewFactory",
    "MarketDataAccessV1",
    "MonthBoundaryObserver",
    "NoOpMonthBoundaryObserver",
    "OpenPositionMarkEventV1",
    "PendingOrderV1",
    "SecurityMarketDataV1",
    "SessionBatchSink",
    "SettlingExitType",
    "SimulationError",
    "SimulationErrorCode",
    "SimulationOutputV1",
    "SkipReasonCode",
    "SkippedSignalEventV1",
    "SplitAppliedEventV1",
    "TerminalExitV1",
    "TerminalSettlementEventV1",
    "TradeLogEvent",
    "run_simulation",
]
