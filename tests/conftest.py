import pytest

import graph


@pytest.fixture(autouse=True)
def _no_previous_digest_lookup(monkeypatch):
    """Keep tests off GitHub; tests of the lookup replace this stub themselves."""
    monkeypatch.setattr(graph, "previous_digest_links", lambda: [])
