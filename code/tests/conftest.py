"""Suite-wide guards: the offline suite can never reach a real provider, and runs on a fresh checkout."""
from __future__ import annotations

from pathlib import Path

import httpx
import pytest


def pytest_configure(config):
    # pytest.ini uses --basetemp=out/pytest-tmp; out/ is gitignored and pytest does not create the parent
    if config.option.basetemp:
        Path(config.option.basetemp).parent.mkdir(parents=True, exist_ok=True)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Any real HTTP request fails the test. httpx.MockTransport (used by the adapter tests) is unaffected."""
    def refuse(self, request):
        raise RuntimeError(f"offline suite: real HTTP request to {request.url.host} refused")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
