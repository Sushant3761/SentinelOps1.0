"""ASGI application entry point for local development."""

from sentinelops.ingestion.api import create_app
from sentinelops.database.session import make_engine, make_session_factory
from sentinelops.database.settings import DatabaseSettings

def build_app():
    settings = DatabaseSettings.from_env()
    engine = make_engine(settings.sqlalchemy_url)
    return create_app(make_session_factory(engine))


app = build_app()
