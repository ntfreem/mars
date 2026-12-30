"""Keep the tests independent of a local .env: litellm loads ./.env into the environment when imported,
so a developer's MARS_CONFIG would otherwise decide which setup the server tests get."""
import pytest


@pytest.fixture(autouse=True)
def no_local_config_file(monkeypatch):
    monkeypatch.delenv("MARS_CONFIG", raising=False)
