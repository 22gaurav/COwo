import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import (
    artifacts,
    billing,
    branches,
    contracts,
    demo,
    health,
    integrations,
    merges,
    runs,
    workspaces,
    ws,
)
from app.core.config import get_settings
from app.core.errors import install_error_handlers
from app.core.scrub import configure_logging
from app.core.telemetry import init_sentry
from app.db.session import dispose_engine, session_scope
from app.seeds.dev import seed_dev_data
from app.services.agent_runner.runner import recover_interrupted_runs
from app.services.agent_runner.runner import runs as active_runs
from app.services.chat import registry
from app.services.llm_router.http import close_client
from app.services.merge.analysis import recover_interrupted_analyses
from app.workers.reaper import run_reaper

logger = logging.getLogger("app")


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    if settings.dev_auth_bypass:
        logger.warning("DEV_AUTH_BYPASS is on: anyone who can reach this server can act as a demo user")
        async with session_scope() as db:
            await seed_dev_data(db)
    await recover_interrupted_analyses()
    await recover_interrupted_runs()
    reaper = asyncio.create_task(run_reaper())
    yield
    reaper.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await reaper
    await active_runs.drain()
    await registry.drain()
    await close_client()
    await dispose_engine()


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)
    init_sentry(settings)
    app = FastAPI(title="COwo API", version="0.1.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "X-Dev-User", "X-Admin-Secret"],
    )
    install_error_handlers(app)
    api = APIRouter(prefix="/api/v1")
    for module in (
        health,
        workspaces,
        branches,
        runs,
        contracts,
        artifacts,
        merges,
        billing,
        integrations,
        demo,
        ws,
    ):
        api.include_router(module.router)
    app.include_router(api)
    app.include_router(health.router, include_in_schema=False)  # platform probes hit the bare paths
    return app


app = create_app()
