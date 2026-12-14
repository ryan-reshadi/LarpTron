"""Permission tiers for orchestrator roles.

A role prompt is text; this module is the control. Each role gets the smallest
set of permissions that does its job, a refusal is a typed error, and every
decision can be written to the audit log by the caller.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Iterable

from ultron.orchestrator.models import PolicyViolation


class Permission(str, Enum):
    READ_PROJECT = "read_project"
    WRITE_WORKSPACE = "write_workspace"
    RUN_CHECKS = "run_checks"
    NETWORK = "network"
    USER_DIRECTORIES = "user_directories"
    MODIFY_SHARED_STATE = "modify_shared_state"
    DELETE_FILES = "delete_files"
    EXTERNAL_SIDE_EFFECTS = "external_side_effects"


ROLE_PERMISSIONS: dict[str, frozenset[Permission]] = {
    "supervisor": frozenset({Permission.READ_PROJECT}),
    "implementer": frozenset(
        {
            Permission.READ_PROJECT,
            Permission.WRITE_WORKSPACE,
            Permission.RUN_CHECKS,
        }
    ),
    "reviewer": frozenset({Permission.READ_PROJECT, Permission.RUN_CHECKS}),
    "integration": frozenset(
        {
            Permission.READ_PROJECT,
            Permission.RUN_CHECKS,
            Permission.MODIFY_SHARED_STATE,
        }
    ),
    "user": frozenset(Permission),
}


class PermissionDenied(PolicyViolation):
    """A role asked for an operation outside its tier."""


@dataclass(frozen=True)
class Decision:
    role: str
    permission: Permission
    allowed: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "permission": self.permission.value,
            "allowed": self.allowed,
            "reason": self.reason,
        }


class PermissionPolicy:
    """Default-deny role tiers."""

    def __init__(self, grants: dict[str, Iterable[Permission]] | None = None) -> None:
        self._grants = {
            role: frozenset(perms) for role, perms in ROLE_PERMISSIONS.items()
        }
        for role, perms in (grants or {}).items():
            self._grants[role] = frozenset(Permission(item) for item in perms)

    def grants(self, role: str) -> frozenset[Permission]:
        return self._grants.get(role, frozenset())

    def decide(self, role: str, permission: Permission) -> Decision:
        key = str(getattr(permission, "value", permission))
        try:
            wanted = Permission(key)
        except ValueError:
            return Decision(
                role=role,
                permission=permission,
                allowed=False,
                reason="unknown permission",
            )
        allowed = wanted in self.grants(role)
        reason = (
            f"{role} may {wanted.value}"
            if allowed
            else f"{role} may not {wanted.value}"
        )
        return Decision(role=role, permission=wanted, allowed=allowed, reason=reason)

    def allows(self, role: str, permission: Permission) -> bool:
        return self.decide(role, permission).allowed

    def require(self, role: str, permission: Permission) -> None:
        decision = self.decide(role, permission)
        if not decision.allowed:
            raise PermissionDenied(decision.reason)

    def describe(self) -> dict[str, list[str]]:
        return {
            role: sorted(item.value for item in perms)
            for role, perms in sorted(self._grants.items())
        }


__all__ = [
    "Decision",
    "Permission",
    "PermissionDenied",
    "PermissionPolicy",
    "ROLE_PERMISSIONS",
]
