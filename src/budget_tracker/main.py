"""Application entry point: builds the shell (navigation + content) and wires views."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path

import flet as ft

from . import __version__
from .backups import (
    RESTORE_APPLIED_MESSAGE,
    apply_pending_restore,
    create_backup_if_due,
    sync_backup,
    sync_dir_from_setting,
)
from .config import APP_NAME, db_path
from .db import connect
from .formatting import format_money
from .repository import Repository
from .services import BudgetService
from .sms import SmsError, load_config, send_due_sms_for_today, send_velocity_sms
from .models import TransactionType
from .ui.context import AppContext
from .ui.shell import NARROW_BELOW, NAV_GROUPS, Command, CommandPalette, NavRail
from .ui.theme import (
    EXPENSE_COLOR,
    PRESETS,
    THEME_PRESET_SETTING,
    WARNING_COLOR,
    build_theme,
    fs,
    set_dark,
    set_text_scale,
)
from .ui.views.accounts import AccountsView
from .ui.views.backups import BackupsDialog
from .ui.views.bills import BillsView, bill_avatar, status_chip
from .ui.views.budgets import BudgetsView
from .ui.views.categories import CategoriesView
from .ui.views.currency import CurrencyConverterDialog
from .ui.views.dashboard import DashboardView
from .ui.views.debts import DebtsView
from .ui.views.duplicates import DuplicatesDialog
from .ui.views.goals import GoalsView
from .ui.views.help import HelpView
from .ui.views.reports import ReportsView
from .ui.views.transactions import TransactionsView
from .ui.views.year import YearView

log = logging.getLogger(__name__)

THEME_SETTING = "theme_mode"
TEXT_SIZE_SETTING = "text_scale"

# Every page, in view-index order: the rail pages first (grouped in ``ui.shell``), then the
# two that open from Settings and the rail footer instead of taking a rail slot.
NAV_ITEMS = [item for _, items in NAV_GROUPS for item in items] + [
    ("Categories", ft.Icons.CATEGORY_OUTLINED, ft.Icons.CATEGORY),
    ("Help", ft.Icons.HELP_OUTLINE, ft.Icons.HELP),
]
RAIL_PAGE_COUNT = len(NAV_ITEMS) - 2
REPORTS_INDEX = 2
TRANSACTIONS_INDEX = 3
ACCOUNTS_INDEX = 4
BILLS_INDEX = 5
BUDGETS_INDEX = 6
GOALS_INDEX = 7
DEBTS_INDEX = 8
CATEGORIES_INDEX = 9
HELP_INDEX = 10
NAV_COLLAPSED_SETTING = "nav_collapsed"
MIN_WINDOW_WIDTH = 760
ALERT_MAX_ROWS = 6
AUTO_BACKUP_INTERVAL_SECONDS = 6 * 60 * 60
DAY_CHECK_INTERVAL_SECONDS = 60
TEXT_NOT_BEFORE_HOUR = 8


async def auto_backup_task(repo: Repository) -> None:
    """Take a due automatic snapshot on startup, then check again every six hours.

    ``create_backup_if_due`` holds the backup lock and re-checks the 24-hour window, so an
    overlapping tick or a manual backup never produces a second snapshot. The backup core
    records failures in ``backups/status.json``; a failure must not stop the timer. When a
    cloud sync folder is configured, the new snapshot is copied there as well.
    """
    while True:
        try:
            path = await asyncio.to_thread(create_backup_if_due)
            if path is not None:
                sync_dir = sync_dir_from_setting(repo)
                if sync_dir is not None:
                    try:
                        await asyncio.to_thread(sync_backup, path, sync_dir)
                    except Exception:  # noqa: BLE001 - the local backup is still valid
                        log.exception("Automatic backup sync failed")
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a failed automatic backup must not stop the timer
            log.exception("Automatic backup failed")
        await asyncio.sleep(AUTO_BACKUP_INTERVAL_SECONDS)


async def payment_alert_task(
    ctx: AppContext,
    *,
    interval: float = DAY_CHECK_INTERVAL_SECONDS,
    today=date.today,
    now=datetime.now,
    sleep=asyncio.sleep,
    send_due=send_due_sms_for_today,
) -> None:
    """Keep due-date alerts current across midnight and send the daily text.

    Views only recompute "due soon" when something tells them data changed. A bill's
    status also changes with the calendar, so a long-running window would otherwise keep
    yesterday's "due in 2 days" until the app restarted. The tick compares the local date;
    only a real date change refreshes the views.

    The optional text is sent once per day, but not before ``TEXT_NOT_BEFORE_HOUR``: a
    window left open overnight should not text at midnight, and a window opened before
    breakfast should wait until the morning check. The scheduled reminder command still
    uses whatever time the owner registered.
    """
    async def send_due_text() -> None:
        try:
            if await asyncio.to_thread(send_due):
                log.info("Sent the due-bill text message")
        except SmsError as exc:
            log.warning("Could not send the due-bill text: %s", exc)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a text failure must not stop the refresh timer
            log.exception("Could not send the due-bill text")

    last = today()
    checked_for: date | None = None
    if now().hour >= TEXT_NOT_BEFORE_HOUR:
        checked_for = last
        await send_due_text()
    while True:
        await sleep(interval)
        current = today()
        if current != last:
            last = current
            checked_for = None
            ctx.data_changed()
        if checked_for != current and now().hour >= TEXT_NOT_BEFORE_HOUR:
            checked_for = current
            await send_due_text()


def _icon_path() -> Path:
    """Absolute path to the runtime ``.ico``.

    Flet ignores a relative ``assets/...`` icon path on Windows; the title-bar icon only
    appears when this is an absolute ``.ico`` path.
    """
    return Path(__file__).resolve().parent.parent / "assets" / "icon.ico"


def _pinned_page(control: ft.Control) -> ft.Control:
    """Pin a view's page header and let everything below it scroll.

    Every view's control is a Column whose first child is its ``page_header``. Splitting that
    Column keeps the title and its actions fixed while the body scrolls beneath them. A view can
    set ``_pinned_count`` to pin more than the header, such as the Dashboard or Accounts summary
    cards, while the rest of its body still scrolls.
    """
    if not isinstance(control, ft.Column) or len(control.controls) < 2:
        return control
    if getattr(control, "_pinned_body", False):
        # The view manages its own scrolling body, e.g. a fixed report-details panel
        # beside a scrollable preview.
        return ft.Column(
            list(control.controls),
            spacing=control.spacing,
            expand=True,
        )
    pinned_count = max(1, min(len(control.controls) - 1, int(getattr(control, "_pinned_count", 1))))
    pinned = control.controls[:pinned_count]
    body = control.controls[pinned_count:]
    return ft.Column(
        [
            *pinned,
            ft.Column(
                body,
                spacing=control.spacing,
                expand=True,
                scroll=ft.ScrollMode.AUTO,
            ),
        ],
        spacing=control.spacing,
        expand=True,
    )


def blocking_dialog_open(page: ft.Page) -> bool:
    """Whether a dialog other than a snackbar is open, so shortcuts do not act underneath it."""
    dialogs = getattr(getattr(page, "_dialogs", None), "controls", None) or []
    return any(getattr(dialog, "open", False) and not isinstance(dialog, ft.SnackBar) for dialog in dialogs)


def shortcut_action(key: str, *, ctrl: bool, page_count: int = RAIL_PAGE_COUNT) -> tuple[str, int | None] | None:
    """Map a key press to a shell action: ("palette" | "add" | "undo", None) or ("page", index)."""
    if not ctrl:
        return None
    key = (key or "").upper()
    if key in ("K", "N", "Z"):
        return ({"K": "palette", "N": "add", "Z": "undo"}[key], None)
    if key.isdigit() and 1 <= int(key) <= page_count:
        return ("page", int(key) - 1)
    return None


def apply_preset(page: ft.Page, repo: Repository, ctx: AppContext, name: str) -> None:
    """Apply a theme preset and refresh every view, including the bitmap cash-flow chart.

    Role colors elsewhere follow the theme automatically, but the chart is rendered to a PNG, so
    it must be rebuilt. ``data_changed`` also updates the page once after every listener runs.
    """
    page.theme = build_theme(preset=name)
    page.dark_theme = build_theme(dark=True, preset=name)
    repo.set_setting(THEME_PRESET_SETTING, name)
    ctx.data_changed()


def main(page: ft.Page) -> None:
    # A staged restore must replace the files before anything opens the database.
    restore_message = apply_pending_restore()
    repo = Repository(connect(db_path()))
    ctx = AppContext(page=page, repo=repo, service=BudgetService(repo))

    page.title = APP_NAME
    current_preset = repo.get_setting(THEME_PRESET_SETTING) or "indigo"
    if current_preset not in PRESETS:
        current_preset = "indigo"
    page.theme = build_theme(preset=current_preset)
    page.dark_theme = build_theme(dark=True, preset=current_preset)
    page.theme_mode = ft.ThemeMode.DARK if repo.get_setting(THEME_SETTING) == "dark" else ft.ThemeMode.LIGHT
    set_dark(page.theme_mode == ft.ThemeMode.DARK)
    set_text_scale(1.15 if repo.get_setting(TEXT_SIZE_SETTING) == "large" else 1.0)
    page.padding = 0
    page.window.width = 1320
    page.window.height = 860
    page.window.min_width = MIN_WINDOW_WIDTH
    page.window.min_height = 640
    icon = _icon_path()
    page.window.icon = str(icon) if icon.is_file() else "assets/icon.ico"

    current = 0
    nav_pinned = repo.get_setting(NAV_COLLAPSED_SETTING) == "1"

    def narrow() -> bool:
        width = getattr(page, "width", None)
        return bool(width) and width < NARROW_BELOW

    def render_shell() -> None:
        """Show the current view and bring the rail and page padding in line with the window."""
        rail.render(
            current if current < RAIL_PAGE_COUNT else None,
            collapsed=nav_pinned or narrow(),
            pinned=nav_pinned,
        )
        content.content = _pinned_page(views[current].control)
        content.padding = ft.Padding.symmetric(horizontal=16 if narrow() else 32, vertical=24)

    def show_view(index: int) -> None:
        nonlocal current
        current = index
        render_shell()
        page.update()

    def view_category(category_id: int, month: str | None = None) -> None:
        """Drill down from a summary to that category's transactions."""
        views[TRANSACTIONS_INDEX].show_filtered(category_id=category_id, month=month)
        show_view(TRANSACTIONS_INDEX)

    def onboarding_step(step: str) -> None:
        if step == "accounts":
            show_view(ACCOUNTS_INDEX)
        elif step == "budgets":
            show_view(BUDGETS_INDEX)
        elif step == "import":
            import_statement()
        else:
            quick_add()

    def build_views() -> list:
        return [
            DashboardView(
                ctx,
                on_view_bills=lambda: show_view(BILLS_INDEX),
                on_view_category=view_category,
                on_onboarding=onboarding_step,
            ),
            YearView(ctx, on_view_budgets=lambda: show_view(BUDGETS_INDEX)),
            ReportsView(ctx),
            TransactionsView(ctx),
            AccountsView(ctx),
            BillsView(ctx),
            BudgetsView(ctx),
            GoalsView(ctx),
            DebtsView(ctx),
            CategoriesView(ctx),
            HelpView(ctx),
        ]

    views = build_views()
    content = ft.Container(
        content=_pinned_page(views[0].control),
        padding=ft.Padding.symmetric(horizontal=32, vertical=24),
        expand=True,
    )

    def apply_mode(dark: bool) -> None:
        page.theme_mode = ft.ThemeMode.DARK if dark else ft.ThemeMode.LIGHT
        set_dark(dark)
        repo.set_setting(THEME_SETTING, "dark" if dark else "light")
        ctx.data_changed()

    def choose_preset(name: str) -> None:
        nonlocal current_preset
        current_preset = name
        apply_preset(page, repo, ctx, name)

    def quick_add(_: ft.Event | None = None) -> None:
        show_view(TRANSACTIONS_INDEX)
        views[TRANSACTIONS_INDEX].open_editor()

    def import_statement() -> None:
        show_view(TRANSACTIONS_INDEX)
        page.run_task(views[TRANSACTIONS_INDEX]._import_statement, None)

    def scan_receipt() -> None:
        show_view(TRANSACTIONS_INDEX)
        page.run_task(views[TRANSACTIONS_INDEX]._scan_receipt, None)

    def toggle_nav() -> None:
        nonlocal nav_pinned
        nav_pinned = not nav_pinned
        repo.set_setting(NAV_COLLAPSED_SETTING, "1" if nav_pinned else "0")
        render_shell()
        page.update()

    def undo() -> None:
        if not ctx.undo_last():
            ctx.notify("Nothing to undo")

    def choose_settings(_: ft.Event | None = None) -> None:
        def open_backups(_: ft.Event) -> None:
            page.pop_dialog()
            BackupsDialog(ctx).open()

        def open_categories(_: ft.Event) -> None:
            page.pop_dialog()
            show_view(CATEGORIES_INDEX)

        def open_help(_: ft.Event) -> None:
            page.pop_dialog()
            show_view(HELP_INDEX)

        def mode_button(label: str, dark: bool, icon: ft.IconData):
            active = (page.theme_mode == ft.ThemeMode.DARK) == dark
            button = ft.FilledButton if active else ft.OutlinedButton
            return button(content=label, icon=icon, on_click=lambda _: apply_mode(dark))

        def size_button(label: str, scale: float, setting: str):
            active = repo.get_setting(TEXT_SIZE_SETTING) == setting
            button = ft.FilledButton if active else ft.OutlinedButton
            return button(
                content=label,
                icon=ft.Icons.FORMAT_SIZE,
                on_click=lambda _: apply_text_scale(scale, setting),
            )

        page.show_dialog(
            ft.AlertDialog(
                modal=True,
                title=ft.Text("Settings"),
                content=ft.Container(
                    width=420,
                    content=ft.Column(
                        [
                            ft.Text("Appearance", weight=ft.FontWeight.W_600),
                            ft.Row(
                                [
                                    mode_button("Light", False, ft.Icons.LIGHT_MODE),
                                    mode_button("Dark", True, ft.Icons.DARK_MODE),
                                ],
                                spacing=8,
                            ),
                            ft.Dropdown(
                                label="Theme",
                                options=[
                                    ft.DropdownOption(key=key, text=preset.label)
                                    for key, preset in PRESETS.items()
                                ],
                                value=current_preset,
                                on_select=lambda event: choose_preset(event.control.value),
                            ),
                            ft.Divider(),
                            ft.Text("Text size", weight=ft.FontWeight.W_600),
                            ft.Row(
                                [
                                    size_button("Normal", 1.0, "normal"),
                                    size_button("Large", 1.15, "large"),
                                ],
                                spacing=8,
                            ),
                            ft.Divider(),
                            ft.Text("Data", weight=ft.FontWeight.W_600),
                            ft.OutlinedButton(
                                content="Categories & rules",
                                icon=ft.Icons.CATEGORY_OUTLINED,
                                on_click=open_categories,
                            ),
                            ft.OutlinedButton(
                                content="Backups",
                                icon=ft.Icons.BACKUP,
                                on_click=open_backups,
                            ),
                            ft.OutlinedButton(
                                content="Help & Guide",
                                icon=ft.Icons.HELP_OUTLINE,
                                on_click=open_help,
                            ),
                        ],
                        spacing=12,
                        tight=True,
                        scroll=ft.ScrollMode.AUTO,
                    ),
                ),
                actions=[
                    ft.TextButton(content="Close", on_click=lambda _: page.pop_dialog())
                ],
                actions_alignment=ft.MainAxisAlignment.END,
            )
        )

    def commands() -> list[Command]:
        """Everything the palette can do. Built on demand so labels follow the current state."""
        dark = page.theme_mode == ft.ThemeMode.DARK
        found = [
            Command(
                f"Go to {label}",
                f"Ctrl+{index + 1}" if index < RAIL_PAGE_COUNT else "Page",
                icon,
                lambda index=index: show_view(index),
            )
            for index, (label, icon, _) in enumerate(NAV_ITEMS)
        ]
        found += [
            Command("New transaction…", "Ctrl+N", ft.Icons.ADD, quick_add),
            Command("Undo last delete", "Ctrl+Z", ft.Icons.UNDO, undo),
            Command("Import statement…", "Transactions", ft.Icons.UPLOAD_FILE, import_statement),
            Command("Scan receipt…", "Transactions", ft.Icons.DOCUMENT_SCANNER, scan_receipt),
            Command(
                "Convert JMD to USD…",
                "Currency",
                ft.Icons.CURRENCY_EXCHANGE,
                lambda: CurrencyConverterDialog(ctx).open(),
            ),
            Command(
                "Find duplicates…",
                "Transactions",
                ft.Icons.CONTENT_COPY,
                lambda: DuplicatesDialog(ctx).open(),
            ),
            Command("Backups…", "Data", ft.Icons.BACKUP, lambda: BackupsDialog(ctx).open()),
            Command("Settings…", "App", ft.Icons.SETTINGS_OUTLINED, choose_settings),
            Command(
                "Switch to light mode" if dark else "Switch to dark mode",
                "Appearance",
                ft.Icons.LIGHT_MODE if dark else ft.Icons.DARK_MODE,
                lambda: apply_mode(not dark),
            ),
            Command(
                "Expand navigation" if nav_pinned else "Collapse navigation",
                "Layout",
                ft.Icons.MENU_OPEN,
                toggle_nav,
            ),
        ]
        month = ctx.service.current_month()
        found += [
            Command(
                f"Show {category.name} transactions",
                "This month",
                ft.Icons.FILTER_ALT_OUTLINED,
                lambda category_id=category.id: view_category(category_id, month),
            )
            for category in repo.list_categories(TransactionType.EXPENSE)
        ]
        return found

    palette = CommandPalette(page, commands)

    def on_keyboard(e: ft.KeyboardEvent) -> None:
        if palette.is_open:
            key = (e.key or "").upper()
            if key in ("ARROW DOWN", "ARROW UP"):
                palette.move(1 if key == "ARROW DOWN" else -1)
                page.update()
            return
        action = shortcut_action(e.key, ctrl=bool(e.ctrl or e.meta))
        if action is None or blocking_dialog_open(page):
            return
        name, index = action
        if name == "palette":
            palette.open()
        elif name == "add":
            quick_add()
        elif name == "undo":
            undo()
        else:
            show_view(index)

    was_narrow = narrow()

    def on_resize(_: ft.Event) -> None:
        nonlocal was_narrow
        if narrow() != was_narrow:
            was_narrow = narrow()
            render_shell()
            page.update()

    rail = NavRail(
        version=__version__,
        on_select=show_view,
        on_add=quick_add,
        on_search=palette.open,
        on_settings=choose_settings,
        on_help=lambda: show_view(HELP_INDEX),
        on_toggle=toggle_nav,
    )
    render_shell()

    def rebuild_views() -> None:
        nonlocal views
        ctx.reset_listeners()
        views = build_views()
        render_shell()
        page.update()

    def apply_text_scale(scale: float, label: str) -> None:
        set_text_scale(scale)
        repo.set_setting(TEXT_SIZE_SETTING, label)
        page.pop_dialog()
        rebuild_views()

    def on_disconnect(_: ft.Event) -> None:
        auto_backup.cancel()
        payment_alerts.cancel()
        repo.close()

    page.on_disconnect = on_disconnect
    page.on_keyboard_event = on_keyboard
    page.on_resize = on_resize
    page.add(
        ft.Row(
            [rail.control, ft.VerticalDivider(width=1), content],
            expand=True,
            spacing=0,
            vertical_alignment=ft.CrossAxisAlignment.STRETCH,
        )
    )
    auto_backup = page.run_task(auto_backup_task, repo)
    payment_alerts = page.run_task(payment_alert_task, ctx)
    if restore_message:
        ctx.notify(
            restore_message,
            error=restore_message != RESTORE_APPLIED_MESSAGE,
        )
    bills_alerted = show_due_bills_alert(ctx, lambda: show_view(BILLS_INDEX))
    velocity_alerted = show_velocity_reminder_alert(
        ctx,
        lambda: show_view(DEBTS_INDEX),
        quiet=bills_alerted,
    )
    show_statement_alert(
        ctx,
        lambda: show_view(ACCOUNTS_INDEX),
        quiet=bills_alerted or velocity_alerted,
    )


def show_statement_alert(
    ctx: AppContext,
    on_view_accounts: Callable[[], None],
    *,
    quiet: bool = False,
) -> bool:
    """Show credit-card statement dates that are today or coming up."""
    reminders = ctx.service.statement_reminders()
    if not reminders:
        return False
    if quiet:
        ctx.notify(
            f"{len(reminders)} credit-card statement date"
            f"{'' if len(reminders) == 1 else 's'} approaching"
        )
        return True

    page = ctx.page

    def view_accounts(_: ft.Event) -> None:
        page.pop_dialog()
        on_view_accounts()

    rows: list[ft.Control] = []
    for reminder in reminders:
        when = "today" if reminder.days_until == 0 else (
            f"in {reminder.days_until} day{'s' if reminder.days_until != 1 else ''}"
        )
        detail = f"Statement {reminder.statement_date:%b %d} ({when})"
        if reminder.due_date is not None:
            detail += f" · Payment due ~{reminder.due_date:%b %d}"
        if reminder.utilization is not None:
            detail += f" · {reminder.utilization:.0%} utilized"
        rows.append(
            ft.Row(
                [
                    ft.Icon(ft.Icons.CREDIT_CARD, color=WARNING_COLOR, size=fs(20)),
                    ft.Column(
                        [
                            ft.Text(reminder.account_name, weight=ft.FontWeight.W_500),
                            ft.Text(detail, size=fs(12), color=ft.Colors.ON_SURFACE_VARIANT),
                        ],
                        spacing=2,
                        expand=True,
                    ),
                ],
                spacing=10,
            )
        )
    page.show_dialog(
        ft.AlertDialog(
            modal=True,
            icon=ft.Icon(ft.Icons.EVENT_AVAILABLE, color=WARNING_COLOR),
            title=ft.Text("Card statements"),
            content=ft.Container(width=440, content=ft.Column(rows, spacing=12, tight=True)),
            actions=[
                ft.TextButton(content="Dismiss", on_click=lambda _: page.pop_dialog()),
                ft.FilledTonalButton(
                    content="View Accounts",
                    icon=ft.Icons.ACCOUNT_BALANCE,
                    on_click=view_accounts,
                ),
            ],
            actions_alignment=ft.MainAxisAlignment.END,
        )
    )
    return True


def show_velocity_reminder_alert(
    ctx: AppContext,
    on_view_debts: Callable[[], None],
    *,
    quiet: bool = False,
) -> bool:
    """Show the monthly PLOC draw or sweep reminder; return True when one was due."""
    reminder = ctx.service.velocity_reminder()
    if reminder is None:
        return False
    if quiet:
        ctx.notify(f"{reminder.title}: {reminder.body}")
        ctx.service.mark_velocity_reminder_sent()
        return True

    page = ctx.page

    def view_debts(_: ft.Event) -> None:
        page.pop_dialog()
        on_view_debts()

    page.show_dialog(
        ft.AlertDialog(
            modal=True,
            icon=ft.Icon(ft.Icons.ACCOUNT_BALANCE_WALLET, color=WARNING_COLOR),
            title=ft.Text(reminder.title),
            content=ft.Text(reminder.body, size=fs(13)),
            actions=[
                ft.TextButton(content="Dismiss", on_click=lambda _: page.pop_dialog()),
                ft.FilledTonalButton(
                    content="View Debts",
                    on_click=view_debts,
                ),
            ],
            actions_alignment=ft.MainAxisAlignment.END,
        )
    )
    if load_config(ctx.repo).notify_velocity:
        page.run_task(_send_velocity_text, ctx, reminder)
    else:
        ctx.service.mark_velocity_reminder_sent()
    return True


async def _send_velocity_text(ctx: AppContext, reminder) -> None:
    """Send the PLOC text in the background after the startup reminder is shown."""
    try:
        await asyncio.to_thread(send_velocity_sms, ctx.repo, reminder)
    except SmsError as exc:
        ctx.notify(f"PLOC text not sent: {exc}", error=True)
    except Exception:  # noqa: BLE001 - a text failure must not break the app
        log.exception("Could not send the PLOC reminder text")
    finally:
        ctx.service.mark_velocity_reminder_sent()


def show_due_bills_alert(ctx: AppContext, on_view_bills: Callable[[], None]) -> bool:
    """On startup, pop up a summary of overdue and soon-due bills. Returns True if shown."""
    due = ctx.service.due_bills()
    if not due:
        return False
    page = ctx.page

    def view_bills(_: ft.Event) -> None:
        page.pop_dialog()
        on_view_bills()

    overdue = sum(1 for d in due if d.status == "overdue")
    rows: list[ft.Control] = [
        ft.Row(
            [
                bill_avatar(d.bill, 32),
                ft.Column([ft.Text(d.bill.name, weight=ft.FontWeight.W_500), status_chip(d)], spacing=4, expand=True),
                ft.Text(format_money(d.amount_cents), weight=ft.FontWeight.W_600),
            ],
            spacing=10,
        )
        for d in due[:ALERT_MAX_ROWS]
    ]
    if len(due) > ALERT_MAX_ROWS:
        rows.append(ft.Text(f"and {len(due) - ALERT_MAX_ROWS} more…", size=fs(13), color=ft.Colors.ON_SURFACE_VARIANT))
    page.show_dialog(
        ft.AlertDialog(
            modal=True,
            icon=ft.Icon(ft.Icons.NOTIFICATIONS_ACTIVE, color=EXPENSE_COLOR if overdue else WARNING_COLOR),
            title=ft.Text("Payments due"),
            content=ft.Container(width=420, content=ft.Column(rows, spacing=12, tight=True)),
            actions=[
                ft.TextButton(content="Dismiss", on_click=lambda _: page.pop_dialog()),
                ft.FilledButton(content="View bills", icon=ft.Icons.EVENT_NOTE, on_click=view_bills),
            ],
            actions_alignment=ft.MainAxisAlignment.END,
        )
    )
    return True


def _assets_dir() -> str:
    """Return the assets folder for a source run; bundled builds keep the default.

    ``flet run`` resolves ``assets`` relative to the app path, but running from the project root
    would miss ``src/assets``. Prefer the checkout's folder when it exists, otherwise leave the
    default string so ``flet build`` behaves exactly as before.
    """
    if Path("assets").is_dir():
        return "assets"
    candidate = Path(__file__).resolve().parent.parent / "assets"
    return str(candidate) if candidate.is_dir() else "assets"


def _taskbar_identity() -> dict[str, str]:
    """Return the Windows taskbar AppUserModel/relaunch values for a source run.

    A source run launches the shared ``flet.exe`` desktop client, so Windows resolves the
    taskbar button from that executable. Packaged builds already set
    ``FLET_APP_USER_MODEL_ID`` in their PyInstaller runtime hook; for source runs, these
    values give the client window Budget Tracker's name, icon and relaunch target.
    ``page.window.icon`` alone only changes the window icon, not the taskbar identity.
    """
    if sys.platform != "win32" or os.environ.get("FLET_APP_USER_MODEL_ID"):
        return {}
    root = Path(__file__).resolve().parents[2]
    icon = root / "src" / "assets" / "icon.ico"
    if not icon.is_file():
        return {}
    launcher = root / "packaging" / "launch.pyw"
    command = (
        f'"{sys.executable}" "{launcher}"'
        if launcher.is_file()
        else f'"{sys.executable}" -m budget_tracker'
    )
    return {
        "FLET_APP_USER_MODEL_ID": "com.budgettracker.budget_tracker",
        "FLET_APP_RELAUNCH_DISPLAY_NAME": APP_NAME,
        "FLET_APP_RELAUNCH_ICON": f"{icon},0",
        "FLET_APP_RELAUNCH_COMMAND": command,
    }


def _apply_taskbar_identity() -> None:
    """Publish the source-run taskbar identity before the Flet client starts."""
    os.environ.update(_taskbar_identity())


def run() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    log.info("Using database at %s", db_path())
    _apply_taskbar_identity()
    ft.run(main, assets_dir=_assets_dir())


if __name__ == "__main__":
    run()
