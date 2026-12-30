"""``RunInputManifestV1`` -- one Backtest Run's complete replay identity.

Mirrors ``source_manifest.ReconstructionInputManifestV1``'s
``canonical_payload()``/``canonical_json()``/``digest()`` pattern exactly
(AD-19/AD-20): a frozen, strict, ``extra="forbid"`` pydantic model whose
canonical payload deterministically sorts every nested collection before
handing it to ``canonical_manifest``'s shared canonicalizer/digest
functions -- never a second canonicalizer.

Two digests exist for two different questions:

- :meth:`RunInputManifestV1.digest` (via :meth:`canonical_payload`) answers
  "replay this exact Run from cache alone" -- it covers everything,
  including the pinned Strategy source, validated parameters, starting
  capital, and every exact per-security price/action/FX revision.
- :meth:`RunInputManifestV1.execution_contract_digest` (via
  :meth:`execution_contract_payload`) answers "are two Runs' *engine
  semantics* comparable" (AD-19's ``is_comparable``) -- a deliberately
  narrower subset that excludes Strategy identity, parameters, capital,
  and evidence revisions, so two Runs of different Strategies (or the
  same Strategy re-run against newer evidence) can still compare cleanly
  when the engine/protocol/view/fill/ledger/action/metrics/numeric/
  rounding/runtime-lock/calendar semantics behind them are identical.

:func:`build_run_input_manifest` is the one pure, read-only builder that
resolves and pins everything: it never writes a job/run/staging row (Story
2.6 owns lifecycle mutation) and never refetches or substitutes a newer
revision for evidence a caller already pinned -- a revision that no longer
resolves fails with ``historical_price_repo.EvidenceMissingError``
(``evidence_missing``) unmodified.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version
import json
from pathlib import Path
import sys
from typing import Annotated, Literal, Mapping, cast

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.repositories.backtest_repo import BacktestRepository
from app.repositories.historical_price_repo import (
    HistoricalPriceRepository,
)
from app.services.backtest.canonical_manifest import (
    jsonable,
    manifest_digest,
)
from app.services.backtest.detectors import DETECTOR_REGISTRY
from app.services.backtest.historical_price_evidence import (
    FX_PAIR,
    FX_SERIES_SECURITY_ID,
)
from app.services.backtest.etf_universe import (
    ETF_UNIVERSE_HOST_PARAMS,
    validate_etf_universe_pin,
)
from app.services.backtest.historical_scan_record import DetectorId, FrozenDict
from app.services.backtest.market_planes import PRICE_VOLUME_PLANE_VERSION
from app.services.backtest.sector_reference import (
    SECTOR_HOST_PARAMS,
    validate_sector_pin,
)
from app.services.backtest.skill_discovery import StrategyDescriptorV1
from app.services.backtest.source_manifest import (
    SourceManifestArtifact,
    build_source_manifest,
    detector_source_manifests,
)
from app.services.backtest.strategy_protocol import (
    JsonValue,
    validate_strategy_parameters,
)
from app.services.backtest.strategy_job import (
    RegimeBenchmarkPinV1,
    RunUniverseSelectionV1,
)
from app.services.backtest.trading_calendar import TradingCalendar

RUN_INPUT_MANIFEST_VERSION = "run_input_manifest.v1"
RUN_INPUT_MANIFEST_V2_VERSION = "run_input_manifest.v2"
RUN_INPUT_MANIFEST_V3_VERSION = "run_input_manifest.v3"

#: Story 2.4 lands the real deterministic Backtest Engine and its
#: concrete Strategy protocol semantics (fill/ledger/action processing
#: over ``StrategyProtocolV1``) -- these are stable semantic-version
#: literals (matching ``RECONSTRUCTION_INPUT_MANIFEST_VERSION``'s literal-
#: version convention), not source-code digests. Bumped from ``.v1`` to
#: ``.v2`` now that real engine semantics exist, so any
#: ``execution_contract_digest`` computed against the pre-Story-2.4
#: placeholder semantics is no longer comparable. Bump again the moment
#: engine/protocol behavior changes.
ENGINE_VERSION = "backtest_engine.v10"
PROTOCOL_SCHEMA_VERSION = "strategy_protocol.v6"

#: Story 2.4 landed ``backtest_engine.py`` as real, hashable source, so
#: :func:`_ledger_action_metrics_digest` now hashes it via
#: ``build_source_manifest`` (mirroring :func:`_market_view_source_manifest`
#: exactly) instead of returning this placeholder's digest. The version
#: string itself is kept only as the ``defaults`` identity fed into that
#: digest -- bump it whenever fill/ledger/action semantics change.
LEDGER_ACTION_METRICS_POLICY_VERSION = "ledger_action_metrics.v4"

#: The concrete file behind the real fill/ledger/action/skip-reason
#: semantics ``_ledger_action_metrics_digest`` now hashes -- mirrors
#: ``_MARKET_VIEW_ALLOWLIST``'s narrow, explicit-allowlist convention.
_LEDGER_ACTION_METRICS_ALLOWLIST = ("app/services/backtest/backtest_engine.py",)

#: The concrete files behind ``MarketView``'s Strategy-facing contract.
#: Deliberately narrower than ``backtest_repo.py``'s whole surface (most of
#: which is job/roster/snapshot-commit machinery unrelated to what a
#: Strategy can observe through a bound view) -- an unrelated change
#: elsewhere in that file must never bump this identity.
_MARKET_VIEW_ALLOWLIST = (
    "app/services/backtest/market_view.py",
    "app/services/backtest/market_planes.py",
    "app/services/backtest/currency.py",
    "app/services/backtest/strategy_protocol.py",
    "app/services/backtest/historical_scan_record.py",
    "app/repositories/historical_price_repo.py",
)

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
NonEmpty = Annotated[str, Field(min_length=1)]
SnapshotMonth = Annotated[str, Field(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")]


class RunInputManifestError(ValueError):
    """A stable, machine-readable failure resolving/binding a Run's inputs.

    Reserved for genuine launch-configuration problems this builder is
    the authority on (no active profile, incomplete interval coverage,
    invalid submitted parameters, evidence that resolves but belongs to
    the wrong security). Never used for a previously pinned revision that
    no longer resolves at all -- that is
    ``historical_price_repo.EvidenceMissingError`` (``evidence_missing``),
    reused verbatim rather than reclassified.
    """

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


class _RunInputModel(BaseModel):
    """Frozen, strict, extra-forbidding base, matching ``_ManifestModel``/
    ``_StrategyModel``'s established immutability convention."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, allow_inf_nan=False
    )


class DetectorSourceDigestV1(_RunInputModel):
    """One registered detector's runtime source-code identity."""

    detector_id: DetectorId
    source_digest: Digest


def _encode_manifest(payload: Mapping[str, object]) -> str:
    """Encode one manifest payload deterministically."""
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


class PinnedSecurityEvidenceV1(_RunInputModel):
    """One security's exact pinned price/action/FX evidence for a Run.

    ``price_revision``/``action_revision`` are usually the same value --
    this codebase's evidence model stores OHLCV rows and corporate
    actions together under one content-addressed ``data_revision`` -- but
    are kept as two named fields (matching this story's design notes)
    rather than collapsed into one, so a future evidence model that does
    separate them needs no shape change here. ``fx_revision`` is ``None``
    exactly when the security's native quote currency already equals the
    Run's ``base_currency`` (no conversion, hence no FX evidence to pin)
    -- mirroring ``currency.CurrencyConversion.fx_revision``'s own
    same-currency ``None`` convention.
    """

    security_id: NonEmpty
    price_revision: Digest
    action_revision: Digest
    fx_revision: Digest | None = None


#: Exit types that settle a held position (#82); ``still_trading``,
#: ``rename`` and ``unknown`` are not company exits.
SettlingExitType = Literal["acquisition", "bankruptcy", "delisting"]


class TerminalExitV1(_RunInputModel):
    """One pinned company exit (#82): a held position is cashed out on the
    first engine session on or after ``exit_session``."""

    security_id: NonEmpty
    exit_session: date
    exit_type: SettlingExitType
    #: Native quote-unit price; ``None`` settles at the last close on or
    #: before ``exit_session``.
    terminal_price_native: Decimal | None = Field(default=None, ge=Decimal(0))
    source_digest: Digest


class LeftOutDatesV1(_RunInputModel):
    """One pinned range of a security's prices the user left out (gh-151).

    Nothing is bought from ``start`` through ``end``; a position held when it
    begins is sold at the last close before ``start``.
    """

    security_id: NonEmpty
    start: date
    end: date

    @model_validator(mode="after")
    def _ordered(self) -> "LeftOutDatesV1":
        if self.start > self.end:
            raise ValueError("left-out dates must not end before they start")
        return self

    def digest(self) -> str:
        """Identify this range as the source of a forced sale."""
        return manifest_digest(self.model_dump(mode="json"))


class PriceCorrectionV1(_RunInputModel):
    """One pinned split, payout or corrected dividend of a security (gh-151)."""

    security_id: NonEmpty
    #: The first session priced after it.
    session: date
    kind: Literal["split", "payout", "dividend"]
    #: New shares per old share, or native currency per share. A payout adds to a
    #: stored dividend; a dividend replaces it, and 0 removes it.
    amount: Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]
    #: The stored prices before the split are divided by it twice, not never.
    counted_twice: bool = False

    @model_validator(mode="after")
    def _only_dividends_can_be_nothing(self) -> "PriceCorrectionV1":
        if self.amount == 0 and self.kind != "dividend":
            raise ValueError("a split or payout needs an amount")
        return self


type SourceRowV1 = tuple[
    date, Decimal, Decimal, Decimal, Decimal, Decimal, Decimal, Decimal
]


class SourcePricesV1(_RunInputModel):
    """One pinned range where a run uses another source's prices (gh-151).

    The prices are kept here, so a replay needs neither the source's files nor
    the choice that is saved now.
    """

    security_id: NonEmpty
    source: Literal["EODHD", "WIKI"]
    start: date
    end: date
    #: Day, open, high, low, close, volume, payout and split ratio (1 for none),
    #: all as traded that day.
    rows: Annotated[tuple[SourceRowV1, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def _rows_in_range(self) -> "SourcePricesV1":
        days = [row[0] for row in self.rows]
        if days != sorted(set(days)) or days[0] < self.start or days[-1] > self.end:
            raise ValueError("source prices must be in order and inside their dates")
        return self


class RunInputManifestV1(_RunInputModel):
    """One Backtest Run's complete, canonically pinned replay identity.

    Every field is either a stable semantic-version literal, a source-code
    digest, or an exact evidence/coverage identity -- nothing here is
    resolved implicitly at replay time. :meth:`canonical_payload` is the
    one method every serialization (``canonical_json``/``digest``) goes
    through, matching ``ReconstructionInputManifestV1``'s pattern.
    """

    schema_version: Literal["run_input_manifest.v1"]

    # Engine/protocol/view semantics (also in execution_contract_payload).
    engine_version: NonEmpty
    protocol_schema_version: NonEmpty
    market_view_source_digest: Digest
    ledger_action_metrics_digest: Digest
    numeric_rounding_policy: NonEmpty
    runtime_lock_digest: Digest
    calendar_session_table_digest: Digest

    # Runtime identity (full manifest only -- not in execution_contract).
    python_runtime: NonEmpty
    timezone_dataset_version: NonEmpty

    # Strategy identity and validated launch parameters.
    strategy_id: NonEmpty
    strategy_api_version: Annotated[int, Field(ge=1)]
    strategy_source_digest: Digest
    detector_source_digests: tuple[DetectorSourceDigestV1, ...]
    parameters: dict[str, object]

    # Evidence and coverage identity.
    alias_revision: Digest
    securities: tuple[PinnedSecurityEvidenceV1, ...]
    profile_hash: Digest
    start_month: SnapshotMonth
    end_month: SnapshotMonth
    ordered_month_digest: Digest

    # Capital/currency -- v1 supports only GBP/USD (epics.md Story 2.7 UX:
    # "Capital/currency require positive capital and default GBP (or USD)"),
    # not an open ISO 4217 set.
    base_currency: Literal["GBP", "USD"]
    starting_capital: Decimal = Field(gt=Decimal(0))

    #: Pinned company exits of point-in-time runs (#82); omitted from the
    #: canonical payload when empty so earlier digests are unchanged.
    terminal_exits: tuple[TerminalExitV1, ...] = ()

    #: Pinned left-out dates (gh-151), likewise omitted when empty.
    left_out_dates: tuple[LeftOutDatesV1, ...] = ()

    #: Pinned splits and payouts the user added, likewise omitted when empty.
    price_corrections: tuple[PriceCorrectionV1, ...] = ()

    #: Pinned prices of another source the user chose, likewise omitted when empty.
    source_prices: tuple[SourcePricesV1, ...] = ()

    @field_validator("detector_source_digests")
    @classmethod
    def _exact_detector_set(
        cls, value: tuple[DetectorSourceDigestV1, ...]
    ) -> tuple[DetectorSourceDigestV1, ...]:
        expected = {detector.detector_id for detector in DETECTOR_REGISTRY}
        if {item.detector_id for item in value} != expected or len(value) != len(
            expected
        ):
            raise ValueError("manifest requires the exact registered detector set")
        return value

    @field_validator("securities")
    @classmethod
    def _unique_nonempty_securities(
        cls, value: tuple[PinnedSecurityEvidenceV1, ...]
    ) -> tuple[PinnedSecurityEvidenceV1, ...]:
        if not value:
            raise ValueError("securities must pin at least one security")
        security_ids = [item.security_id for item in value]
        if len(set(security_ids)) != len(security_ids):
            raise ValueError("securities must not repeat a security_id")
        return value

    @field_validator("parameters")
    @classmethod
    def _immutable_parameters(cls, value: dict[str, object]) -> dict[str, object]:
        return cast(dict[str, object], FrozenDict(value))

    @model_validator(mode="after")
    def _normalized_month_range(self) -> "RunInputManifestV1":
        if self.start_month > self.end_month:
            raise ValueError("start_month must not be after end_month")
        return self

    @model_validator(mode="after")
    def _exits_of_pinned_securities(self) -> "RunInputManifestV1":
        exit_ids = [item.security_id for item in self.terminal_exits]
        if len(set(exit_ids)) != len(exit_ids):
            raise ValueError("terminal_exits must not repeat a security_id")
        if not set(exit_ids) <= {item.security_id for item in self.securities}:
            raise ValueError("terminal_exits must name pinned securities")
        return self

    @model_validator(mode="after")
    def _left_out_dates_of_pinned_securities(self) -> "RunInputManifestV1":
        ranges = sorted(self.left_out_dates, key=lambda x: (x.security_id, x.start))
        if not {x.security_id for x in ranges} <= {
            item.security_id for item in self.securities
        }:
            raise ValueError("left_out_dates must name pinned securities")
        for before, after in zip(ranges, ranges[1:]):
            if before.security_id == after.security_id and before.end >= after.start:
                raise ValueError("left_out_dates must not overlap")
        return self

    @model_validator(mode="after")
    def _price_corrections_of_pinned_securities(self) -> "RunInputManifestV1":
        keys = [(x.security_id, x.session, x.kind) for x in self.price_corrections]
        if not {key[0] for key in keys} <= {x.security_id for x in self.securities}:
            raise ValueError("price_corrections must name pinned securities")
        if len(set(keys)) != len(keys):
            raise ValueError("price_corrections must be unique")
        return self

    @model_validator(mode="after")
    def _source_prices_of_pinned_securities(self) -> "RunInputManifestV1":
        ranges = sorted(self.source_prices, key=lambda x: (x.security_id, x.start))
        if not {x.security_id for x in ranges} <= {
            item.security_id for item in self.securities
        }:
            raise ValueError("source_prices must name pinned securities")
        for before, after in zip(ranges, ranges[1:]):
            if before.security_id == after.security_id and before.end >= after.start:
                raise ValueError("source_prices must not overlap")
        return self

    def canonical_payload(self) -> dict[str, object]:
        """Return the flat, sorted mapping every digest is computed over.

        Nested collections are rebuilt in one deterministic sort order
        (by ``detector_id``/``security_id``) regardless of the order a
        caller supplied them in, and ``starting_capital`` is rendered as
        its exact decimal string -- ``canonical_manifest.jsonable`` has
        no ``Decimal`` case, matching every other AD-6 consumer's
        explicit ``str(Decimal(...))`` convention at the JSON boundary.
        """
        payload = self.model_dump(
            mode="python",
            exclude={
                "detector_source_digests",
                "securities",
                "starting_capital",
                "terminal_exits",
                "left_out_dates",
                "price_corrections",
                "source_prices",
            },
        )
        payload["detector_source_digests"] = [
            detector.model_dump(mode="python")
            for detector in sorted(
                self.detector_source_digests, key=lambda item: item.detector_id
            )
        ]
        payload["securities"] = [
            security.model_dump(mode="python")
            for security in sorted(self.securities, key=lambda item: item.security_id)
        ]
        payload["starting_capital"] = str(self.starting_capital)
        if self.terminal_exits:
            payload["terminal_exits"] = [
                item.model_dump(mode="json")
                for item in sorted(self.terminal_exits, key=lambda x: x.security_id)
            ]
        if self.left_out_dates:
            payload["left_out_dates"] = [
                item.model_dump(mode="json")
                for item in sorted(
                    self.left_out_dates, key=lambda x: (x.security_id, x.start)
                )
            ]
        if self.price_corrections:
            payload["price_corrections"] = [
                item.model_dump(mode="json")
                for item in sorted(
                    self.price_corrections,
                    key=lambda x: (x.security_id, x.session, x.kind),
                )
            ]
        if self.source_prices:
            payload["source_prices"] = [
                item.model_dump(mode="json")
                for item in sorted(
                    self.source_prices, key=lambda x: (x.security_id, x.start)
                )
            ]
        return payload

    def canonical_json(self) -> str:
        """Return the exact stored rendering, ``python_runtime`` included."""
        return _encode_manifest(self._json_payload())

    def digest(self) -> str:
        """The full cache-only replay identity -- see module docstring.

        ``python_runtime`` is recorded in :meth:`canonical_json` but
        deliberately excluded here (gh-641): two Runs pinned to the same
        sources, dependencies and evidence replay identically on any
        supported interpreter, so a Python minor-version bump must not
        fork replay identity.
        """
        payload = self._json_payload()
        payload.pop("python_runtime", None)
        return sha256(_encode_manifest(payload).encode("utf-8")).hexdigest()

    def accepts_stored_digest(self, stored_digest: str) -> bool:
        """Return whether a persisted digest still names this manifest.

        gh-641 compatibility: manifests pinned before ``python_runtime``
        left the hash carry a digest of the full rendering. Retire this
        together with ``source_manifest.legacy_runtime_digests`` once
        every stored Run has been re-pinned.
        """
        legacy = sha256(self.canonical_json().encode("utf-8")).hexdigest()
        return stored_digest in (self.digest(), legacy)

    def _json_payload(self) -> dict[str, object]:
        # Strategy parameters are executable typed inputs.  The shared
        # evidence canonicalizer renders floats as hexadecimal strings,
        # which is appropriate for opaque evidence but would change a
        # numeric Strategy parameter into a runtime string on replay.
        # Canonicalize every other manifest field through the shared
        # authority, then restore the already-validated JSON parameter
        # values before the final deterministic encoding.
        payload = cast(dict[str, object], jsonable(self.canonical_payload()))
        payload["parameters"] = dict(self.parameters)
        return payload

    def execution_contract_payload(self) -> dict[str, object]:
        """AD-20's narrower comparison-eligibility subset (AD-19).

        Deliberately excludes Strategy source, parameters, capital, and
        every per-security evidence revision -- only engine/protocol/
        view/fill/ledger/action/metrics/numeric/rounding/runtime-lock/
        calendar-session-table semantics remain, so ``is_comparable`` can
        require this digest's equality while still allowing Strategy,
        parameter, or evidence differences between two Runs.
        """
        return {
            "engine_version": self.engine_version,
            "protocol_schema_version": self.protocol_schema_version,
            "market_view_source_digest": self.market_view_source_digest,
            "ledger_action_metrics_digest": self.ledger_action_metrics_digest,
            "numeric_rounding_policy": self.numeric_rounding_policy,
            "runtime_lock_digest": self.runtime_lock_digest,
            "calendar_session_table_digest": self.calendar_session_table_digest,
        }

    def execution_contract_digest(self) -> str:
        return manifest_digest(self.execution_contract_payload())


def current_execution_contract_payload(project_root: Path) -> dict[str, str]:
    """Return the execution identity fields of the installed runtime.

    Workers use this to reject a pinned manifest created by an older source,
    lockfile, calendar, or numeric-policy build even when the semantic version
    literals have not changed.
    """
    return {
        "engine_version": ENGINE_VERSION,
        "protocol_schema_version": PROTOCOL_SCHEMA_VERSION,
        "market_view_source_digest": _market_view_source_manifest(project_root).digest,
        "ledger_action_metrics_digest": _ledger_action_metrics_digest(project_root),
        "numeric_rounding_policy": PRICE_VOLUME_PLANE_VERSION,
        "runtime_lock_digest": _runtime_lock_digest(project_root),
        "calendar_session_table_digest": TradingCalendar().session_table_digest(),
    }


def current_execution_contract_digest(project_root: Path) -> str:
    """Return the execution identity of the currently installed runtime."""
    return manifest_digest(current_execution_contract_payload(project_root))


class RunInputManifestV2(RunInputManifestV1):
    schema_version: Literal["run_input_manifest.v2"]  # pyrefly: ignore [bad-override]
    universe_selection: RunUniverseSelectionV1
    source_preparation_job_id: NonEmpty

    @model_validator(mode="after")
    def _v2_consistency(self) -> "RunInputManifestV2":
        selection = self.universe_selection
        if (
            tuple(sorted(x.security_id for x in self.securities))
            != selection.canonical_security_ids
            or self.profile_hash != selection.profile_hash
        ):
            raise ValueError("manifest evidence does not match selected universe")
        if self.parameters.get(selection.universe_parameter) != list(
            selection.canonical_security_ids
        ):
            raise ValueError("runtime universe does not match selected universe")
        validate_sector_pin(self.parameters, selection.canonical_security_ids)
        validate_etf_universe_pin(self.parameters)
        return self


class RunInputManifestV3(RunInputManifestV2):
    """V2's selected trade universe plus one separately pinned benchmark."""

    schema_version: Literal["run_input_manifest.v3"]  # pyrefly: ignore [bad-override]
    regime_benchmark: RegimeBenchmarkPinV1

    @model_validator(mode="after")
    def _reference_consistency(self) -> "RunInputManifestV3":
        if self.parameters.get("regime_filter_enabled") is not True:
            raise ValueError("V3 requires an enabled regime filter")
        ma_length = self.parameters.get("regime_filter_ma_length", 200)
        if (
            isinstance(ma_length, bool)
            or not isinstance(ma_length, int)
            or ma_length < 2
        ):
            raise ValueError("regime benchmark moving-average length is invalid")
        benchmark_id = self.parameters.get("regime_filter_benchmark_security_id")
        if benchmark_id != self.regime_benchmark.security_id:
            raise ValueError("regime benchmark pin does not match its parameter")
        if (
            self.regime_benchmark.security_id
            in self.universe_selection.canonical_security_ids
        ):
            raise ValueError("regime benchmark must remain outside the trade universe")
        return self

    def canonical_payload(self) -> dict[str, object]:
        payload = super().canonical_payload()
        payload["regime_benchmark"] = self.regime_benchmark.model_dump(mode="python")
        return payload


def read_run_input_manifest(
    raw: str,
) -> RunInputManifestV1 | RunInputManifestV2 | RunInputManifestV3:
    import json

    try:

        def reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
            payload: dict[str, object] = {}
            for key, value in pairs:
                if key in payload:
                    raise ValueError(f"duplicate manifest key: {key}")
                payload[key] = value
            return payload

        payload = json.loads(raw, object_pairs_hook=reject_duplicate_keys)
        schema = payload.get("schema_version") if isinstance(payload, dict) else None
    except (TypeError, ValueError) as exc:
        raise RunInputManifestError(
            "invalid_manifest", "run input manifest is invalid"
        ) from exc
    if schema == RUN_INPUT_MANIFEST_VERSION:
        return RunInputManifestV1.model_validate_json(raw)
    if schema == RUN_INPUT_MANIFEST_V2_VERSION:
        return RunInputManifestV2.model_validate_json(raw)
    if schema == RUN_INPUT_MANIFEST_V3_VERSION:
        return RunInputManifestV3.model_validate_json(raw)
    raise RunInputManifestError(
        "unsupported_manifest_version", "run input manifest version is unsupported"
    )


def build_run_input_manifest_v2(
    base: RunInputManifestV1,
    *,
    selection: RunUniverseSelectionV1,
    source_preparation_job_id: str,
) -> RunInputManifestV2:
    return RunInputManifestV2(
        **base.model_dump(mode="python", exclude={"schema_version"}),
        schema_version=RUN_INPUT_MANIFEST_V2_VERSION,
        universe_selection=selection,
        source_preparation_job_id=source_preparation_job_id,
    )


def build_run_input_manifest_v3(
    base: RunInputManifestV1,
    *,
    selection: RunUniverseSelectionV1,
    source_preparation_job_id: str,
    regime_benchmark: RegimeBenchmarkPinV1,
) -> RunInputManifestV3:
    return RunInputManifestV3(
        **base.model_dump(mode="python", exclude={"schema_version"}),
        schema_version=RUN_INPUT_MANIFEST_V3_VERSION,
        universe_selection=selection,
        source_preparation_job_id=source_preparation_job_id,
        regime_benchmark=regime_benchmark,
    )


def _installed_version(package: str) -> str:
    try:
        return version(package)
    except PackageNotFoundError as exc:
        raise ValueError(f"runtime dependency is unavailable: {package}") from exc


def _python_runtime() -> str:
    return f"{sys.version_info.major}.{sys.version_info.minor}"


def _timezone_dataset_version() -> str:
    """Return the installed IANA ``tzdata`` package version, if any.

    Not every platform installs timezone data as a pip package (macOS/
    Linux commonly rely on the system database instead), so a missing
    package is a legitimate, stable identity -- ``"system"`` -- not an
    error.
    """
    try:
        return version("tzdata")
    except PackageNotFoundError:
        return "system"


def _runtime_lock_digest(project_root: Path) -> str:
    """SHA-256 over ``uv.lock``'s newline-normalized UTF-8 bytes.

    Mirrors ``source_manifest._normalized_source_digest``'s newline
    normalization exactly, applied to the one file that pins every
    dependency's exact resolved version.
    """
    lock_path = project_root.resolve() / "uv.lock"
    try:
        text = lock_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ValueError("runtime lock file is unreadable: uv.lock") from exc
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return sha256(normalized.encode("utf-8")).hexdigest()


def _ledger_action_metrics_source_manifest(
    project_root: Path,
) -> SourceManifestArtifact:
    """Return the real fill/ledger/action/skip-reason semantics identity.

    Mirrors :func:`_market_view_source_manifest` exactly: Story 2.4 landed
    ``backtest_engine.py`` as genuine, hashable source, so this now hashes
    that one allowlisted file instead of returning a deterministic
    placeholder digest.
    """
    return build_source_manifest(
        project_root=project_root,
        producer_id="backtest_engine",
        api_version="1",
        allowlist=_LEDGER_ACTION_METRICS_ALLOWLIST,
        defaults={"policy_version": LEDGER_ACTION_METRICS_POLICY_VERSION},
        python_runtime=_python_runtime(),
        dependency_versions={"pandas": _installed_version("pandas")},
    )


def _ledger_action_metrics_digest(project_root: Path) -> str:
    """The real fill/ledger/action/skip-reason semantics digest -- see
    :func:`_ledger_action_metrics_source_manifest`."""
    return _ledger_action_metrics_source_manifest(project_root).digest


def _market_view_source_manifest(project_root: Path) -> SourceManifestArtifact:
    return build_source_manifest(
        project_root=project_root,
        producer_id="market_view",
        api_version="1",
        allowlist=_MARKET_VIEW_ALLOWLIST,
        defaults={},
        python_runtime=_python_runtime(),
        dependency_versions={
            "pandas": _installed_version("pandas"),
            "pydantic": _installed_version("pydantic"),
        },
    )


def _detector_source_digests(project_root: Path) -> tuple[DetectorSourceDigestV1, ...]:
    manifests = detector_source_manifests(project_root)
    return tuple(
        DetectorSourceDigestV1(
            detector_id=detector.detector_id,
            source_digest=manifests[detector.detector_id].digest,
        )
        for detector in DETECTOR_REGISTRY
    )


def _verify_pinned_evidence(
    historical_price_repo: HistoricalPriceRepository,
    security: PinnedSecurityEvidenceV1,
    base_currency: str,
) -> None:
    """Verify every pinned revision still resolves and matches its security.

    Lets ``EvidenceMissingError`` propagate unmodified for a price/action
    revision that no longer resolves -- never refetches, never falls back
    to a newer revision. A revision that resolves but belongs to a
    *different* security is a caller-side pinning bug, not a
    missing-evidence replay failure, so that raises
    :class:`RunInputManifestError` instead.

    FX evidence lives in ``HistoricalPriceRepository`` as the daily
    ``GBPUSD=X`` series ingested under the ``fx:GBPUSD=X`` pseudo-security
    (#459) -- the exact artifact the engine replays through
    ``currency.py``. A pinned ``fx_revision`` that resolves only in the
    single-day ``fx_quotes`` store (a pre-#459 manifest) is rejected as
    missing evidence. ``fx_revision`` must be ``None`` exactly when the
    security's own evidence currency already equals ``base_currency`` (no
    conversion needed, per ``PinnedSecurityEvidenceV1``'s documented
    invariant); a mismatch either way is a caller-side pinning bug.
    """
    price_evidence = historical_price_repo.get(security.price_revision)
    if price_evidence.security_id != security.security_id:
        raise RunInputManifestError(
            "evidence_mismatch",
            f"pinned price revision does not belong to {security.security_id!r}",
        )
    if security.action_revision != security.price_revision:
        action_evidence = historical_price_repo.get(security.action_revision)
        if action_evidence.security_id != security.security_id:
            raise RunInputManifestError(
                "evidence_mismatch",
                f"pinned action revision does not belong to {security.security_id!r}",
            )
    needs_fx = price_evidence.currency != base_currency
    if needs_fx != (security.fx_revision is not None):
        raise RunInputManifestError(
            "evidence_mismatch",
            f"{security.security_id!r} fx_revision must be set exactly when "
            "its evidence currency differs from base_currency",
        )
    if security.fx_revision is not None:
        fx_evidence = historical_price_repo.get(security.fx_revision)
        if (
            fx_evidence.security_id != FX_SERIES_SECURITY_ID
            or fx_evidence.requested_symbol != FX_PAIR
        ):
            raise RunInputManifestError(
                "evidence_mismatch",
                f"pinned fx_revision is not the {FX_PAIR} daily series evidence",
            )


def build_run_input_manifest(
    *,
    project_root: Path,
    backtest_repo: BacktestRepository,
    historical_price_repo: HistoricalPriceRepository,
    strategy: StrategyDescriptorV1,
    submitted_parameters: Mapping[str, JsonValue],
    profile_hash: str | None,
    start_month: str,
    end_month: str,
    base_currency: Literal["GBP", "USD"],
    starting_capital: Decimal,
    securities: tuple[PinnedSecurityEvidenceV1, ...],
    terminal_exits: tuple[TerminalExitV1, ...] = (),
    left_out_dates: tuple[LeftOutDatesV1, ...] = (),
    price_corrections: tuple[PriceCorrectionV1, ...] = (),
    source_prices: tuple[SourcePricesV1, ...] = (),
) -> RunInputManifestV1:
    """Resolve, verify, and canonically bind one Run's complete input identity.

    Pure and read-only against ``backtest_repo``/``historical_price_repo``
    -- resolves the active snapshot profile only when
    ``profile_hash`` is
    omitted, requires ``[start_month, end_month]`` to already be fully
    Ready coverage, validates ``submitted_parameters`` against
    ``strategy.parameters`` (applying declared defaults, the same
    authority Skill discovery and a future UI both reuse), and verifies
    every caller-pinned price/action/FX revision in ``securities`` still
    resolves to that exact security -- never re-resolving *which*
    revision to use. No job/run/staging row is written; Story 2.6 owns
    that lifecycle mutation.
    """
    if not securities:
        raise RunInputManifestError(
            "invalid_securities", "securities must pin at least one security"
        )
    security_ids = [security.security_id for security in securities]
    if len(set(security_ids)) != len(security_ids):
        raise RunInputManifestError(
            "invalid_securities", "securities must not repeat a security_id"
        )

    resolved_profile_hash = profile_hash
    if resolved_profile_hash is None:
        active = backtest_repo.active_snapshot_profile()
        if active is None:
            raise RunInputManifestError(
                "no_active_profile", "no active snapshot profile is set"
            )
        resolved_profile_hash = active.profile_hash

    profile = backtest_repo.snapshot_profile(resolved_profile_hash)
    if profile is None:
        raise RunInputManifestError(
            "unknown_profile",
            f"snapshot profile does not exist: {resolved_profile_hash}",
        )

    readiness = backtest_repo.interval_readiness(
        resolved_profile_hash, start_month, end_month
    )
    if not readiness.ready or readiness.ordered_month_digest is None:
        raise RunInputManifestError(
            "coverage_incomplete",
            f"snapshot coverage for {start_month}..{end_month} is not Ready "
            f"(missing months: {readiness.missing_months!r})",
        )
    ordered_month_digest = readiness.ordered_month_digest

    alias_revision = backtest_repo.roster_alias_revision(profile.roster_digest)
    if alias_revision is None:
        raise RunInputManifestError(
            "unknown_roster", f"roster does not exist: {profile.roster_digest}"
        )

    # ``regime_filter_enabled`` is a host-owned V3 contract switch.  Keep it
    # in the sealed manifest, but do not require every Strategy descriptor to
    # declare the host's runtime control as a user-authored parameter.
    manifest_parameters = dict(submitted_parameters)
    for host_param in (*SECTOR_HOST_PARAMS, *ETF_UNIVERSE_HOST_PARAMS):
        manifest_parameters.pop(host_param, None)
    regime_filter_enabled = manifest_parameters.pop("regime_filter_enabled", None)
    if regime_filter_enabled is not None and not isinstance(
        regime_filter_enabled, bool
    ):
        raise RunInputManifestError(
            "invalid_parameters", "regime_filter_enabled must be a boolean"
        )
    validated = validate_strategy_parameters(
        strategy.parameters, manifest_parameters, apply_defaults=True
    )
    if isinstance(validated, tuple):
        detail = "; ".join(
            f"{error.parameter_name}: {error.code.value}" for error in validated
        )
        raise RunInputManifestError(
            "invalid_parameters", f"submitted parameters are invalid: {detail}"
        )

    if isinstance(validated, dict) and regime_filter_enabled is not None:
        validated["regime_filter_enabled"] = regime_filter_enabled

    for security in securities:
        _verify_pinned_evidence(historical_price_repo, security, base_currency)

    return RunInputManifestV1(
        schema_version=RUN_INPUT_MANIFEST_VERSION,
        engine_version=ENGINE_VERSION,
        protocol_schema_version=PROTOCOL_SCHEMA_VERSION,
        market_view_source_digest=_market_view_source_manifest(project_root).digest,
        ledger_action_metrics_digest=_ledger_action_metrics_digest(project_root),
        numeric_rounding_policy=PRICE_VOLUME_PLANE_VERSION,
        runtime_lock_digest=_runtime_lock_digest(project_root),
        calendar_session_table_digest=TradingCalendar().session_table_digest(),
        python_runtime=_python_runtime(),
        timezone_dataset_version=_timezone_dataset_version(),
        strategy_id=strategy.strategy_id,
        strategy_api_version=strategy.api_version,
        strategy_source_digest=strategy.source_digest,
        detector_source_digests=_detector_source_digests(project_root),
        parameters=dict(validated),
        alias_revision=alias_revision,
        securities=securities,
        profile_hash=resolved_profile_hash,
        start_month=start_month,
        end_month=end_month,
        ordered_month_digest=ordered_month_digest,
        base_currency=base_currency,
        starting_capital=starting_capital,
        terminal_exits=terminal_exits,
        left_out_dates=left_out_dates,
        price_corrections=price_corrections,
        source_prices=source_prices,
    )


__all__ = [
    "DetectorSourceDigestV1",
    "ENGINE_VERSION",
    "LEDGER_ACTION_METRICS_POLICY_VERSION",
    "LeftOutDatesV1",
    "PROTOCOL_SCHEMA_VERSION",
    "PinnedSecurityEvidenceV1",
    "PriceCorrectionV1",
    "SourcePricesV1",
    "RUN_INPUT_MANIFEST_VERSION",
    "RUN_INPUT_MANIFEST_V2_VERSION",
    "RunInputManifestError",
    "RunInputManifestV1",
    "RunInputManifestV2",
    "TerminalExitV1",
    "current_execution_contract_payload",
    "current_execution_contract_digest",
    "read_run_input_manifest",
    "build_run_input_manifest_v2",
    "build_run_input_manifest",
]
