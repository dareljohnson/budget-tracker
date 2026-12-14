"""UI logic tests: drive the editors with real Flet controls against an in-memory page stub."""

import asyncio
import tempfile
import unittest
import unittest.mock
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

from statement_fixture import make_statement_pdf

try:
    import flet as ft
except ImportError:  # pragma: no cover - UI tests need Flet installed
    ft = None

from budget_tracker.db import connect
from budget_tracker.models import (
    Account,
    AccountKind,
    Bill,
    BillFrequency,
    CategoryTotal,
    Statement,
    Transaction,
    TransactionType,
)
from budget_tracker.repository import Repository, RepositoryError
from budget_tracker.services import BudgetService


class _PageStub:
    def __init__(self) -> None:
        self.overlay: list = []

    def show_dialog(self, control) -> None:
        self.overlay.append(control)

    def pop_dialog(self) -> None:
        dialogs = [c for c in self.overlay if isinstance(c, ft.AlertDialog)]
        if dialogs:
            self.overlay.remove(dialogs[-1])

    def update(self, *_) -> None:
        pass

    @property
    def open_dialogs(self) -> list:
        return [c for c in self.overlay if isinstance(c, ft.AlertDialog)]

    @property
    def errors(self) -> list[str]:
        from budget_tracker.ui.theme import INCOME_COLOR

        return [
            c.content.value
            for c in self.overlay
            if isinstance(c, ft.SnackBar) and c.bgcolor != INCOME_COLOR
        ]


def _event(**attrs) -> SimpleNamespace:
    return SimpleNamespace(control=SimpleNamespace(**attrs))


@unittest.skipIf(ft is None, "flet is not installed")
class TestEditors(unittest.TestCase):
    def setUp(self) -> None:
        from budget_tracker.ui.context import AppContext

        self.repo = Repository(connect(":memory:"))
        self.page = _PageStub()
        self.ctx = AppContext(page=self.page, repo=self.repo, service=BudgetService(self.repo))
        self.accts = {a.name: a for a in self.repo.list_accounts()}

    def tearDown(self) -> None:
        self.repo.close()

    def _editor(self, **kwargs):
        from budget_tracker.ui.views.transactions import TransactionEditor

        editor = TransactionEditor(self.ctx, kwargs.pop("tx", None), **kwargs)
        editor.open()
        return editor

    def _import_row(self, type_: TransactionType, cents: int, day: int, description: str,
                    *, duplicate: bool = False) -> "object":
        from budget_tracker.statements.model import ImportRow

        category_type = type_.category_type or TransactionType.EXPENSE
        category = self.repo.list_categories(category_type)[0]
        account = self.accts["Checking"]
        return ImportRow(
            transaction=Transaction(
                cents, type_, category.id, date(2026, 9, day), description,
                account_id=account.id,
            ),
            duplicate=duplicate,
            direction="income" if type_ is TransactionType.INCOME else "expense",
        )

    def _import_dialog(self, rows: list):
        from budget_tracker.statements.model import ImportPreview
        from budget_tracker.ui.views.statement_import import StatementImportDialog

        account = self.accts["Checking"]
        statement = Statement(
            account_id=account.id,
            institution="Regions Bank",
            account_label="62+ LIFEGREEN CHECKING",
            period_start=date(2026, 9, 16),
            period_end=date(2026, 10, 15),
            beginning_cents=100_000,
            deposits_cents=50_000,
            withdrawals_cents=30_000,
            fees_cents=1_000,
            ending_cents=119_000,
            file_sha256="c" * 64,
        )
        dialog = StatementImportDialog(self.ctx)
        dialog.account.value = str(account.id)
        dialog._install_preview(ImportPreview(statement=statement, account_id=account.id, rows=rows))
        return dialog

    def _widget_for(self, dialog, description: str):
        return next(
            widgets for widgets in dialog._row_widgets
            if widgets.row.transaction.description == description
        )

    def _set_opening(self, account_id: int, cents: int) -> None:
        account = self.repo.get_account(account_id)
        account.opening_balance_cents = cents
        self.repo.update_account(account)

    def test_statement_import_dialog_commits_only_included_rows(self):
        dialog = self._import_dialog([
            self._import_row(TransactionType.EXPENSE, 2_000, 20, "Groceries"),
            self._import_row(TransactionType.EXPENSE, 3_000, 25, "Rent"),
        ])
        groceries = self._widget_for(dialog, "Groceries")
        groceries.include.value = False
        dialog._row_toggled(groceries)

        with unittest.mock.patch.object(self.ctx.service, "commit_import") as commit:
            commit.return_value = dialog.preview.statement
            dialog._commit(None)

        payload = commit.call_args.args[1]
        self.assertEqual([row.transaction.description for row in payload], ["Rent"])
        self.assertEqual(len(self.repo.list_transactions()), 0)

    def test_statement_import_dialog_bulk_category_applies_to_selected_rows(self):
        dialog = self._import_dialog([
            self._import_row(TransactionType.EXPENSE, 2_000, 20, "Groceries"),
            self._import_row(TransactionType.EXPENSE, 3_000, 25, "Rent"),
            self._import_row(TransactionType.INCOME, 4_000, 2, "Payroll"),
        ])
        category = next(c for c in self.repo.list_categories(TransactionType.EXPENSE) if c.name == "Groceries")
        dialog.apply_category.value = str(category.id)
        dialog._apply_category(None)

        self.assertEqual(
            [self._widget_for(dialog, name).row.transaction.category_id for name in ("Groceries", "Rent")],
            [category.id, category.id],
        )
        self.assertNotEqual(self._widget_for(dialog, "Payroll").row.transaction.category_id, category.id)

    def test_statement_import_dialog_flags_duplicates_for_user_choice(self):
        dialog = self._import_dialog([
            self._import_row(TransactionType.EXPENSE, 2_000, 20, "Groceries", duplicate=True),
        ])
        duplicate = self._widget_for(dialog, "Groceries")
        self.assertFalse(duplicate.include.value)
        self.assertFalse(duplicate.row.include)
        row_container = dialog.rows_column.controls[1]
        row = row_container.content.controls[0]
        self.assertIn("Duplicate", str(row.controls[-1].content.value))

        # The user may deliberately include a duplicate; only then is it part of the payload.
        duplicate.include.value = True
        dialog._row_toggled(duplicate)
        with unittest.mock.patch.object(self.ctx.service, "commit_import") as commit:
            commit.return_value = dialog.preview.statement
            dialog._commit(None)
        self.assertEqual([row.transaction.description for row in commit.call_args.args[1]], ["Groceries"])

    def test_refund_on_card_then_pay_card_from_accounts_view(self):
        from budget_tracker.ui.views.accounts import AccountsView

        card_id = str(self.accts["Credit Card"].id)
        for type_, amount in (("expense", "120"), ("refund", "20")):
            editor = self._editor()
            editor._type_changed(_event(selected=[type_]))
            self.assertTrue(editor.category.visible)
            self.assertFalse(editor.to_account.visible)
            editor.amount.value = amount
            editor.account.value = card_id
            editor._save(None)
        self.assertEqual(self.page.errors, [])
        self.assertEqual(self.page.open_dialogs, [])

        view = AccountsView(self.ctx)
        [card] = [b for b in self.repo.account_balances() if b.account.kind.is_liability]
        view._pay_card(card)
        [dialog] = self.page.open_dialogs
        _, _, amount_row, account_row, category, *_ = dialog.content.content.controls
        amount = amount_row.controls[0]
        from_account, to_account = account_row.controls
        self.assertEqual((amount.value, from_account.label), ("100.00", "From account"))
        self.assertEqual(to_account.value, str(card.account.id))
        self.assertTrue(to_account.visible)
        self.assertFalse(category.visible)
        dialog.actions[-1].on_click(None)
        self.assertEqual(self.page.errors, [])
        self.assertEqual(self.page.open_dialogs, [])

        balances = {b.account.name: b.balance_cents for b in self.repo.account_balances()}
        self.assertEqual((balances["Credit Card"], balances["Checking"]), (0, -10000))
        self.assertEqual(self.repo.summary(self.ctx.service.current_month()).expense_cents, 10000)

    def test_edit_transfer_restores_accounts(self):
        tx = self.repo.add_transaction(
            Transaction(
                500, TransactionType.TRANSFER, None, date.today(),
                account_id=self.accts["Checking"].id, transfer_account_id=self.accts["Cash"].id,
            )
        )
        editor = self._editor(tx=tx)
        self.assertEqual(editor.account.value, str(self.accts["Checking"].id))
        self.assertEqual(editor.to_account.value, str(self.accts["Cash"].id))
        self.assertTrue(editor.to_account.visible)

    def test_card_account_opening_balance_is_entered_as_amount_owed(self):
        from budget_tracker.ui.views.accounts import AccountEditor

        editor = AccountEditor(self.ctx, None)
        editor.open()
        editor.name.value = "Visa"
        editor._kind_changed(_event(value="credit_card"))
        self.assertEqual(editor.opening.label, "Amount currently owed")
        editor.opening.value = "250"
        editor._save(None)
        visa = next(a for a in self.repo.list_accounts() if a.name == "Visa")
        self.assertEqual(visa.opening_balance_cents, -25000)
        self.assertEqual(AccountEditor(self.ctx, visa).opening.value, "250.00")

    def test_account_editor_preserves_number_last4_when_renaming(self):
        """Regression: editing an account must never drop its stored account suffix."""
        from budget_tracker.ui.views.accounts import AccountEditor

        account = self.repo.add_account(Account("Joint", AccountKind.CHECKING, number_last4="3060"))
        editor = AccountEditor(self.ctx, self.repo.get_account(account.id))
        editor.open()
        self.assertEqual(editor.number_last4.value, "3060")

        editor.name.value = "Joint (renamed)"
        editor._save(None)

        self.assertEqual(self.page.errors, [])
        self.assertEqual(self.page.open_dialogs, [])
        saved = self.repo.get_account(account.id)
        self.assertEqual((saved.name, saved.number_last4), ("Joint (renamed)", "3060"))

    def test_account_editor_validates_and_saves_last_digits(self):
        from budget_tracker.ui.views.accounts import AccountEditor

        editor = AccountEditor(self.ctx, None)
        editor.open()
        editor.name.value = "Visa"
        editor.number_last4.value = "12a4"
        with unittest.mock.patch.object(type(editor.dialog), "update"):
            editor._save(None)
        self.assertEqual(editor.number_last4.error, "Digits only")
        self.assertIsNone(next((a for a in self.repo.list_accounts() if a.name == "Visa"), None))

        editor.number_last4.value = "060"
        editor._save(None)
        self.assertEqual(self.page.errors, [])
        self.assertEqual(next((a for a in self.repo.list_accounts() if a.name == "Visa"), None).number_last4, "060")

    def test_account_editor_rejects_non_ascii_last_digits(self):
        from budget_tracker.ui.views.accounts import AccountEditor

        editor = AccountEditor(self.ctx, None)
        editor.open()
        editor.name.value = "Visa"
        editor.number_last4.value = "٠٦٠"
        with unittest.mock.patch.object(type(editor.dialog), "update"):
            editor._save(None)
        self.assertEqual(editor.number_last4.error, "Digits only")
        self.assertIsNone(next((a for a in self.repo.list_accounts() if a.name == "Visa"), None))

    def test_balance_check_adjustment_resolves_and_records_history(self):
        from budget_tracker.ui.views.reconcile import BalanceCheckDialog

        self.repo.add_transaction(
            Transaction(5000, TransactionType.INCOME, self.repo.list_categories(TransactionType.INCOME)[0].id,
                        date(2026, 10, 1), "pay", account_id=self.accts["Checking"].id)
        )
        dialog = BalanceCheckDialog(self.ctx, self.accts["Checking"])
        dialog.open()
        dialog.date.value = "2026-10-05"
        dialog.stated.value = "45"
        dialog.note.value = "bank app"
        dialog._save(None)

        self.assertEqual((self.page.errors, self.page.open_dialogs), ([], [dialog.dialog]))
        self.assertTrue(dialog.result.visible)
        self.assertEqual(
            (dialog.computed_value.value, dialog.stated_value.value, dialog.difference_value.value),
            ("$50.00", "$45.00", "$5.00"),
        )
        self.assertTrue(dialog.adjust_row.visible)
        self.assertEqual(dialog.adjustment.value, "-5.00")
        self.assertEqual(dialog.adjustment.label, "Correction to ledger")
        self.assertIn("added to the ledger balance", dialog.adjustment.hint_text.lower())
        self.assertEqual(dialog.result.controls[2].controls[0].value, "Difference (ledger - statement)")

        dialog._adjust(None)
        self.assertFalse(dialog.adjust_row.visible)
        self.assertEqual((dialog.computed_value.value, dialog.difference_value.value), ("$45.00", "$0.00"))
        records = self.repo.list_reconciliations(self.accts["Checking"].id)
        self.assertEqual([r.difference_cents for r in records], [0, 500])
        self.assertEqual({b.account.name: b.balance_cents for b in self.repo.account_balances()}["Checking"], 4500)
        self.assertEqual(self.repo.summary("2026-10").expense_cents, 0)

    def test_balance_check_liability_uses_positive_amount_owed(self):
        from budget_tracker.ui.views.reconcile import BalanceCheckDialog

        self.repo.add_transaction(
            Transaction(25000, TransactionType.EXPENSE, self.repo.list_categories(TransactionType.EXPENSE)[0].id,
                        date(2026, 10, 1), "shopping", account_id=self.accts["Credit Card"].id)
        )
        dialog = BalanceCheckDialog(self.ctx, self.accts["Credit Card"])
        dialog.open()
        self.assertEqual(dialog.stated.label, "Amount owed")
        dialog.date.value = "2026-10-05"
        dialog.stated.value = "240"
        dialog._save(None)

        self.assertEqual(
            (dialog.computed_value.value, dialog.stated_value.value, dialog.difference_value.value),
            ("$250.00", "$240.00", "$10.00"),
        )
        self.assertEqual(dialog.adjustment.value, "10.00")
        self.assertEqual(self.repo.list_reconciliations(self.accts["Credit Card"].id)[0].stated_cents, -24000)

        dialog._adjust(None)
        self.assertFalse(dialog.adjust_row.visible)
        self.assertEqual({b.account.name: b.balance_cents for b in self.repo.account_balances()}["Credit Card"], -24000)
        newest = self.repo.list_reconciliations(self.accts["Credit Card"].id)[0]
        self.assertEqual((newest.stated_cents, newest.computed_cents, newest.difference_cents), (-24000, -24000, 0))

    def test_balance_check_rejects_blank_stated_and_accepts_a_credit(self):
        from budget_tracker.ui.views.reconcile import BalanceCheckDialog

        dialog = BalanceCheckDialog(self.ctx, self.accts["Credit Card"])
        dialog.open()
        dialog.date.value = "2026-10-05"
        with unittest.mock.patch.object(type(dialog.dialog), "update"):
            dialog.stated.value = ""
            dialog._save(None)
            self.assertEqual(dialog.stated.error, "Enter the stated balance")
            self.assertEqual(self.repo.list_reconciliations(self.accts["Credit Card"].id), [])

            # A negative amount owed is a card in credit, not an input error.
            dialog.stated.value = "-10"
            dialog._save(None)
        self.assertIsNone(dialog.stated.error)
        [reconciliation] = self.repo.list_reconciliations(self.accts["Credit Card"].id)
        self.assertEqual((reconciliation.stated_cents, reconciliation.computed_cents), (1_000, 0))

    def test_deposit_retyped_as_transfer_credits_statement_account(self):
        """A deposit retyped as a transfer must add money to the statement account.

        The ledger debits ``account_id`` and credits ``transfer_account_id``, so an income-origin
        transfer is oriented counterparty -> statement account, the opposite of an expense transfer.
        """
        from budget_tracker.ui.views.statement_import import StatementImportDialog

        checking = self.accts["Checking"]
        cash = self.accts["Cash"]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "statement.pdf"
            make_statement_pdf(path)
            preview = self.ctx.service.prepare_import(path, checking.id)
        dialog = StatementImportDialog(self.ctx)
        dialog._path = path
        dialog.account.value = str(checking.id)
        dialog._install_preview(preview)
        # Isolate the transfer: include only the $300 payroll deposit and do not set an opening balance.
        deposit = next(
            widgets
            for widgets in dialog._row_widgets
            if widgets.row.transaction.type is TransactionType.INCOME
            and widgets.row.transaction.amount_cents == 30_000
        )
        for widgets in dialog._row_widgets:
            widgets.include.value = widgets is deposit
            dialog._row_toggled(widgets)
        dialog.opening_balance.value = False

        deposit.type_dd.value = TransactionType.TRANSFER.value
        dialog._type_changed(deposit)
        self.assertEqual(deposit.destination_dd.label, "From account")
        deposit.destination_dd.value = str(cash.id)
        dialog._destination_changed(deposit)

        dialog._commit(None)
        self.assertEqual(self.page.errors, [])
        balances = {b.account.name: b.balance_cents for b in self.repo.account_balances()}
        self.assertEqual(balances["Checking"], 30_000)
        self.assertEqual(balances["Cash"], -30_000)
        [imported] = self.repo.list_transactions(account_id=cash.id)
        self.assertEqual(
            (imported.account_id, imported.transfer_account_id),
            (cash.id, checking.id),
        )

    def test_statement_import_dialog_confirms_account_switch_after_edits(self):
        dialog = self._import_dialog([self._import_row(TransactionType.EXPENSE, 2_000, 20, "Groceries")])
        dialog._path = Path("unused.pdf")
        widgets = self._widget_for(dialog, "Groceries")
        other = next(c for c in self.repo.list_categories(TransactionType.EXPENSE) if c.id != widgets.row.transaction.category_id)
        widgets.category_dd.value = str(other.id)
        dialog._category_changed(widgets)

        dialog.account.value = str(self.accts["Cash"].id)
        asyncio.run(dialog._account_changed(None))
        [confirm] = self.page.open_dialogs
        self.assertEqual(confirm.title.value, "Discard row changes?")
        confirm.actions[0].on_click(None)
        self.assertEqual(dialog.account.value, str(self.accts["Checking"].id))

        dialog.account.value = str(self.accts["Cash"].id)
        with unittest.mock.patch.object(dialog, "_load_for_account") as load:
            asyncio.run(dialog._account_changed(None))
            [confirm] = self.page.open_dialogs
            asyncio.run(confirm.actions[1].on_click(None))
        load.assert_called_once_with(self.accts["Cash"].id)

    def test_balance_check_adjustment_refreshes_when_follow_up_check_fails(self):
        from budget_tracker.ui.views.reconcile import BalanceCheckDialog

        dialog = BalanceCheckDialog(self.ctx, self.accts["Checking"])
        dialog.open()
        dialog.date.value = "2026-10-05"
        dialog.stated.value = "45"
        with unittest.mock.patch.object(type(dialog.dialog), "update"):
            dialog._save(None)
        dialog.adjustment.value = "-5.00"
        changes: list[bool] = []
        self.ctx.on_data_changed(lambda: changes.append(True))
        with unittest.mock.patch.object(
            self.ctx.service, "check_balance", side_effect=RepositoryError("follow-up failed")
        ):
            dialog._adjust(None)

        self.assertEqual(changes, [True])
        self.assertEqual(
            self.page.errors,
            ["The adjustment was recorded, but the follow-up balance check failed: follow-up failed"],
        )
        self.assertEqual(
            {b.account.name: b.balance_cents for b in self.repo.account_balances()}["Checking"], -500
        )
        self.assertTrue(dialog.adjust_button.disabled)

        # A failed recheck must not offer the same correction again.
        adjustments = self.repo.list_transactions(type_=TransactionType.ADJUSTMENT)
        self.assertEqual(len(adjustments), 1)
        dialog.adjustment.value = "-5.00"
        with unittest.mock.patch.object(self.ctx.service, "adjust_balance") as adjust:
            dialog._adjust(None)
        adjust.assert_not_called()
        self.assertEqual(len(self.repo.list_transactions(type_=TransactionType.ADJUSTMENT)), 1)
        self.assertEqual(
            self.page.errors[-1], "An adjustment was already recorded for this balance check"
        )

    def test_projection_uses_only_included_rows(self):
        self._set_opening(self.accts["Checking"].id, 100_000)
        dialog = self._import_dialog([
            self._import_row(TransactionType.INCOME, 50_000, 20, "Payroll"),
            self._import_row(TransactionType.EXPENSE, 30_000, 25, "Rent"),
            self._import_row(TransactionType.EXPENSE, 1_000, 30, "Fee"),
        ])
        self.assertEqual(dialog.projection_difference.value, "$0.00")

        payroll = self._widget_for(dialog, "Payroll")
        payroll.include.value = False
        dialog._row_toggled(payroll)
        self.assertEqual(dialog.projection_difference.value, "-$500.00")

    def test_projection_includes_activity_inside_the_period(self):
        self._set_opening(self.accts["Checking"].id, 100_000)
        groceries = next(c for c in self.repo.list_categories(TransactionType.EXPENSE) if c.name == "Groceries")
        self.repo.add_transaction(Transaction(
            5_000, TransactionType.EXPENSE, groceries.id, date(2026, 9, 18), "Manual",
            account_id=self.accts["Checking"].id,
        ))
        dialog = self._import_dialog([
            self._import_row(TransactionType.INCOME, 50_000, 20, "Payroll"),
            self._import_row(TransactionType.EXPENSE, 30_000, 25, "Rent"),
            self._import_row(TransactionType.EXPENSE, 1_000, 30, "Fee"),
        ])
        self.assertEqual(dialog.projection_difference.value, "-$50.00")

    def test_projection_credits_statement_account_for_income_origin_transfer(self):
        self._set_opening(self.accts["Checking"].id, 100_000)
        dialog = self._import_dialog([self._import_row(TransactionType.INCOME, 50_000, 20, "Payroll")])
        payroll = self._widget_for(dialog, "Payroll")
        payroll.type_dd.value = TransactionType.TRANSFER.value
        dialog._type_changed(payroll)
        payroll.destination_dd.value = str(self.accts["Cash"].id)
        dialog._destination_changed(payroll)

        # +50000 effect: the statement account is the credited side of the income-origin transfer.
        self.assertEqual(dialog.projection_difference.value, "+$310.00")

    def test_import_result_uses_the_imports_own_reconciliation(self):
        checking = self.accts["Checking"]
        newer = self.ctx.service.check_balance(checking.id, date(2026, 12, 1), 0)
        dialog = self._import_dialog([self._import_row(TransactionType.INCOME, 19_000, 20, "Payroll")])
        dialog.opening_balance.value = False
        with unittest.mock.patch(
            "budget_tracker.ui.views.statement_import.ImportResultDialog"
        ) as result_cls:
            dialog._commit(None)

        self.assertEqual(self.page.errors, [])
        self.assertIs(self.ctx.service.last_reconciliation(checking.id).id, newer.id)
        imported_id = dialog.preview.statement.id
        self.assertIsNotNone(imported_id)
        passed = result_cls.call_args.args[2]
        self.assertEqual(passed.statement_id, imported_id)
        self.assertEqual(passed.as_of, date(2026, 10, 15))
        self.assertEqual(self.repo.reconciliation_for_statement(imported_id).id, passed.id)

    def test_import_dialog_maps_read_error_to_message(self):
        from budget_tracker.statements.model import StatementReadError
        from budget_tracker.ui.views.statement_import import _notify_parse_error

        _notify_parse_error(self.ctx, StatementReadError("library detail"))
        self.assertEqual(self.page.errors, ["Could not read this file. Nothing was imported."])

    def test_parse_error_copy_is_generalized(self):
        from budget_tracker.statements.model import UnsupportedStatementError
        from budget_tracker.ui.views.statement_import import _notify_parse_error

        with unittest.mock.patch.object(self.ctx, "notify") as notify:
            _notify_parse_error(self.ctx, UnsupportedStatementError("no summary"))
        message = notify.call_args.args[0]
        self.assertNotIn("Regions", message)
        self.assertIn("statement", message.lower())

    def test_parse_error_copy_distinguishes_out_of_scope_statements(self):
        from budget_tracker.statements.model import UnsupportedStatementError
        from budget_tracker.ui.views.statement_import import _notify_parse_error

        with unittest.mock.patch.object(self.ctx, "notify") as notify:
            _notify_parse_error(
                self.ctx, UnsupportedStatementError("Credit card statements are not supported")
            )
        self.assertIn("credit card", notify.call_args.args[0].lower())

        with unittest.mock.patch.object(self.ctx, "notify") as notify:
            _notify_parse_error(
                self.ctx, UnsupportedStatementError("Only US dollar statements are supported")
            )
        message = notify.call_args.args[0]
        self.assertIn("US dollar", message)
        self.assertNotIn("Regions", message)

    def test_parse_error_copy_names_missing_ocr_engine(self):
        """Use the parser's real message so rewording it fails this test, not production."""
        from budget_tracker.statements import load_statement
        from budget_tracker.statements.model import UnsupportedStatementError
        from budget_tracker.ui.views.statement_import import _notify_parse_error

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "statement.png"
            path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
            with unittest.mock.patch(
                "budget_tracker.statements.ocr_available", return_value=False
            ):
                with self.assertRaises(UnsupportedStatementError) as raised:
                    load_statement(path)

        with unittest.mock.patch.object(self.ctx, "notify") as notify:
            _notify_parse_error(self.ctx, raised.exception)
        self.assertIn("OCR", notify.call_args.args[0])

    def test_ocr_preview_shows_badge(self):
        from budget_tracker.statements.model import ImportPreview

        rows = [self._import_row(TransactionType.EXPENSE, 2_000, 20, "Groceries")]
        dialog = self._import_dialog(rows)
        self.assertFalse(dialog.ocr_badge.visible)          # text preview: hidden
        dialog._install_preview(ImportPreview(
            statement=dialog.preview.statement, account_id=dialog.preview.account_id,
            rows=rows, source="ocr"))
        self.assertTrue(dialog.ocr_badge.visible)
        self.assertIn(dialog.ocr_badge, dialog.summary_holder.controls)

    def test_all_reparse_paths_are_async(self):
        import inspect

        from budget_tracker.ui.views.statement_import import StatementImportDialog

        self.assertTrue(inspect.iscoroutinefunction(StatementImportDialog._load_for_account))
        self.assertTrue(inspect.iscoroutinefunction(StatementImportDialog._account_changed))

    def test_views_render(self):
        from budget_tracker.ui.views.accounts import AccountsView
        from budget_tracker.ui.views.dashboard import DashboardView
        from budget_tracker.ui.views.transactions import TransactionsView

        self.repo.add_transaction(
            Transaction(
                500, TransactionType.TRANSFER, None, date.today(),
                account_id=self.accts["Checking"].id, transfer_account_id=self.accts["Cash"].id,
            )
        )
        for view_type in (DashboardView, TransactionsView, AccountsView):
            self.assertIsNotNone(view_type(self.ctx).control)

    def test_bill_editor_creates_card_payment_and_mark_paid_uses_balance_owed(self):
        from budget_tracker.ui.views.bills import BillEditor, BillsView, MarkPaidDialog

        self.repo.add_transaction(
            Transaction(4500, TransactionType.EXPENSE, self.repo.list_categories(TransactionType.EXPENSE)[0].id, date.today(),
                        account_id=self.accts["Credit Card"].id)
        )
        editor = BillEditor(self.ctx, None)
        editor.open()
        editor._kind_changed(_event(selected=["card"]))
        self.assertTrue(editor.pay_to.visible)
        self.assertFalse(editor.category.visible)
        self.assertEqual(editor.account.value, str(self.accts["Checking"].id))
        self.assertEqual(editor.pay_to.value, str(self.accts["Credit Card"].id))
        editor.name.value = "Visa payment"
        editor.amount.value = ""
        editor._save(None)
        self.assertEqual((self.page.errors, self.page.open_dialogs), ([], []))
        [bill] = self.repo.list_bills()
        self.assertTrue(bill.is_card_payment)
        self.assertEqual(bill.amount_cents, 0)

        view = BillsView(self.ctx)
        self.assertEqual(view.stats.controls[1].content.controls[0].controls[1].value, "1")
        dialog = MarkPaidDialog(self.ctx, bill)
        dialog.open()
        self.assertEqual(dialog.amount.value, "45.00")
        self.assertNotIn(str(self.accts["Credit Card"].id), [o.key for o in dialog.account.options])
        dialog.confirmation.value = "  CONF-4471  "
        dialog._save(None)
        self.assertEqual((self.page.errors, self.page.open_dialogs), ([], []))
        balances = {b.account.name: b.balance_cents for b in self.repo.account_balances()}
        self.assertEqual((balances["Credit Card"], balances["Checking"]), (0, -4500))
        self.assertEqual(self.repo.get_bill(bill.id).next_due.month, (date.today().month % 12) + 1)
        [payment] = [
            tx for tx in self.repo.list_transactions() if tx.type is TransactionType.TRANSFER
        ]
        self.assertEqual(payment.confirmation_number, "CONF-4471")

    def test_transactions_month_filter_follows_the_current_month_until_touched(self):
        from budget_tracker.ui.views.transactions import TransactionsView

        view = TransactionsView(self.ctx)
        view.month_filter.value = "2025-01"
        view.refresh()
        self.assertEqual(view.month_filter.value, self.ctx.service.current_month())

        view.month_filter.value = "2025-01"
        view._month_touched = True
        view.refresh()
        self.assertEqual(view.month_filter.value, "2025-01")

    def test_transactions_search_and_filters_are_pinned(self):
        from budget_tracker.main import _pinned_page
        from budget_tracker.ui.views.transactions import TransactionsView

        view = TransactionsView(self.ctx)
        self.assertEqual(view.control._pinned_count, 2)
        page = _pinned_page(view.control)
        self.assertIs(page.controls[1], view.control.controls[1])
        self.assertEqual(page.controls[2].scroll, ft.ScrollMode.AUTO)
        self.assertEqual(page.controls[2].controls, [view.control.controls[2]])

    def test_transaction_subtitle_shows_the_confirmation_number(self):
        from budget_tracker.ui.components import _transaction_subtitle

        tx = Transaction(
            4500,
            TransactionType.TRANSFER,
            None,
            date(2026, 11, 4),
            "Visa payment",
            account_id=self.accts["Checking"].id,
            transfer_account_id=self.accts["Credit Card"].id,
            confirmation_number="CONF-4471",
        )
        self.assertIn("Confirmation CONF-4471", _transaction_subtitle(tx))

    def test_bill_editor_validation_and_startup_alert(self):
        from budget_tracker.main import show_due_bills_alert
        from budget_tracker.ui.views.bills import BillEditor
        from budget_tracker.ui.views.dashboard import DashboardView

        editor = BillEditor(self.ctx, None)
        editor.open()
        with unittest.mock.patch.object(type(editor.dialog), "update"):
            editor._save(None)
        self.assertEqual(editor.name.error, "Name is required")
        self.assertIsNotNone(editor.amount.error)
        self.assertEqual(editor.category.error_text, "Required")
        self.assertFalse(self.repo.list_bills())
        self.assertFalse(show_due_bills_alert(self.ctx, lambda: None))

        editor.name.value = "Internet"
        editor.amount.value = "60"
        editor.category.value = editor.category.options[0].key
        editor._save(None)
        self.assertEqual((self.page.errors, self.page.open_dialogs), ([], []))
        self.assertIsNotNone(DashboardView(self.ctx).control)

        opened = []
        self.assertTrue(show_due_bills_alert(self.ctx, lambda: opened.append(True)))
        [alert] = self.page.open_dialogs
        alert.actions[-1].on_click(None)
        self.assertEqual((opened, self.page.open_dialogs), ([True], []))

    def test_bill_editor_offers_biweekly_and_semimonthly_schedules(self):
        from budget_tracker.ui.views.bills import BillEditor, monthly_equivalent

        editor = BillEditor(self.ctx, None)
        keys = [option.key for option in editor.frequency.options]
        self.assertIn(BillFrequency.BIWEEKLY.value, keys)
        self.assertIn(BillFrequency.SEMIMONTHLY.value, keys)
        self.assertFalse(editor.second_day.visible)

        editor.frequency.value = BillFrequency.SEMIMONTHLY.value
        editor._frequency_changed(_event(value=BillFrequency.SEMIMONTHLY.value))
        self.assertTrue(editor.second_day.visible)
        editor.name.value = "Rent twice"
        editor.amount.value = "1000"
        editor.next_due.value = "2026-11-01"
        editor.second_day.value = "15"
        editor.category.value = str(
            self.repo.list_categories(TransactionType.EXPENSE)[0].id
        )
        editor._save(None)

        bill = next(b for b in self.repo.list_bills() if b.name == "Rent twice")
        self.assertEqual(
            (bill.frequency, bill.anchor_day, bill.second_day),
            (BillFrequency.SEMIMONTHLY, 1, 15),
        )
        self.assertEqual(monthly_equivalent(bill), 200_000)
        biweekly = Bill(
            "Gym", 10_000, BillFrequency.BIWEEKLY, date(2026, 11, 1),
            self.accts["Checking"].id, category_id=bill.category_id,
        )
        self.assertEqual(monthly_equivalent(biweekly), round(10_000 * 26 / 12))

    def test_bill_editor_requires_a_distinct_semimonthly_day(self):
        from budget_tracker.ui.views.bills import BillEditor

        editor = BillEditor(self.ctx, None)
        editor.name.value = "Rent twice"
        editor.amount.value = "1000"
        editor.frequency.value = BillFrequency.SEMIMONTHLY.value
        editor.next_due.value = "2026-11-01"
        editor.second_day.value = "1"
        editor.category.value = str(
            self.repo.list_categories(TransactionType.EXPENSE)[0].id
        )
        with unittest.mock.patch.object(type(editor.dialog), "update"):
            editor._save(None)
        self.assertEqual(editor.second_day.error, "The two days must be different")
        self.assertFalse(self.repo.list_bills())

    def test_bills_search_filters_and_stays_pinned(self):
        from budget_tracker.ui.views.bills import BillsView

        category = self.repo.list_categories(TransactionType.EXPENSE)[0]
        for name, cents in (("Rent", 100_000), ("Gym", 4_000)):
            self.repo.add_bill(Bill(
                name, cents, BillFrequency.MONTHLY, date.today(),
                account_id=self.accts["Checking"].id, category_id=category.id,
            ))
        view = BillsView(self.ctx)
        self.assertEqual(view.control._pinned_count, 3)

        view.search.value = "gym"
        view._search_changed()
        texts = self._texts(view.list)
        self.assertIn("Gym", texts)
        self.assertNotIn("Rent", texts)

        view.search.value = "zzzz"
        view._search_changed()
        self.assertIn("No matching bills", self._texts(view.list))

        view._clear_search()
        texts = self._texts(view.list)
        self.assertIn("Gym", texts)
        self.assertIn("Rent", texts)

    def test_budgets_summary_is_pinned(self):
        from budget_tracker.main import _pinned_page
        from budget_tracker.models import Budget
        from budget_tracker.ui.views.budgets import BudgetsView

        category = self.repo.list_categories(TransactionType.EXPENSE)[0]
        self.repo.set_budget(Budget(category.id, self.ctx.service.current_month(), 50_000))
        view = BudgetsView(self.ctx)
        self.assertEqual(view.control._pinned_count, 2)
        page = _pinned_page(view.control)
        self.assertIs(page.controls[1], view.summary)
        self.assertEqual(page.controls[2].scroll, ft.ScrollMode.AUTO)
        self.assertEqual(page.controls[2].controls, [view.grid])

    def test_bill_editor_preserves_inactive_state(self):
        from budget_tracker.ui.views.bills import BillEditor
        self.repo.add_bill(Bill(
            name="Gym", amount_cents=4000, frequency=BillFrequency.ONCE,
            next_due=date(2026, 3, 1), account_id=self.accts["Checking"].id,
            category_id=self.repo.list_categories(TransactionType.EXPENSE)[0].id,
            active=False,
        ))
        bill = self.repo.list_bills()[0]
        editor = BillEditor(self.ctx, bill)
        editor.open()
        editor.name.value = "Gym (renamed)"
        editor._save(None)
        self.assertFalse(self.repo.get_bill(bill.id).active)

    def test_dashboard_keeps_kpis_pinned_above_the_scrolling_body(self):
        from budget_tracker.main import _pinned_page
        from budget_tracker.ui.views.dashboard import DashboardView

        view = DashboardView(self.ctx)
        self.assertEqual(view.control._pinned_count, 2)
        page = _pinned_page(view.control)
        self.assertIs(page.controls[1], view.kpis)
        self.assertEqual(page.controls[2].scroll, ft.ScrollMode.AUTO)
        self.assertEqual(page.controls[2].controls, [view.body])
        self.assertTrue(view.kpis.controls)
        self.assertTrue(view.body.controls)

    def test_dashboard_breakdown_survives_zero_net_spending(self):
        from budget_tracker.ui.views.dashboard import DashboardView
        self.assertIsNotNone(
            DashboardView._breakdown([CategoryTotal(1, "Groceries", "#43A047", 5000)])
        )

    def test_dashboard_breakdown_skips_stacked_bar_without_positive_totals(self):
        from budget_tracker.ui.views.dashboard import DashboardView
        totals = [
            CategoryTotal(1, "Groceries", "#43A047", 0),
            CategoryTotal(2, "Refunded", "#E53935", -500),
        ]
        controls = DashboardView._breakdown(totals).controls
        self.assertFalse(
            any(isinstance(control, ft.Container) and control.height == 14 for control in controls)
        )
        legend = controls[-1]
        self.assertEqual(legend.controls[2].value, "—")

    def test_adjustment_editor_saves_signed_amount_and_keeps_type(self):
        from budget_tracker.ui.components import _transaction_subtitle, amount_text, transaction_row
        from budget_tracker.ui.theme import EXPENSE_COLOR, INCOME_COLOR
        from budget_tracker.ui.views.transactions import TransactionsView

        tx = self.repo.add_transaction(
            Transaction(
                -1500, TransactionType.ADJUSTMENT, None, date(2026, 11, 3), "bank correction",
                account_id=self.accts["Checking"].id,
            )
        )
        editor = self._editor(tx=tx)
        self.assertIs(editor.type, TransactionType.ADJUSTMENT)
        self.assertFalse(editor.type_toggle.visible)
        self.assertFalse(editor.category.visible)
        self.assertTrue(editor.adjustment_label.visible)
        self.assertEqual(editor.amount.value, "-15.00")
        self.assertEqual(editor.account.value, str(self.accts["Checking"].id))

        editor.amount.value = "-20.50"
        editor.date.value = "2026-11-04"
        editor.description.value = "corrected"
        editor._save(None)

        self.assertEqual((self.page.errors, self.page.open_dialogs), ([], []))
        [saved] = self.repo.list_transactions(type_=TransactionType.ADJUSTMENT)
        self.assertEqual(
            (saved.type, saved.amount_cents, saved.category_id),
            (TransactionType.ADJUSTMENT, -2050, None),
        )
        self.assertEqual((saved.occurred_on, saved.description), (date(2026, 11, 4), "corrected"))
        summary = self.repo.summary("2026-11")
        self.assertEqual((summary.income_cents, summary.expense_cents), (0, 0))

        negative = amount_text(saved)
        self.assertEqual((negative.value, negative.color), ("-$20.50", EXPENSE_COLOR))
        row = transaction_row(saved)
        self.assertEqual(row.content.controls[1].controls[0].value, "corrected")
        self.assertEqual(_transaction_subtitle(saved), "Adjustment  •  Checking  •  Nov 04, 2026")

        # Delete happens at once, with Undo in the snackbar instead of a confirmation.
        TransactionsView(self.ctx)._delete(saved)
        self.assertEqual(self.page.open_dialogs, [])
        self.assertEqual(self.repo.list_transactions(type_=TransactionType.ADJUSTMENT), [])
        snack = self.page.overlay[-1]
        self.assertEqual(snack.content.value, "Deleted corrected (-$20.50)")
        self.assertEqual(snack.action.label, "Undo")
        self.assertTrue(self.ctx.undo_last())
        [restored] = self.repo.list_transactions(type_=TransactionType.ADJUSTMENT)
        self.assertEqual((restored.amount_cents, restored.description), (-2050, "corrected"))
        self.assertFalse(self.ctx.undo_last())

        self.repo.add_transaction(
            Transaction(
                500, TransactionType.ADJUSTMENT, None, date(2026, 11, 5), "",
                account_id=self.accts["Checking"].id,
            )
        )
        positive = next(t for t in self.repo.list_transactions(type_=TransactionType.ADJUSTMENT) if t.amount_cents > 0)
        self.assertEqual((amount_text(positive).value, amount_text(positive).color), ("+$5.00", INCOME_COLOR))

        editor.amount.value = "0"
        editor._save(None)
        self.assertEqual(self.page.errors, ["Adjustment amount cannot be zero"])

    def test_category_rules_dialog_lists_and_deletes_rules(self):
        from budget_tracker.ui.views.categories import CategoriesView
        from budget_tracker.ui.views.category_rules import CategoryRulesDialog

        groceries = self.repo.list_categories(TransactionType.EXPENSE)[0]
        income = self.repo.list_categories(TransactionType.INCOME)[0]
        self.repo.add_category_rule("Kroger", groceries.id)
        self.repo.add_category_rule("PAYROLL", income.id)

        view = CategoriesView(self.ctx)

        def buttons(control):
            found = []
            if getattr(control, "content", None) == "Rules":
                found.append(control)
            for child in getattr(control, "controls", None) or []:
                found.extend(buttons(child))
            content = getattr(control, "content", None)
            if content is not None and not isinstance(content, str):
                found.extend(buttons(content))
            return found

        rules_button = buttons(view.control.controls[0])[0]
        rules_button.on_click(None)
        [opened] = self.page.open_dialogs
        self.assertIn("Kroger", " ".join(text.value for text in _dialog_rule_texts(opened)))

        dialog = CategoryRulesDialog(self.ctx)
        dialog.open()
        self.assertEqual(len(dialog.list_column.controls), 2)
        kroger = next(row for row in dialog.list_column.controls if "Kroger" in row.content.controls[1].value)
        self.assertEqual(kroger.content.controls[1].value, f'"Kroger" → {groceries.name}')
        kroger.content.controls[-1].on_click(None)
        self.assertEqual([rule.match_text for rule in self.repo.list_category_rules()], ["PAYROLL"])
        self.assertEqual(len(dialog.list_column.controls), 1)

        dialog._delete(self.repo.list_category_rules()[0])
        self.assertEqual(dialog.list_column.controls[0].value, "No rules yet — save one from the import preview.")
        self.assertEqual(self.repo.list_category_rules(), [])
        self.assertIsNone(self.repo.suggest_category_id("Card Purchase Kroger #443", TransactionType.EXPENSE))

    def test_context_reset_listeners_drops_view_callbacks(self):
        calls: list[int] = []
        self.ctx.on_data_changed(lambda: calls.append(1))
        self.ctx.reset_listeners()
        self.ctx.data_changed()
        self.assertEqual(calls, [])

    def test_context_reset_listeners_drops_view_callbacks(self):
        calls: list[int] = []
        self.ctx.on_data_changed(lambda: calls.append(1))
        self.ctx.reset_listeners()
        self.ctx.data_changed()
        self.assertEqual(calls, [])

    def test_accounts_debts_stat_counts_negative_liabilities(self):
        from budget_tracker.formatting import format_money
        from budget_tracker.ui.views.accounts import AccountsView

        savings = self.repo.add_account(Account("Regions Savings", AccountKind.SAVINGS))
        self.repo.add_account(Account("Mortgage", AccountKind.LOAN, opening_balance_cents=-100_000))
        category = self.repo.list_categories(TransactionType.EXPENSE)[0]
        self.repo.add_transaction(Transaction(
            26_996, TransactionType.EXPENSE, category.id, date(2026, 11, 14),
            "Insurance", account_id=savings.id,
        ))
        self.repo.add_transaction(Transaction(
            5_000, TransactionType.EXPENSE, category.id, date(2026, 11, 14),
            "Card purchase", account_id=self.accts["Credit Card"].id,
        ))
        view = AccountsView(self.ctx)
        stats = {
            card.content.controls[0].controls[0].value: card.content.controls[0].controls[1].value
            for card in view.stats.controls
        }
        self.assertEqual(stats["Debts"], "$1,050.00")
        self.assertEqual(
            stats["Net Worth"],
            format_money(sum(b.balance_cents for b in self.repo.account_balances())),
        )

    def test_accounts_grid_cards_size_to_their_content(self):
        from budget_tracker.ui.components import STAT_CARD_HEIGHT
        from budget_tracker.ui.theme import fs
        from budget_tracker.ui.views.accounts import AccountsView

        view = AccountsView(self.ctx)
        cards = view.cards
        self.assertTrue(cards)
        texts = self._texts(view.grid)
        self.assertIn("Cash and bank", texts)
        self.assertIn("Credit cards", texts)
        self.assertEqual({card.height for card in cards}, {None})
        self.assertEqual(
            {card.height for card in view.stats.controls}, {fs(STAT_CARD_HEIGHT)}
        )
        for card in cards:
            _header, body, footer = card.content.controls
            self.assertIsInstance(body, ft.Column)
            self.assertEqual(footer.alignment, ft.MainAxisAlignment.END)
            self.assertTrue(footer.wrap)
        from budget_tracker.main import _pinned_page

        self.assertEqual(view.control._pinned_count, 2)
        page = _pinned_page(view.control)
        self.assertIs(page.controls[1], view.stats)
        self.assertEqual(page.controls[2].scroll, ft.ScrollMode.AUTO)
        self.assertEqual(page.controls[2].controls, [view.grid])

    def test_account_editor_saves_apr_loan_type_and_promo(self):
        from budget_tracker.models import AccountKind, LoanType
        from budget_tracker.ui.views.accounts import AccountEditor

        editor = AccountEditor(self.ctx, None)
        editor.name.value = "Promo Card"
        editor.kind = AccountKind.CREDIT_CARD
        editor.loan_type.value = LoanType.SAME_AS_CASH.value
        editor.apr.value = "24.99"
        editor.promo_apr.value = "0"
        editor.promo_end.value = "2027-03-01"
        editor._render()
        editor._save(None)

        card = next(a for a in self.repo.list_accounts() if a.name == "Promo Card")
        self.assertEqual(
            (card.kind, card.apr_bps, card.loan_type),
            (AccountKind.CREDIT_CARD, 2499, LoanType.SAME_AS_CASH),
        )
        self.assertEqual(
            (card.promo_apr_bps, card.promo_end_date), (0, date(2027, 3, 1))
        )

    def test_account_editor_saves_a_credit_limit(self):
        from budget_tracker.models import AccountKind, LoanType
        from budget_tracker.ui.views.accounts import AccountEditor

        editor = AccountEditor(self.ctx, None)
        editor.name.value = "Personal LOC"
        editor.kind = AccountKind.LOAN
        editor.kind_dropdown.value = AccountKind.LOAN.value
        editor.loan_type.value = LoanType.REVOLVING.value
        editor.apr.value = "3.99"
        editor.credit_limit.value = "12000"
        editor._render()
        editor._save(None)

        account = next(a for a in self.repo.list_accounts() if a.name == "Personal LOC")
        self.assertEqual(account.credit_limit_cents, 1_200_000)

    def test_account_editor_saves_statement_day_and_grace(self):
        from budget_tracker.models import AccountKind
        from budget_tracker.ui.views.accounts import AccountEditor

        editor = AccountEditor(self.ctx, None)
        editor.name.value = "Visa"
        editor.kind = AccountKind.CREDIT_CARD
        editor.kind_dropdown.value = AccountKind.CREDIT_CARD.value
        editor._render()
        self.assertTrue(editor.card_terms_block.visible)
        editor.statement_day.value = "15"
        editor.grace_period.value = "21"
        editor._save(None)

        card = next(a for a in self.repo.list_accounts() if a.name == "Visa")
        self.assertEqual((card.statement_day, card.grace_period_days), (15, 21))

    def test_accounts_card_shows_statement_and_credit_utilization(self):
        from budget_tracker.models import Account, AccountKind
        from budget_tracker.ui.views.accounts import AccountsView

        today = date.today()
        self.repo.add_account(Account(
            "Visa",
            AccountKind.CREDIT_CARD,
            opening_balance_cents=-50_000,
            credit_limit_cents=100_000,
            statement_day=today.day,
            grace_period_days=21,
        ))
        texts = self._texts(AccountsView(self.ctx).grid)
        self.assertTrue(any("Statement closes" in text and "today" in text for text in texts))
        self.assertIn("Utilization", texts)
        self.assertIn("50%", texts)

    def test_statement_reminders_and_startup_alert(self):
        from budget_tracker.main import show_statement_alert
        from budget_tracker.models import Account, AccountKind

        today = date.today()
        self.repo.add_account(Account(
            "Visa",
            AccountKind.CREDIT_CARD,
            opening_balance_cents=-50_000,
            credit_limit_cents=100_000,
            statement_day=today.day,
            grace_period_days=21,
        ))
        [reminder] = self.ctx.service.statement_reminders(today=today)
        self.assertEqual((reminder.account_name, reminder.days_until), ("Visa", 0))
        self.assertEqual(reminder.due_date, today + timedelta(days=21))
        self.assertAlmostEqual(reminder.utilization or 0, 0.5)

        from budget_tracker.reminders import check_statement_reminders

        messages: list[tuple[str, str]] = []
        check_statement_reminders(self.repo, today=today, notifier=lambda title, body: messages.append((title, body)))
        self.assertEqual(len(messages), 1)
        self.assertIn("Visa", messages[0][1])

        self.assertTrue(show_statement_alert(self.ctx, lambda: None))
        [dialog] = self.page.open_dialogs
        self.assertEqual(dialog.title.value, "Card statements")
        dialog.actions[0].on_click(None)
        self.assertEqual(self.page.open_dialogs, [])

    def test_accounts_card_shows_loc_limit_and_available_credit(self):
        from budget_tracker.models import Account, AccountKind, LoanType
        from budget_tracker.ui.views.accounts import AccountsView

        self.repo.add_account(Account(
            "Personal LOC",
            AccountKind.LOAN,
            opening_balance_cents=-100_000,
            apr_bps=399,
            loan_type=LoanType.REVOLVING,
            credit_limit_cents=1_200_000,
        ))
        texts = self._texts(AccountsView(self.ctx).grid)
        self.assertTrue(any("Credit limit $12,000.00" in text for text in texts))
        self.assertTrue(any("Available $11,000.00" in text for text in texts))

    def test_account_editor_saves_a_cash_location(self):
        from budget_tracker.ui.views.accounts import AccountEditor

        editor = AccountEditor(self.ctx, None)
        editor.name.value = "Wallet"
        editor.kind = AccountKind.CASH
        editor.storage_location.value = "Home safe"
        editor._render()
        self.assertTrue(editor.storage_location.visible)
        editor._save(None)
        wallet = next(a for a in self.repo.list_accounts() if a.name == "Wallet")
        self.assertEqual(wallet.storage_location, "Home safe")

    def test_accounts_card_shows_the_cash_location(self):
        from budget_tracker.ui.views.accounts import AccountsView

        self.repo.add_account(Account(
            "Wallet", AccountKind.CASH, 10_000, storage_location="Home safe"
        ))
        texts = self._texts(AccountsView(self.ctx).grid)
        self.assertIn("Location: Home safe", texts)

    def test_accounts_card_shows_rate_type_and_promo(self):
        from budget_tracker.models import Account, AccountKind, LoanType
        from budget_tracker.ui.views.accounts import AccountsView

        self.repo.add_account(Account(
            "Promo Card",
            AccountKind.CREDIT_CARD,
            0,
            apr_bps=2499,
            loan_type=LoanType.SAME_AS_CASH,
            promo_apr_bps=0,
            promo_end_date=date(2027, 3, 1),
        ))
        texts = self._texts(AccountsView(self.ctx).grid)
        self.assertTrue(
            any(
                "Same as cash • 0% until Mar 01, 2027, then 24.99%" in text
                for text in texts
            )
        )

    def test_debt_card_shows_loan_type_and_account_apr(self):
        from budget_tracker.models import DebtKind
        from budget_tracker.ui.views.debts import DebtsView

        card = self.accts["Credit Card"]
        card.apr_bps = 2499
        self.repo.update_account(card)
        self.ctx.service.create_debt(
            "Visa", DebtKind.CREDIT_CARD, 0, 999, 10_500, account_id=card.id
        )
        texts = self._texts(DebtsView(self.ctx).grid)
        self.assertIn("Revolving • APR 24.99%", texts)

    def test_debt_editor_uses_the_linked_account_rate(self):
        from budget_tracker.models import DebtKind
        from budget_tracker.ui.views.debts import DebtEditor

        card = self.accts["Credit Card"]
        card.apr_bps = 2499
        self.repo.update_account(card)
        debt = self.ctx.service.create_debt(
            "Visa", DebtKind.CREDIT_CARD, 0, 999, 10_500, account_id=card.id
        )
        editor = DebtEditor(self.ctx, debt)
        self.assertTrue(editor.apr.disabled)
        self.assertEqual(editor.apr.value, "24.99")

    def test_year_view_builds_with_empty_data(self):
        from budget_tracker.ui.views.year import YearView

        view = YearView(self.ctx)
        self.assertEqual(view.year.value, str(date.today().year))
        self.assertTrue(view.body.controls)

    def test_nav_indices_stay_in_sync_with_budgets(self):
        from budget_tracker import main as shell

        self.assertEqual(shell.BUDGETS_INDEX, 6)
        self.assertEqual(shell.NAV_ITEMS[shell.BUDGETS_INDEX][0], "Budgets")

    def test_year_view_keeps_summary_tiles_pinned(self):
        from budget_tracker.main import _pinned_page
        from budget_tracker.models import Budget, Transaction, TransactionType
        from budget_tracker.ui.views.year import YearView

        groceries = next(
            category for category in self.repo.list_categories(TransactionType.EXPENSE)
            if category.name == "Groceries"
        )
        month = self.ctx.service.current_month()
        self.repo.set_budget(Budget(groceries.id, month, 50_000))
        self.repo.add_transaction(Transaction(
            60_000, TransactionType.EXPENSE, groceries.id, date.today(),
            "Groceries", account_id=self.accts["Checking"].id,
        ))
        view = YearView(self.ctx)
        self.assertEqual(view.control._pinned_count, 2)
        page = _pinned_page(view.control)
        self.assertIs(page.controls[1], view.kpis)
        self.assertEqual(page.controls[2].controls, [view.body])
        self.assertIs(page.controls[2].controls[0], view.body)
        self.assertTrue(view.kpis.controls)

        view._toggle_months()
        self.assertIn("Jan", self._texts(page.controls[2].controls[0]))

    def test_year_view_accepts_a_budgets_callback(self):
        from budget_tracker.ui.views.year import YearView

        calls: list[bool] = []
        view = YearView(self.ctx, on_view_budgets=lambda: calls.append(True))
        self.assertIsNotNone(view.control)
        self.assertTrue(callable(view.on_view_budgets))

    def test_year_view_shows_kpis_when_data_exists(self):
        from budget_tracker.models import Budget, Transaction, TransactionType
        from budget_tracker.ui.views.year import YearView

        groceries = next(
            category for category in self.repo.list_categories(TransactionType.EXPENSE)
            if category.name == "Groceries"
        )
        month = self.ctx.service.current_month()
        self.repo.set_budget(Budget(groceries.id, month, 50_000))
        self.repo.add_transaction(
            Transaction(
                60_000,
                TransactionType.EXPENSE,
                groceries.id,
                date.today(),
                "Test",
                account_id=self.accts["Checking"].id,
            )
        )
        view = YearView(self.ctx)
        self.assertGreaterEqual(len(view.body.controls), 3)

    def test_minimum_payment_dialog_records_and_lists(self):
        from budget_tracker.ui.views.minimum_payments import MinimumPaymentDialog

        card = self.accts["Credit Card"]
        dialog = MinimumPaymentDialog(self.ctx, card)
        dialog.month.value = "2026-11"
        dialog.amount.value = "35.00"
        dialog._save(None)
        self.assertEqual(
            [(payment.month, payment.amount_cents) for payment in self.repo.list_minimum_payments(card.id)],
            [("2026-11", 3500)],
        )
        self.assertEqual(dialog.history.controls[0].controls[0].value, "November 2026")

    def test_minimum_history_ignores_a_future_dated_payment(self):
        from datetime import date, timedelta

        from budget_tracker.models import Transaction, TransactionType
        from budget_tracker.ui.views.minimum_payments import MinimumPaymentDialog

        card = self.accts["Credit Card"]
        month = date.today().strftime("%Y-%m")
        self.ctx.service.record_minimum_payment(card.id, month, 3500)
        self.repo.add_transaction(
            Transaction(
                3500,
                TransactionType.TRANSFER,
                None,
                date.today() + timedelta(days=5),
                "Scheduled payment",
                account_id=self.accts["Checking"].id,
                transfer_account_id=card.id,
            )
        )
        dialog = MinimumPaymentDialog(self.ctx, card)
        dialog._render_history()
        chip = dialog.history.controls[0].controls[2].content
        self.assertEqual(chip.value, "Unpaid")

    def test_minimum_status_chip_states(self):
        from budget_tracker.models import MinimumPaymentStatus
        from budget_tracker.ui.views.minimum_payments import minimum_status_chip

        self.assertEqual(minimum_status_chip(MinimumPaymentStatus("2026-11", 3500, 3500)).value, "Paid")
        self.assertIn("Partial", minimum_status_chip(MinimumPaymentStatus("2026-11", 3500, 1000)).value)
        self.assertEqual(minimum_status_chip(MinimumPaymentStatus("2026-11", 3500, 0)).value, "Unpaid")
        self.assertEqual(minimum_status_chip(None).value, "Not recorded")

    def test_goals_view_empty_and_after_adding(self):
        from budget_tracker.models import Account, AccountKind
        from budget_tracker.ui.views.goals import GoalsView

        savings = self.repo.add_account(Account("Savings", AccountKind.SAVINGS))
        view = GoalsView(self.ctx)
        self.assertTrue(view.grid.controls)  # empty-state card
        self.ctx.service.create_savings_goal("Trip", 100_000, date.today() + timedelta(days=90), savings.id)
        view.refresh()
        self.assertEqual(len(view.grid.controls), 1)

    def test_goal_editor_save_replaces_the_empty_state_with_the_card(self):
        from budget_tracker.models import Account, AccountKind
        from budget_tracker.ui.views.goals import GoalEditor, GoalsView

        savings = self.repo.add_account(Account("Savings", AccountKind.SAVINGS))
        view = GoalsView(self.ctx)
        self.assertIn("No goals yet", self._texts(view.grid.controls[0]))

        editor = GoalEditor(self.ctx, None)
        editor.name.value = "Trip"
        editor.target.value = "500.00"
        editor.target_date.value = (date.today() + timedelta(days=90)).isoformat()
        editor.destination.value = str(savings.id)
        editor._save(None)

        self.assertEqual(len(view.grid.controls), 1)
        texts = self._texts(view.grid.controls[0])
        self.assertIn("Trip", texts)
        self.assertNotIn("No goals yet", texts)

    def test_loan_account_card_has_pay_loan_and_no_minimum(self):
        from budget_tracker.models import Account, AccountKind
        from budget_tracker.ui.views.accounts import AccountsView

        def labels(control):
            found = []
            content = getattr(control, "content", None)
            if isinstance(content, str):
                found.append(content)
            for child in getattr(control, "controls", None) or []:
                found.extend(labels(child))
            if content is not None and not isinstance(content, str):
                found.extend(labels(content))
            return found

        self.repo.add_account(Account("Mortgage", AccountKind.LOAN, opening_balance_cents=-100_000))
        view = AccountsView(self.ctx)
        loan_card = next(
            c for c in view.grid.controls
            if any("Mortgage" in t for t in self._texts(c))
        )
        texts = self._texts(loan_card)
        button_labels = labels(loan_card)
        self.assertTrue(any("Loan" in t for t in texts))
        self.assertIn("Pay loan", button_labels)
        self.assertNotIn("Minimum", texts)
        self.assertNotIn("Pay card", button_labels)

    def test_schedule_only_account_card_does_not_claim_a_transaction(self):
        from budget_tracker.models import IncomeFrequency, IncomeSchedule
        from budget_tracker.ui.views.accounts import AccountsView

        cash = self.accts["Cash"]
        self.repo.add_income_schedule(
            IncomeSchedule(
                "Paycheck",
                200_000,
                IncomeFrequency.MONTHLY,
                date.today(),
                1,
                cash.id,
            )
        )
        view = AccountsView(self.ctx)
        cash_card = next(
            card for card in view.grid.controls
            if any(text == "Cash" for text in self._texts(card))
        )

        texts = self._texts(cash_card)
        self.assertNotIn("1 transaction(s)", texts)
        self.assertTrue(any("in use by an income schedule" in text for text in texts))

        def walk(control):
            yield control
            for child in getattr(control, "controls", None) or []:
                yield from walk(child)
            content = getattr(control, "content", None)
            if content is not None and not isinstance(content, str):
                yield from walk(content)

        delete_button = next(
            control
            for control in walk(cash_card)
            if isinstance(control, ft.IconButton) and control.icon == ft.Icons.DELETE_OUTLINE
        )
        self.assertTrue(delete_button.disabled)

    def test_account_editor_creates_a_loan_with_owed_opening_balance(self):
        from budget_tracker.models import AccountKind
        from budget_tracker.ui.views.accounts import AccountEditor

        editor = AccountEditor(self.ctx, None)
        editor.name.value = "Mortgage"
        editor._kind_changed(_event(value=AccountKind.LOAN.value))
        editor.opening.value = "1000.00"
        editor._save(None)
        loan = next(a for a in self.repo.list_accounts() if a.name == "Mortgage")
        self.assertEqual((loan.kind, loan.opening_balance_cents), (AccountKind.LOAN, -100_000))

    def test_account_editor_saves_liquid_flag_for_an_other_asset(self):
        from budget_tracker.ui.views.accounts import AccountEditor

        editor = AccountEditor(self.ctx, None)
        editor.name.value = "Brokerage"
        editor._kind_changed(_event(value=AccountKind.OTHER.value))
        self.assertTrue(editor.liquid_block.visible)
        self.assertFalse(editor.liquid_switch.value)

        editor.liquid_switch.value = True
        editor._liquid_changed(_event(value=True))
        editor.opening.value = "1000.00"
        editor._save(None)

        account = next(a for a in self.repo.list_accounts() if a.name == "Brokerage")
        self.assertTrue(account.liquid)

    def test_accounts_mark_liquid_and_other_assets(self):
        from budget_tracker.ui.views.accounts import AccountsView

        self.repo.add_account(Account("Rainy Day", AccountKind.SAVINGS, 50_000))
        self.repo.add_account(Account("Brokerage", AccountKind.OTHER, 100_000))
        view = AccountsView(self.ctx)
        stats = {
            card.content.controls[0].controls[0].value: card.content.controls[0].controls[1].value
            for card in view.stats.controls
        }
        self.assertEqual(stats["Liquid Assets"], "$500.00")
        self.assertEqual(stats["Other Assets"], "$1,000.00")

        savings_card = next(c for c in view.cards if any("Rainy Day" in t for t in self._texts(c)))
        brokerage_card = next(c for c in view.cards if any("Brokerage" in t for t in self._texts(c)))
        self.assertTrue(any("Liquid" in t for t in self._texts(savings_card)))
        self.assertTrue(any("Non-liquid" in t for t in self._texts(brokerage_card)))

    @staticmethod
    def _texts(control) -> list[str]:
        values = []
        value = getattr(control, "value", None)
        if isinstance(value, str):
            values.append(value)
        for child in getattr(control, "controls", None) or []:
            values.extend(TestEditors._texts(child))
        content = getattr(control, "content", None)
        if content is not None:
            values.extend(TestEditors._texts(content))
        return values

    def test_goals_grid_is_not_stretch_aligned(self):
        """Flet 1.1.2 collapses a STRETCH ResponsiveRow in the Goals scrollable body.

        The grid then renders no cards at all (not even the empty state), so keep it on the
        default alignment until the client handles STRETCH without an explicit height.
        """
        from budget_tracker.ui.views.goals import GoalsView

        view = GoalsView(self.ctx)
        self.assertNotEqual(view.grid.vertical_alignment, ft.CrossAxisAlignment.STRETCH)

    def test_contribute_dialog_prefills_and_saves(self):
        from budget_tracker.models import Account, AccountKind
        from budget_tracker.ui.views.goals import ContributeDialog, GoalsView

        savings = self.repo.add_account(Account("Savings", AccountKind.SAVINGS))
        goal = self.ctx.service.create_savings_goal("Trip", 90_000, date.today() + timedelta(days=90), savings.id)
        progress = self.ctx.service.goal_progress(goal.id)
        dialog = ContributeDialog(self.ctx, progress)
        self.assertEqual(dialog.amount.value, f"{progress.required_monthly_cents / 100:.2f}")
        dialog._save(None)
        self.assertEqual(self.ctx.service.goal_progress(goal.id).contributed_cents, progress.required_monthly_cents)

    def test_nav_indices_stay_in_sync_with_goals(self):
        from budget_tracker import main as shell
        self.assertEqual(shell.NAV_ITEMS[shell.GOALS_INDEX][0], "Goals")
        self.assertEqual(shell.NAV_ITEMS[shell.BILLS_INDEX][0], "Bills")

    def test_editing_a_goal_contribution_preserves_the_tag(self):
        from budget_tracker.models import Account, AccountKind
        from budget_tracker.ui.views.transactions import TransactionEditor

        savings = self.repo.add_account(Account("Savings", AccountKind.SAVINGS))
        goal = self.ctx.service.create_savings_goal("Trip", 90_000, date.today() + timedelta(days=90), savings.id)
        self.ctx.service.contribute_to_goal(goal.id, self.accts["Checking"].id, 30_000, date.today())
        tx = self.repo.list_transactions(limit=1)[0]
        editor = TransactionEditor(self.ctx, tx)
        editor.amount.value = "60.00"
        editor._save(None)
        loaded = self.repo.list_transactions(limit=1)[0]
        self.assertEqual((loaded.amount_cents, loaded.goal_id), (6_000, goal.id))

    def test_debts_view_empty_and_after_adding(self):
        from budget_tracker.models import DebtKind
        from budget_tracker.ui.views.debts import DebtsView

        view = DebtsView(self.ctx)
        self.assertTrue(any("No debts" in text for text in self._texts(view.grid.controls[0])))
        debt = self.ctx.service.create_debt("Loan", DebtKind.PERSONAL, 100_000, 1200, 2_000)
        view.refresh()
        texts = self._texts(view.grid.controls[0])
        self.assertIn("Loan", texts)
        self.assertTrue(any("$1,000.00" in text for text in texts))

    def test_debts_grid_is_not_stretch_aligned(self):
        from budget_tracker.ui.views.debts import DebtsView

        view = DebtsView(self.ctx)
        self.assertNotEqual(view.grid.vertical_alignment, ft.CrossAxisAlignment.STRETCH)

    def test_debt_editor_creates_and_links(self):
        from budget_tracker.models import Account, AccountKind, DebtKind
        from budget_tracker.ui.views.debts import DebtEditor

        card = self.accts["Credit Card"]
        other = next(c for c in self.repo.list_categories() if c.name == "Other")
        self.repo.add_transaction(Transaction(
            40_000, TransactionType.EXPENSE, other.id, date(2026, 11, 1),
            "Purchase", account_id=card.id,
        ))
        editor = DebtEditor(self.ctx, None)
        editor.name.value = "Visa"
        editor.kind.value = DebtKind.CREDIT_CARD.value
        editor.apr.value = "24.99"
        editor.minimum.value = "105.00"
        editor.link.value = str(card.id)
        editor._save(None)
        debt = self.ctx.repo.list_debts()[0]
        self.assertEqual((debt.name, debt.balance_cents, debt.apr_bps), ("Visa", 40_000, 2499))
        self.assertEqual(debt.account_id, card.id)

    def test_debt_editor_rejects_a_bad_apr(self):
        from budget_tracker.models import DebtKind
        from budget_tracker.ui.views.debts import DebtEditor

        editor = DebtEditor(self.ctx, None)
        editor.name.value = "Loan"
        editor.kind.value = DebtKind.PERSONAL.value
        editor.balance.value = "500.00"
        editor.apr.value = "150"
        editor.minimum.value = "10.00"
        editor._save(None)
        self.assertEqual(self.ctx.repo.list_debts(), [])
        self.assertEqual(editor.apr.error, "Enter a rate between 0 and 100")

    def _statement_driven_debt(self):
        from budget_tracker.models import DebtKind

        card = self.accts["Credit Card"]
        other = next(c for c in self.repo.list_categories() if c.name == "Other")
        self.repo.add_transaction(Transaction(
            40_000, TransactionType.EXPENSE, other.id, date(2026, 11, 1),
            "Purchase", account_id=card.id,
        ))
        debt = self.ctx.service.create_debt("Visa", DebtKind.CREDIT_CARD, 0, 2499, 10_500,
                                            account_id=card.id)
        self.ctx.service.record_minimum_payment(card.id, self.ctx.service.current_month(), 7_500)
        return debt

    def test_debt_editor_keeps_the_stored_minimum_for_a_statement_driven_card(self):
        from budget_tracker.ui.views.debts import DebtEditor

        debt = self._statement_driven_debt()
        editor = DebtEditor(self.ctx, debt)
        self.assertEqual(editor.minimum.value, "75.00")
        editor.name.value = "Visa Signature"
        editor._save(None)
        stored = self.ctx.repo.get_debt(debt.id)
        self.assertEqual((stored.name, stored.minimum_cents), ("Visa Signature", 10_500))

    def test_debt_editor_disables_fields_driven_by_the_statement(self):
        from budget_tracker.ui.views.debts import DebtEditor

        debt = self._statement_driven_debt()
        editor = DebtEditor(self.ctx, debt)
        self.assertTrue(editor.balance.disabled)
        self.assertTrue(editor.minimum.disabled)
        self.assertEqual(editor.minimum.value, "75.00")
        self.assertTrue(editor.minimum_note.visible)
        self.assertIn("statement minimum", editor.minimum_note.value)

    def test_no_payment_warning_when_minimums_and_extra_are_zero(self):
        from budget_tracker.models import DebtKind
        from budget_tracker.ui.views.debts import DebtsView

        self.ctx.service.create_debt("Loan", DebtKind.PERSONAL, 100_000, 0, 0)
        view = DebtsView(self.ctx)
        self.assertIn("No payment is being made.", self._texts(view.plan_panel))

    def test_paid_off_debt_minimum_does_not_suppress_the_no_payment_warning(self):
        from budget_tracker.models import DebtKind
        from budget_tracker.ui.views.debts import DebtsView

        self.ctx.service.create_debt("Paid loan", DebtKind.PERSONAL, 0, 1200, 2_000)
        self.ctx.service.create_debt("Active loan", DebtKind.PERSONAL, 100_000, 0, 0)
        view = DebtsView(self.ctx)
        self.assertIn("No payment is being made.", self._texts(view.plan_panel))

    def test_nav_indices_stay_in_sync_with_debts(self):
        from budget_tracker import main as shell
        self.assertEqual(shell.NAV_ITEMS[shell.DEBTS_INDEX][0], "Debts")
        self.assertEqual(shell.NAV_ITEMS[shell.BILLS_INDEX][0], "Bills")

    def test_percent_parsing_and_formatting(self):
        from budget_tracker.formatting import format_percent, parse_percent_bps
        self.assertEqual(parse_percent_bps("24.99"), 2499)
        self.assertEqual(parse_percent_bps("0"), 0)
        self.assertEqual(parse_percent_bps("24.99%"), 2499)
        self.assertEqual(format_percent(2499), "24.99%")
        with self.assertRaises(ValueError):
            parse_percent_bps("101")

    def test_editing_a_debt_payment_preserves_the_tag(self):
        from budget_tracker.models import Debt, DebtKind
        from budget_tracker.ui.views.transactions import TransactionEditor

        debt = self.repo.add_debt(Debt("Loan", DebtKind.PERSONAL, 100_000, 1200, 2_000))
        category = next(c for c in self.repo.list_categories() if c.name == "Debt payments")
        tx = self.repo.add_transaction(Transaction(
            20_000, TransactionType.EXPENSE, category.id, date.today(), "Payment",
            account_id=self.accts["Checking"].id, debt_id=debt.id,
        ))
        editor = TransactionEditor(self.ctx, tx)
        editor.amount.value = "300.00"
        editor._save(None)

        loaded = self.repo.list_transactions(limit=1)[0]
        self.assertEqual((loaded.debt_id, loaded.amount_cents), (debt.id, 30_000))
        self.assertEqual(self.repo.get_debt(debt.id).balance_cents, 70_000)

    def test_balance_check_records_the_statement_minimum(self):
        from budget_tracker.ui.views.reconcile import BalanceCheckDialog

        card = self.accts["Credit Card"]
        dialog = BalanceCheckDialog(self.ctx, card)
        dialog.date.value = "2026-11-15"
        dialog.stated.value = "100.00"
        dialog.minimum.value = "35.00"
        dialog._save(None)
        self.assertEqual(
            [(payment.month, payment.amount_cents) for payment in self.repo.list_minimum_payments(card.id)],
            [("2026-11", 3500)],
        )

    def test_balance_check_statement_minimum_is_only_for_credit_cards(self):
        from budget_tracker.ui.views.reconcile import BalanceCheckDialog

        card_dialog = BalanceCheckDialog(self.ctx, self.accts["Credit Card"])
        self.assertTrue(card_dialog.minimum.visible)
        loan = self.repo.add_account(Account("Mortgage", AccountKind.LOAN, opening_balance_cents=-100_000))
        loan_dialog = BalanceCheckDialog(self.ctx, loan)
        self.assertFalse(loan_dialog.minimum.visible)

    def test_standalone_payment_dialog_moves_money(self):
        from budget_tracker.models import DebtKind
        from budget_tracker.ui.views.debts import DebtPaymentDialog

        debt = self.ctx.service.create_debt("Loan", DebtKind.PERSONAL, 100_000, 1200, 2_000)
        summary = self.ctx.service.debt_summary(debt.id)
        dialog = DebtPaymentDialog(self.ctx, summary)
        dialog.amount.value = "200.00"
        dialog.funding.value = str(self.accts["Checking"].id)
        dialog._save(None)
        self.assertEqual(self.ctx.repo.get_debt(debt.id).balance_cents, 80_000)
        [tx] = self.ctx.repo.list_debt_payments(debt.id)
        self.assertEqual((tx.type, tx.category_name), (TransactionType.EXPENSE, "Debt payments"))

    def test_linked_payment_dialog_creates_a_transfer(self):
        from budget_tracker.models import AccountKind, DebtKind, Transaction, TransactionType
        from budget_tracker.ui.views.debts import DebtPaymentDialog

        card = self.accts["Credit Card"]
        other = next(c for c in self.repo.list_categories() if c.name == "Other")
        self.repo.add_transaction(Transaction(
            40_000, TransactionType.EXPENSE, other.id, date(2026, 11, 1),
            "Purchase", account_id=card.id,
        ))
        debt = self.ctx.service.create_debt("Visa", DebtKind.CREDIT_CARD, 0, 2499, 10_500, account_id=card.id)
        dialog = DebtPaymentDialog(self.ctx, self.ctx.service.debt_summary(debt.id))
        dialog.amount.value = "100.00"
        dialog.funding.value = str(self.accts["Checking"].id)
        dialog._save(None)
        [tx] = self.ctx.repo.list_debt_payments(debt.id)
        self.assertEqual((tx.type, tx.transfer_account_id), (TransactionType.TRANSFER, card.id))

    def test_loan_payment_dialog_splits_principal_interest_and_escrow(self):
        from budget_tracker.models import Account, AccountKind, Category, DebtKind, TransactionType
        from budget_tracker.ui.views.debts import DebtPaymentDialog

        loan = self.repo.add_account(Account("Mortgage", AccountKind.LOAN, -10_000_000))
        debt = self.ctx.service.create_debt(
            "Mortgage", DebtKind.MORTGAGE, 0, 365, 105_549, account_id=loan.id
        )
        interest = self.repo.add_category(Category("Mortgage interest", TransactionType.EXPENSE))
        escrow = self.repo.add_category(Category("Escrow", TransactionType.EXPENSE))
        dialog = DebtPaymentDialog(self.ctx, self.ctx.service.debt_summary(debt.id))
        self.assertIsNotNone(dialog.split)
        self.assertEqual(dialog.amount.value, "1055.49")
        dialog.split.interest.value = "355.49"
        dialog.split.escrow.value = "50.00"
        dialog.split.interest_category.value = str(interest.id)
        dialog.split.escrow_category.value = str(escrow.id)
        dialog.funding.value = str(self.accts["Checking"].id)
        dialog._save(None)

        self.assertEqual([p.amount_cents for p in self.repo.list_debt_payments(debt.id)], [65_000])
        balances = {b.account.name: b.balance_cents for b in self.repo.account_balances()}
        self.assertEqual(balances["Mortgage"], -9_935_000)
        self.assertEqual(balances["Checking"], -105_549)
        categories = {
            tx.category_name for tx in self.repo.list_transactions() if tx.category_name
        }
        self.assertEqual(categories, {"Mortgage interest", "Escrow"})

    def test_loan_payment_dialog_prefills_estimated_interest(self):
        from budget_tracker.models import Account, AccountKind, DebtKind
        from budget_tracker.ui.views.debts import DebtPaymentDialog

        loan = self.repo.add_account(Account("Mortgage", AccountKind.LOAN, -10_000_000))
        debt = self.ctx.service.create_debt(
            "Mortgage", DebtKind.MORTGAGE, 0, 365, 105_549, account_id=loan.id
        )
        dialog = DebtPaymentDialog(self.ctx, self.ctx.service.debt_summary(debt.id))
        self.assertEqual(dialog.split.interest.value, "304.17")
        dialog.split.interest.value = ""
        dialog.split.estimate()
        self.assertEqual(dialog.split.interest.value, "304.17")

    def test_mark_paid_dialog_prefills_estimated_interest(self):
        from budget_tracker.models import (
            Account,
            AccountKind,
            Bill,
            BillFrequency,
            DebtKind,
        )
        from budget_tracker.ui.views.bills import MarkPaidDialog

        loan = self.repo.add_account(Account("Mortgage", AccountKind.LOAN, -10_000_000))
        self.ctx.service.create_debt(
            "Mortgage", DebtKind.MORTGAGE, 0, 365, 105_549, account_id=loan.id
        )
        self.repo.add_bill(Bill(
            "Mortgage - Chase",
            105_549,
            BillFrequency.MONTHLY,
            date(2026, 11, 1),
            self.accts["Checking"].id,
            pay_to_account_id=loan.id,
            anchor_day=1,
        ))
        bill = next(b for b in self.repo.list_bills() if b.name == "Mortgage - Chase")
        dialog = MarkPaidDialog(self.ctx, bill)
        self.assertEqual(dialog.split.interest.value, "304.17")

    def test_bill_editor_saves_a_temporary_amount_step(self):
        from budget_tracker.models import TransactionType
        from budget_tracker.ui.views.bills import BillEditor

        category = next(c for c in self.repo.list_categories() if c.type is TransactionType.EXPENSE)
        editor = BillEditor(self.ctx, None)
        self.assertTrue(editor.reduced_until.expand)
        self.assertTrue(editor.amount_after.expand)
        editor.name.value = "Rent"
        editor.amount.value = "1000.00"
        editor.category.value = str(category.id)
        editor.reduced_until.value = "2028-12-31"
        editor.amount_after.value = "1200.00"
        editor._save(None)
        bill = next(b for b in self.repo.list_bills() if b.name == "Rent")
        self.assertEqual(
            (bill.amount_cents, bill.amount_after_cents, bill.reduced_until),
            (100_000, 120_000, date(2028, 12, 31)),
        )

    def test_debt_editor_saves_a_later_minimum(self):
        from budget_tracker.models import Account, AccountKind, DebtKind
        from budget_tracker.ui.views.debts import DebtEditor

        loan = self.repo.add_account(Account("Mortgage", AccountKind.LOAN, -10_000_000))
        debt = self.ctx.service.create_debt(
            "Mortgage", DebtKind.MORTGAGE, 0, 365, 50_000, account_id=loan.id
        )
        editor = DebtEditor(self.ctx, debt)
        editor.minimum_after.value = "756.18"
        editor.minimum_after_date.value = "2029-01-01"
        editor._save(None)
        saved = self.repo.get_debt(debt.id)
        self.assertEqual(
            (saved.minimum_after_cents, saved.minimum_after_date),
            (75_618, date(2029, 1, 1)),
        )

    def test_loan_payment_prefills_the_bill_total_not_the_minimum(self):
        from budget_tracker.models import (
            Account,
            AccountKind,
            Bill,
            BillFrequency,
            DebtKind,
        )
        from budget_tracker.ui.views.debts import DebtPaymentDialog

        loan = self.repo.add_account(Account("Mortgage", AccountKind.LOAN, -10_000_000))
        debt = self.ctx.service.create_debt(
            "Mortgage", DebtKind.MORTGAGE, 0, 365, 50_000, account_id=loan.id
        )
        self.repo.add_bill(Bill(
            "Mortgage - Chase",
            105_549,
            BillFrequency.MONTHLY,
            date(2026, 11, 1),
            self.accts["Checking"].id,
            pay_to_account_id=loan.id,
            anchor_day=1,
        ))
        dialog = DebtPaymentDialog(self.ctx, self.ctx.service.debt_summary(debt.id))
        self.assertEqual(dialog.amount.value, "1055.49")

    def test_debts_plan_notes_a_later_minimum(self):
        from budget_tracker.models import DebtKind
        from budget_tracker.ui.views.debts import DebtsView

        self.ctx.service.create_debt(
            "Mortgage",
            DebtKind.MORTGAGE,
            100_000,
            365,
            10_000,
            minimum_after_cents=75_618,
            minimum_after_date=date(2029, 1, 1),
        )
        view = DebtsView(self.ctx)
        texts = self._texts(view.plan_panel)
        self.assertTrue(
            any(
                "debt payment (P&I) changes to $756.18 from January 2029" in text
                for text in texts
            )
        )

    def test_debts_plan_notes_the_bill_cash_step(self):
        from budget_tracker.models import (
            Account,
            AccountKind,
            Bill,
            BillFrequency,
            DebtKind,
        )
        from budget_tracker.ui.views.debts import DebtsView

        loan = self.repo.add_account(Account("Mortgage", AccountKind.LOAN, -10_000_000))
        self.ctx.service.create_debt(
            "Mortgage", DebtKind.MORTGAGE, 0, 365, 56_713, account_id=loan.id
        )
        self.repo.add_bill(Bill(
            "Mortgage - Chase",
            105_549,
            BillFrequency.MONTHLY,
            date(2028, 12, 1),
            self.accts["Checking"].id,
            pay_to_account_id=loan.id,
            anchor_day=1,
            amount_after_cents=124_454,
            reduced_until=date(2028, 12, 31),
        ))
        view = DebtsView(self.ctx)
        texts = self._texts(view.plan_panel)
        self.assertTrue(
            any(
                "Mortgage - Chase: cash payment changes to $1,244.54 from "
                "January 2029 (currently $1,055.49)." in text
                for text in texts
            )
        )

    def test_debts_view_splits_the_extra_across_accounts(self):
        from budget_tracker.debt_planner import DebtStrategy
        from budget_tracker.models import DebtKind
        from budget_tracker.ui.views.debts import DebtsView

        first = self.ctx.service.create_debt("Card", DebtKind.PERSONAL, 15_000, 0, 10_000)
        second = self.ctx.service.create_debt("Loan", DebtKind.PERSONAL, 100_000, 0, 10_000)
        view = DebtsView(self.ctx)
        view.extra_cents = 20_000
        view.strategy = DebtStrategy.AVALANCHE
        self.assertEqual(view._plan_extra_for(first.id), 5_000)
        self.assertEqual(view._plan_extra_for(second.id), 15_000)

    def test_debt_payment_dialog_prefills_plan_extra(self):
        from budget_tracker.models import Account, AccountKind, DebtKind
        from budget_tracker.ui.views.debts import DebtPaymentDialog

        loan = self.repo.add_account(Account("Mortgage", AccountKind.LOAN, -10_000_000))
        debt = self.ctx.service.create_debt(
            "Mortgage", DebtKind.MORTGAGE, 0, 365, 105_549, account_id=loan.id
        )
        dialog = DebtPaymentDialog(
            self.ctx, self.ctx.service.debt_summary(debt.id), extra_cents=10_000
        )
        self.assertEqual(dialog.split.extra.value, "100.00")

    def test_debts_view_loads_the_saved_plan_extra_and_strategy(self):
        from budget_tracker.debt_planner import DebtStrategy
        from budget_tracker.ui.views.debts import DebtsView

        self.ctx.service.set_debt_plan_extra(12_345)
        self.ctx.service.set_debt_plan_strategy(DebtStrategy.SNOWBALL)
        view = DebtsView(self.ctx)
        self.assertEqual(view.extra_cents, 12_345)
        self.assertEqual(view.strategy, DebtStrategy.SNOWBALL)

    def test_mark_paid_dialog_prefills_the_plan_extra(self):
        from budget_tracker.models import (
            Account,
            AccountKind,
            Bill,
            BillFrequency,
            DebtKind,
        )
        from budget_tracker.ui.views.bills import MarkPaidDialog

        loan = self.repo.add_account(Account("Mortgage", AccountKind.LOAN, -10_000_000))
        self.ctx.service.create_debt(
            "Mortgage", DebtKind.MORTGAGE, 0, 365, 105_549, account_id=loan.id
        )
        self.repo.add_bill(Bill(
            "Mortgage - Chase",
            105_549,
            BillFrequency.MONTHLY,
            date(2026, 11, 1),
            self.accts["Checking"].id,
            pay_to_account_id=loan.id,
            anchor_day=1,
        ))
        bill = next(b for b in self.repo.list_bills() if b.name == "Mortgage - Chase")
        self.ctx.service.set_debt_plan_extra(20_000)
        dialog = MarkPaidDialog(self.ctx, bill)
        self.assertEqual(dialog.split.extra.value, "200.00")

    def test_mark_paid_dialog_includes_extra_principal(self):
        from budget_tracker.models import (
            Account,
            AccountKind,
            Bill,
            BillFrequency,
            DebtKind,
        )
        from budget_tracker.ui.views.bills import MarkPaidDialog

        loan = self.repo.add_account(Account("Mortgage", AccountKind.LOAN, -10_000_000))
        debt = self.ctx.service.create_debt(
            "Mortgage", DebtKind.MORTGAGE, 0, 365, 105_549, account_id=loan.id
        )
        self.repo.add_bill(Bill(
            "Mortgage - Chase",
            105_549,
            BillFrequency.MONTHLY,
            date(2026, 11, 1),
            self.accts["Checking"].id,
            pay_to_account_id=loan.id,
            anchor_day=1,
        ))
        bill = next(b for b in self.repo.list_bills() if b.name == "Mortgage - Chase")
        dialog = MarkPaidDialog(self.ctx, bill)
        dialog.split.extra.value = "100.00"
        dialog._save(None)
        self.assertEqual(
            [p.amount_cents for p in self.repo.list_debt_payments(debt.id)],
            [85_132],
        )

    def test_loan_payment_dialog_autofills_escrow_from_pi(self):
        from budget_tracker.models import Account, AccountKind, DebtKind
        from budget_tracker.ui.views.debts import DebtPaymentDialog

        loan = self.repo.add_account(Account("Mortgage", AccountKind.LOAN, -12_053_185))
        debt = self.ctx.service.create_debt(
            "Mortgage",
            DebtKind.MORTGAGE,
            0,
            365,
            105_549,
            account_id=loan.id,
            pi_payment_cents=78_849,
        )
        dialog = DebtPaymentDialog(self.ctx, self.ctx.service.debt_summary(debt.id))
        self.assertEqual(dialog.split.interest.value, "366.62")
        self.assertEqual(dialog.split.escrow.value, "267.00")

        dialog.split.escrow.value = "10.00"
        dialog.split._escrow_changed()
        dialog._total_changed()
        self.assertEqual(dialog.split.escrow.value, "10.00")
        dialog.split.auto_fill_escrow()
        self.assertEqual(dialog.split.escrow.value, "267.00")

    def test_mark_paid_dialog_autofills_escrow_from_maturity(self):
        from budget_tracker.debt_planner import remaining_payments, scheduled_pi_payment_cents
        from budget_tracker.models import (
            Account,
            AccountKind,
            Bill,
            BillFrequency,
            DebtKind,
        )
        from budget_tracker.ui.views.bills import MarkPaidDialog

        loan = self.repo.add_account(Account("Mortgage", AccountKind.LOAN, -10_000_000))
        self.ctx.service.create_debt(
            "Mortgage",
            DebtKind.MORTGAGE,
            0,
            365,
            105_549,
            account_id=loan.id,
            maturity_date=date(2046, 4, 1),
        )
        self.repo.add_bill(Bill(
            "Mortgage - Chase",
            105_549,
            BillFrequency.MONTHLY,
            date(2026, 11, 1),
            self.accts["Checking"].id,
            pay_to_account_id=loan.id,
            anchor_day=1,
        ))
        bill = next(b for b in self.repo.list_bills() if b.name == "Mortgage - Chase")
        dialog = MarkPaidDialog(self.ctx, bill)
        expected = 105_549 - scheduled_pi_payment_cents(
            10_000_000, 365, remaining_payments(date.today(), date(2046, 4, 1))
        )
        self.assertEqual(dialog.split.escrow.value, f"{expected / 100:.2f}")

    def test_debt_editor_saves_maturity_and_pi(self):
        from budget_tracker.models import Account, AccountKind, DebtKind
        from budget_tracker.ui.views.debts import DebtEditor

        loan = self.repo.add_account(Account("Mortgage", AccountKind.LOAN, -10_000_000))
        debt = self.ctx.service.create_debt(
            "Mortgage", DebtKind.MORTGAGE, 0, 365, 105_549, account_id=loan.id
        )
        editor = DebtEditor(self.ctx, debt)
        editor.maturity.value = "2046-04-01"
        editor.pi_payment.value = "788.49"
        editor._save(None)
        saved = self.repo.get_debt(debt.id)
        self.assertEqual(saved.maturity_date, date(2046, 4, 1))
        self.assertEqual(saved.pi_payment_cents, 78_849)

    def test_mark_paid_dialog_splits_a_loan_bill(self):
        from budget_tracker.models import (
            Account,
            AccountKind,
            Bill,
            BillFrequency,
            Category,
            DebtKind,
            TransactionType,
        )
        from budget_tracker.ui.views.bills import MarkPaidDialog

        loan = self.repo.add_account(Account("Mortgage", AccountKind.LOAN, -10_000_000))
        debt = self.ctx.service.create_debt(
            "Mortgage", DebtKind.MORTGAGE, 0, 365, 105_549, account_id=loan.id
        )
        interest = self.repo.add_category(Category("Mortgage interest", TransactionType.EXPENSE))
        escrow = self.repo.add_category(Category("Escrow", TransactionType.EXPENSE))
        self.repo.add_bill(Bill(
            "Mortgage - Chase",
            105_549,
            BillFrequency.MONTHLY,
            date(2026, 11, 1),
            self.accts["Checking"].id,
            pay_to_account_id=loan.id,
            anchor_day=1,
        ))
        bill = next(b for b in self.repo.list_bills() if b.name == "Mortgage - Chase")
        dialog = MarkPaidDialog(self.ctx, bill)
        self.assertIsNotNone(dialog.split)
        self.assertEqual(dialog.amount.value, "1055.49")
        dialog.split.interest.value = "355.49"
        dialog.split.escrow.value = "50.00"
        dialog.split.interest_category.value = str(interest.id)
        dialog.split.escrow_category.value = str(escrow.id)
        dialog._save(None)

        self.assertEqual(self.repo.get_bill(bill.id).next_due, date(2026, 12, 1))
        self.assertEqual([p.amount_cents for p in self.repo.list_debt_payments(debt.id)], [65_000])
        balances = {b.account.name: b.balance_cents for b in self.repo.account_balances()}
        self.assertEqual(balances["Mortgage"], -9_935_000)
        self.assertEqual(balances["Checking"], -105_549)
        self.assertEqual(
            {tx.category_name for tx in self.repo.list_transactions() if tx.category_name},
            {"Mortgage interest", "Escrow"},
        )

    def test_history_lists_payments_newest_first(self):
        from budget_tracker.models import DebtKind
        from budget_tracker.ui.views.debts import DebtHistoryDialog

        debt = self.ctx.service.create_debt("Loan", DebtKind.PERSONAL, 100_000, 1200, 2_000)
        self.ctx.service.record_debt_payment(debt.id, self.accts["Checking"].id, 10_000,
                                             date(2026, 11, 1), today=date(2026, 11, 14))
        self.ctx.service.record_debt_payment(debt.id, self.accts["Checking"].id, 20_000,
                                             date(2026, 11, 10), today=date(2026, 11, 14))
        dialog = DebtHistoryDialog(self.ctx, debt)
        texts = self._texts(dialog.dialog.content)
        self.assertLess(texts.index("$200.00"), texts.index("$100.00"))

    def test_comparison_amounts(self):
        from budget_tracker.ui.views.debts import comparison_amounts
        self.assertEqual(comparison_amounts(""), [0, 5_000, 10_000, 20_000])
        self.assertEqual(comparison_amounts("50"), [0, 5_000, 10_000, 20_000])
        self.assertEqual(comparison_amounts("75"), [0, 5_000, 10_000, 20_000, 7_500])
        self.assertEqual(comparison_amounts("nope"), [0, 5_000, 10_000, 20_000])

    def test_savings_label_requires_both_plans_to_finish(self):
        from budget_tracker.debt_planner import DebtStrategy, DebtPlan
        from budget_tracker.ui.views.debts import savings_cents

        def plan(finished, interest):
            return DebtPlan(DebtStrategy.AVALANCHE, 0, 1, "2026-12", interest, interest, finished, [], [], None)

        self.assertEqual(savings_cents(plan(True, 1_000), plan(True, 1_400)), 400)
        self.assertIsNone(savings_cents(plan(True, 1_000), plan(True, 1_000)))
        self.assertIsNone(savings_cents(plan(False, 1_000), plan(True, 1_400)))

    def test_plan_panel_shows_both_strategies_and_chunks_the_schedule(self):
        from budget_tracker.models import DebtKind
        from budget_tracker.ui.views.debts import DebtsView

        self.ctx.service.create_debt("Loan", DebtKind.PERSONAL, 100_000, 1200, 10_000)
        view = DebtsView(self.ctx)
        view.refresh()
        texts = self._texts(view.plan_panel)
        self.assertIn("Avalanche", texts)
        self.assertIn("Snowball", texts)
        self.assertEqual(view.schedule_limit, 24)
        view._show_more(None)
        self.assertEqual(view.schedule_limit, 48)

    def test_plan_panel_lists_every_debt_in_the_schedule(self):
        from budget_tracker.models import DebtKind
        from budget_tracker.ui.views.debts import DebtsView

        self.ctx.service.create_debt("Visa", DebtKind.CREDIT_CARD, 50_000, 2400, 2_500)
        self.ctx.service.create_debt("Car", DebtKind.AUTO, 300_000, 600, 5_000)
        self.ctx.service.create_debt("Old Loan", DebtKind.PERSONAL, 0, 1200, 2_000)
        view = DebtsView(self.ctx)
        view.refresh()
        texts = self._texts(view.plan_panel)
        self.assertIn("Included in this plan", texts)
        self.assertIn("Debt payoff order", texts)
        self.assertIn("Combined monthly schedule", texts)
        self.assertIn("Visa", texts)
        self.assertIn("Car", texts)
        self.assertNotIn("Old Loan", texts)
        self.assertIn("Covers 2 debts", texts)

    def test_plan_panel_notes_when_strategies_match(self):
        from budget_tracker.models import DebtKind
        from budget_tracker.ui.views.debts import DebtsView

        self.ctx.service.create_debt("Visa", DebtKind.CREDIT_CARD, 50_000, 2400, 2_500)
        self.ctx.service.create_debt("Car", DebtKind.AUTO, 300_000, 600, 5_000)
        view = DebtsView(self.ctx)
        view.refresh()
        texts = " ".join(self._texts(view.plan_panel))
        self.assertIn("so the plans match", texts)

    def test_plan_panel_omits_match_note_when_strategies_differ(self):
        from budget_tracker.models import DebtKind
        from budget_tracker.ui.views.debts import DebtsView

        self.ctx.service.create_debt("High", DebtKind.CREDIT_CARD, 50_000, 2400, 2_500)
        self.ctx.service.create_debt("Small", DebtKind.AUTO, 40_000, 1200, 2_000)
        view = DebtsView(self.ctx)
        view._set_extra(5_000)
        texts = " ".join(self._texts(view.plan_panel))
        self.assertNotIn("so the plans match", texts)

    def test_zero_minimum_and_unfinished_plans_warn(self):
        from budget_tracker.models import DebtKind
        from budget_tracker.ui.views.debts import DebtsView

        self.ctx.service.create_debt("Loan", DebtKind.PERSONAL, 100_000, 3600, 0)
        view = DebtsView(self.ctx)
        view.refresh()
        texts = " ".join(self._texts(view.plan_panel)).lower()
        self.assertIn("does not cover", texts)
        self.assertIn("not paid off within 50 years", texts)

    def test_custom_extra_updates_the_plan(self):
        from budget_tracker.models import DebtKind
        from budget_tracker.ui.views.debts import DebtsView

        self.ctx.service.create_debt("Loan", DebtKind.PERSONAL, 100_000, 0, 10_000)
        view = DebtsView(self.ctx)
        view._set_custom_extra("200")
        self.assertEqual(view.extra_cents, 20_000)

    def test_calculate_button_applies_the_custom_extra(self):
        from budget_tracker.models import DebtKind
        from budget_tracker.ui.views.debts import DebtsView

        self.ctx.service.create_debt("Loan", DebtKind.PERSONAL, 100_000, 0, 10_000)
        view = DebtsView(self.ctx)
        view.custom_extra.value = "75"
        self.assertEqual(view.custom_calculate.content, "Calculate")
        view.custom_calculate.on_click(None)
        self.assertEqual(view.extra_cents, 7_500)

    def test_debts_chart_shows_stacked_bands_and_a_debt_panel(self):
        from budget_tracker.models import DebtKind
        from budget_tracker.ui.views.debts import DebtsView

        self.ctx.service.create_debt("Visa", DebtKind.CREDIT_CARD, 180_000, 2499, 4_800)
        self.ctx.service.create_debt("Auto", DebtKind.AUTO, 280_000, 690, 5_600)
        view = DebtsView(self.ctx)

        texts = self._texts(view.chart_panel)
        self.assertIn("Debt reduction", texts)
        self.assertIn("Debts in this plan", texts)
        self.assertIn("Visa", texts)
        self.assertIn("Auto", texts)
        self.assertTrue(any(text.startswith("Debt-free ") for text in texts))
        self.assertTrue(any(text.startswith("Est. interest ") for text in texts))
        self.assertTrue(any(text.startswith("5-year view · ") for text in texts))
        self.assertIn("escrow excluded", " ".join(texts))

    def test_debts_chart_horizon_changes_the_view(self):
        from budget_tracker.models import DebtKind
        from budget_tracker.ui.views.debts import DebtsView

        self.ctx.service.create_debt("Loan", DebtKind.PERSONAL, 100_000, 0, 5_000)
        view = DebtsView(self.ctx)
        self.assertEqual(view.chart_horizon, "60")

        view._set_horizon("12")

        self.assertEqual(view.chart_horizon, "12")
        self.assertIn(
            "1-year view", " ".join(self._texts(view.chart_panel))
        )

    def test_debts_chart_groups_debts_after_the_eighth_band(self):
        from budget_tracker.models import DebtKind
        from budget_tracker.ui.views.debts import DebtsView

        for index in range(9):
            self.ctx.service.create_debt(
                f"Debt {index}", DebtKind.PERSONAL, 10_000, 0, 5_000
            )
        view = DebtsView(self.ctx)

        texts = self._texts(view.chart_panel)
        self.assertIn("Other (2 debts)", texts)
        self.assertNotIn("Debt 8", texts)
        self.assertIn("Debt 6", texts)

    def test_debts_velocity_setup_card_appears_without_an_eligible_target(self):
        from budget_tracker.ui.views.debts import DebtsView

        view = DebtsView(self.ctx)
        texts = self._texts(view.velocity_panel.control)
        self.assertIn("Velocity banking", texts)
        self.assertIn("Add a credit card, auto loan or personal loan with a balance", " ".join(texts))

    def test_debts_velocity_setup_card_appears_for_a_card_target(self):
        from budget_tracker.models import DebtKind
        from budget_tracker.ui.views.debts import DebtsView

        self.ctx.service.create_debt("Visa", DebtKind.CREDIT_CARD, 180_000, 2499, 4_800)
        view = DebtsView(self.ctx)
        texts = self._texts(view.velocity_panel.control)
        self.assertIn("Velocity banking", texts)
        self.assertIn("Set up velocity banking", texts)

    def test_debts_velocity_card_uses_the_saved_plan(self):
        from budget_tracker.models import DebtKind
        from budget_tracker.services import VelocitySettings
        from budget_tracker.ui.views.debts import DebtsView

        debt = self.ctx.service.create_debt("Visa", DebtKind.CREDIT_CARD, 180_000, 2499, 4_800)
        self.ctx.service.set_velocity_settings(VelocitySettings(
            target_debt_ids=(debt.id or 0,),
            loc_limit_cents=1_200_000,
            loc_apr_bps=399,
            loc_balance_cents=0,
            chunk_cents=300_000,
            sweep_cents=30_000,
            reserve_cents=100_000,
        ))
        view = DebtsView(self.ctx)
        texts = self._texts(view.velocity_panel.control)
        self.assertIn("Velocity banking", texts)
        self.assertIn("Target Visa: $1,800.00 at 24.99% APR", texts)
        self.assertIn("Variable-rate scenarios", texts)
        self.assertIn("Net interest saved", texts)
        self.assertIn("Cycles / peak line", texts)
        self.assertIn("Break-even PLOC rate", " ".join(texts))
        self.assertTrue(any(text.startswith("3.99%") for text in texts))
        self.assertTrue(any(text.startswith("5.99%") for text in texts))
        self.assertTrue(any(text.startswith("7.99%") for text in texts))

    def test_velocity_card_lists_multiple_targets(self):
        from budget_tracker.models import DebtKind
        from budget_tracker.services import VelocitySettings
        from budget_tracker.ui.views.debts import DebtsView

        visa = self.ctx.service.create_debt("Visa", DebtKind.CREDIT_CARD, 180_000, 2499, 4_800)
        auto = self.ctx.service.create_debt("Auto", DebtKind.AUTO, 500_000, 690, 20_000)
        self.ctx.service.set_velocity_settings(VelocitySettings(
            target_debt_ids=(visa.id or 0, auto.id or 0),
            loc_limit_cents=1_200_000,
            loc_apr_bps=399,
            loc_balance_cents=0,
            chunk_cents=300_000,
            sweep_cents=30_000,
            reserve_cents=100_000,
        ))
        view = DebtsView(self.ctx)
        texts = self._texts(view.velocity_panel.control)
        self.assertIn("Targets (2): Visa, Auto", texts)
        self.assertIn("Target payoff", texts)
        self.assertIn("All targets paid", texts)
        self.assertNotIn("Visa", self._texts(view.plan_panel))

    def test_velocity_dialog_saves_a_valid_plan(self):
        from budget_tracker.models import DebtKind
        from budget_tracker.ui.views.velocity import VelocityPlanDialog

        debt = self.ctx.service.create_debt("Visa", DebtKind.CREDIT_CARD, 180_000, 2499, 4_800)
        dialog = VelocityPlanDialog(self.ctx, None)
        dialog.limit.value = "12000"
        dialog.apr.value = "3.99"
        dialog.loc_balance.value = "0"
        dialog.chunk.value = "3000"
        dialog.sweep.value = "300"
        dialog.reserve.value = "1000"
        dialog.reminder_day.value = "15"
        dialog._save(None)

        settings = self.ctx.service.velocity_settings()
        self.assertIsNotNone(settings)
        self.assertEqual(settings.target_debt_ids, (debt.id,))
        self.assertEqual(settings.reminder_day, 15)
        self.assertEqual(
            (settings.loc_limit_cents, settings.loc_apr_bps, settings.chunk_cents,
             settings.sweep_cents, settings.reserve_cents),
            (1_200_000, 399, 300_000, 30_000, 100_000),
        )

    def test_velocity_dialog_selects_multiple_targets(self):
        from budget_tracker.models import DebtKind
        from budget_tracker.ui.views.velocity import VelocityPlanDialog

        visa = self.ctx.service.create_debt("Visa", DebtKind.CREDIT_CARD, 180_000, 2499, 4_800)
        auto = self.ctx.service.create_debt("Auto", DebtKind.AUTO, 500_000, 690, 20_000)
        dialog = VelocityPlanDialog(self.ctx, None)
        for _, checkbox in dialog.target_checks:
            checkbox.value = True
        dialog.limit.value = "12000"
        dialog.apr.value = "3.99"
        dialog.loc_balance.value = "0"
        dialog.chunk.value = "3000"
        dialog.sweep.value = "300"
        dialog.reserve.value = "1000"
        dialog._save(None)

        settings = self.ctx.service.velocity_settings()
        self.assertIsNotNone(settings)
        self.assertEqual(set(settings.target_debt_ids), {visa.id, auto.id})

    def test_velocity_dialog_fields_have_tooltips(self):
        from budget_tracker.models import DebtKind
        from budget_tracker.ui.views.velocity import VelocityPlanDialog

        self.ctx.service.create_debt("Visa", DebtKind.CREDIT_CARD, 180_000, 2499, 4_800)
        dialog = VelocityPlanDialog(self.ctx, None)

        for field in (
            dialog.limit,
            dialog.apr,
            dialog.loc_balance,
            dialog.chunk,
            dialog.sweep,
            dialog.reserve,
        ):
            self.assertTrue(field.tooltip)
        self.assertTrue(dialog.target_checks[0][1].tooltip)
        self.assertIn("credit limit", dialog.limit.tooltip.lower())
        self.assertIn("interest", dialog.sweep.tooltip.lower())

    def test_debt_cards_are_marked_velocity_or_payoff(self):
        from budget_tracker.models import DebtKind
        from budget_tracker.services import VelocitySettings
        from budget_tracker.ui.views.debts import DebtsView

        visa = self.ctx.service.create_debt("Visa", DebtKind.CREDIT_CARD, 180_000, 2499, 4_800)
        self.ctx.service.create_debt("Auto", DebtKind.AUTO, 500_000, 690, 20_000)
        self.ctx.service.set_velocity_settings(VelocitySettings(
            target_debt_ids=(visa.id or 0,),
            loc_limit_cents=1_200_000,
            loc_apr_bps=399,
            loc_balance_cents=0,
            chunk_cents=300_000,
            sweep_cents=30_000,
            reserve_cents=100_000,
        ))
        view = DebtsView(self.ctx)

        card_texts = self._texts(view.grid)
        self.assertIn("Velocity", card_texts)
        self.assertIn("Payoff", card_texts)
        plan_texts = self._texts(view.plan_panel)
        self.assertNotIn("Visa", plan_texts)
        self.assertIn("Auto", plan_texts)

    def test_velocity_dialog_links_a_revolving_loc_account(self):
        from budget_tracker.models import DebtKind, LoanType
        from budget_tracker.ui.views.velocity import VelocityPlanDialog

        debt = self.ctx.service.create_debt("Visa", DebtKind.CREDIT_CARD, 180_000, 2499, 4_800)
        account = self.repo.add_account(Account(
            "Personal LOC",
            AccountKind.LOAN,
            opening_balance_cents=-100_000,
            apr_bps=399,
            loan_type=LoanType.REVOLVING,
            credit_limit_cents=1_200_000,
        ))
        dialog = VelocityPlanDialog(self.ctx, None)
        dialog.loc_account.value = str(account.id)
        dialog._loc_account_changed()
        self.assertTrue(dialog.apr.disabled)
        self.assertTrue(dialog.loc_balance.disabled)
        self.assertTrue(dialog.limit.disabled)
        self.assertEqual(dialog.limit.value, "12000.00")
        self.assertEqual(dialog.apr.value, "3.99")
        self.assertEqual(dialog.loc_balance.value, "1000.00")
        self.assertIn("Linked to Personal LOC", dialog.loc_note.value)

        dialog.limit.value = "12000"
        dialog.chunk.value = "3000"
        dialog.sweep.value = "300"
        dialog.reserve.value = "1000"
        dialog._save(None)

        settings = self.ctx.service.velocity_settings()
        self.assertIsNotNone(settings)
        self.assertEqual(settings.target_debt_ids, (debt.id,))
        self.assertEqual(settings.loc_account_id, account.id)
        self.assertEqual((settings.loc_balance_cents, settings.loc_apr_bps), (100_000, 399))

    def test_velocity_card_shows_linked_loc_account(self):
        from budget_tracker.models import DebtKind, LoanType
        from budget_tracker.services import VelocitySettings
        from budget_tracker.ui.views.debts import DebtsView

        debt = self.ctx.service.create_debt("Visa", DebtKind.CREDIT_CARD, 180_000, 2499, 4_800)
        account = self.repo.add_account(Account(
            "Personal LOC",
            AccountKind.LOAN,
            opening_balance_cents=-100_000,
            apr_bps=399,
            loan_type=LoanType.REVOLVING,
            credit_limit_cents=1_200_000,
        ))
        self.ctx.service.set_velocity_settings(VelocitySettings(
            target_debt_ids=(debt.id or 0,),
            loc_limit_cents=1_200_000,
            loc_apr_bps=399,
            loc_balance_cents=100_000,
            chunk_cents=300_000,
            sweep_cents=30_000,
            reserve_cents=100_000,
            loc_account_id=account.id,
        ))
        view = DebtsView(self.ctx)
        texts = " ".join(self._texts(view.velocity_panel.control))
        self.assertIn("PLOC linked to Personal LOC", texts)
        self.assertIn("3.99% APR", texts)
        self.assertIn("read from the linked account", texts)
        self.assertIn("$12,000.00 limit", texts)

    def test_velocity_reminder_dialog_and_marking(self):
        from budget_tracker.main import show_velocity_reminder_alert
        from budget_tracker.models import DebtKind
        from budget_tracker.services import VelocitySettings

        debt = self.ctx.service.create_debt("Visa", DebtKind.CREDIT_CARD, 180_000, 2499, 4_800)
        self.ctx.service.set_velocity_settings(VelocitySettings(
            target_debt_ids=(debt.id or 0,),
            loc_limit_cents=1_200_000,
            loc_apr_bps=399,
            loc_balance_cents=50_000,
            chunk_cents=300_000,
            sweep_cents=30_000,
            reserve_cents=100_000,
            reminder_day=date.today().day,
        ))
        shown = []
        self.assertTrue(show_velocity_reminder_alert(
            self.ctx, lambda: shown.append(True), quiet=False
        ))
        [dialog] = self.page.open_dialogs
        self.assertEqual(dialog.title.value, "PLOC sweep due")
        self.assertIn("Transfer $300.00", " ".join(self._texts(dialog.content)))
        self.assertFalse(show_velocity_reminder_alert(
            self.ctx, lambda: shown.append(True), quiet=False
        ))

    def test_velocity_record_draw_prefills_a_transfer(self):
        from budget_tracker.models import DebtKind, LoanType
        from budget_tracker.services import VelocitySettings
        from budget_tracker.ui.views.debts import DebtsView

        debt = self.ctx.service.create_debt("Visa", DebtKind.CREDIT_CARD, 180_000, 2499, 4_800)
        account = self.repo.add_account(Account(
            "Personal LOC",
            AccountKind.LOAN,
            opening_balance_cents=0,
            apr_bps=399,
            loan_type=LoanType.REVOLVING,
        ))
        self.ctx.service.set_velocity_settings(VelocitySettings(
            target_debt_ids=(debt.id or 0,),
            loc_limit_cents=1_200_000,
            loc_apr_bps=399,
            loc_balance_cents=0,
            chunk_cents=300_000,
            sweep_cents=30_000,
            reserve_cents=100_000,
            loc_account_id=account.id,
        ))
        view = DebtsView(self.ctx)
        view.velocity_panel._record_transfer(draw=True)

        [dialog] = self.page.open_dialogs
        texts = self._texts(dialog.content)
        self.assertIn("PLOC draw", texts)

    def test_velocity_dialog_rejects_a_chunk_above_available_credit(self):
        from budget_tracker.models import DebtKind
        from budget_tracker.ui.views.velocity import VelocityPlanDialog

        self.ctx.service.create_debt("Visa", DebtKind.CREDIT_CARD, 180_000, 2499, 4_800)
        dialog = VelocityPlanDialog(self.ctx, None)
        dialog.limit.value = "12000"
        dialog.apr.value = "3.99"
        dialog.loc_balance.value = "0"
        dialog.chunk.value = "11500"
        dialog.sweep.value = "300"
        dialog.reserve.value = "1000"
        dialog._save(None)

        self.assertIsNone(self.ctx.service.velocity_settings())
        self.assertEqual(
            dialog.chunk.error, "Chunk cannot exceed available credit after the reserve"
        )

    def test_debt_editor_lists_loan_accounts_and_uses_loan_kind(self):
        from budget_tracker.models import Account, AccountKind, DebtKind
        from budget_tracker.ui.views.debts import DebtEditor

        loan = self.repo.add_account(Account("Mortgage", AccountKind.LOAN, opening_balance_cents=-100_000))
        editor = DebtEditor(self.ctx, None)
        self.assertIn(str(loan.id), [o.key for o in editor.link.options])
        editor.name.value = "Mortgage"
        editor.kind.value = DebtKind.MORTGAGE.value
        editor.apr.value = "3.65"
        editor.minimum.value = "500.00"
        editor.link.value = str(loan.id)
        editor._link_changed()
        self.assertFalse(editor.minimum.disabled)
        self.assertFalse(editor.minimum_note.visible)
        self.assertEqual(editor.kind.value, DebtKind.MORTGAGE.value)
        editor._save(None)
        debt = self.repo.list_debts()[0]
        self.assertEqual((debt.kind, debt.balance_cents), (DebtKind.MORTGAGE, 100_000))

    def test_debt_editor_switches_a_card_kind_when_a_loan_is_linked(self):
        from budget_tracker.models import Account, AccountKind, DebtKind
        from budget_tracker.ui.views.debts import DebtEditor

        loan = self.repo.add_account(Account("Mortgage", AccountKind.LOAN, opening_balance_cents=-100_000))
        editor = DebtEditor(self.ctx, None)
        editor.kind.value = DebtKind.CREDIT_CARD.value
        editor.link.value = str(loan.id)
        editor._link_changed()
        self.assertEqual(editor.kind.value, DebtKind.PERSONAL.value)
        self.assertFalse(editor.minimum.disabled)
        self.assertFalse(editor.minimum_note.visible)

    def test_debt_editor_keeps_a_typed_minimum_when_linking_a_loan(self):
        from budget_tracker.models import Account, AccountKind, DebtKind
        from budget_tracker.ui.views.debts import DebtEditor

        loan = self.repo.add_account(Account("Mortgage", AccountKind.LOAN, opening_balance_cents=-100_000))
        editor = DebtEditor(self.ctx, None)
        editor.name.value = "Mortgage"
        editor.kind.value = DebtKind.MORTGAGE.value
        editor.apr.value = "3.65"
        editor.minimum.value = "500.00"
        editor.link.value = str(loan.id)
        editor._link_changed()
        self.assertEqual(editor.minimum.value, "500.00")
        editor._save(None)
        self.assertEqual(self.repo.list_debts()[0].minimum_cents, 50_000)

    def test_debt_editor_resets_only_a_statement_driven_minimum_when_linking_a_loan(self):
        from budget_tracker.models import Account, AccountKind
        from budget_tracker.ui.views.debts import DebtEditor

        loan = self.repo.add_account(Account("Mortgage", AccountKind.LOAN, opening_balance_cents=-100_000))
        debt = self._statement_driven_debt()
        editor = DebtEditor(self.ctx, debt)
        self.assertTrue(editor.minimum.disabled)
        self.assertEqual(editor.minimum.value, "75.00")
        editor.link.value = str(loan.id)
        editor._link_changed()
        self.assertEqual(editor.minimum.value, "105.00")
        self.assertFalse(editor.minimum.disabled)
        self.assertFalse(editor.minimum_note.visible)

    def test_debt_editor_restores_the_stored_minimum_when_unlinking(self):
        from budget_tracker.ui.views.debts import DebtEditor

        debt = self._statement_driven_debt()
        editor = DebtEditor(self.ctx, debt)
        self.assertTrue(editor.minimum.disabled)
        self.assertEqual(editor.minimum.value, "75.00")

        editor.link.value = "none"
        editor._link_changed()

        self.assertEqual(editor.minimum.value, "105.00")
        self.assertFalse(editor.minimum.disabled)
        self.assertFalse(editor.minimum_note.visible)

    def test_debt_editor_restores_the_stored_minimum_for_a_card_without_a_statement(self):
        from budget_tracker.ui.views.debts import DebtEditor

        visa = self.repo.add_account(Account("Visa", AccountKind.CREDIT_CARD))
        debt = self._statement_driven_debt()
        editor = DebtEditor(self.ctx, debt)
        self.assertTrue(editor.minimum.disabled)
        self.assertEqual(editor.minimum.value, "75.00")

        editor.link.value = str(visa.id)
        editor._link_changed()

        self.assertEqual(editor.minimum.value, "105.00")
        self.assertFalse(editor.minimum.disabled)
        self.assertFalse(editor.minimum_note.visible)

    def test_bill_paid_to_a_loan_says_loan_payment(self):
        from budget_tracker.models import Account, AccountKind, Bill, BillFrequency
        from budget_tracker.ui.views.bills import BillsView

        loan = self.repo.add_account(Account("Mortgage", AccountKind.LOAN, opening_balance_cents=-100_000))
        self.repo.add_bill(Bill(
            "Mortgage", 1_000, BillFrequency.MONTHLY, date(2026, 12, 1),
            self.accts["Checking"].id, pay_to_account_id=loan.id,
        ))
        view = BillsView(self.ctx)
        texts = self._texts(view.list)
        self.assertTrue(any("Loan payment" in text for text in texts))

    def test_bill_paid_to_a_card_says_card_payment(self):
        from budget_tracker.models import Bill, BillFrequency
        from budget_tracker.ui.views.bills import BillsView

        self.repo.add_bill(Bill(
            "Visa payment", 1_000, BillFrequency.MONTHLY, date(2026, 12, 1),
            self.accts["Checking"].id, pay_to_account_id=self.accts["Credit Card"].id,
        ))
        view = BillsView(self.ctx)
        texts = self._texts(view.list)
        self.assertTrue(any("Card payment" in text for text in texts))
        self.assertFalse(any("Loan payment" in text for text in texts))


def _dialog_rule_texts(dialog) -> list:
    return [row.content.controls[1] for row in dialog.content.content.controls]


if __name__ == "__main__":
    unittest.main()
