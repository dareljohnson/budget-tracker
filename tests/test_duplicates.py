"""Duplicate finder: grouping rules, dismissals and the review dialog."""

import unittest
from datetime import date, timedelta
from unittest import mock

import flet as ft

from budget_tracker.db import connect
from budget_tracker.duplicates import find_duplicates
from budget_tracker.models import Transaction, TransactionType
from budget_tracker.repository import Repository
from budget_tracker.services import DUPLICATES_IGNORED_SETTING, BudgetService
from budget_tracker.ui.context import AppContext

DAY = date.today() - timedelta(days=20)


class _PageStub:
    def __init__(self) -> None:
        self.shown: list = []

    def show_dialog(self, control) -> None:
        control.open = True
        self.shown.append(control)

    def pop_dialog(self):
        for control in reversed(self.shown):
            if isinstance(control, ft.AlertDialog) and control.open:
                control.open = False
                return control
        return None

    def update(self, *_) -> None:
        pass


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = Repository(connect(":memory:"))
        self.service = BudgetService(self.repo)
        self.page = _PageStub()
        self.ctx = AppContext(page=self.page, repo=self.repo, service=self.service)
        self.accounts = {a.name: a for a in self.repo.list_accounts()}
        self.expense = {c.name: c for c in self.repo.list_categories(TransactionType.EXPENSE)}
        self.income = {c.name: c for c in self.repo.list_categories(TransactionType.INCOME)}

    def add(self, cents, description="", *, days=0, category="Shopping", type_=TransactionType.EXPENSE,
            account="Checking", to=None, source="manual") -> Transaction:
        categories = self.income if type_ == TransactionType.INCOME else self.expense
        tx = Transaction(
            cents,
            type_,
            None if type_ == TransactionType.TRANSFER else categories[category].id,
            DAY + timedelta(days=days),
            description,
            account_id=self.accounts[account].id,
            transfer_account_id=self.accounts[to].id if to else None,
            source=source,
        )
        return self.repo.add_transaction(tx)

    def groups(self, **kwargs):
        return find_duplicates(self.repo.list_transactions(), **kwargs)


class TestFindDuplicates(Base):
    def test_typed_then_imported_under_another_date_and_name(self):
        manual = self.add(4992, "AMAZON MKTPLACE", days=0, category="Groceries")
        imported = self.add(4992, "Card Purchase Amazon Mktpl*7c", days=4, source="import")
        self.add(4992, "Something else", days=30)  # outside the window

        [group] = self.groups()

        self.assertEqual([e.key for e in group.entries], [manual.id, imported.id])
        self.assertTrue(group.likely)
        self.assertEqual((group.signed_cents, group.account_name), (-4992, "Checking"))

    def test_a_transfer_and_a_card_purchase_of_the_same_amount(self):
        transfer = self.add(20000, "Top up", type_=TransactionType.TRANSFER, to="Cash")
        purchase = self.add(20000, "Card Purchase Wise US Inc.", days=5, source="import")

        [group] = self.groups()

        self.assertEqual({e.key for e in group.entries}, {transfer.id, purchase.id})
        self.assertTrue(group.likely)
        self.assertEqual(group.account_name, "Checking")

    def test_a_refund_and_an_income_row_for_the_same_credit(self):
        self.add(10500, "Zelle credit", type_=TransactionType.REFUND, category="Shopping")
        self.add(10500, "Zelle Credit From D", days=1, type_=TransactionType.INCOME, category="Other Income")

        [group] = self.groups()

        self.assertEqual(group.signed_cents, 10500)
        self.assertTrue(group.likely)

    def test_a_repeat_purchase_is_only_possible_and_a_shared_bank_reference_makes_it_likely(self):
        self.add(254, "365 Retail Markets", days=0, category="Dining Out")
        self.add(254, "365 Retail Markets", days=1, category="Dining Out")
        self.add(3635, "AMAZON MKTPLACE 12061043 2883", days=0)
        self.add(3635, "Amazon 12061043", days=4)

        by_amount = {g.signed_cents: g for g in self.groups()}

        self.assertFalse(by_amount[-254].likely)
        self.assertTrue(by_amount[-3635].likely)
        # Likely groups are listed first.
        self.assertEqual([g.signed_cents for g in self.groups()], [-3635, -254])

    def test_different_accounts_amounts_or_directions_are_not_grouped(self):
        self.add(5000, "Store")
        self.add(5000, "Store", account="Cash")
        self.add(5001, "Store")
        self.add(5000, "Store", type_=TransactionType.INCOME, category="Salary")

        self.assertEqual(self.groups(), [])

    def test_entries_chain_while_each_is_within_the_window(self):
        for days in (0, 4, 8, 20):
            self.add(4000, "Landscaping", days=days)

        [group] = self.groups()

        self.assertEqual([(e.occurred_on - DAY).days for e in group.entries], [0, 4, 8])

    def test_a_split_counts_as_one_entry_at_its_total(self):
        parts = self.repo.save_split([
            Transaction(4431, TransactionType.EXPENSE, self.expense["Groceries"].id, DAY, "Amazon",
                        account_id=self.accounts["Checking"].id),
            Transaction(3175, TransactionType.EXPENSE, self.expense["Shopping"].id, DAY, "Amazon",
                        account_id=self.accounts["Checking"].id),
        ])
        single = self.add(7606, "Amazon", days=1)

        [group] = self.groups()

        self.assertEqual(group.signed_cents, -7606)
        split_entry = next(e for e in group.entries if e.is_split)
        self.assertEqual(split_entry.ids, tuple(p.id for p in parts))
        self.assertEqual({e.key for e in group.entries}, {parts[0].id, single.id})

    def test_two_identical_transfers_are_reported_once_and_adjustments_never(self):
        self.add(2000, "Top up", type_=TransactionType.TRANSFER, to="Cash")
        self.add(2000, "Top up", days=1, type_=TransactionType.TRANSFER, to="Cash")
        for days in (0, 1):
            self.repo.add_transaction(Transaction(
                700, TransactionType.ADJUSTMENT, None, DAY + timedelta(days=days), "Balance adjustment",
                account_id=self.accounts["Checking"].id,
            ))

        self.assertEqual(len(self.groups()), 1)

    def test_account_filter(self):
        self.add(5000, "Store")
        self.add(5000, "Store", days=1)
        self.add(900, "Kiosk", account="Cash")
        self.add(900, "Kiosk", days=1, account="Cash")

        self.assertEqual(len(self.groups()), 2)
        [only] = self.groups(account_id=self.accounts["Cash"].id)
        self.assertEqual(only.signed_cents, -900)


class TestService(Base):
    def test_dismissed_groups_stay_hidden_until_another_entry_joins(self):
        self.add(254, "365 Retail Markets")
        self.add(254, "365 Retail Markets", days=1)
        [group] = self.service.find_duplicates()

        self.service.ignore_duplicates(group)
        self.service.ignore_duplicates(group)

        self.assertEqual(self.service.find_duplicates(), [])
        self.assertEqual(self.repo.get_setting(DUPLICATES_IGNORED_SETTING), f'["{group.signature}"]')

        self.add(254, "365 Retail Markets", days=2)
        [bigger] = self.service.find_duplicates()
        self.assertEqual(len(bigger.entries), 3)

    def test_since_limits_the_search_and_a_corrupt_setting_is_ignored(self):
        self.add(5000, "Store")
        self.add(5000, "Store", days=1)
        self.repo.set_setting(DUPLICATES_IGNORED_SETTING, "not json")

        self.assertEqual(len(self.service.find_duplicates()), 1)
        self.assertEqual(self.service.find_duplicates(since=DAY + timedelta(days=1)), [])


class TestDialog(Base):
    def dialog(self, **kwargs):
        from budget_tracker.ui.views.duplicates import DuplicatesDialog

        return DuplicatesDialog(self.ctx, **kwargs)

    @staticmethod
    def remove_button(card) -> ft.FilledButton:
        return card.content.controls[-1].controls[1]

    def test_nothing_is_preselected_and_one_entry_must_be_kept(self):
        first = self.add(4992, "AMAZON MKTPLACE")
        second = self.add(4992, "Card Purchase Amazon", days=3, source="import")
        dialog = self.dialog()

        self.assertIn("1 group(s) to review: 1 likely, 0 possible", dialog.summary.value)
        self.assertTrue(self.remove_button(dialog.list_column.controls[0]).disabled)

        dialog._toggle(first.id, True)
        button = self.remove_button(dialog.list_column.controls[0])
        self.assertEqual((button.content, button.disabled), ("Remove 1 selected", False))

        dialog._toggle(second.id, True)
        button = self.remove_button(dialog.list_column.controls[0])
        self.assertEqual((button.disabled, button.tooltip), (True, "Keep at least one entry"))
        dialog._remove(dialog.groups[0])
        self.assertEqual(len(self.repo.list_transactions()), 2)  # refused: both were ticked

    def test_removing_keeps_the_other_copy_and_can_be_undone_once(self):
        keep = self.add(4992, "AMAZON MKTPLACE", category="Groceries")
        gone = self.add(4992, "Card Purchase Amazon", days=3, source="import")
        changed: list[int] = []
        self.ctx.on_data_changed(lambda: changed.append(1))
        dialog = self.dialog()
        dialog._toggle(gone.id, True)

        dialog._remove(dialog.groups[0])

        self.assertEqual([t.id for t in self.repo.list_transactions()], [keep.id])
        self.assertEqual(dialog.groups, [])
        self.assertEqual(dialog.summary.value, "Nothing to review")
        self.assertTrue(dialog.undo_button.visible)
        self.assertEqual(self.page.shown[-1].content.value, "Removed 1 duplicate(s) ($49.92)")
        self.assertEqual(changed, [1])

        dialog.undo_button.on_click(None)

        self.assertEqual(len(self.repo.list_transactions()), 2)
        self.assertEqual(len(dialog.groups), 1)
        self.assertFalse(dialog.undo_button.visible)
        self.ctx.undo_last()  # the snackbar's Undo must not restore a second copy
        self.assertEqual(len(self.repo.list_transactions()), 2)

    def test_not_duplicates_dismisses_the_group(self):
        self.add(254, "365 Retail Markets")
        self.add(254, "365 Retail Markets", days=1)
        dialog = self.dialog()
        card = dialog.list_column.controls[0]

        card.content.controls[-1].controls[0].on_click(None)

        self.assertEqual(dialog.groups, [])
        self.assertEqual(self.dialog().groups, [])
        self.assertEqual(len(self.repo.list_transactions()), 2)

    def test_period_and_account_scope(self):
        old = date.today() - timedelta(days=200)
        for _ in range(2):
            self.repo.add_transaction(Transaction(
                900, TransactionType.EXPENSE, self.expense["Shopping"].id, old, "Kiosk",
                account_id=self.accounts["Cash"].id,
            ))
        self.add(5000, "Store")
        self.add(5000, "Store", days=1)

        dialog = self.dialog()
        self.assertEqual(len(dialog.groups), 1)
        dialog.period.value = "365"
        dialog.refresh()
        self.assertEqual(len(dialog.groups), 2)

        scoped = self.dialog(account_id=self.accounts["Cash"].id)
        self.assertEqual(scoped.dialog.title.value, "Find duplicates in Cash")
        self.assertEqual(scoped.groups, [])

    def test_import_result_points_at_duplicates_in_that_account(self):
        from budget_tracker.ui.views.statement_import import ImportResultDialog

        checking = self.accounts["Checking"]
        clean = ImportResultDialog(self.ctx, checking, None, 3)
        self.assertEqual([a.content for a in clean.dialog.actions], ["Done", "Check balance"])

        self.add(4992, "AMAZON MKTPLACE")
        self.add(4992, "Card Purchase Amazon", days=3, source="import")
        result = ImportResultDialog(self.ctx, checking, None, 3)
        self.assertEqual(result.duplicate_count, 1)
        self.assertEqual([a.content for a in result.dialog.actions], ["Done", "Review duplicates", "Check balance"])

        result.open()
        result.dialog.actions[1].on_click(None)
        self.assertFalse(result.dialog.open)
        self.assertEqual(self.page.shown[-1].title.value, "Find duplicates in Checking")

    def test_transactions_page_and_palette_open_the_finder(self):
        from budget_tracker.ui.views.transactions import TransactionsView

        view = TransactionsView(self.ctx)
        actions = view.control.controls[0].controls[1].controls
        button = next(a for a in actions if getattr(a, "content", None) == "Find duplicates")
        with mock.patch("budget_tracker.ui.views.transactions.DuplicatesDialog") as opened:
            button.on_click(None)
        opened.assert_called_once_with(self.ctx)


if __name__ == "__main__":
    unittest.main()
