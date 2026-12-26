"""Pytest wiring for temple's offline suite — the fixtures themselves live in
temple_fixtures.py (a uniquely named module, so several plugin suites can run
under one pytest session without conftest name collisions)."""
import pytest

from temple_fixtures import make_temple


@pytest.fixture
def temple(tmp_path):
    return make_temple(tmp_path)
