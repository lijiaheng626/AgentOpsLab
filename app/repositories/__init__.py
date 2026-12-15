from __future__ import annotations

from app.core.config import Settings
from app.repositories.base import IncidentRepository
from app.repositories.postgres_repo import PostgresRepository
from app.repositories.sqlite_repo import SQLiteRepository


def create_repository(settings: Settings) -> IncidentRepository:
    if settings.db_backend == "postgres":
        return PostgresRepository(settings.database_url)
    return SQLiteRepository(settings.db_path)


__all__ = ["IncidentRepository", "PostgresRepository", "SQLiteRepository", "create_repository"]
