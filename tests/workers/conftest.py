"""Fixtures for the worker-management tests."""

from __future__ import annotations

import time

import pytest

from ultron.tools.approval_store import ApprovalStore
from ultron.workers import FakeWorker, WorkerManager, WorkerRegistry, WorkerStore


@pytest.fixture
def store(tmp_path):
    database = WorkerStore(tmp_path / "workers.db")
    yield database
    database.close()


@pytest.fixture
def manager(store):
    registry = WorkerRegistry()
    registry.register(FakeWorker())
    instance = WorkerManager(
        store,
        registry,
        auto_recover=False,
        policy_check=lambda _name: True,
    )
    yield instance
    instance.close(close_store=False)


@pytest.fixture
def approvals(tmp_path):
    database = ApprovalStore(db_path=str(tmp_path / "approvals.db"))
    yield database
    database._conn.close()


@pytest.fixture
def wait_for():
    """Poll a predicate with a bounded timeout (test-side only)."""

    def _wait(predicate, timeout: float = 5.0, interval: float = 0.02):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = predicate()
            if last:
                return last
            time.sleep(interval)
        raise AssertionError(f"condition not met within {timeout}s: {last!r}")

    return _wait
