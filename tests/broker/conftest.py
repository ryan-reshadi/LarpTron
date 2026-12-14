"""Fixtures for broker tests: temporary databases, one fake service."""

from __future__ import annotations

import pytest

from ultron.broker import (
    Access,
    Approval,
    BrokerPolicy,
    BrokerStore,
    Operation,
    Parameter,
    ServiceBroker,
    VerificationFailed,
)
from ultron.tools.approval_store import ApprovalStore


class RecordingIntegration:
    """A fake service with one read and one approved write operation."""

    service = "demo"

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.fail_writes = False
        self.verify_writes = True
        self.delay = 0.0

    def operations(self):
        return [
            Operation(
                service=self.service,
                name="lookup",
                description="Read one item.",
                access=Access.READ,
                scopes=("demo.read",),
                parameters={
                    "name": Parameter(str, "Item name", required=True, max_length=100)
                },
                handler=self.lookup,
            ),
            Operation(
                service=self.service,
                name="create",
                description="Create one item.",
                access=Access.WRITE,
                approval=Approval.REQUIRED,
                scopes=("demo.write",),
                parameters={
                    "name": Parameter(str, "Item name", required=True, max_length=100)
                },
                handler=self.create,
                verify=self.verify,
            ),
            Operation(
                service=self.service,
                name="plain_write",
                description="Write without an approval requirement.",
                access=Access.WRITE,
                scopes=("demo.write",),
                parameters={"name": Parameter(str, required=True, max_length=100)},
                handler=self.create,
            ),
            Operation(
                service=self.service,
                name="admin_read",
                description="A read that needs a scope the policy never grants.",
                access=Access.READ,
                scopes=("demo.admin",),
                parameters={},
                handler=lambda context, params: {"ok": True},
            ),
        ]

    def status(self):
        return {"configured": True, "has_token": False}

    def lookup(self, context, params):
        self.calls.append(("lookup", dict(params)))
        return {"name": params["name"], "value": 42}

    def create(self, context, params):
        self.calls.append(("create", dict(params)))
        if self.delay:
            import time

            time.sleep(self.delay)
        if self.fail_writes:
            raise RuntimeError("simulated adapter crash")
        return {"id": "item-1", "name": params["name"]}

    def verify(self, context, params, data):
        if not self.verify_writes:
            raise VerificationFailed(
                "the item was not found after the write", data=data
            )


@pytest.fixture
def integration():
    return RecordingIntegration()


@pytest.fixture
def approvals(tmp_path):
    store = ApprovalStore(db_path=str(tmp_path / "approvals.db"))
    yield store
    store.close()


@pytest.fixture
def broker(tmp_path, integration, approvals):
    instance = ServiceBroker(
        policy=BrokerPolicy(services={"demo"}, allow_writes=True),
        store=BrokerStore(tmp_path / "broker.db"),
        approvals=approvals,
    )
    instance.register(integration)
    yield instance
    instance.close()


@pytest.fixture
def strict_broker(tmp_path, integration):
    """Default deny: no service enabled, no writes allowed."""
    instance = ServiceBroker(
        policy=BrokerPolicy(services=set(), allow_writes=False),
        store=BrokerStore(tmp_path / "strict.db"),
        approvals=None,
    )
    instance.register(integration)
    yield instance
    instance.close()
