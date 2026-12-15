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

## What a check can reach

A check is a shell command line; the code it runs is project code. CIM bounds
three things and says plainly what it does not bound:

| Property | Enforced by | Limit |
|---|---|---|
| Environment | `check_env.build_check_environment`: platform allowlist, `ULTRON_*`, explicit passthrough; credential-like names are never copied | The check still runs as the same account and can read credential *files* |
| Working directory | `cwd` is the staging worktree and children inherit it; a missing, moved or in-project staging path is refused | `cwd` is not a boundary |
| Filesystem | **Nothing** | An absolute path, a deep relative path and a link inside the tree read and write outside staging |
| Canonical project | A fingerprint of HEAD, status, refs, worktree list, config and hooks before and after each check; a change fails the change | `.git/index` and loose objects are not covered; a write elsewhere is invisible. A check that runs `git branch`, `git worktree add` or `git config` against its own tree changes the shared repository and is refused; use `git init` for throwaway repositories |
| Staging identity | The staging path is checked again before the patch, each check and the commit, and a link or a moved directory is refused | Two separate checks of the same path are not atomic; a swap in between is not closed |

`GitRepository.create_staging` refuses a staging root inside the project, and
`run_checks` refuses a staging tree that is missing, that moved between
commands, or that resolves into the canonical project. Detection is not
prevention: a check that writes to the project still makes the write, and the
change fails with the reason and the paths to inspect. The fingerprint covers
the check's own run; a background process it leaves can write afterwards.
Staging is checked again immediately before the patch, each check and the
commit, so a link swapped in later is refused. Genuine confinement needs an OS
boundary (a separate account, a container or an AppContainer profile) and is
out of scope for this version.

`tests/cim/test_cim_check_filesystem.py` records both sides: it asserts that an
absolute, deep relative, junction and (where the account allows it) symlink
access **succeeds**, and that a canonical change is detected.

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
