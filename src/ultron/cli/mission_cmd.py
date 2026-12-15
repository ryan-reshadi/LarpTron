"""``ultron mission`` -- drive the OpenUltron orchestrator from a terminal."""

from __future__ import annotations

import json
from typing import Any

import click
from rich.console import Console
from rich.table import Table

from ultron.orchestrator import get_orchestrator
from ultron.orchestrator.models import OrchestratorError

console = Console()


def _orchestrator():
    return get_orchestrator()


def _print_json(payload: Any) -> None:
    click.echo(json.dumps(payload, indent=2, default=str))


def _mission(orchestrator: Any, mission_id: str):
    try:
        return orchestrator.missions.get(mission_id)
    except OrchestratorError as exc:
        raise click.ClickException(str(exc)) from exc


@click.group("mission")
def mission() -> None:
    """Run missions: plan, implement, integrate, review, accept."""


@mission.command("status")
@click.option("--json", "as_json", is_flag=True, help="Print the raw JSON.")
def status(as_json: bool) -> None:
    """Show lanes, models, spend policy and mission counts."""
    data = _orchestrator().status()
    if as_json:
        _print_json(data)
        return
    console.print(
        f"[bold]OpenUltron[/bold] runtime=[cyan]{data['runtime']}[/cyan] "
        f"scheduler={'running' if data['started'] else 'stopped'} "
        f"schema={data['schema_version']}"
    )
    spend = data["zero_spend"]
    console.print(
        f"Policy: {spend.get('policy', 'zero_cost_only')}; "
        f"paid inference: {spend.get('paid_inference', 'disabled')}; "
        f"local reasoning: {spend.get('local_inference', 'disabled_for_reasoning')}"
    )
    lanes = Table(title="Lanes")
    lanes.add_column("lane")
    lanes.add_column("queued", justify="right")
    lanes.add_column("running", justify="right")
    for lane, counts in data["lanes"].items():
        lanes.add_row(lane, str(counts["queued"]), str(counts["running"]))
    console.print(lanes)
    if data["models"]:
        models = Table(title="Models")
        models.add_column("provider")
        models.add_column("model")
        models.add_column("cost")
        for entry in data["models"]:
            models.add_row(entry["provider"], entry["model"], entry["cost_class"])
        console.print(models)
    else:
        models_path = data["config"].get("models_path", "orchestrator-models.json")
        console.print(
            "[yellow]No models are registered.[/yellow] Add a free hosted model to "
            f"{models_path}."
        )
    if data["missions_by_state"]:
        console.print(
            "Missions: "
            + ", ".join(
                f"{state}={count}"
                for state, count in sorted(data["missions_by_state"].items())
            )
        )


@mission.command("list")
@click.option("--state", default="", help="Filter by mission state.")
@click.option("--limit", default=25, show_default=True)
@click.option("--json", "as_json", is_flag=True)
def list_missions(state: str, limit: int, as_json: bool) -> None:
    """List missions, newest first."""
    missions = _orchestrator().missions.list(state=state or None, limit=limit)
    if as_json:
        _print_json([item.to_dict() for item in missions])
        return
    table = Table(title="Missions")
    table.add_column("id")
    table.add_column("state")
    table.add_column("goal")
    table.add_column("updated")
    for item in missions:
        table.add_row(item.mission_id, item.state, item.goal[:60], str(item.updated_at))
    console.print(table)


@mission.command("show")
@click.argument("mission_id")
@click.option("--json", "as_json", is_flag=True)
def show(mission_id: str, as_json: bool) -> None:
    """Show one mission with its tasks, changes, sessions and audit."""
    data = _orchestrator().mission_detail(mission_id)
    if as_json:
        _print_json(data)
        return
    item = data["mission"]
    console.print(f"[bold]{item['mission_id']}[/bold] {item['state']}")
    console.print(f"goal: {item['goal']}")
    if item.get("blocked_reason"):
        console.print(f"[red]blocked:[/red] {item['blocked_reason']}")
    if item.get("result"):
        revision = item["result"].get("integration_revision", "")
        if revision:
            console.print(f"integrated at {revision[:12]}")
    for title, key in (
        ("Tasks", "tasks"),
        ("Changes", "changes"),
        ("Sessions", "sessions"),
    ):
        rows = data[key]
        if not rows:
            continue
        table = Table(title=title)
        for column in rows[0]:
            table.add_column(column)
        for row in rows:
            table.add_row(*[str(value)[:80] for value in row.values()])
        console.print(table)
    for event in data["audit"][-10:]:
        console.print(f"  {event['event_type']}: {event['message'][:100]}")


@mission.command("create")
@click.argument("goal")
@click.option("--project", "project_path", default="", help="Git project path.")
@click.option("--plan", "plan", multiple=True, help="Plan step (repeatable).")
@click.option("--criteria", "criteria", multiple=True, help="Acceptance criterion.")
@click.option("--risk", default="low", type=click.Choice(["low", "medium", "high"]))
@click.option("--conversation", "conversation_id", default="")
@click.option("--no-run", is_flag=True, help="Create it paused instead of running.")
@click.option("--json", "as_json", is_flag=True)
def create(
    goal: str,
    project_path: str,
    plan: tuple[str, ...],
    criteria: tuple[str, ...],
    risk: str,
    conversation_id: str,
    no_run: bool,
    as_json: bool,
) -> None:
    """Create a mission directly, without a supervisor round trip."""
    orchestrator = _orchestrator()
    result = orchestrator.create_mission(
        goal,
        project_path=project_path,
        plan=list(plan),
        acceptance_criteria=list(criteria),
        risk=risk,
        conversation_id=conversation_id,
        run=not no_run,
    )
    if as_json:
        _print_json(result)
        return
    console.print(f"{result['mission_id']} {result['state']}")


@mission.command("approve")
@click.argument("mission_id")
def approve(mission_id: str) -> None:
    """Approve a mission that is waiting for the user."""
    result = _orchestrator().approve(mission_id)
    console.print(f"{result['mission_id']} {result['state']}")


@mission.command("reject")
@click.argument("mission_id")
@click.option("--reason", default="")
def reject(mission_id: str, reason: str) -> None:
    """Reject a mission that is waiting for the user."""
    result = _orchestrator().reject(mission_id, reason)
    console.print(f"{result['mission_id']} {result['state']}")


@mission.command("pause")
@click.argument("mission_id")
def pause(mission_id: str) -> None:
    """Pause a mission; the scheduler stops picking it up."""
    result = _orchestrator().pause(mission_id)
    console.print(f"{result['mission_id']} {result['state']}")


@mission.command("resume")
@click.argument("mission_id")
def resume(mission_id: str) -> None:
    """Resume a paused mission from where it stopped."""
    result = _orchestrator().resume(mission_id)
    console.print(f"{result['mission_id']} {result['state']}")


@mission.command("cancel")
@click.argument("mission_id")
@click.option("--reason", default="")
def cancel(mission_id: str, reason: str) -> None:
    """Cancel a mission. Queued work for it is dropped."""
    result = _orchestrator().cancel(mission_id, reason)
    console.print(f"{result['mission_id']} {result['state']}")


@mission.command("providers")
@click.option("--json", "as_json", is_flag=True)
def providers(as_json: bool) -> None:
    """List models with their cost decision."""
    data = _orchestrator().providers()
    if as_json:
        _print_json(data)
        return
    for entry in data["models"]:
        console.print(
            f"{entry['provider']}/{entry['model']} cost={entry['cost_class']} "
            f"allowed={entry['cost']['allowed']}"
        )
    console.print(f"policy: {data['zero_spend']['default_state']}")


@mission.command("audit")
@click.option("--mission", "mission_id", default="")
@click.option("--limit", default=50, show_default=True)
def audit(mission_id: str, limit: int) -> None:
    """Show the append-only audit log."""
    for event in _orchestrator().audit(mission_id=mission_id, limit=limit):
        console.print(f"{event['event_type']}: {event['message'][:160]}")


@mission.command("conversations")
@click.option("--limit", default=20, show_default=True)
def conversations(limit: int) -> None:
    """List conversations."""
    for item in _orchestrator().store.list_conversations(limit=limit):
        console.print(f"{item.conversation_id} {item.status} {item.title[:60]}")


@mission.command("new-conversation")
@click.option("--title", default="")
@click.option("--project", "project_path", default="")
def new_conversation(title: str, project_path: str) -> None:
    """Start a conversation."""
    result = _orchestrator().start_conversation(title, project_path)
    console.print(result["conversation_id"])


@mission.command("say")
@click.argument("conversation_id")
@click.argument("text", nargs=-1)
@click.option("--wait", is_flag=True, help="Wait for the reply.")
def say(conversation_id: str, text: tuple[str, ...], wait: bool) -> None:
    """Send a message to a conversation."""
    message = " ".join(text).strip()
    if not message:
        raise click.ClickException("say needs a message")
    try:
        result = _orchestrator().say(conversation_id, message, wait=wait)
    except OrchestratorError as exc:
        raise click.ClickException(str(exc)) from exc
    console.print(result.get("reply") or result.get("state", ""))


__all__ = ["mission"]
