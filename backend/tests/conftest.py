from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def disable_remote_embeddings_in_tests(monkeypatch):
    monkeypatch.setenv("SEMANTIC_CACHE_ENABLED", "false")
