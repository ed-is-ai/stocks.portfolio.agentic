"""FastAPI application factory.

Assembles the thin route modules into the app. Business logic lives in the
service layer; routes obtain services via dependency injection.

Run with:
    python -m uvicorn app.api.app:app --reload
"""

import asyncio
import logging
from collections.abc import Callable
from contextlib import asynccontextmanager
import sqlite3
from typing import AsyncIterator, Protocol

from fastapi import FastAPI
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles

from app.api.routes import (
    copilot,
    desk,
    notifications,
    pipeline,
    portfolio,
    portfolios,
    price_checks,
    settings,
    strategy_manager,
    theses,
    trade_review,
    trades,
    views,
)
from app.core.config import STATIC_DIR
from app.core import config
from app.api.dependencies import (
    get_backtest_repository,
    get_bootstrap_service,
    get_pipeline_service,
    get_strategy_job_service,
    get_strategy_notification_projector,
)
from app.repositories.backtest_repo import BacktestIntegrityError
from app.services.pipeline_scheduler import (
    start_pipeline_scheduler,
    stop_pipeline_scheduler,
)


class StrategyJobLifecycleService(Protocol):
    def reconcile_startup(self) -> object: ...

    def start_dispatcher(self) -> None: ...

    def shutdown(self) -> None: ...


def _prepare_strategy_coverage() -> None:
    repository = get_backtest_repository()
    if repository.active_snapshot_profile() is not None:
        try:
            repository.prepare_snapshot_coverage()
        except BacktestIntegrityError:
            if not get_bootstrap_service().reset_pending():
                raise
            logging.getLogger(__name__).warning(
                "Skipping stale Strategy Manager coverage; profile refresh is required",
                exc_info=True,
            )


def _backfill_result_verdicts() -> None:
    # gh-133: runs after preparation, off the event loop, so a slow or failing
    # backfill never delays or fails Strategy Manager preparation.
    get_backtest_repository().backfill_backtest_result_verdicts()


def _run_scheduled_pipeline() -> None:
    # Scheduled runs refresh institutional sources so observed scan records
    # carry current enrichment (#2, #7).
    get_pipeline_service().run_once(extract=True)


def create_app(
    *,
    strategy_job_service: StrategyJobLifecycleService | None = None,
    strategy_jobs_enabled: bool | None = None,
    prepare_strategy_coverage: Callable[[], object] | None = None,
) -> FastAPI:
    """Build and return the FastAPI application."""

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        enabled = (
            config.strategy_manager_worker_enabled()
            if strategy_jobs_enabled is None
            else strategy_jobs_enabled
        )
        service = None
        try:
            get_strategy_notification_projector().project_pending()
        except sqlite3.OperationalError:
            # The notification centre remains available if the optional
            # Strategy Manager store is not configured or temporarily offline.
            pass
        if enabled:
            service = strategy_job_service or get_strategy_job_service()
            service.reconcile_startup()
        try:
            get_strategy_notification_projector().project_pending()
        except sqlite3.OperationalError:
            # The notification centre remains available if the optional
            # Strategy Manager store is not configured or temporarily offline.
            pass
        if service is not None:
            service.start_dispatcher()
        start_pipeline_scheduler(
            config.pipeline_schedule_cron(),
            config.PIPELINE_SCHEDULE_TIMEZONE,
            _run_scheduled_pipeline,
        )

        async def prepare() -> None:
            try:
                await asyncio.to_thread(
                    prepare_strategy_coverage or _prepare_strategy_coverage
                )
            except Exception:
                logging.getLogger(__name__).exception(
                    "Strategy Manager startup preparation failed"
                )
                _app.state.strategy_preparation = "failed"
            else:
                _app.state.strategy_preparation = "ready"

        async def backfill() -> None:
            await preparation
            try:
                await asyncio.to_thread(_backfill_result_verdicts)
            except Exception:
                logging.getLogger(__name__).exception(
                    "Backtest result verdict backfill failed"
                )

        _app.state.strategy_preparation = "pending"
        preparation = asyncio.create_task(prepare())
        _app.state.strategy_preparation_task = preparation
        backfilling = asyncio.create_task(backfill())
        try:
            yield
        finally:
            # to_thread cancellation does not stop SQLite work. Join the owned
            # tasks before shutdown rather than leaving their threads detached.
            try:
                try:
                    await asyncio.shield(backfilling)
                except asyncio.CancelledError:
                    await backfilling
                    raise
            finally:
                stop_pipeline_scheduler()
                if service is not None:
                    service.shutdown()

    app = FastAPI(title="Stock Trader", lifespan=lifespan)
    app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)
    app.state.strategy_preparation = "ready"

    @app.middleware("http")
    async def wait_for_strategy_preparation(request, call_next):
        # Hold Strategy Manager requests until boot-time coverage is ready, so
        # a handler never blocks a threadpool worker on the coverage lock.
        if app.state.strategy_preparation == "pending" and (
            request.url.path.startswith("/strategy-manager")
            or request.url.path.startswith("/partials/strategies")
        ):
            await asyncio.shield(app.state.strategy_preparation_task)
        return await call_next(request)

    app.include_router(views.router)
    app.include_router(price_checks.router)
    app.include_router(portfolios.router)
    app.include_router(portfolio.router)
    app.include_router(trades.router)
    app.include_router(pipeline.router)
    app.include_router(notifications.router)
    app.include_router(settings.router)
    app.include_router(strategy_manager.router)
    app.include_router(copilot.router)
    app.include_router(theses.router)
    app.include_router(trade_review.router)
    app.include_router(desk.router)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    return app


app = create_app()
