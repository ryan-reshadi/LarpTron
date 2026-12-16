"""User-visible queue across the store, dashboard API and conversation commands."""

import time

from ultron.orchestrator.store import OrchestratorStore


def test_queue_follows_mission_and_retry(store):
    run = store.create_mission(goal="Ship report")
    step = store.create_task(title="Write report", mission_id=run.run_id)
    store.transition_mission(run.run_id, "ready")
    job = store.enqueue(lane="planning", kind="run_mission", mission_id=run.run_id)

    def only(group):
        groups = store.work_queue()["groups"]
        assert sum(entry["total"] for entry in groups.values()) == 1
        (row,) = groups[group]["rows"]
        assert row["id"] == run.work_item_id
        return row

    assert only("queued")["stage"] == "Implementation"
    assert store.claim_next("planning", "worker").id == job.id
    store.transition_mission(run.run_id, "running")
    assert only("in_progress")["stage"] == "Implementation"
    store.set_task_state(step.task_id, "in_progress")
    store.transition_mission(
        run.run_id, "blocked_provider_unavailable", reason="Offline"
    )
    retry = time.time() + 90
    store.finish_queue_item(job.id, status="queued", available_at=retry)
    row = only("waiting")
    assert (row["reason"], row["available_at"]) == ("Offline", retry)
    store.transition_mission(run.run_id, "running")
    store.finish_queue_item(job.id, status="done")
    store.transition_mission(run.run_id, "implementation_complete")
    assert only("in_progress")["stage"] == "Implementation complete"
    store.transition_mission(run.run_id, "review_pending")
    review = store.enqueue(lane="review", kind="review_mission", mission_id=run.run_id)
    assert only("queued")["stage"] == "Review"
    assert store.claim_next("review", "worker").id == review.id
    assert only("in_progress")["stage"] == "Review"
    store.transition_mission(run.run_id, "cancelled")
    assert only("open")["stage"] == "Last run cancelled"

    new = store.create_mission(goal="Retry report", work_item_id=run.work_item_id)
    store.transition_mission(
        new.run_id, "awaiting_user_approval", reason="Approve plan"
    )
    assert only("waiting")["run_id"] == new.run_id
    assert only("waiting")["reason"] == "Approve plan"
    store.transition_mission(new.run_id, "ready")
    store.transition_mission(new.run_id, "paused")
    assert only("waiting")["stage"] == "Paused"
    store.transition_mission(new.run_id, "ready")
    store.transition_mission(new.run_id, "failed", reason="Check failed")
    assert only("waiting")["reason"] == "Check failed"
    store.set_work_item_state(run.work_item_id, "cancelled")
    assert not any(group["total"] for group in store.work_queue()["groups"].values())


def test_pagination_history_and_persisted_tasks(tmp_path):
    path = tmp_path / "queue.db"
    store = OrchestratorStore(path)
    try:
        first = store.create_task(title="Long running")
        store.set_task_state(first.task_id, "in_progress")
        with store.transaction():
            for i in range(155):
                item = store.create_work_item(title=f"Finished {i}")
                store.set_work_item_state(item.work_item_id, "done")
        store.create_work_item(title="First", priority=10)
        store.create_work_item(title="Second", priority=10)
        store.create_work_item(title="Last")
        store.enqueue(lane="interactive", kind="interpret_message")
        before = store.work_queue(limit=1, pages={"open": 1})
        assert before["groups"]["open"]["total"] == 3
        assert before["groups"]["open"]["rows"][0]["title"] == "Second"
        assert before["groups"]["in_progress"]["rows"][0]["id"] == first.task_id
    finally:
        store.close()
    reopened = OrchestratorStore(path)
    try:
        assert reopened.work_queue(1, {"open": 1}) == before
        last = reopened.work_queue(1, {"open": 100})["groups"]["open"]
        assert last["page"] == 2 and last["rows"][0]["title"] == "Last"
        reopened.set_task_state(first.task_id, "done")
        assert reopened.work_queue()["groups"]["in_progress"]["total"] == 0
    finally:
        reopened.close()
