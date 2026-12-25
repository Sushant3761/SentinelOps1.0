"""Small settings surface for the ingestion service."""

from pydantic import BaseModel, ConfigDict


class Settings(BaseModel):
    model_config = ConfigDict(frozen=True)

    service_name: str = "sentinelops-ingestion"
    environment: str = "local"
