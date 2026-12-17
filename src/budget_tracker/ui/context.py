"""Shared application context passed to every view."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

import flet as ft

from ..repository import Repository
from ..services import BudgetService
from .theme import EXPENSE_COLOR, INCOME_COLOR

# Undo stays available a little longer than its snackbar, then expires, so a later Ctrl+Z
# cannot bring back something the owner has stopped thinking about.
UNDO_SECONDS = 8
ERROR_SECONDS = 10
UNDO_GRACE_SECONDS = 4


@dataclass
class AppContext:
    page: ft.Page
    repo: Repository
    service: BudgetService
    _listeners: list[Callable[[], None]] = field(default_factory=list)
    _undo: Callable[[], None] | None = None
    _undo_expires: float = 0.0

    def on_data_changed(self, callback: Callable[[], None]) -> None:
        self._listeners.append(callback)

    def reset_listeners(self) -> None:
        """Drop view callbacks before the shell rebuilds its views."""
        self._listeners.clear()

    def reset_listeners(self) -> None:
        """Drop view callbacks before the shell rebuilds its views."""
        self._listeners.clear()

    def data_changed(self) -> None:
        """Notify all views that underlying data changed so they can re-render."""
        for callback in self._listeners:
            callback()
        self.page.update()

    def notify(
        self,
        message: str,
        *,
        error: bool = False,
        action: str | None = None,
        on_action: Callable[[], None] | None = None,
    ) -> None:
        self.page.show_dialog(
            ft.SnackBar(
                content=ft.Text(message, color=ft.Colors.WHITE),
                bgcolor=EXPENSE_COLOR if error else INCOME_COLOR,
                behavior=ft.SnackBarBehavior.FLOATING,
                # An error needs reading, and may arrive after a long wait, so it stays longer
                # and can be closed by hand.
                duration=ft.Duration(seconds=UNDO_SECONDS if action else ERROR_SECONDS if error else 3),
                show_close_icon=error,
                width=460 if action else 420,
                action=ft.SnackBarAction(label=action, text_color=ft.Colors.WHITE) if action else None,
                on_action=(lambda _: on_action()) if action and on_action else None,
            )
        )

    def offer_undo(self, message: str, undo: Callable[[], None]) -> None:
        """Report a change that already happened and offer to reverse it (snackbar or Ctrl+Z)."""
        self._undo = undo
        self._undo_expires = time.monotonic() + UNDO_SECONDS + UNDO_GRACE_SECONDS
        self.notify(message, action="Undo", on_action=self.undo_last)

    def undo_last(self) -> bool:
        """Run the pending undo once. Returns False when there is nothing recent to undo."""
        undo, self._undo = self._undo, None
        if undo is None or time.monotonic() > self._undo_expires:
            return False
        undo()
        return True
