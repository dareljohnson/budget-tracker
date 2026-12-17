"""Transactions: searchable, filterable ledger with add/edit/delete and CSV export."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import flet as ft

from ...config import export_dir
from ...formatting import format_money, month_label, parse_date, parse_money, parse_signed_money
from ...models import Transaction, TransactionType
from ...receipts.errors import ReceiptReadError
from ...receipts.storage import open_receipt
from ...repository import RepositoryError
from ..components import (
    card,
    collapse_splits,
    date_field,
    empty_state,
    page_header,
    split_summary,
    transaction_row,
)
from ..context import AppContext
from ..theme import EXPENSE_COLOR, GAP, INCOME_COLOR, fs
from .currency import CurrencyConverterDialog
from .duplicates import DuplicatesDialog
from .receipts import ReceiptAttachmentDialog, ReceiptImportDialog
from .statement_import import StatementImportDialog, open_imported_statements

ALL = "all"


class TransactionsView:
    def __init__(self, ctx: AppContext) -> None:
        self.ctx = ctx
        self._file_picker = ft.FilePicker()
        self.search = ft.TextField(
            hint_text="Search description, category or account",
            prefix_icon=ft.Icons.SEARCH,
            on_change=lambda _: self.refresh(),
            dense=True,
            border_radius=10,
            col={"xs": 12, "lg": 4},
        )
        filter_col = {"xs": 6, "md": 3, "lg": 2}
        filter_style = {"dense": True, "expand": True, "text_size": 14, "col": filter_col}
        self.type_filter = ft.Dropdown(
            label="Type",
            value=ALL,
            options=[ft.DropdownOption(key=ALL, text="All types")]
            + [ft.DropdownOption(key=t.value, text=t.label) for t in TransactionType],
            on_select=lambda _: self.refresh(),
            **filter_style,
        )
        self.account_filter = ft.Dropdown(label="Account", value=ALL, on_select=lambda _: self.refresh(), **filter_style)
        self.category_filter = ft.Dropdown(label="Category", value=ALL, on_select=lambda _: self.refresh(), **filter_style)
        self._month_touched = False
        self.month_filter = ft.Dropdown(
            label="Month",
            value=ctx.service.current_month(),
            on_select=self._month_filter_changed,
            **filter_style,
        )
        self.list_column = ft.Column(spacing=2)
        self.footer = ft.Row(spacing=24)
        # Removable chips for the filters in effect, so a drill-down from the Dashboard is
        # visible and one click clears it.
        self.filter_chips = ft.Row(spacing=8, wrap=True, visible=False)
        self.receipt_button = ft.FilledTonalButton(
            content="Scan receipt",
            icon=ft.Icons.DOCUMENT_SCANNER,
            tooltip="Scan or import a paper receipt",
            on_click=self._scan_receipt,
        )
        self.import_button = ft.FilledTonalButton(
            content="Import statement",
            icon=ft.Icons.UPLOAD_FILE,
            tooltip="Review a statement before importing it",
            on_click=self._import_statement,
        )

        self.control = ft.Column(
            [
                page_header(
                    "Transactions",
                    "Track every dollar coming in and going out",
                    [
                        self.receipt_button,
                        self.import_button,
                        ft.OutlinedButton(
                            content="Imported statements…",
                            icon=ft.Icons.HISTORY,
                            tooltip="Undo a statement import",
                            on_click=lambda _: open_imported_statements(self.ctx),
                        ),
                        ft.OutlinedButton(
                            content="Find duplicates",
                            icon=ft.Icons.CONTENT_COPY,
                            tooltip="Review entries that were probably recorded twice",
                            on_click=lambda _: DuplicatesDialog(self.ctx).open(),
                        ),
                        ft.OutlinedButton(
                            content="Export CSV",
                            icon=ft.Icons.DOWNLOAD,
                            tooltip="Filtered transactions as CSV",
                            on_click=self._export,
                        ),
                        ft.OutlinedButton(
                            content="Export Excel",
                            icon=ft.Icons.TABLE_CHART_OUTLINED,
                            tooltip="Full workbook with formulas: summary, transactions, accounts, budgets, bills",
                            on_click=self._export_excel,
                        ),
                        ft.OutlinedButton(
                            content="JMD → USD",
                            icon=ft.Icons.CURRENCY_EXCHANGE,
                            tooltip="Convert Jamaican dollars to US dollars",
                            on_click=lambda _: CurrencyConverterDialog(self.ctx).open(),
                        ),
                        ft.FilledButton(content="Add Transaction", icon=ft.Icons.ADD, on_click=lambda _: self.open_editor()),
                    ],
                ),
                card(
                    ft.Column(
                        [
                            ft.ResponsiveRow(
                                [self.search, self.type_filter, self.account_filter, self.category_filter, self.month_filter],
                                spacing=12,
                                run_spacing=12,
                                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                            ),
                            self.filter_chips,
                        ],
                        spacing=10,
                    ),
                    padding=14,
                ),
                card(ft.Column([self.list_column, ft.Divider(height=1), self.footer], spacing=12), padding=12),
            ],
            spacing=GAP,
            expand=True,
        )
        # Keep the search and filters visible while the transaction list scrolls.
        self.control._pinned_count = 2
        ctx.on_data_changed(self.refresh)
        self.refresh()

    # ---------- data ----------
    def _filters(self) -> dict:
        type_ = None if self.type_filter.value in (None, ALL) else TransactionType(self.type_filter.value)
        category = None if self.category_filter.value in (None, ALL) else int(self.category_filter.value)
        account = None if self.account_filter.value in (None, ALL) else int(self.account_filter.value)
        month = None if self.month_filter.value in (None, ALL) else self.month_filter.value
        return {
            "type_": type_,
            "category_id": category,
            "account_id": account,
            "month": month,
            "search": self.search.value or None,
        }

    def _current_transactions(self) -> list[Transaction]:
        return self.ctx.repo.list_transactions(**self._filters())

    def _sync_filter_options(self) -> None:
        accounts = self.ctx.repo.list_accounts()
        self.account_filter.options = [ft.DropdownOption(key=ALL, text="All accounts")] + [
            ft.DropdownOption(key=str(a.id), text=a.name) for a in accounts
        ]
        if self.account_filter.value != ALL and self.account_filter.value not in {str(a.id) for a in accounts}:
            self.account_filter.value = ALL

        categories = self.ctx.repo.list_categories()
        self.category_filter.options = [ft.DropdownOption(key=ALL, text="All categories")] + [
            ft.DropdownOption(key=str(c.id), text=c.name) for c in categories
        ]
        if self.category_filter.value != ALL and self.category_filter.value not in {str(c.id) for c in categories}:
            self.category_filter.value = ALL

        months = set(self.ctx.repo.transaction_months()) | {self.ctx.service.current_month()}
        if self.month_filter.value and self.month_filter.value != ALL:
            months.add(self.month_filter.value)
        self.month_filter.options = [ft.DropdownOption(key=ALL, text="All time")] + [
            ft.DropdownOption(key=m, text=month_label(m)) for m in sorted(months, reverse=True)
        ]

    def _month_filter_changed(self, _: ft.Event | None = None) -> None:
        self._month_touched = True
        self.refresh()

    def show_filtered(self, *, category_id: int | None = None, month: str | None = None) -> None:
        """Show one category's transactions for a month, e.g. after a Dashboard drill-down."""
        self.search.value = ""
        self.type_filter.value = ALL
        self.account_filter.value = ALL
        self.category_filter.value = ALL if category_id is None else str(category_id)
        if month is not None:
            self.month_filter.value = month
            self._month_touched = True
        self.refresh()

    def _clear_filter(self, name: str) -> None:
        if name == "search":
            self.search.value = ""
        elif name == "month":
            self.month_filter.value = self.ctx.service.current_month()
            self._month_touched = False
        else:
            getattr(self, f"{name}_filter").value = ALL
        self.refresh()

    def _sync_filter_chips(self) -> None:
        def text_of(dropdown: ft.Dropdown) -> str:
            return next((o.text for o in dropdown.options or [] if o.key == dropdown.value), str(dropdown.value))

        active: list[tuple[str, str]] = []
        if (self.search.value or "").strip():
            active.append(("search", f"“{self.search.value.strip()}”"))
        for name in ("type", "account", "category"):
            dropdown = getattr(self, f"{name}_filter")
            if dropdown.value not in (None, ALL):
                active.append((name, text_of(dropdown)))
        if self.month_filter.value != self.ctx.service.current_month():
            active.append(("month", text_of(self.month_filter)))
        self.filter_chips.controls = [
            ft.Chip(
                label=ft.Text(label, size=fs(13)),
                on_delete=lambda _, n=name: self._clear_filter(n),
                delete_icon_tooltip="Remove filter",
                bgcolor=ft.Colors.PRIMARY_CONTAINER,
            )
            for name, label in active
        ]
        self.filter_chips.visible = bool(active)

    def refresh(self) -> None:
        current_month = self.ctx.service.current_month()
        if not self._month_touched and self.month_filter.value != current_month:
            # Follow the calendar month until the owner explicitly chooses a period, so
            # payments recorded after midnight do not disappear under last month's filter.
            self.month_filter.value = current_month
        self._sync_filter_options()
        self._sync_filter_chips()
        transactions = self._current_transactions()
        groups = collapse_splits(transactions)
        if transactions:
            # Callbacks receive a real ledger row (the first part), never the display summary.
            self.list_column.controls = [
                transaction_row(
                    parts[0] if len(parts) == 1 else split_summary(parts),
                    lambda _, tx=parts[0]: self.open_editor(tx),
                    lambda _, tx=parts[0]: self._delete(tx),
                    on_open_receipt=lambda shown: self._open_receipt(shown),
                )
                for parts in groups
            ]
        else:
            self.list_column.controls = [
                empty_state(
                    ft.Icons.RECEIPT_LONG,
                    "No transactions found",
                    "Try adjusting your filters, or add a new transaction.",
                    ft.FilledTonalButton(content="Add Transaction", icon=ft.Icons.ADD, on_click=lambda _: self.open_editor()),
                )
            ]
        income = sum(t.amount_cents for t in transactions if t.type == TransactionType.INCOME)
        spending = sum(t.amount_cents * -t.flow_sign for t in transactions if t.type in (TransactionType.EXPENSE, TransactionType.REFUND))
        self.footer.controls = [
            ft.Text(f"{len(groups)} transaction(s)", color=ft.Colors.ON_SURFACE_VARIANT, expand=True),
            ft.Text(f"Income {format_money(income)}", color=INCOME_COLOR, weight=ft.FontWeight.W_600),
            ft.Text(
                f"Spending {format_money(spending)}",
                color=EXPENSE_COLOR,
                weight=ft.FontWeight.W_600,
                tooltip="Expenses minus refunds. Transfers (e.g. card payments) are excluded.",
            ),
            ft.Text(f"Net {format_money(income - spending, signed=True)}", weight=ft.FontWeight.BOLD),
        ]

    # ---------- actions ----------
    async def _import_statement(self, _: ft.Event) -> None:
        """Open the import review; the button is re-enabled when that dialog closes."""
        self.import_button.disabled = True
        self.import_button.update()
        dialog = StatementImportDialog(self.ctx, on_close=self._import_closed)
        await dialog.open()

    def _import_closed(self) -> None:
        self.import_button.disabled = False
        self.import_button.update()

    async def _scan_receipt(self, _: ft.Event) -> None:
        """Open the capture dialog; the button is re-enabled when that dialog closes."""
        if self.receipt_button.disabled:
            return
        self.receipt_button.disabled = True
        self.receipt_button.update()
        dialog = ReceiptImportDialog(self.ctx, on_close=self._receipt_closed)
        await dialog.open()

    def _receipt_closed(self) -> None:
        self.receipt_button.disabled = False
        self.receipt_button.update()

    def _open_receipt(self, tx: Transaction) -> None:
        if not tx.receipt_path:
            return
        try:
            open_receipt(tx.receipt_path)
        except FileNotFoundError:
            self.ctx.notify("The receipt file is missing", error=True)
        except (OSError, ReceiptReadError) as exc:
            self.ctx.notify(f"Could not open the receipt: {exc}", error=True)

    def _delete(self, tx: Transaction) -> None:
        """Delete at once and offer Undo, instead of asking first.

        A split purchase is deleted, and restored, as a whole.
        """
        parts = self.ctx.repo.split_parts(tx)
        self.ctx.repo.delete_transactions([part.id for part in parts])

        def undo() -> None:
            try:
                self.ctx.repo.restore_transactions(parts)
            except RepositoryError as exc:
                self.ctx.notify(f"Could not restore the transaction: {exc}", error=True)
                return
            self.ctx.notify("Transaction restored")
            self.ctx.data_changed()

        name = tx.description or (
            "Adjustment"
            if tx.type == TransactionType.ADJUSTMENT
            else f"Transfer to {tx.transfer_account_name}"
            if tx.type == TransactionType.TRANSFER
            else (tx.category_name if len(parts) == 1 else "Split purchase") or "Transaction"
        )
        total = sum(part.amount_cents for part in parts)
        self.ctx.offer_undo(f"Deleted {name} ({format_money(total)})", undo)
        self.ctx.data_changed()

    async def _export(self, _: ft.Event) -> None:
        transactions = self._current_transactions()
        if not transactions:
            self.ctx.notify("Nothing to export with the current filters", error=True)
            return
        chosen = await self._choose_path("Export transactions", self.ctx.service.export_filename(), "csv")
        if not chosen:
            return
        try:
            path = self.ctx.service.export_csv(chosen, transactions)
        except OSError as exc:
            self.ctx.notify(f"Export failed: {exc.strerror or exc}", error=True)
            return
        self.ctx.notify(f"Exported {len(transactions)} transaction(s) to {path}")

    async def _export_excel(self, _: ft.Event) -> None:
        chosen = await self._choose_path("Export Excel workbook", self.ctx.service.export_xlsx_filename(), "xlsx")
        if not chosen:
            return
        try:
            path = self.ctx.service.export_xlsx(chosen)
        except OSError as exc:
            self.ctx.notify(f"Export failed (is the file open in another program?): {exc.strerror or exc}", error=True)
            return
        self.ctx.notify(f"Exported workbook to {path}")

    async def _choose_path(self, title: str, filename: str, extension: str) -> Path | None:
        try:
            chosen = await self._file_picker.save_file(
                dialog_title=title,
                file_name=filename,
                initial_directory=str(export_dir()),
                file_type=ft.FilePickerFileType.CUSTOM,
                allowed_extensions=[extension],
            )
        except Exception:  # noqa: BLE001 - fall back to the default folder if the native dialog is unavailable
            chosen = str(export_dir() / filename)
        if not chosen:
            return None
        path = Path(chosen)
        return path if path.suffix.lower() == f".{extension}" else path.with_name(f"{path.name}.{extension}")

    def open_editor(
        self,
        tx: Transaction | None = None,
        *,
        preset_type: TransactionType | None = None,
        preset_account_id: int | None = None,
        preset_to_account_id: int | None = None,
        preset_amount_cents: int | None = None,
        preset_description: str = "",
    ) -> None:
        TransactionEditor(
            self.ctx,
            tx,
            preset_type=preset_type,
            preset_account_id=preset_account_id,
            preset_to_account_id=preset_to_account_id,
            preset_amount_cents=preset_amount_cents,
            preset_description=preset_description,
        ).open()


TYPE_HINTS = {
    TransactionType.EXPENSE: "Money spent. Pick the account you paid with, e.g. a credit card.",
    TransactionType.INCOME: "Money received into an account.",
    TransactionType.REFUND: "Money returned for a purchase. Reduces spending in the category.",
    TransactionType.TRANSFER: "Moves money between your accounts, e.g. paying a credit card bill. Not counted as spending.",
}


class TransactionEditor:
    """Modal dialog for creating or editing a transaction."""

    def __init__(
        self,
        ctx: AppContext,
        tx: Transaction | None,
        *,
        preset_type: TransactionType | None = None,
        preset_account_id: int | None = None,
        preset_to_account_id: int | None = None,
        preset_amount_cents: int | None = None,
        preset_description: str = "",
    ) -> None:
        self.ctx = ctx
        self.tx = tx
        self.type = tx.type if tx else (preset_type or TransactionType.EXPENSE)
        self.is_adjustment = self.type == TransactionType.ADJUSTMENT
        accounts = ctx.repo.list_accounts()
        # Every stored row of this purchase: one for a plain transaction, several for a split.
        self.parts = ctx.repo.split_parts(tx) if tx and tx.id else []
        self.split_rows: list[tuple[ft.Dropdown, ft.TextField]] = []
        amount_cents = sum(p.amount_cents for p in self.parts) if len(self.parts) > 1 else (
            tx.amount_cents if tx else preset_amount_cents
        )

        self.type_toggle = ft.SegmentedButton(
            selected=[self.type.value],
            segments=[
                ft.Segment(value=TransactionType.EXPENSE.value, label=ft.Text("Expense"), icon=ft.Icon(ft.Icons.ARROW_UPWARD)),
                ft.Segment(value=TransactionType.INCOME.value, label=ft.Text("Income"), icon=ft.Icon(ft.Icons.ARROW_DOWNWARD)),
                ft.Segment(value=TransactionType.REFUND.value, label=ft.Text("Refund"), icon=ft.Icon(ft.Icons.UNDO)),
                ft.Segment(value=TransactionType.TRANSFER.value, label=ft.Text("Transfer"), icon=ft.Icon(ft.Icons.SWAP_HORIZ)),
            ],
            on_change=self._type_changed,
        )
        self.adjustment_label = ft.Text("Adjustment", weight=ft.FontWeight.W_600, visible=self.is_adjustment)
        self.hint = ft.Text(size=fs(13), color=ft.Colors.ON_SURFACE_VARIANT)
        self.amount = ft.TextField(
            label="Amount",
            prefix_icon=ft.Icons.ATTACH_MONEY,
            value=f"{amount_cents / 100:.2f}" if amount_cents else "",
            keyboard_type=ft.KeyboardType.NUMBER,
            autofocus=True,
            on_submit=self._save,
            on_change=lambda _: self._refresh_split(),
            expand=True,
        )
        self.amount_row = ft.Row(
            [
                self.amount,
                ft.OutlinedButton(
                    content="JMD",
                    icon=ft.Icons.CURRENCY_EXCHANGE,
                    tooltip="Convert a JMD amount to USD",
                    on_click=self._open_converter,
                ),
            ],
            spacing=8,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )
        account_options = [ft.DropdownOption(key=str(a.id), text=f"{a.name} ({a.kind.label})") for a in accounts]
        self.account = ft.Dropdown(
            label="Account",
            expand=True,
            options=account_options,
            value=self._pick(account_options, tx.account_id if tx else preset_account_id),
        )
        self.to_account = ft.Dropdown(
            label="To account",
            expand=True,
            options=list(account_options),
            value=self._pick(
                account_options,
                tx.transfer_account_id if tx else preset_to_account_id,
                fallback=account_options[1].key if len(account_options) > 1 else None,
            ),
        )
        self.category = ft.Dropdown(label="Category", expand=True)
        self.date = date_field(ctx.page, "Date", tx.occurred_on if tx else date.today())
        self.description = ft.TextField(
            label="Description (optional)",
            value=tx.description if tx else preset_description,
            max_length=120,
            on_submit=self._save,
        )
        attached = bool(tx and tx.receipt_path)
        self.receipt_status = ft.Text(
            "Receipt attached" if attached else "No receipt attached",
            size=fs(13),
            color=ft.Colors.ON_SURFACE_VARIANT,
        )
        self.attach_receipt_button = ft.OutlinedButton(
            content="Replace receipt" if attached else "Attach receipt",
            icon=ft.Icons.ATTACH_FILE,
            on_click=self._attach_receipt,
        )
        self.remove_receipt_button = ft.OutlinedButton(
            content="Remove receipt",
            icon=ft.Icons.DELETE_OUTLINE,
            tooltip="Removes the link and the stored copy",
            visible=attached,
            on_click=self._remove_receipt,
        )
        self.receipt_section = ft.Column(
            [
                ft.Row(
                    [self.receipt_status, self.attach_receipt_button, self.remove_receipt_button],
                    spacing=8,
                    wrap=True,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                )
            ],
            visible=bool(tx and tx.id),
            spacing=4,
        )
        self._attach_dialog_open = False
        self.account_row = ft.Row(spacing=12)
        self.split_button = ft.TextButton(
            content="Split across categories",
            icon=ft.Icons.CALL_SPLIT,
            tooltip="Divide this amount between two or more categories",
            on_click=lambda _: self._start_split(),
        )
        self.split_list = ft.Column(spacing=8)
        self.split_remaining = ft.Text(size=fs(13), weight=ft.FontWeight.W_600)
        self.split_section = ft.Column(
            [
                ft.Text("Split", weight=ft.FontWeight.W_600),
                self.split_list,
                ft.Row(
                    [
                        ft.TextButton(content="Add split", icon=ft.Icons.ADD, on_click=lambda _: self._add_split_row()),
                        self.split_remaining,
                    ],
                    alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                ),
            ],
            spacing=8,
            visible=False,
        )
        if self.is_adjustment:
            self._setup_adjustment()
        else:
            self._load_categories(selected=tx.category_id if tx else None)
            if len(self.parts) > 1:
                for part in self.parts:
                    self._add_split_row(part.category_id, part.amount_cents)
            self._apply_type()

        self.dialog = ft.AlertDialog(
            modal=True,
            title=ft.Text("Edit Transaction" if tx else "New Transaction"),
            content=ft.Container(
                width=520,
                content=ft.Column(
                    [
                        self.adjustment_label if self.is_adjustment else self.type_toggle,
                        self.hint,
                        self.amount_row,
                        self.account_row,
                        self.category,
                        self.split_button,
                        self.split_section,
                        self.date,
                        self.description,
                        self.receipt_section,
                    ],
                    spacing=14,
                    tight=True,
                    horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
                ),
            ),
            scrollable=True,
            actions=[
                ft.TextButton(content="Cancel", on_click=lambda _: ctx.page.pop_dialog()),
                ft.FilledButton(content="Save", icon=ft.Icons.CHECK, on_click=self._save),
            ],
            actions_alignment=ft.MainAxisAlignment.END,
        )

    @staticmethod
    def _pick(options: list[ft.DropdownOption], wanted: int | None, fallback: str | None = None) -> str | None:
        keys = [o.key for o in options]
        if wanted is not None and str(wanted) in keys:
            return str(wanted)
        return fallback if fallback is not None else (keys[0] if keys else None)

    def open(self) -> None:
        self.ctx.page.show_dialog(self.dialog)

    def _open_converter(self, _: ft.Event | None = None) -> None:
        CurrencyConverterDialog(self.ctx, on_use=self._apply_usd_amount).open()

    def _apply_usd_amount(self, usd_cents: int) -> None:
        """Fill the amount field with a converted USD value; the ledger still stores USD."""
        self.amount.value = f"{usd_cents / 100:.2f}"
        self.amount.error = None
        try:
            self.amount.update()
        except RuntimeError:
            # Direct tests build the editor without a page; the value still matters.
            pass

    def _setup_adjustment(self) -> None:
        """A signed balance correction: no type toggle or category, just account/date/amount."""
        self.type_toggle.visible = False
        self.adjustment_label.visible = True
        self.hint.visible = False
        self.category.visible = False
        self.account_row.controls = [self.account]
        self.account.label = "Account"
        self.amount.keyboard_type = ft.KeyboardType.TEXT
        self.split_button.visible = False
        self.split_section.visible = False

    def _load_categories(self, selected: int | None = None) -> None:
        category_type = self.type.category_type
        categories = self.ctx.repo.list_categories(category_type) if category_type else []
        self.category.options = [ft.DropdownOption(key=str(c.id), text=c.name) for c in categories]
        self.category.value = self._pick(self.category.options, selected)
        keys = {option.key for option in self.category.options}
        for dropdown, _ in self.split_rows:
            dropdown.options = list(self.category.options)
            if dropdown.value not in keys:
                dropdown.value = None

    # ---------- split ----------
    @property
    def is_split(self) -> bool:
        return len(self.split_rows) > 1

    def _can_split(self) -> bool:
        """Debt and goal payments update other records, so they stay a single row."""
        linked = bool(self.tx and (self.tx.debt_id is not None or self.tx.goal_id is not None))
        return self.type.category_type is not None and not linked

    def _total_cents(self) -> int:
        try:
            return parse_money(self.amount.value)
        except ValueError:
            return 0

    @staticmethod
    def _cents(field: ft.TextField) -> int:
        try:
            return parse_money(field.value) if (field.value or "").strip() else 0
        except ValueError:
            return 0

    def _start_split(self) -> None:
        """Turn a single-category amount into two parts: the chosen category, and the rest."""
        selected = int(self.category.value) if self.category.value else None
        self._add_split_row(selected, self._total_cents())
        self._add_split_row()

    def _add_split_row(self, category_id: int | None = None, amount_cents: int | None = None) -> None:
        if amount_cents is None:
            # A new part starts with whatever is still unassigned.
            amount_cents = max(0, self._total_cents() - sum(self._cents(field) for _, field in self.split_rows))
        used = {dropdown.value for dropdown, _ in self.split_rows}
        value = str(category_id) if category_id is not None else next(
            (option.key for option in self.category.options if option.key not in used), None
        )
        dropdown = ft.Dropdown(label="Category", options=list(self.category.options), value=value, expand=True, dense=True)
        field = ft.TextField(
            label="Amount",
            value=f"{amount_cents / 100:.2f}" if amount_cents else "",
            keyboard_type=ft.KeyboardType.NUMBER,
            width=130,
            dense=True,
            text_align=ft.TextAlign.RIGHT,
            on_change=lambda _: self._refresh_split(),
            on_submit=self._save,
        )
        self.split_rows.append((dropdown, field))
        self._render_split()

    def _remove_split_row(self, row: tuple[ft.Dropdown, ft.TextField]) -> None:
        self.split_rows.remove(row)
        if len(self.split_rows) == 1:
            # One part left is an ordinary transaction again.
            [(dropdown, _)] = self.split_rows
            self.category.value = dropdown.value or self.category.value
            self.split_rows.clear()
        self._render_split()

    def _render_split(self) -> None:
        self.split_list.controls = [
            ft.Row(
                [
                    row[0],
                    row[1],
                    ft.IconButton(ft.Icons.CLOSE, tooltip="Remove this part", on_click=lambda _, r=row: self._remove_split_row(r)),
                ],
                spacing=8,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            )
            for row in self.split_rows
        ]
        allowed = self._can_split()
        self.split_section.visible = allowed and self.is_split
        self.split_button.visible = allowed and not self.is_split
        self.category.visible = self.type.category_type is not None and not self.is_split
        self._refresh_split()

    def _refresh_split(self) -> None:
        if not self.is_split:
            return
        left = self._total_cents() - sum(self._cents(field) for _, field in self.split_rows)
        if left == 0 and any(self._cents(field) == 0 for _, field in self.split_rows):
            self.split_remaining.value = "Enter an amount for each part"
            self.split_remaining.color = EXPENSE_COLOR
        elif left == 0 and self._total_cents() > 0:
            self.split_remaining.value = "Fully assigned"
            self.split_remaining.color = INCOME_COLOR
        else:
            self.split_remaining.value = (
                f"{format_money(left)} left to assign" if left > 0 else f"{format_money(-left)} over the amount"
            )
            self.split_remaining.color = EXPENSE_COLOR

    def _validate_split(self, total_cents: int | None) -> bool:
        """Every part needs a category of its own and an amount, and the parts must add up."""
        valid = True
        seen: set[str] = set()
        assigned = 0
        for dropdown, field in self.split_rows:
            dropdown.error_text = None
            field.error = None
            if not dropdown.value:
                dropdown.error_text = "Select a category"
                valid = False
            elif dropdown.value in seen:
                dropdown.error_text = "Already used above"
                valid = False
            seen.add(dropdown.value)
            try:
                assigned += parse_money(field.value)
            except ValueError as exc:
                field.error = str(exc)
                valid = False
        if valid and total_cents is not None and assigned != total_cents:
            self.amount.error = f"The parts add up to {format_money(assigned)}"
            valid = False
        return valid

    def _apply_type(self) -> None:
        is_transfer = self.type == TransactionType.TRANSFER
        if is_transfer:
            self.split_rows.clear()
        self._render_split()
        self.to_account.visible = is_transfer
        self.account_row.controls = [self.account, self.to_account] if is_transfer else [self.account]
        self.account.label = {
            TransactionType.EXPENSE: "Paid with",
            TransactionType.INCOME: "Deposited to",
            TransactionType.REFUND: "Refunded to",
            TransactionType.TRANSFER: "From account",
        }[self.type]
        self.hint.value = TYPE_HINTS[self.type]

    def _type_changed(self, e: ft.Event[ft.SegmentedButton]) -> None:
        self.type = TransactionType(e.control.selected[0])
        self._load_categories()
        self._apply_type()

    # ---------- receipt ----------
    def _attach_receipt(self, _: ft.Event | None = None) -> None:
        """Open the attachment dialog once; a second click while it is open is ignored."""
        if self.tx is None or self.tx.id is None or self._attach_dialog_open:
            return
        self._attach_dialog_open = True
        ReceiptAttachmentDialog(
            self.ctx,
            self.tx,
            on_changed=self._receipt_changed,
            on_close=self._attach_closed,
        ).open()

    def _attach_closed(self) -> None:
        self._attach_dialog_open = False

    def _receipt_changed(self, stored: str | None) -> None:
        if self.tx is not None:
            self.tx.receipt_path = stored
        attached = bool(stored)
        self.receipt_status.value = "Receipt attached" if attached else "No receipt attached"
        self.attach_receipt_button.content = "Replace receipt" if attached else "Attach receipt"
        self.remove_receipt_button.visible = attached
        if self._is_mounted():
            self.dialog.update()

    def _remove_receipt(self, _: ft.Event | None = None) -> None:
        if self.tx is None or self.tx.id is None:
            return
        try:
            self.ctx.service.remove_receipt(self.tx.id)
        except (RepositoryError, OSError) as exc:
            self.ctx.notify(str(exc), error=True)
            return
        self.ctx.notify("Receipt removed")
        self._receipt_changed(None)
        self.ctx.data_changed()

    def _is_mounted(self) -> bool:
        control: ft.Control | None = self.dialog
        while control is not None:
            if isinstance(control, ft.Page):
                return True
            control = control.parent
        return False

    def _save(self, _: ft.Event) -> None:
        valid = True
        try:
            amount = parse_signed_money(self.amount.value) if self.is_adjustment else parse_money(self.amount.value)
            self.amount.error = None
        except ValueError as exc:
            self.amount.error = str(exc)
            valid = False
        try:
            occurred = parse_date(self.date.value)
            self.date.error = None
        except ValueError as exc:
            self.date.error = str(exc)
            valid = False
        is_transfer = self.type == TransactionType.TRANSFER
        is_adjustment = self.type == TransactionType.ADJUSTMENT
        if not self.account.value:
            self.account.error_text = "Select an account (create one on the Accounts page)"
            valid = False
        else:
            self.account.error_text = None
        self.to_account.error_text = None
        if is_adjustment:
            self.category.error_text = None
        elif is_transfer:
            if not self.to_account.value or self.to_account.value == self.account.value:
                self.to_account.error_text = "Choose a different account"
                valid = False
        elif self.is_split:
            self.category.error_text = None
            valid = self._validate_split(amount if self.amount.error is None else None) and valid
        elif not self.category.value:
            self.category.error_text = "Select a category (create one on the Categories page)"
            valid = False
        else:
            self.category.error_text = None
        if not valid:
            self.dialog.update()
            return

        was_split = len(self.parts) > 1
        try:
            if self.is_split or was_split:
                # Parts are ordinary rows sharing a group, so they are replaced as a set.
                shares = (
                    [(int(dropdown.value), parse_money(field.value)) for dropdown, field in self.split_rows]
                    if self.is_split
                    else [(int(self.category.value), amount)]
                )
                origin = self.parts[0] if self.parts else None
                receipt = next((part.receipt_path for part in self.parts if part.receipt_path), None)
                parts = [
                    Transaction(
                        amount_cents=cents,
                        type=self.type,
                        category_id=category_id,
                        occurred_on=occurred,
                        description=self.description.value or "",
                        account_id=int(self.account.value),
                        statement_id=origin.statement_id if origin else None,
                        import_ref=origin.import_ref if origin else None,
                        source=origin.source if origin else "manual",
                        receipt_path=receipt if index == 0 else None,
                        confirmation_number=origin.confirmation_number if origin and index == 0 else None,
                    )
                    for index, (category_id, cents) in enumerate(shares)
                ]
                self.ctx.repo.save_split(parts, replace_ids=[part.id for part in self.parts])
            else:
                tx = Transaction(
                    id=self.tx.id if self.tx else None,
                    amount_cents=amount,
                    type=self.type,
                    category_id=None if (is_transfer or is_adjustment) else int(self.category.value),
                    occurred_on=occurred,
                    description=self.description.value or "",
                    account_id=int(self.account.value),
                    transfer_account_id=int(self.to_account.value) if is_transfer else None,
                    goal_id=self.tx.goal_id if self.tx else None,
                    debt_id=self.tx.debt_id if self.tx else None,
                )
                if tx.id:
                    self.ctx.repo.update_transaction(tx)
                else:
                    self.ctx.repo.add_transaction(tx)
        except RepositoryError as exc:
            self.ctx.notify(str(exc), error=True)
            return
        self.ctx.page.pop_dialog()
        self.ctx.notify("Transaction updated" if self.tx else "Transaction added")
        self.ctx.data_changed()
