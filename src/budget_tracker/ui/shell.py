"""App shell pieces: the grouped navigation rail and the command palette."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import flet as ft

from .theme import SEED_COLOR, fs, text_scale

# Rail pages, grouped by what the owner is doing. The flat order of these entries is the
# view index used everywhere else, so Ctrl+1..9 follow the rail from top to bottom.
NAV_GROUPS: list[tuple[str, list[tuple[str, ft.IconData, ft.IconData]]]] = [
    (
        "Overview",
        [
            ("Dashboard", ft.Icons.DASHBOARD_OUTLINED, ft.Icons.DASHBOARD),
            ("Year", ft.Icons.CALENDAR_MONTH_OUTLINED, ft.Icons.CALENDAR_MONTH),
            ("Reports", ft.Icons.DESCRIPTION_OUTLINED, ft.Icons.DESCRIPTION),
        ],
    ),
    (
        "Money",
        [
            ("Transactions", ft.Icons.RECEIPT_LONG_OUTLINED, ft.Icons.RECEIPT_LONG),
            ("Accounts", ft.Icons.ACCOUNT_BALANCE_OUTLINED, ft.Icons.ACCOUNT_BALANCE),
            ("Bills", ft.Icons.EVENT_NOTE_OUTLINED, ft.Icons.EVENT_NOTE),
        ],
    ),
    (
        "Planning",
        [
            ("Budgets", ft.Icons.TRACK_CHANGES_OUTLINED, ft.Icons.TRACK_CHANGES),
            ("Goals", ft.Icons.SAVINGS_OUTLINED, ft.Icons.SAVINGS),
            ("Debts", ft.Icons.CREDIT_SCORE_OUTLINED, ft.Icons.CREDIT_SCORE),
        ],
    ),
]

# Below this window width the rail shows icons only and the page padding tightens, so the
# content area is never narrower than it was with the old fixed rail.
NARROW_BELOW = 1100
RAIL_WIDTH = 216
RAIL_COLLAPSED_WIDTH = 76


@dataclass(frozen=True, slots=True)
class Command:
    """One command-palette entry."""

    label: str
    hint: str
    icon: ft.IconData
    run: Callable[[], None]


def match_commands(commands: list[Command], query: str) -> list[Command]:
    """Commands whose label or hint contains every word of ``query``, in their given order."""
    words = query.lower().split()
    return [c for c in commands if all(w in c.label.lower() or w in c.hint.lower() for w in words)]


class NavRail:
    """Grouped navigation that collapses to icons. Use ``.control`` to place it in a layout."""

    def __init__(
        self,
        *,
        version: str,
        on_select: Callable[[int], None],
        on_add: Callable[[], None],
        on_search: Callable[[], None],
        on_settings: Callable[[], None],
        on_help: Callable[[], None],
        on_toggle: Callable[[], None],
    ) -> None:
        self.version = version
        self.on_select = on_select
        self.on_add = on_add
        self.on_search = on_search
        self.on_settings = on_settings
        self.on_help = on_help
        self.on_toggle = on_toggle
        self.selected: int | None = 0
        self.collapsed = False
        self.control = ft.Container(
            padding=ft.Padding.symmetric(horizontal=12, vertical=16),
            bgcolor=ft.Colors.SURFACE_CONTAINER_LOW,
        )
        self.render(0, collapsed=False, pinned=False)

    def render(self, selected: int | None, *, collapsed: bool, pinned: bool) -> None:
        """Rebuild for the selected page. ``pinned`` means the owner chose to keep it collapsed."""
        self.selected = selected
        self.collapsed = collapsed
        muted = ft.Colors.ON_SURFACE_VARIANT
        items: list[ft.Control] = [
            ft.Row(
                [
                    ft.Container(
                        content=ft.Icon(ft.Icons.ACCOUNT_BALANCE_WALLET, color=ft.Colors.ON_PRIMARY, size=fs(22)),
                        width=40,
                        height=40,
                        border_radius=12,
                        bgcolor=SEED_COLOR,
                        alignment=ft.Alignment.CENTER,
                    ),
                    *([] if collapsed else [ft.Text("Budget", size=fs(15), weight=ft.FontWeight.BOLD)]),
                ],
                spacing=10,
                alignment=ft.MainAxisAlignment.CENTER if collapsed else ft.MainAxisAlignment.START,
            ),
            ft.Container(height=4),
            ft.IconButton(
                ft.Icons.ADD,
                tooltip="Add transaction (Ctrl+N)",
                bgcolor=ft.Colors.PRIMARY,
                icon_color=ft.Colors.ON_PRIMARY,
                on_click=lambda _: self.on_add(),
            )
            if collapsed
            else ft.FilledButton(
                content="New",
                icon=ft.Icons.ADD,
                tooltip="Add transaction (Ctrl+N)",
                on_click=lambda _: self.on_add(),
            ),
            ft.Container(
                content=ft.Row(
                    [
                        ft.Icon(ft.Icons.SEARCH, size=fs(18), color=muted),
                        *(
                            []
                            if collapsed
                            else [
                                ft.Text("Search…", size=fs(13), color=muted, expand=True),
                                ft.Text("Ctrl K", size=fs(11), color=muted),
                            ]
                        ),
                    ],
                    spacing=8,
                    alignment=ft.MainAxisAlignment.CENTER,
                ),
                padding=ft.Padding.symmetric(horizontal=10, vertical=8),
                border=ft.Border.all(1, ft.Colors.OUTLINE_VARIANT),
                border_radius=10,
                ink=True,
                tooltip="Find a page or action (Ctrl+K)",
                on_click=lambda _: self.on_search(),
            ),
        ]
        index = 0
        for group, entries in NAV_GROUPS:
            items.append(
                ft.Divider(height=17, color=ft.Colors.OUTLINE_VARIANT)
                if collapsed
                else ft.Container(
                    content=ft.Text(group.upper(), size=fs(11), weight=ft.FontWeight.W_600, color=muted),
                    padding=ft.Padding.only(left=12, top=12, bottom=2),
                )
            )
            for label, icon, selected_icon in entries:
                active = index == selected
                color = ft.Colors.ON_PRIMARY_CONTAINER if active else muted
                items.append(
                    ft.Container(
                        content=ft.Row(
                            [
                                ft.Icon(selected_icon if active else icon, color=color, size=fs(22)),
                                *(
                                    []
                                    if collapsed
                                    else [
                                        ft.Text(
                                            label,
                                            size=fs(14),
                                            color=color,
                                            weight=ft.FontWeight.BOLD if active else ft.FontWeight.W_500,
                                        )
                                    ]
                                ),
                            ],
                            spacing=12,
                            alignment=ft.MainAxisAlignment.CENTER if collapsed else ft.MainAxisAlignment.START,
                        ),
                        padding=ft.Padding.symmetric(horizontal=12, vertical=9),
                        border_radius=10,
                        bgcolor=ft.Colors.PRIMARY_CONTAINER if active else None,
                        ink=True,
                        tooltip=f"{label} (Ctrl+{index + 1})",
                        on_click=lambda _, i=index: self.on_select(i),
                    )
                )
                index += 1
        footer: list[ft.Control] = [
            ft.IconButton(ft.Icons.SETTINGS_OUTLINED, tooltip="Settings", on_click=lambda _: self.on_settings()),
            ft.IconButton(ft.Icons.HELP_OUTLINE, tooltip="Help & Guide", on_click=lambda _: self.on_help()),
            ft.IconButton(
                ft.Icons.KEYBOARD_DOUBLE_ARROW_RIGHT if pinned else ft.Icons.KEYBOARD_DOUBLE_ARROW_LEFT,
                tooltip="Expand navigation" if pinned else "Collapse navigation",
                # A narrow window collapses the rail by itself; there is nothing to toggle then.
                visible=pinned or not collapsed,
                on_click=lambda _: self.on_toggle(),
            ),
        ]
        self.control.width = RAIL_COLLAPSED_WIDTH if collapsed else round(RAIL_WIDTH * text_scale())
        self.control.content = ft.Column(
            [
                ft.Column(
                    items,
                    spacing=2,
                    scroll=ft.ScrollMode.AUTO,
                    expand=True,
                    horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
                ),
                ft.Column(footer, spacing=0, horizontal_alignment=ft.CrossAxisAlignment.CENTER)
                if collapsed
                else ft.Row(footer, spacing=0, alignment=ft.MainAxisAlignment.SPACE_BETWEEN),
                ft.Text(
                    f"v{self.version}",
                    size=fs(11),
                    color=muted,
                    text_align=ft.TextAlign.CENTER,
                    visible=not collapsed,
                ),
            ],
            spacing=8,
            horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
        )


class CommandPalette:
    """Ctrl+K: type to find a page or action, arrows to choose, Enter to run."""

    MAX_ROWS = 8

    def __init__(self, page: ft.Page, commands: Callable[[], list[Command]]) -> None:
        self.page = page
        self._commands = commands
        self.matches: list[Command] = []
        self.index = 0
        self.dialog: ft.AlertDialog | None = None
        self._rows = ft.Column(spacing=2, tight=True)

    @property
    def is_open(self) -> bool:
        return self.dialog is not None

    def open(self) -> None:
        if self.is_open:
            return
        self.filter("")
        self.dialog = ft.AlertDialog(
            content=ft.Container(
                width=520,
                content=ft.Column(
                    [
                        ft.TextField(
                            hint_text="Type a page or action…",
                            prefix_icon=ft.Icons.SEARCH,
                            autofocus=True,
                            border=ft.NoInputBorder(),
                            on_change=lambda e: self.filter(e.control.value or ""),
                            on_submit=lambda _: self.run(),
                        ),
                        ft.Divider(height=1),
                        self._rows,
                        ft.Divider(height=1),
                        ft.Text(
                            "↑↓ select    Enter run    Esc close",
                            size=fs(12),
                            color=ft.Colors.ON_SURFACE_VARIANT,
                        ),
                    ],
                    spacing=8,
                    tight=True,
                ),
            ),
            content_padding=16,
            alignment=ft.Alignment(0, -0.6),
            on_dismiss=lambda _: self._closed(),
        )
        self.page.show_dialog(self.dialog)

    def _closed(self) -> None:
        self.dialog = None

    def close(self) -> None:
        dialog, self.dialog = self.dialog, None
        if dialog is not None and dialog.open:
            # Close this dialog specifically; pop_dialog would close whatever is on top.
            dialog.open = False
            dialog.update()

    def filter(self, query: str) -> None:
        self.matches = match_commands(self._commands(), query)[: self.MAX_ROWS]
        self.index = 0
        self._render()

    def move(self, step: int) -> None:
        if self.matches:
            self.index = (self.index + step) % len(self.matches)
            self._render()

    def run(self, index: int | None = None) -> None:
        index = self.index if index is None else index
        if not 0 <= index < len(self.matches):
            return
        command = self.matches[index]
        self.close()
        command.run()

    def _render(self) -> None:
        muted = ft.Colors.ON_SURFACE_VARIANT
        self._rows.controls = [
            ft.Container(
                content=ft.Row(
                    [
                        ft.Icon(command.icon, size=fs(18), color=muted),
                        ft.Text(command.label, expand=True),
                        ft.Text(command.hint, size=fs(12), color=muted),
                    ],
                    spacing=12,
                ),
                padding=ft.Padding.symmetric(horizontal=12, vertical=9),
                border_radius=8,
                bgcolor=ft.Colors.PRIMARY_CONTAINER if position == self.index else None,
                ink=True,
                on_click=lambda _, i=position: self.run(i),
            )
            for position, command in enumerate(self.matches)
        ] or [ft.Container(content=ft.Text("Nothing matches", color=muted), padding=12)]
