"""ASGI application entry point."""

from contextlib import asynccontextmanager

from fastapi import FastAPI

from sentinelops.config.settings import ApiSecuritySettings
from sentinelops.database.session import make_engine_from_settings, make_session_factory
from sentinelops.database.settings import DatabaseSettings
from sentinelops.ingestion.api import create_app


def build_app():
    security_settings = ApiSecuritySettings.from_env()
    db_settings = DatabaseSettings.from_env()
    engine = make_engine_from_settings(db_settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            engine.dispose()

    return create_app(
        make_session_factory(engine),
        lifespan=lifespan,
        security_settings=security_settings,
    )


app = build_app()
