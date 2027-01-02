"""Keep the tests independent of a local .env: litellm loads ./.env into the environment when imported,
so a developer's MARS_CONFIG would otherwise decide which setup the server tests get."""
import os

import pytest


@pytest.fixture(autouse=True)
def no_local_config_file(monkeypatch):
    monkeypatch.delenv("MARS_CONFIG", raising=False)


@pytest.fixture(autouse=True)
def a_server_gridscan_key(monkeypatch):
    """Tests get Gridscan with a server key unless they say otherwise: without one it is used only with a
    workspace's own key (spec 002 amendment). The live tests read the real key at import and are unaffected."""
    if not os.environ.get("GRIDSCAN_API_KEY"):
        monkeypatch.setenv("GRIDSCAN_API_KEY", "test-gs-key")
