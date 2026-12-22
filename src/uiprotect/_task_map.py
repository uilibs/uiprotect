"""Background tasks keyed by device id."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any, TypeVarTuple

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

_LOGGER = logging.getLogger(__name__)

_Ts = TypeVarTuple("_Ts")


class TaskMap(dict[str, "asyncio.Task[None]"]):
    """Map of device id to its background task, started only while allowed."""

    __slots__ = ("_allowed",)

    def __init__(self, allowed: Callable[[], bool]) -> None:
        super().__init__()
        self._allowed = allowed

    def start(
        self,
        device_id: str,
        func: Callable[[*_Ts], Coroutine[Any, Any, None]],
        *args: *_Ts,
    ) -> asyncio.Task[None] | None:
        """Start ``func(*args)`` for a device, replacing its task; ``None`` if not."""
        if not self._allowed():
            _LOGGER.debug("Background work not allowed, %s not started", device_id)
            return None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # ``process_devices_ws_message`` may be driven from outside the loop.
            _LOGGER.debug("No running event loop, %s not started", device_id)
            return None
        self.cancel(device_id)
        task = self[device_id] = loop.create_task(func(*args))
        return task

    def cancel(self, device_id: str) -> None:
        """Cancel and drop a device's task, if any."""
        if (task := self.pop(device_id, None)) is not None:
            task.cancel()

    def cancel_all(self) -> list[asyncio.Task[None]]:
        """Cancel and drop every task, returning them for the caller to await."""
        tasks = list(self.values())
        self.clear()
        for task in tasks:
            task.cancel()
        return tasks
