"""Test-wide guard: never read the developer's live .env.

Once `.env` exists (it does on the deployed box, with FLIGHT_PROVIDER=skiplagged),
`Settings()` picks it up and the suite starts calling the real provider: tests
got slow, live searches went out, and "provider == mock" assertions failed.
Tests must be hermetic and offline.
"""
import pytest

from app.config import Settings


@pytest.fixture(autouse=True)
def _no_env_file(monkeypatch):
    monkeypatch.setattr(
        Settings, "model_config",
        {**Settings.model_config, "env_file": None})
    yield


@pytest.fixture(autouse=True)
def _three_city_config(monkeypatch):
    """The app's default config for tests is the frozen three-city copy, so
    the shipped config.yaml can gain cities without breaking expectations."""
    monkeypatch.setenv("CONFIG_PATH", "tests/fixtures/config_3city.yaml")
    yield
