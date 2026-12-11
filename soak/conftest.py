"""Long backend runs (Run 8, W3), outside ``tests/`` so the normal suite never collects them.

    .venv/bin/python -m pytest -p no:cacheprovider -m slow -s soak

The ``slow`` marker is registered here because ``pytest.ini`` and ``tests/conftest.py`` are protected files. Without
``-m slow`` everything here is deselected. The helpers come from ``tests/``."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
for p in (REPO, REPO / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))


def pytest_configure(config):
    config.addinivalue_line("markers", "slow: long soak and fuzz runs; deselected unless -m names 'slow'")


def pytest_collection_modifyitems(config, items):
    if "slow" not in (config.option.markexpr or ""):
        config.hook.pytest_deselected(items=list(items))
        items[:] = []


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
