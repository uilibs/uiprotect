"""Callback list shared by every subscription of the client."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Generic, ParamSpec

_LOGGER = logging.getLogger(__name__)

P = ParamSpec("P")


class Subscribers(list[Callable[P, None]], Generic[P]):
    """Callbacks notified in order; one raising or unsubscribing spares the rest."""

    __slots__ = ("name",)

    def __init__(self, name: str) -> None:
        super().__init__()
        self.name = name

    def subscribe(
        self,
        callback: Callable[P, None],
        on_discard: Callable[[], None] | None = None,
    ) -> Callable[[], None]:
        """
        Add ``callback`` and return a function that removes it.

        Only the first call of the returned function has an effect, so it never
        removes another registration of an equal callback. ``on_discard`` runs
        after that call removed ``callback``.
        """
        self.append(callback)
        subscribed = True

        def unsubscribe() -> None:
            nonlocal subscribed
            if not subscribed:
                return
            subscribed = False
            if self.discard(callback) and on_discard is not None:
                on_discard()

        return unsubscribe

    def discard(self, callback: Callable[P, None]) -> bool:
        """Remove ``callback``; return whether it was subscribed."""
        try:
            self.remove(callback)
        except ValueError:
            return False
        return True

    def notify(self, *args: P.args, **kwargs: P.kwargs) -> None:
        """Call every callback subscribed now, logging the exceptions they raise."""
        for callback in self.copy():
            try:
                callback(*args, **kwargs)
            except Exception:
                _LOGGER.exception("Exception while running %s handler", self.name)
