"""The FastAPI app and its lifespan: database, speech provider and dispatcher."""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI

from car_code import __version__
from car_code.agent.claude_proc import ClaudeSpec
from car_code.agent.session_worker import ProcLike
from car_code.api import public, router
from car_code.auth import load_token
from car_code.config import Settings
from car_code.core import Core
from car_code.db import create_schema, make_engine, make_sessionmaker
from car_code.dispatcher import Dispatcher
from car_code.speech import SpeechProvider, make_provider


def create_app(
    settings: Settings,
    *,
    speech: SpeechProvider | None = None,
    proc_factory: Callable[[ClaudeSpec], ProcLike] | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        settings.audio_dir.mkdir(parents=True, exist_ok=True)
        engine = make_engine(settings.db_path)
        await create_schema(engine)
        core = Core(settings, engine, make_sessionmaker(engine), speech or make_provider(settings))
        core.dispatcher = Dispatcher(core, proc_factory)
        app.state.core = core
        app.state.token = load_token(settings)
        await core.dispatcher.start()
        try:
            yield
        finally:
            await core.dispatcher.shutdown()
            await core.drain(5)
            await engine.dispose()

    app = FastAPI(title="car-code", version=__version__, lifespan=lifespan,
                  docs_url="/api/docs", openapi_url="/api/openapi.json", redoc_url=None)
    app.include_router(public)
    app.include_router(router)
    return app
