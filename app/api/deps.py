"""Shared API dependencies: settings, app config, per-request DB connection."""
from __future__ import annotations

import sqlite3
from typing import Iterator

from fastapi import Depends, Request

from .. import db
from ..config import AppConfig, Settings, default_config_path, load_config


def get_settings() -> Settings:
    return Settings()


def get_config(request: Request) -> AppConfig:
    config = getattr(request.app.state, "config", None)
    if config is None:  # tests may skip the lifespan
        config = load_config(default_config_path())
        request.app.state.config = config
    return config


def get_db(
    settings: Settings = Depends(get_settings),
) -> Iterator[sqlite3.Connection]:
    conn = db.get_connection(settings.database_path)
    try:
        yield conn
    finally:
        conn.close()
