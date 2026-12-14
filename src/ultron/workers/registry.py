"""Provider registry.

Providers are identified by a stable string (``fake`` and ``local`` today).
Adding a provider never requires changing the manager.
"""

from __future__ import annotations

import logging
import os
from typing import Iterable

from ultron.workers.base import (
    DuplicateProvider,
    ProviderDisabled,
    TaskWorker,
    UnknownProvider,
    WorkerUnavailable,
)

logger = logging.getLogger(__name__)

_DISABLED_ENV = "ULTRON_WORKER_DISABLED"


class WorkerRegistry:
    """Holds one worker per provider id and enforces unique registration."""

    def __init__(self) -> None:
        self._workers: dict[str, TaskWorker] = {}

    def register(self, worker: TaskWorker, *, replace: bool = False) -> None:
        provider = (getattr(worker, "provider_id", "") or "").strip().lower()
        if not provider:
            raise ValueError("worker has no provider_id")
        if provider in self._workers and not replace:
            raise DuplicateProvider(f"worker provider {provider!r} is registered")
        if provider in self._workers:
            self._workers[provider].close()
        self._workers[provider] = worker

    def unregister(self, provider: str) -> bool:
        worker = self._workers.pop(provider, None)
        if worker is None:
            return False
        worker.close()
        return True

    def get(self, provider: str) -> TaskWorker:
        key = (provider or "").strip().lower()
        worker = self._workers.get(key)
        if worker is None:
            raise UnknownProvider(f"no worker provider named {provider!r}")
        return worker

    def require(self, provider: str) -> TaskWorker:
        """Return a usable provider or raise a typed error."""
        worker = self.get(provider)
        if not self.is_enabled(worker.provider_id):
            raise ProviderDisabled(
                f"worker provider {worker.provider_id!r} is disabled"
            )
        try:
            usable = worker.available()
        except Exception as exc:  # noqa: BLE001 - adapter failures are data
            raise WorkerUnavailable(
                f"worker provider {worker.provider_id!r} failed its health check: "
                f"{type(exc).__name__}"
            ) from exc
        if not usable:
            raise WorkerUnavailable(
                f"worker provider {worker.provider_id!r} is not available"
            )
        return worker

    def providers(self) -> list[str]:
        return sorted(self._workers)

    def available(self) -> dict[str, bool]:
        result: dict[str, bool] = {}
        for provider, worker in sorted(self._workers.items()):
            if not self.is_enabled(provider):
                result[provider] = False
                continue
            try:
                result[provider] = bool(worker.available())
            except Exception:  # noqa: BLE001
                logger.debug("worker %s health check failed", provider, exc_info=True)
                result[provider] = False
        return result

    @staticmethod
    def is_enabled(provider: str) -> bool:
        disabled = {
            part.strip().lower()
            for part in os.environ.get(_DISABLED_ENV, "").split(",")
            if part.strip()
        }
        return (provider or "").strip().lower() not in disabled

    def close_all(self) -> None:
        for provider, worker in list(self._workers.items()):
            try:
                worker.close()
            except Exception:  # noqa: BLE001 - shutdown keeps going
                logger.warning("worker %s close failed", provider, exc_info=True)
        self._workers.clear()

    def __contains__(self, provider: object) -> bool:
        return isinstance(provider, str) and provider.lower() in self._workers

    def __iter__(self) -> Iterable[str]:
        return iter(self.providers())

    def __len__(self) -> int:
        return len(self._workers)


__all__ = ["WorkerRegistry"]
