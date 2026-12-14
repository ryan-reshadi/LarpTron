# Change Integration Manager (CIM)

CIM integrates code changes that independent agents produce in isolated
workspaces. It is a **standalone** service: it imports nothing from `ultron`,
starts no model session, and needs only Git and Python 3.9+.

```
agent worktree  ──commit/branch──▶  change proposal ──▶  CIM  ──▶  project head
                                              │
                                              ├─ checks (your commands)
                                              ├─ optional review gate
                                              └─ conflict ──▶ the originating agent
```

## Why it exists

Several agents may change one project at the same time. Editing the shared
checkout directly would let them overwrite each other, and a merge failure late
in a mission loses all the work. CIM makes integration a separate, auditable
step:

* a change is a **patch plus metadata**, applied to a fresh staging copy of the
  latest head, never to the shared checkout;
* checks run on the staged tree;
* only a clean, checked tree is fast-forwarded into the project;
* a conflict becomes a **revision request to the agent that made the change**,
  with the conflict report attached;
* every state change is written to an append-only audit table.

## Quick start

```python
from change_integration_manager import (
    ChangeIntegrationManager,
    GitRepository,
    SqliteChangeStore,
)

repository = GitRepository(roots={"proj-1": "/path/to/project"})
store = SqliteChangeStore("/path/to/cim.db")
cim = ChangeIntegrationManager(
    repository,
    store,
    check_commands=['"python" -m pytest -q'],
    require_checks=True,
)

record = cim.submit(proposal)          # ChangeProposal, see API.md
record = cim.process_queue("proj-1")   # checks, review, integrate
print(record.status, record.integration_revision)
```

`ChangeProposal` needs a `change_id`, a `project_id`, a Git `base_revision`, the
`patch` (a unified diff produced by `git diff <base>`), the `changed_files`
list, a `mission_id` and an `origin_agent_id`. See [API.md](API.md).

## Guarantees

| Guarantee | How |
|---|---|
| The shared checkout is never patched directly | `git worktree add --detach` at the proposal's base revision |
| A stale proposal cannot silently overwrite newer work | `git apply --3way` on the latest head, then `git merge --ff-only` |
| A change is not called verified without checks | `require_checks=True`; with no command configured the change fails closed |
| Nothing is integrated twice | patch digest compared with every integrated change of the project |
| A conflict reaches its author | `RevisionDispatcherPort`, plus `ConflictReport` with paths and hunks |
| The service is recoverable | every state is persisted; `recover()` finds changes that were mid-flight |

## Roles that CIM does not play

CIM does not plan, implement or decide what a project should do. It does not
review code unless you supply a `ReviewPort`. It does not call a model. Those
belong to the caller — for OpenUltron, to the orchestrator
([docs/architecture/openultron.md](../architecture/openultron.md)).

## Tests

```bash
python -m pytest tests/cim -q
```

The suite builds real Git repositories in temporary directories. It covers
validation, duplicate detection, three-way application, conflict dispatch,
revision flow, checks, review verdicts, recovery and status reporting.
