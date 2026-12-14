"""A small, local file workspace exposed through the service broker.

This is the first broker integration with no third-party account: the user can
enable it without a token, and an approval-gated write has a real, verifiable
effect on disk. It is not a general filesystem tool. Reads are limited to one
notes directory, and every write needs user approval and is read back.

Paths are names inside ``<workspace>/notes``. A name cannot contain a separator
or start with a dot, so it cannot escape the directory.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path
from typing import Any, Iterable, Mapping

from ultron.broker.base import (
    MAX_PARAMETER_STRING,
    Access,
    Approval,
    CallContext,
    IntegrationUnavailable,
    InvalidParameters,
    Operation,
    Parameter,
    VerificationFailed,
)
from ultron.core.paths import get_config_dir

# The broker rejects any parameter string above MAX_PARAMETER_STRING, so
# advertising a larger note would be a lie. A non-ASCII note can still be
# longer in bytes; the handler rejects that with a typed parameter error.
MAX_NOTE_BYTES = MAX_PARAMETER_STRING
ALLOWED_SUFFIXES = {".md", ".txt"}
# One plain file name in the notes directory: no separator, no leading dot,
# no parent segment, and a text suffix.
NOTE_NAME_PATTERN = r"(?!\.)[A-Za-z0-9][A-Za-z0-9._-]{0,63}\.(?:md|txt)"


class WorkspaceIntegration:
    service = "workspace"

    def __init__(self, root: str | Path | None = None) -> None:
        configured = root or os.environ.get("ULTRON_WORKSPACE_DIR") or (
            get_config_dir() / "workspace"
        )
        self.root = Path(configured)
        self.notes = self.root / "notes"

    # -- health ----------------------------------------------------------
    def status(self) -> Mapping[str, Any]:
        return {
            "configured": True,
            "note_count": self._count_notes(),
            "writes": "each write needs user approval and is verified by read-back",
            "root": str(self.root),
            "notes_directory": str(self.notes),
        }

    def _count_notes(self) -> int:
        try:
            return sum(
                1
                for item in self.notes.iterdir()
                if item.is_file() and item.suffix.lower() in ALLOWED_SUFFIXES
            )
        except OSError:
            return 0

    # -- operations ------------------------------------------------------
    def operations(self) -> Iterable[Operation]:
        return [
            Operation(
                service=self.service,
                name="list_notes",
                description="List note files in the local workspace.",
                access=Access.READ,
                scopes=("workspace.read",),
                parameters={
                    "limit": Parameter(int, "Maximum notes, 1-50"),
                },
                handler=self._list_notes,
                rate_limit_per_minute=60,
            ),
            Operation(
                service=self.service,
                name="read_note",
                description="Read one note in the local workspace.",
                access=Access.READ,
                scopes=("workspace.read",),
                parameters={
                    "name": Parameter(
                        str,
                        "Note file name",
                        required=True,
                        max_length=64,
                        pattern=NOTE_NAME_PATTERN,
                    )
                },
                handler=self._read_note,
                rate_limit_per_minute=60,
            ),
            Operation(
                service=self.service,
                name="write_note",
                description="Create or replace one note after user approval.",
                access=Access.WRITE,
                approval=Approval.REQUIRED,
                scopes=("workspace.write",),
                parameters={
                    "name": Parameter(
                        str,
                        "Note file name",
                        required=True,
                        max_length=64,
                        pattern=NOTE_NAME_PATTERN,
                    ),
                    "content": Parameter(
                        str,
                        f"UTF-8 note content (at most {MAX_NOTE_BYTES} characters)",
                        required=True,
                        max_length=MAX_NOTE_BYTES,
                        strip=False,
                    ),
                },
                handler=self._write_note,
                verify=self._verify_write,
                rate_limit_per_minute=10,
            ),
        ]

    def _list_notes(self, context: CallContext, params: Mapping[str, Any]) -> Any:
        try:
            limit = int(params.get("limit") or 20)
        except (TypeError, ValueError):
            limit = 20
        limit = max(1, min(limit, 50))
        try:
            items = [
                item
                for item in self.notes.iterdir()
                if item.is_file() and item.suffix.lower() in ALLOWED_SUFFIXES
            ]
        except FileNotFoundError:
            items = []
        except OSError as exc:
            raise IntegrationUnavailable(
                f"the workspace directory could not be read ({type(exc).__name__})"
            ) from exc
        items.sort(key=lambda item: item.name.lower())
        notes = [
            {"name": item.name, "bytes": item.stat().st_size}
            for item in items[:limit]
        ]
        return {"notes": notes, "count": len(notes)}

    def _read_note(self, context: CallContext, params: Mapping[str, Any]) -> Any:
        name = _note_name(params.get("name"))
        path = self.notes / name
        if path.is_symlink():
            raise InvalidParameters("a note cannot be a symbolic link")
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return {"name": name, "found": False, "content": None}
        except OSError as exc:
            raise IntegrationUnavailable(
                f"the note could not be read ({type(exc).__name__})"
            ) from exc
        if len(raw) > MAX_NOTE_BYTES:
            raise InvalidParameters(
                f"the note is larger than {MAX_NOTE_BYTES} bytes"
            )
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise InvalidParameters("the note is not UTF-8 text") from exc
        return {
            "name": name,
            "found": True,
            "bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "content": content,
        }

    def _write_note(self, context: CallContext, params: Mapping[str, Any]) -> Any:
        name = _note_name(params.get("name"))
        destination = self.notes / name
        if destination.is_symlink():
            raise InvalidParameters("a note cannot be a symbolic link")
        content = str(params.get("content") or "")
        raw = content.encode("utf-8")
        if len(raw) > MAX_NOTE_BYTES:
            raise InvalidParameters(
                f"the note is larger than {MAX_NOTE_BYTES} bytes"
            )
        digest = hashlib.sha256(raw).hexdigest()
        temp_name = ""
        try:
            self.notes.mkdir(parents=True, exist_ok=True)
            handle = tempfile.NamedTemporaryFile(
                mode="wb",
                dir=self.notes,
                prefix=".ultron-",
                suffix=".tmp",
                delete=False,
            )
            temp_name = handle.name
            try:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            finally:
                handle.close()
            os.replace(temp_name, destination)
            temp_name = ""
        except OSError as exc:
            raise IntegrationUnavailable(
                f"the note could not be written ({type(exc).__name__})"
            ) from exc
        finally:
            if temp_name:
                try:
                    Path(temp_name).unlink()
                except OSError:
                    pass
        return {
            "path": f"notes/{name}",
            "name": name,
            "bytes": len(raw),
            "sha256": digest,
        }

    def _verify_write(
        self, context: CallContext, params: Mapping[str, Any], data: Any
    ) -> None:
        name = _note_name(params.get("name"))
        try:
            raw = (self.notes / name).read_bytes()
        except OSError as exc:
            raise VerificationFailed(
                "the note was not readable after the write",
                data=data,
            ) from exc
        expected = str((data or {}).get("sha256") or "")
        actual = hashlib.sha256(raw).hexdigest()
        if actual != expected:
            raise VerificationFailed(
                "the note content changed after the write",
                data=data,
            )


def _note_name(value: Any) -> str:
    name = str(value or "").strip()
    if not name:
        raise InvalidParameters("a note name is required")
    if len(name) > 64:
        raise InvalidParameters("the note name is longer than 64 characters")
    if name.startswith("."):
        raise InvalidParameters("a note name cannot start with a dot")
    if "/" in name or "\\" in name or ".." in name:
        raise InvalidParameters("the note name cannot contain a path")
    if Path(name).name != name:
        raise InvalidParameters("the note name is not a plain file name")
    if Path(name).suffix.lower() not in ALLOWED_SUFFIXES:
        raise InvalidParameters(
            "the note name must end with .md or .txt"
        )
    return name


__all__ = ["WorkspaceIntegration", "MAX_NOTE_BYTES"]
