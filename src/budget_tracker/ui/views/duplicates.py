"""Find duplicates: review entries that were probably recorded twice and remove the extras."""

from __future__ import annotations

from datetime import date, timedelta

import flet as ft

from ...duplicates import DuplicateEntry, DuplicateGroup
from ...formatting import format_money
from ...matching import source_label
from ...models import TransactionType
from ...repository import RepositoryError
from ..components import card, empty_state
from ..context import AppContext
from ..theme import EXPENSE_COLOR, INCOME_COLOR, WARNING_COLOR, fs

ALL = "all"
PERIODS = [("90", "Last 90 days"), ("365", "Last 12 months"), (ALL, "All time")]


def entry_label(entry: DuplicateEntry) -> str:
    """What kind of entry this is and where it came from, e.g. "Groceries · Imported"."""
    tx = entry.first
    if tx.type == TransactionType.TRANSFER:
        kind = f"Transfer · {tx.account_name} → {tx.transfer_account_name}"
    elif entry.is_split:
        kind = f"Split · {len(entry.transactions)} categories"
    else:
        kind = f"{tx.category_name} (refund)" if tx.type == TransactionType.REFUND else (tx.category_name or tx.type.label)
    extras = [source_label(tx.source)]
    if any(part.receipt_path for part in entry.transactions):
        extras.append("Receipt attached")
    return "  •  ".join([kind, *extras])


class DuplicatesDialog:
    """Lists likely duplicates. Nothing is removed until the owner ticks entries and confirms."""

    def __init__(self, ctx: AppContext, *, account_id: int | None = None) -> None:
        self.ctx = ctx
        self.account_id = account_id
        self._selected: set[int] = set()  # entry keys ticked for removal
        self.groups: list[DuplicateGroup] = []
        self.period = ft.Dropdown(
            label="Look back",
            value="90",
            options=[ft.DropdownOption(key=key, text=text) for key, text in PERIODS],
            on_select=lambda _: self.refresh(),
            dense=True,
            width=200,
        )
        self.summary = ft.Text(size=fs(13), color=ft.Colors.ON_SURFACE_VARIANT, expand=True)
        # The Undo snackbar sits behind this dialog, so the dialog carries its own Undo.
        self._undo = None
        self.undo_button = ft.TextButton(
            content="Undo last removal", icon=ft.Icons.UNDO, visible=False, on_click=lambda _: self._undo_last()
        )
        self.list_column = ft.Column(spacing=12)
        account = ctx.repo.get_account(account_id) if account_id is not None else None
        self.dialog = ft.AlertDialog(
            modal=True,
            title=ft.Text(f"Find duplicates in {account.name}" if account else "Find duplicates"),
            content=ft.Container(
                width=760,
                content=ft.Column(
                    [
                        ft.Text(
                            "Entries that moved the same amount on the same account within a few days. "
                            "Tick the copies to remove and keep one. If they are separate purchases, "
                            "choose Not duplicates and the group will not be shown again.",
                            size=fs(13),
                            color=ft.Colors.ON_SURFACE_VARIANT,
                        ),
                        ft.Row(
                            [self.summary, self.undo_button, self.period],
                            vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                        self.list_column,
                    ],
                    spacing=12,
                    tight=True,
                ),
            ),
            scrollable=True,
            actions=[ft.TextButton(content="Close", on_click=lambda _: ctx.page.pop_dialog())],
            actions_alignment=ft.MainAxisAlignment.END,
        )
        self.refresh()

    def open(self) -> None:
        self.ctx.page.show_dialog(self.dialog)

    def _since(self) -> date | None:
        return None if self.period.value == ALL else date.today() - timedelta(days=int(self.period.value))

    def refresh(self) -> None:
        self.groups = self.ctx.service.find_duplicates(since=self._since(), account_id=self.account_id)
        present = {entry.key for group in self.groups for entry in group.entries}
        self._selected &= present
        likely = sum(1 for group in self.groups if group.likely)
        if self.groups:
            self.summary.value = (
                f"{len(self.groups)} group(s) to review: {likely} likely, {len(self.groups) - likely} possible"
            )
            self.list_column.controls = [self._group_card(group) for group in self.groups]
        else:
            self.summary.value = "Nothing to review"
            self.list_column.controls = [
                empty_state(
                    ft.Icons.VERIFIED_OUTLINED,
                    "No duplicates found",
                    "No two entries moved the same amount on the same account within a few days.",
                )
            ]

    def _group_card(self, group: DuplicateGroup) -> ft.Control:
        keys = [entry.key for entry in group.entries]
        chosen = [key for key in keys if key in self._selected]
        direction = "into" if group.signed_cents > 0 else "out of"
        badge_color = WARNING_COLOR if group.likely else ft.Colors.ON_SURFACE_VARIANT
        removable = bool(chosen) and len(chosen) < len(keys)
        remove = ft.FilledButton(
            content=f"Remove {len(chosen)} selected" if chosen else "Remove selected",
            icon=ft.Icons.DELETE_OUTLINE,
            disabled=not removable,
            tooltip="Keep at least one entry" if chosen and not removable else None,
            # Styled only when it can act, so a disabled button looks disabled.
            style=ft.ButtonStyle(bgcolor=EXPENSE_COLOR, color=ft.Colors.WHITE) if removable else None,
            on_click=lambda _: self._remove(group),
        )
        rows = [
            ft.Row(
                [
                    ft.Checkbox(
                        value=entry.key in self._selected,
                        tooltip="Remove this entry",
                        on_change=lambda e, key=entry.key: self._toggle(key, bool(e.control.value)),
                    ),
                    ft.Text(f"{entry.occurred_on:%b %d, %Y}", size=fs(13), width=96),
                    ft.Column(
                        [
                            ft.Text(
                                entry.description or "(no description)",
                                weight=ft.FontWeight.W_500,
                                max_lines=1,
                                overflow=ft.TextOverflow.ELLIPSIS,
                            ),
                            ft.Text(entry_label(entry), size=fs(12), color=ft.Colors.ON_SURFACE_VARIANT),
                        ],
                        spacing=0,
                        expand=True,
                    ),
                ],
                spacing=8,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            )
            for entry in group.entries
        ]
        return card(
            ft.Column(
                [
                    ft.Row(
                        [
                            ft.Text(
                                f"{format_money(abs(group.signed_cents))} {direction} {group.account_name}",
                                weight=ft.FontWeight.W_600,
                                color=INCOME_COLOR if group.signed_cents > 0 else None,
                                expand=True,
                            ),
                            ft.Text(
                                "Likely duplicate" if group.likely else "Possible duplicate",
                                size=fs(12),
                                weight=ft.FontWeight.W_600,
                                color=badge_color,
                            ),
                        ]
                    ),
                    *rows,
                    ft.Row(
                        [
                            ft.TextButton(
                                content="Not duplicates",
                                tooltip="These are separate purchases; do not show this group again",
                                on_click=lambda _: self._ignore(group),
                            ),
                            remove,
                        ],
                        alignment=ft.MainAxisAlignment.END,
                        spacing=8,
                    ),
                ],
                spacing=6,
            ),
            padding=14,
        )

    def _toggle(self, key: int, selected: bool) -> None:
        if selected:
            self._selected.add(key)
        else:
            self._selected.discard(key)
        self.list_column.controls = [self._group_card(group) for group in self.groups]

    def _ignore(self, group: DuplicateGroup) -> None:
        self.ctx.service.ignore_duplicates(group)
        self.refresh()

    def _remove(self, group: DuplicateGroup) -> None:
        doomed = [entry for entry in group.entries if entry.key in self._selected]
        if not doomed or len(doomed) == len(group.entries):
            return
        transactions = [tx for entry in doomed for tx in entry.transactions]
        self.ctx.repo.delete_transactions([tx.id for tx in transactions])

        restored = False

        def undo() -> None:
            # Reachable from this dialog's button, the snackbar and Ctrl+Z; restore only once.
            nonlocal restored
            if restored:
                return
            try:
                self.ctx.repo.restore_transactions(transactions)
            except RepositoryError as exc:
                self.ctx.notify(f"Could not restore: {exc}", error=True)
                return
            restored = True
            if self._undo is undo:
                self._undo = None
                self.undo_button.visible = False
            self.ctx.notify("Entries restored")
            self.refresh()
            self.ctx.data_changed()

        total = sum(entry.amount_cents for entry in doomed)
        self._undo = undo
        self.undo_button.visible = True
        self.ctx.offer_undo(f"Removed {len(doomed)} duplicate(s) ({format_money(total)})", undo)
        self.refresh()
        self.ctx.data_changed()

    def _undo_last(self) -> None:
        if self._undo is not None:
            self._undo()
