"""Reusable presentational components."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime

import flet as ft

from ..formatting import format_money, month_label, parse_date, shift_month
from ..models import Account, AccountBalance, Transaction, TransactionType
from .theme import EXPENSE_COLOR, GAP, INCOME_COLOR, RADIUS, SEED_COLOR, icon_for, readable, fs


def card(
    content: ft.Control,
    *,
    padding: int = 20,
    expand: bool | int = False,
    col: dict | int | None = None,
    height: float | None = None,
) -> ft.Container:
    container = ft.Container(
        content=content,
        padding=padding,
        expand=expand,
        height=height,
        bgcolor=ft.Colors.SURFACE_CONTAINER_LOW,
        border_radius=RADIUS,
        border=ft.Border.all(1, ft.Colors.OUTLINE_VARIANT),
    )
    if col is not None:
        container.col = col
    return container


def page_header(title: str, subtitle: str, actions: list[ft.Control] | None = None) -> ft.Control:
    title_block = ft.Column(
        [
            ft.Text(title, size=fs(28), weight=ft.FontWeight.BOLD),
            ft.Text(subtitle, size=fs(14), color=ft.Colors.ON_SURFACE_VARIANT),
        ],
        spacing=2,
    )
    actions_row = ft.Row(
        actions or [],
        spacing=8,
        wrap=True,
        alignment=ft.MainAxisAlignment.END,
        vertical_alignment=ft.CrossAxisAlignment.CENTER,
    )
    if len(actions or []) > 3:
        # Pages with many toolbar buttons stack them below the title, so the title keeps its width
        # at larger text sizes instead of collapsing into a narrow column.
        return ft.Column([title_block, actions_row], spacing=8)
    return ft.ResponsiveRow(
        [
            ft.Column(title_block.controls, spacing=2, col={"xs": 12, "md": 7, "lg": 8}),
            ft.Container(actions_row, col={"xs": 12, "md": 5, "lg": 4}),
        ],
        spacing=GAP,
        run_spacing=8,
        vertical_alignment=ft.CrossAxisAlignment.CENTER,
    )


def section_title(text: str, trailing: ft.Control | None = None) -> ft.Row:
    controls: list[ft.Control] = [ft.Text(text, size=fs(16), weight=ft.FontWeight.W_600, expand=True)]
    if trailing:
        controls.append(trailing)
    return ft.Row(controls, vertical_alignment=ft.CrossAxisAlignment.CENTER)


def category_avatar(icon: str | None, color: str | None, size: int = 40) -> ft.Container:
    color = readable(color) or SEED_COLOR
    return ft.Container(
        content=ft.Icon(icon_for(icon), color=color, size=size * 0.5),
        width=size,
        height=size,
        border_radius=size / 2,
        bgcolor=ft.Colors.with_opacity(0.15, color),
        alignment=ft.Alignment.CENTER,
    )


STAT_CARD_HEIGHT = 150


def stat_card(title: str, value: str, icon: ft.IconData, color: str, caption: str = "") -> ft.Container:
    """A KPI card. Every one shares a height so a wrapped caption cannot make its card taller."""
    return card(
        ft.Row(
            [
                ft.Column(
                    [
                        ft.Text(
                            title,
                            size=fs(13),
                            color=ft.Colors.ON_SURFACE_VARIANT,
                            weight=ft.FontWeight.W_500,
                            max_lines=1,
                            overflow=ft.TextOverflow.ELLIPSIS,
                        ),
                        ft.Text(
                            value,
                            size=fs(24),
                            weight=ft.FontWeight.BOLD,
                            max_lines=1,
                            no_wrap=True,
                            overflow=ft.TextOverflow.ELLIPSIS,
                            tooltip=value,
                        ),
                        ft.Text(
                            caption,
                            size=fs(13),
                            color=ft.Colors.ON_SURFACE_VARIANT,
                            visible=bool(caption),
                            max_lines=2,
                            overflow=ft.TextOverflow.ELLIPSIS,
                            tooltip=caption,
                        ),
                    ],
                    spacing=4,
                    expand=True,
                ),
                ft.Container(
                    content=ft.Icon(icon, color=color, size=fs(26)),
                    width=48,
                    height=48,
                    border_radius=14,
                    bgcolor=ft.Colors.with_opacity(0.12, color),
                    alignment=ft.Alignment.CENTER,
                ),
            ],
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
            expand=True,
        ),
        col={"xs": 12, "sm": 6, "xl": 3},
        height=fs(STAT_CARD_HEIGHT),
    )


def summary_tile(title: str, value: str, caption: str, color: str | None = None) -> ft.Container:
    """A compact summary tile: label, value and caption, with no oversized icon block.

    Four fit one row at the ``md`` breakpoint and above, and two columns below it, so a 900px
    window never leaves a lone fourth tile. ``value`` is intentionally unclamped so a long amount
    is never ellipsized.
    """
    return card(
        ft.Column(
            [
                ft.Text(
                    title,
                    size=fs(12),
                    color=ft.Colors.ON_SURFACE_VARIANT,
                    weight=ft.FontWeight.W_500,
                    max_lines=2,
                ),
                ft.Text(value, size=fs(20), weight=ft.FontWeight.BOLD, color=color),
                ft.Text(
                    caption,
                    size=fs(11),
                    color=ft.Colors.ON_SURFACE_VARIANT,
                    max_lines=2,
                    visible=bool(caption),
                ),
            ],
            spacing=2,
        ),
        padding=12,
        col={"xs": 6, "sm": 6, "md": 3, "lg": 3},
    )


def empty_state(icon: ft.IconData, title: str, message: str, action: ft.Control | None = None) -> ft.Container:
    controls: list[ft.Control] = [
        ft.Icon(icon, size=fs(48), color=ft.Colors.OUTLINE),
        ft.Text(title, size=fs(16), weight=ft.FontWeight.W_600),
        ft.Text(message, size=fs(13), color=ft.Colors.ON_SURFACE_VARIANT, text_align=ft.TextAlign.CENTER),
    ]
    if action:
        controls.append(action)
    return ft.Container(
        content=ft.Column(controls, horizontal_alignment=ft.CrossAxisAlignment.CENTER, spacing=8),
        padding=32,
        alignment=ft.Alignment.CENTER,
    )


def amount_text(tx: Transaction, size: int = 15) -> ft.Text:
    if tx.type == TransactionType.ADJUSTMENT:
        color = (
            INCOME_COLOR
            if tx.amount_cents > 0
            else EXPENSE_COLOR
            if tx.amount_cents < 0
            else ft.Colors.ON_SURFACE_VARIANT
        )
        return ft.Text(
            format_money(tx.amount_cents, signed=True),
            size=size,
            weight=ft.FontWeight.W_600,
            color=color,
        )
    sign = tx.flow_sign
    color = INCOME_COLOR if sign > 0 else EXPENSE_COLOR if sign < 0 else ft.Colors.ON_SURFACE_VARIANT
    return ft.Text(
        format_money(tx.amount_cents * sign, signed=True) if sign else format_money(tx.amount_cents),
        size=size,
        weight=ft.FontWeight.W_600,
        color=color,
    )


def account_avatar(account: Account, size: int = 40) -> ft.Container:
    return category_avatar(account.kind.icon, account.color, size)


def balance_text(balance: AccountBalance, size: int = 15) -> ft.Text:
    """Show credit cards as an amount owed; other accounts as a signed balance."""
    if balance.account.kind.is_liability:
        owed = balance.owed_cents
        value = format_money(owed) if owed else format_money(balance.balance_cents)
        color = EXPENSE_COLOR if owed else INCOME_COLOR
    else:
        value = format_money(balance.balance_cents)
        color = EXPENSE_COLOR if balance.balance_cents < 0 else None
    return ft.Text(value, size=size, weight=ft.FontWeight.W_600, color=color)


def _transaction_subtitle(tx: Transaction) -> str:
    when = f"{tx.occurred_on:%b %d, %Y}"
    if tx.type == TransactionType.ADJUSTMENT:
        subtitle = f"Adjustment  •  {tx.account_name}  •  {when}"
    elif tx.type == TransactionType.TRANSFER:
        subtitle = f"Transfer  •  {tx.account_name} → {tx.transfer_account_name}  •  {when}"
    else:
        label = f"{tx.category_name} (refund)" if tx.type == TransactionType.REFUND else tx.category_name
        if tx.split_group is not None and tx.category_icon != "CALL_SPLIT":
            label = f"{label} (part of a split)"
        subtitle = f"{label}  •  {tx.account_name}  •  {when}"
    if tx.confirmation_number:
        subtitle = f"{subtitle}  •  Confirmation {tx.confirmation_number}"
    return subtitle


def collapse_splits(transactions: list[Transaction]) -> list[list[Transaction]]:
    """Group the listed rows of each split purchase together, keeping the list order.

    Only rows present in ``transactions`` are grouped, so a category filter that matches one
    part of a split shows just that part.
    """
    groups: list[list[Transaction]] = []
    by_split: dict[int, list[Transaction]] = {}
    for tx in transactions:
        if tx.split_group is None:
            groups.append([tx])
        elif tx.split_group in by_split:
            by_split[tx.split_group].append(tx)
        else:
            by_split[tx.split_group] = [tx]
            groups.append(by_split[tx.split_group])
    return groups


def split_summary(parts: list[Transaction]) -> Transaction:
    """One display row standing for every listed part of a split purchase."""
    first = min(parts, key=lambda part: part.id or 0)
    receipt = next((part.receipt_path for part in parts if part.receipt_path), None)
    return replace(
        first,
        amount_cents=sum(part.amount_cents for part in parts),
        category_name=f"Split · {len(parts)} categories",
        category_icon="CALL_SPLIT",
        category_color=None,
        receipt_path=receipt,
    )


# Every action icon uses the same slot, and a row without a receipt keeps an empty slot, so the
# amount column lines up down the list instead of shifting by one icon.
_ACTION_SLOT_WIDTH = 40


def transaction_row(
    tx: Transaction,
    on_edit: Callable[[Transaction], None] | None = None,
    on_delete: Callable[[Transaction], None] | None = None,
    on_open_receipt: Callable[[Transaction], None] | None = None,
) -> ft.Container:
    actions: list[ft.Control] = []
    if on_open_receipt:
        if tx.receipt_path:
            actions.append(
                ft.IconButton(
                    ft.Icons.RECEIPT_LONG,
                    tooltip="Open receipt",
                    icon_size=20,
                    width=_ACTION_SLOT_WIDTH,
                    on_click=lambda _: on_open_receipt(tx),
                )
            )
        else:
            actions.append(ft.Container(width=_ACTION_SLOT_WIDTH, height=_ACTION_SLOT_WIDTH))
    if on_edit:
        actions.append(
            ft.IconButton(
                ft.Icons.EDIT_OUTLINED, tooltip="Edit", icon_size=20,
                width=_ACTION_SLOT_WIDTH, on_click=lambda _: on_edit(tx),
            )
        )
    if on_delete:
        actions.append(
            ft.IconButton(
                ft.Icons.DELETE_OUTLINE, tooltip="Delete", icon_size=20,
                width=_ACTION_SLOT_WIDTH, icon_color=EXPENSE_COLOR,
                on_click=lambda _: on_delete(tx),
            )
        )
    if tx.type == TransactionType.ADJUSTMENT:
        avatar = category_avatar("ACCOUNT_BALANCE", SEED_COLOR)
        title = tx.description or "Adjustment"
    elif tx.type == TransactionType.TRANSFER:
        avatar = category_avatar("SWAP_HORIZ", SEED_COLOR)
        title = tx.description or f"Transfer to {tx.transfer_account_name}"
    else:
        avatar = category_avatar("UNDO" if tx.type == TransactionType.REFUND else tx.category_icon, tx.category_color)
        title = tx.description or tx.category_name or ""
    return ft.Container(
        content=ft.Row(
            [
                avatar,
                ft.Column(
                    [
                        ft.Text(title, weight=ft.FontWeight.W_500, max_lines=1, overflow=ft.TextOverflow.ELLIPSIS),
                        ft.Text(_transaction_subtitle(tx), size=fs(13), color=ft.Colors.ON_SURFACE_VARIANT),
                    ],
                    spacing=2,
                    expand=True,
                ),
                amount_text(tx),
                *actions,
            ],
            spacing=GAP,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        ),
        padding=ft.Padding.symmetric(horizontal=12, vertical=10),
        border_radius=10,
    )


class MonthSelector:
    """Previous / next month navigator. Use ``.control`` to place it in a layout."""

    def __init__(self, month: str, on_change: Callable[[str], None]) -> None:
        self.month = month
        self._on_change = on_change
        self._label = ft.Text(month_label(month), size=fs(15), weight=ft.FontWeight.W_600, width=150, text_align=ft.TextAlign.CENTER)
        self.control = ft.Row(
            controls=[
                ft.IconButton(ft.Icons.CHEVRON_LEFT, tooltip="Previous month", on_click=lambda _: self._shift(-1)),
                self._label,
                ft.IconButton(ft.Icons.CHEVRON_RIGHT, tooltip="Next month", on_click=lambda _: self._shift(1)),
            ],
            spacing=0,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )

    def _shift(self, delta: int) -> None:
        self.month = shift_month(self.month, delta)
        self._label.value = month_label(self.month)
        self._on_change(self.month)


def date_field(page: ft.Page, label: str, value: date, **kwargs) -> ft.TextField:
    """An ISO date text field with a calendar button that opens a DatePicker."""
    field = ft.TextField(label=label, hint_text="YYYY-MM-DD", value=value.isoformat(), **kwargs)

    def picked(e: ft.Event[ft.DatePicker]) -> None:
        if e.control.value:
            chosen = e.control.value
            field.value = (chosen.date() if isinstance(chosen, datetime) else chosen).isoformat()
            field.error = None
            try:
                field.update()
            except RuntimeError:
                # Direct tests build fields without a page; the value change still matters.
                pass
            # Picking a date is a value change too; run the same validation the owner's
            # typing would, so dependent state (such as receipt candidates) refreshes.
            if field.on_change is not None:
                field.on_change(field)

    def open_picker(_: ft.Event) -> None:
        try:
            current = parse_date(field.value)
        except ValueError:
            current = date.today()
        page.show_dialog(
            ft.DatePicker(
                value=datetime.combine(current, datetime.min.time()),
                first_date=datetime(2000, 1, 1),
                last_date=datetime(2100, 12, 31),
                on_change=picked,
            )
        )

    field.suffix = ft.IconButton(ft.Icons.CALENDAR_MONTH, tooltip="Pick a date", on_click=open_picker)
    return field


def confirm_dialog(page: ft.Page, title: str, message: str, on_confirm: Callable[[], None], confirm_text: str = "Delete") -> None:
    def confirm(_: ft.Event) -> None:
        page.pop_dialog()
        on_confirm()

    page.show_dialog(
        ft.AlertDialog(
            modal=True,
            icon=ft.Icon(ft.Icons.WARNING_AMBER_ROUNDED, color=EXPENSE_COLOR),
            title=ft.Text(title),
            content=ft.Text(message),
            actions=[
                ft.TextButton(content="Cancel", on_click=lambda _: page.pop_dialog()),
                ft.FilledButton(content=confirm_text, on_click=confirm, style=ft.ButtonStyle(bgcolor=EXPENSE_COLOR, color=ft.Colors.WHITE)),
            ],
            actions_alignment=ft.MainAxisAlignment.END,
        )
    )
