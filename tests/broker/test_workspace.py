"""The local workspace integration: bounded names, verified approved writes."""

from __future__ import annotations

import pytest

from ultron.broker import (
    ApprovalInvalid,
    BrokerPolicy,
    BrokerStore,
    InvalidParameters,
    ServiceBroker,
    VerificationFailed,
    WorkspaceIntegration,
    payload_hash,
)
from ultron.tools.approval_store import STATUS_APPROVED, STATUS_EXECUTED, ApprovalStore


@pytest.fixture
def workspace(tmp_path):
    return WorkspaceIntegration(root=tmp_path / "workspace")


@pytest.fixture
def approvals(tmp_path):
    store = ApprovalStore(db_path=str(tmp_path / "approvals.db"))
    yield store
    store.close()


@pytest.fixture
def broker(tmp_path, workspace, approvals):
    instance = ServiceBroker(
        policy=BrokerPolicy(services={"workspace"}, allow_writes=True),
        store=BrokerStore(tmp_path / "broker.db"),
        approvals=approvals,
    )
    instance.register(workspace)
    yield instance
    instance.close()


def _approved_write(approvals, parameters, task_id="task-1"):
    digest = payload_hash("workspace", "write_note", parameters)
    action = approvals.queue_unique_action(
        action_type="broker_operation",
        description="Approve the note",
        payload={
            "service": "workspace",
            "operation": "write_note",
            "payload_hash": digest,
            "task_id": task_id,
        },
        permission_key=f"broker:workspace.write:{digest[:16]}:{task_id}",
        tier="high",
    )
    approvals.update_status(action.id, STATUS_APPROVED)
    return action


def test_list_and_read_are_bounded(broker, workspace, tmp_path):
    empty = broker.invoke(
        service="workspace", operation="list_notes", parameters={}
    )
    assert empty.data == {"notes": [], "count": 0}
    (tmp_path / "workspace" / "notes").mkdir(parents=True)
    (tmp_path / "workspace" / "notes" / "one.md").write_text("hello", encoding="utf-8")
    listed = broker.invoke(
        service="workspace", operation="list_notes", parameters={}
    )
    assert listed.data["notes"][0]["name"] == "one.md"
    read = broker.invoke(
        service="workspace", operation="read_note", parameters={"name": "one.md"}
    )
    assert read.data["content"] == "hello"
    assert read.data["sha256"]
    missing = broker.invoke(
        service="workspace", operation="read_note", parameters={"name": "two.md"}
    )
    assert missing.data["found"] is False


@pytest.mark.parametrize(
    "name",
    ["../escape.md", "sub/dir.md", ".hidden.md", "no-suffix", "a" * 65 + ".md"],
)
def test_unsafe_names_are_refused(broker, name):
    with pytest.raises(InvalidParameters):
        broker.invoke(
            service="workspace", operation="write_note", parameters={
                "name": name,
                "content": "x",
            },
            idempotency_key=f"name-{name[:10]}",
        )


def test_approved_write_is_verified(broker, approvals, workspace, tmp_path):
    parameters = {"name": "note.md", "content": "# Note\n"}
    action = _approved_write(approvals, parameters)
    result = broker.invoke(
        service="workspace",
        operation="write_note",
        parameters=parameters,
        idempotency_key="workspace-1",
        approval_id=action.id,
        task_id="task-1",
    )
    assert result.verified is True
    assert result.data["path"] == "notes/note.md"
    assert (tmp_path / "workspace" / "notes" / "note.md").read_text(
        encoding="utf-8"
    ) == "# Note\n"


def test_a_second_use_of_the_approval_cannot_write(broker, approvals):
    parameters = {"name": "once.md", "content": "once"}
    action = _approved_write(approvals, parameters)
    broker.invoke(
        service="workspace",
        operation="write_note",
        parameters=parameters,
        idempotency_key="once-1",
        approval_id=action.id,
        task_id="task-1",
    )
    with pytest.raises(ApprovalInvalid):
        broker.invoke(
            service="workspace",
            operation="write_note",
            parameters={"name": "twice.md", "content": "twice"},
            idempotency_key="once-2",
            approval_id=action.id,
            task_id="task-1",
        )


def test_write_is_refused_without_the_write_switch(tmp_path, workspace):
    broker = ServiceBroker(
        policy=BrokerPolicy(services={"workspace"}, allow_writes=False),
        store=BrokerStore(tmp_path / "no-writes.db"),
    )
    broker.register(workspace)
    from ultron.broker import OperationDenied

    with pytest.raises(OperationDenied):
        broker.invoke(
            service="workspace",
            operation="write_note",
            parameters={"name": "x.md", "content": "x"},
            idempotency_key="no-write-1",
        )
    broker.close()


def test_content_limit_matches_the_advertised_limit(broker):
    with pytest.raises(InvalidParameters):
        broker.invoke(
            service="workspace",
            operation="write_note",
            parameters={"name": "big.md", "content": "a" * 4001},
            idempotency_key="big-1",
        )


def test_failed_readback_is_unverified_and_consumes_the_approval(
    approvals, tmp_path
):
    class TamperingWorkspace(WorkspaceIntegration):
        def _write_note(self, context, params):
            data = super()._write_note(context, params)
            (self.notes / params["name"]).write_text(
                "changed after the write", encoding="utf-8"
            )
            return data

    workspace = TamperingWorkspace(root=tmp_path / "tamper")
    broker = ServiceBroker(
        policy=BrokerPolicy(services={"workspace"}, allow_writes=True),
        store=BrokerStore(tmp_path / "tamper.db"),
        approvals=approvals,
    )
    broker.register(workspace)
    parameters = {"name": "tampered.md", "content": "original"}
    action = _approved_write(approvals, parameters)
    with pytest.raises(VerificationFailed):
        broker.invoke(
            service="workspace",
            operation="write_note",
            parameters=parameters,
            idempotency_key="tamper-1",
            approval_id=action.id,
            task_id="task-1",
        )
    audit = broker.store.list_audit(limit=5)
    assert audit[0]["status"] == "unverified"
    assert approvals.get_action(action.id).status == STATUS_EXECUTED
    broker.close()


def test_verification_detects_a_changed_file(broker, approvals, workspace):
    parameters = {"name": "changed.md", "content": "original"}
    action = _approved_write(approvals, parameters)
    broker.invoke(
        service="workspace",
        operation="write_note",
        parameters=parameters,
        idempotency_key="changed-1",
        approval_id=action.id,
        task_id="task-1",
    )
    # The unit-level verification helper is exercised directly here; the
    # broker already verified the write above.
    with pytest.raises(VerificationFailed):
        workspace._verify_write(
            None, parameters, {"sha256": "0" * 64}
        )
