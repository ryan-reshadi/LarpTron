"""Notion and GitHub integrations for the service broker.

Both adapters are thin, explicit and credential-safe. The token is read once
from the environment and never appears in an error, a result, a log line or a
status record. Tests inject an ``httpx`` client with a mock transport, so the
real HTTP path is exercised without a network call.
"""

from __future__ import annotations

import os
import re
from typing import Any, Iterable, Mapping

import httpx

from ultron.broker.base import (
    Access,
    Approval,
    CallContext,
    ExternalServiceError,
    IntegrationUnavailable,
    InvalidParameters,
    Operation,
    OperationTimeout,
    Parameter,
    VerificationFailed,
)

NOTION_BASE_URL = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"
GITHUB_BASE_URL = "https://api.github.com"

_REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]{1,64}/[A-Za-z0-9_.-]{1,64}$")


def _text(value: Any) -> str:
    return str(value or "").strip()


class NotionIntegration:
    """Read and write tasks in one user-shared Notion database."""

    service = "notion"

    def __init__(
        self,
        *,
        token: str | None = None,
        database_id: str | None = None,
        title_property: str | None = None,
        status_property: str | None = None,
        status_type: str | None = None,
        client: httpx.Client | None = None,
        base_url: str = NOTION_BASE_URL,
    ) -> None:
        self._token = (
            token if token is not None else os.environ.get("NOTION_TOKEN", "")
        ).strip()
        self._database_id = (
            database_id
            if database_id is not None
            else os.environ.get("NOTION_TASKS_DATABASE_ID", "")
        ).strip()
        self.title_property = (
            title_property
            if title_property is not None
            else os.environ.get("NOTION_TITLE_PROPERTY", "Name")
        ).strip() or "Name"
        self.status_property = (
            status_property
            if status_property is not None
            else os.environ.get("NOTION_STATUS_PROPERTY", "Status")
        ).strip()
        chosen = (
            status_type
            if status_type is not None
            else os.environ.get("NOTION_STATUS_TYPE", "select")
        ).strip().lower()
        self.status_type = chosen if chosen in {"select", "status"} else "select"
        self._base_url = base_url.rstrip("/")
        self._client = client

    # -- health ----------------------------------------------------------
    @property
    def configured(self) -> bool:
        return bool(self._token and self._database_id)

    def status(self) -> Mapping[str, Any]:
        return {
            "configured": self.configured,
            "has_token": bool(self._token),
            "has_database": bool(self._database_id),
            "title_property": self.title_property,
            "status_property": self.status_property or None,
            "status_type": self.status_type,
            "api_version": NOTION_VERSION,
            "destination": "one explicit database; never guessed",
            "requires": [
                "NOTION_TOKEN",
                "NOTION_TASKS_DATABASE_ID",
                "the database shared with the integration",
            ],
        }

    # -- operations ------------------------------------------------------
    def operations(self) -> Iterable[Operation]:
        return [
            Operation(
                service=self.service,
                name="get_task",
                description="Read one Notion page by id.",
                access=Access.READ,
                scopes=("notion.read",),
                parameters={
                    "page_id": Parameter(
                        str, "Notion page id", required=True, max_length=64
                    )
                },
                handler=self._get_task,
                rate_limit_per_minute=60,
            ),
            Operation(
                service=self.service,
                name="list_tasks",
                description="List pages in the configured task database.",
                access=Access.READ,
                scopes=("notion.read",),
                parameters={
                    "limit": Parameter(int, "Maximum pages, 1-50"),
                    "status": Parameter(
                        str, "Exact status value to match", max_length=64
                    ),
                },
                handler=self._list_tasks,
                rate_limit_per_minute=30,
            ),
            Operation(
                service=self.service,
                name="create_task",
                description="Create one task page in the configured database.",
                access=Access.WRITE,
                approval=Approval.REQUIRED,
                scopes=("notion.write",),
                parameters={
                    "title": Parameter(
                        str, "Task title", required=True, max_length=500
                    ),
                    "status": Parameter(
                        str, "Initial status value", max_length=64
                    ),
                },
                handler=self._create_task,
                verify=self._verify_create,
                rate_limit_per_minute=10,
            ),
            Operation(
                service=self.service,
                name="update_task",
                description="Change the title or status of one task page.",
                access=Access.WRITE,
                approval=Approval.REQUIRED,
                scopes=("notion.write",),
                parameters={
                    "page_id": Parameter(
                        str, "Notion page id", required=True, max_length=64
                    ),
                    "title": Parameter(str, "New title", max_length=500),
                    "status": Parameter(str, "New status value", max_length=64),
                },
                handler=self._update_task,
                verify=self._verify_update,
                rate_limit_per_minute=10,
            ),
        ]

    # -- handlers --------------------------------------------------------
    def _get_task(self, context: CallContext, params: Mapping[str, Any]) -> Any:
        page = self._request("GET", f"/pages/{params['page_id']}")
        return _page_summary(page, self.title_property, self.status_property)

    def _list_tasks(self, context: CallContext, params: Mapping[str, Any]) -> Any:
        body: dict[str, Any] = {"page_size": int(params.get("limit") or 20)}
        status = _text(params.get("status"))
        if status and self.status_property:
            body["filter"] = {
                "property": self.status_property,
                self.status_type: {"equals": status},
            }
        payload = self._request(
            "POST", f"/databases/{self._database_id}/query", json=body
        )
        results = payload.get("results") if isinstance(payload, Mapping) else None
        tasks = [
            _page_summary(page, self.title_property, self.status_property)
            for page in (results or [])
            if isinstance(page, Mapping)
        ]
        return {"tasks": tasks, "count": len(tasks)}

    def _create_task(
        self, context: CallContext, params: Mapping[str, Any]
    ) -> Any:
        properties: dict[str, Any] = {
            self.title_property: {
                "title": [
                    {
                        "type": "text",
                        "text": {"content": _text(params["title"])[:2000]},
                    }
                ]
            }
        }
        status = _text(params.get("status"))
        if status and self.status_property:
            properties[self.status_property] = {
                self.status_type: {"name": status}
            }
        page = self._request(
            "POST",
            "/pages",
            json={
                "parent": {"database_id": self._database_id},
                "properties": properties,
            },
        )
        summary = _page_summary(page, self.title_property, self.status_property)
        return {
            "page": summary,
            "requested": {"title": _text(params["title"]), "status": status or None},
        }

    def _update_task(
        self, context: CallContext, params: Mapping[str, Any]
    ) -> Any:
        properties: dict[str, Any] = {}
        title = _text(params.get("title"))
        if title:
            properties[self.title_property] = {
                "title": [
                    {
                        "type": "text",
                        "text": {"content": title[:2000]},
                    }
                ]
            }
        status = _text(params.get("status"))
        if status and self.status_property:
            properties[self.status_property] = {self.status_type: {"name": status}}
        if not properties:
            raise InvalidParameters("update_task needs a title or a status")
        page = self._request(
            "PATCH", f"/pages/{params['page_id']}", json={"properties": properties}
        )
        summary = _page_summary(page, self.title_property, self.status_property)
        return {
            "page": summary,
            "requested": {"title": title or None, "status": status or None},
        }

    # -- verification ----------------------------------------------------
    def _verify_create(
        self, context: CallContext, params: Mapping[str, Any], data: Any
    ) -> None:
        self._verify_page(params, data, creating=True)

    def _verify_update(
        self, context: CallContext, params: Mapping[str, Any], data: Any
    ) -> None:
        self._verify_page(params, data, creating=False)

    def _verify_page(
        self, params: Mapping[str, Any], data: Any, *, creating: bool
    ) -> None:
        page = (data or {}).get("page") if isinstance(data, Mapping) else None
        page_id = _text((page or {}).get("id"))
        if not page_id:
            raise VerificationFailed(
                "Notion did not return a page id; the write is unverified", data=data
            )
        fresh = self._request("GET", f"/pages/{page_id}")
        summary = _page_summary(fresh, self.title_property, self.status_property)
        problems: list[str] = []
        if summary.get("archived"):
            problems.append("the page is archived")
        wanted = _text(params.get("title"))
        if creating and wanted and summary.get("title") != wanted:
            problems.append("the title does not match")
        if not creating and wanted and summary.get("title") != wanted:
            problems.append("the title was not updated")
        status = _text(params.get("status"))
        if status and summary.get("status") != status:
            # An unreadable status property is a failed check, not a pass.
            problems.append("the status does not match")
        if problems:
            raise VerificationFailed(
                "the Notion write could not be verified: " + "; ".join(problems),
                data={"page": summary, "requested": {"title": wanted or None,
                                                      "status": status or None}},
            )

    # -- transport -------------------------------------------------------
    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        if not self._token:
            raise IntegrationUnavailable(
                "Notion is not configured: NOTION_TOKEN is missing"
            )
        if not self._database_id and path.startswith("/databases/"):
            raise IntegrationUnavailable(
                "Notion is not configured: NOTION_TASKS_DATABASE_ID is missing"
            )
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Notion-Version": NOTION_VERSION,
            "Content-Type": "application/json",
        }
        client = self._client or httpx.Client(timeout=10.0)
        owned = self._client is None
        try:
            response = client.request(
                method, f"{self._base_url}{path}", headers=headers, **kwargs
            )
        except httpx.TimeoutException as exc:
            raise OperationTimeout("Notion did not answer in time") from exc
        except httpx.HTTPError as exc:
            raise IntegrationUnavailable(
                f"Notion could not be reached ({type(exc).__name__})"
            ) from exc
        finally:
            if owned:
                client.close()
        if response.status_code >= 400:
            raise ExternalServiceError(
                _notion_error_message(response.status_code),
                status=response.status_code,
                detail=_safe_detail(response),
            )
        try:
            return response.json()
        except ValueError as exc:
            raise ExternalServiceError("Notion returned malformed JSON") from exc

    def close(self) -> None:
        if self._client is not None:
            self._client.close()


def _notion_error_message(status: int) -> str:
    if status == 401:
        return "Notion rejected the token (401); the token may be revoked"
    if status == 403:
        return (
            "Notion refused access (403); share the task database with the "
            "integration"
        )
    if status == 404:
        return "Notion could not find the page or database (404)"
    if status == 429:
        return "Notion rate limit reached (429); try later"
    return f"Notion returned HTTP {status}"


def _safe_detail(response: httpx.Response) -> str:
    """Only a Notion error code, never a token or a full header."""
    try:
        payload = response.json()
    except ValueError:
        return ""
    if isinstance(payload, Mapping):
        code = payload.get("code")
        return str(code)[:100] if code else ""
    return ""


def _page_summary(
    page: Mapping[str, Any], title_property: str, status_property: str
) -> dict[str, Any]:
    properties = page.get("properties") or {}
    title = ""
    if isinstance(properties, Mapping):
        chosen = properties.get(title_property)
        title = _title_text(chosen)
        if not title:
            for value in properties.values():
                title = _title_text(value)
                if title:
                    break
    status = ""
    if isinstance(properties, Mapping) and status_property:
        status = _status_text(properties.get(status_property))
    return {
        "id": page.get("id"),
        "url": page.get("url"),
        "archived": bool(page.get("archived")),
        "created_time": page.get("created_time"),
        "last_edited_time": page.get("last_edited_time"),
        "title": title,
        "status": status,
    }


def _title_text(prop: Any) -> str:
    if not isinstance(prop, Mapping):
        return ""
    kind = prop.get("type")
    items = prop.get(kind) if kind else None
    if not isinstance(items, list):
        items = prop.get("title") if isinstance(prop.get("title"), list) else []
    parts = []
    for item in items:
        if isinstance(item, Mapping):
            plain = item.get("plain_text")
            if isinstance(plain, str):
                parts.append(plain)
            elif isinstance(item.get("text"), Mapping):
                content = item["text"].get("content")
                if isinstance(content, str):
                    parts.append(content)
    return "".join(parts).strip()


def _status_text(prop: Any) -> str:
    if not isinstance(prop, Mapping):
        return ""
    for kind in ("status", "select"):
        value = prop.get(kind)
        if isinstance(value, Mapping) and isinstance(value.get("name"), str):
            return value["name"]
    return ""


class GitHubIntegration:
    """Read-only GitHub repository, issue and pull-request context."""

    service = "github"

    def __init__(
        self,
        *,
        token: str | None = None,
        client: httpx.Client | None = None,
        base_url: str = GITHUB_BASE_URL,
    ) -> None:
        self._token = (
            token if token is not None else os.environ.get("GITHUB_TOKEN", "")
        ).strip()
        self._base_url = base_url.rstrip("/")
        self._client = client

    def status(self) -> Mapping[str, Any]:
        return {
            "configured": True,  # public reads need no token
            "has_token": bool(self._token),
            "mode": "read-only",
            "note": (
                "without GITHUB_TOKEN GitHub allows 60 requests per hour; with "
                "a token the limit is higher"
            ),
        }

    def operations(self) -> Iterable[Operation]:
        repository = Parameter(
            str,
            "Repository as owner/name",
            required=True,
            max_length=140,
        )
        state = Parameter(
            str, "Issue or pull state", choices=("open", "closed", "all")
        )
        return [
            Operation(
                service=self.service,
                name="get_repository",
                description="Read repository metadata.",
                access=Access.READ,
                scopes=("github.read",),
                parameters={"repository": repository},
                handler=self._get_repository,
                rate_limit_per_minute=30,
            ),
            Operation(
                service=self.service,
                name="list_issues",
                description="List issues (pull requests excluded) with state.",
                access=Access.READ,
                scopes=("github.read",),
                parameters={
                    "repository": repository,
                    "state": state,
                    "limit": Parameter(int, "Maximum issues, 1-50"),
                },
                handler=self._list_issues,
                rate_limit_per_minute=20,
            ),
            Operation(
                service=self.service,
                name="list_pull_requests",
                description="List pull requests with state.",
                access=Access.READ,
                scopes=("github.read",),
                parameters={
                    "repository": repository,
                    "state": state,
                    "limit": Parameter(int, "Maximum pull requests, 1-50"),
                },
                handler=self._list_pull_requests,
                rate_limit_per_minute=20,
            ),
        ]

    def _get_repository(
        self, context: CallContext, params: Mapping[str, Any]
    ) -> Any:
        repo = self._repo(params)
        payload = self._request("GET", f"/repos/{repo}")
        return _repo_summary(payload)

    def _list_issues(self, context: CallContext, params: Mapping[str, Any]) -> Any:
        repo = self._repo(params)
        limit = _limit(params)
        state = _text(params.get("state")) or "open"
        payload = self._request(
            "GET",
            f"/repos/{repo}/issues",
            params={"state": state, "per_page": limit},
        )
        items = [
            _issue_summary(item)
            for item in payload
            if isinstance(item, Mapping) and "pull_request" not in item
        ][:limit]
        return {
            "repository": repo,
            "state": state,
            "issues": items,
            "count": len(items),
        }

    def _list_pull_requests(
        self, context: CallContext, params: Mapping[str, Any]
    ) -> Any:
        repo = self._repo(params)
        limit = _limit(params)
        state = _text(params.get("state")) or "open"
        payload = self._request(
            "GET",
            f"/repos/{repo}/pulls",
            params={"state": state, "per_page": limit},
        )
        items = [_pr_summary(item) for item in payload if isinstance(item, Mapping)]
        return {
            "repository": repo,
            "state": state,
            "pull_requests": items[:limit],
            "count": len(items[:limit]),
        }

    def _repo(self, params: Mapping[str, Any]) -> str:
        repo = _text(params.get("repository"))
        if not _REPOSITORY.match(repo):
            raise InvalidParameters("repository must look like owner/name")
        return repo

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "OpenUltron-broker",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        client = self._client or httpx.Client(timeout=10.0)
        owned = self._client is None
        try:
            response = client.request(
                method, f"{self._base_url}{path}", headers=headers, **kwargs
            )
        except httpx.TimeoutException as exc:
            raise OperationTimeout("GitHub did not answer in time") from exc
        except httpx.HTTPError as exc:
            raise IntegrationUnavailable(
                f"GitHub could not be reached ({type(exc).__name__})"
            ) from exc
        finally:
            if owned:
                client.close()
        if response.status_code == 404:
            raise ExternalServiceError(
                "GitHub found no such repository (404)", status=404
            )
        if response.status_code == 403:
            raise ExternalServiceError(
                "GitHub refused the request (403); the rate limit may be spent",
                status=403,
            )
        if response.status_code >= 400:
            raise ExternalServiceError(
                f"GitHub returned HTTP {response.status_code}",
                status=response.status_code,
            )
        try:
            return response.json()
        except ValueError as exc:
            raise ExternalServiceError("GitHub returned malformed JSON") from exc

    def close(self) -> None:
        if self._client is not None:
            self._client.close()


def _limit(params: Mapping[str, Any]) -> int:
    try:
        value = int(params.get("limit") or 20)
    except (TypeError, ValueError):
        value = 20
    return max(1, min(value, 50))


def _repo_summary(payload: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "full_name": payload.get("full_name"),
        "description": payload.get("description"),
        "private": payload.get("private"),
        "default_branch": payload.get("default_branch"),
        "open_issues_count": payload.get("open_issues_count"),
        "html_url": payload.get("html_url"),
    }


def _issue_summary(item: Mapping[str, Any]) -> dict[str, Any]:
    labels = [
        label.get("name")
        for label in item.get("labels") or []
        if isinstance(label, Mapping) and label.get("name")
    ]
    return {
        "number": item.get("number"),
        "title": item.get("title"),
        "state": item.get("state"),
        "labels": labels,
        "html_url": item.get("html_url"),
        "updated_at": item.get("updated_at"),
    }


def _pr_summary(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "number": item.get("number"),
        "title": item.get("title"),
        "state": item.get("state"),
        "draft": item.get("draft"),
        "html_url": item.get("html_url"),
        "updated_at": item.get("updated_at"),
    }


__all__ = ["GitHubIntegration", "NotionIntegration"]
