"""Design refresh: split transactions, undo delete, drill-down, first-run checklist, shell."""

import sqlite3
import unittest
from datetime import date
from types import SimpleNamespace
from unittest import mock

import flet as ft

from budget_tracker.db import MIGRATIONS, connect, migrate, schema_version
from budget_tracker.models import Budget, Transaction, TransactionType
from budget_tracker.repository import Repository, RepositoryError
from budget_tracker.services import ONBOARDING_SETTING, BudgetService
from budget_tracker.ui.components import _transaction_subtitle, collapse_splits, split_summary
from budget_tracker.ui.context import AppContext

DAY = date(2026, 3, 21)
MONTH = "2026-03"


class _PageStub:
    def __init__(self) -> None:
        self.overlay: list = []
        self.width = None
        self.run_task = mock.Mock()

    def show_dialog(self, control) -> None:
        control.open = True
        self.overlay.append(control)

    def pop_dialog(self) -> None:
        dialogs = self.open_dialogs
        if dialogs:
            self.overlay.remove(dialogs[-1])

    def update(self, *_) -> None:
        pass

    @property
    def open_dialogs(self) -> list:
        return [c for c in self.overlay if isinstance(c, ft.AlertDialog)]

    @property
    def snackbars(self) -> list:
        return [c for c in self.overlay if isinstance(c, ft.SnackBar)]


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = Repository(connect(":memory:"))
        self.page = _PageStub()
        self.service = BudgetService(self.repo)
        self.ctx = AppContext(page=self.page, repo=self.repo, service=self.service)
        self.accounts = {a.name: a for a in self.repo.list_accounts()}
        self.expense = {c.name: c for c in self.repo.list_categories(TransactionType.EXPENSE)}
        self.income = {c.name: c for c in self.repo.list_categories(TransactionType.INCOME)}

    def part(self, category: str, cents: int, description: str = "PriceSmart", **extra) -> Transaction:
        return Transaction(
            cents,
            TransactionType.EXPENSE,
            self.expense[category].id,
            DAY,
            description,
            account_id=self.accounts["Checking"].id,
            **extra,
        )

    def split(self) -> list[Transaction]:
        return self.repo.save_split(
            [self.part("Groceries", 14830), self.part("Shopping", 4445), self.part("Other", 2000)]
        )


class TestSplitData(Base):
    def test_migration_adds_the_column_and_keeps_existing_rows(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        for version, script in enumerate(MIGRATIONS[:21], start=1):
            conn.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {version};\nCOMMIT;")
        conn.execute("INSERT INTO categories (name, type, color, icon) VALUES ('Food', 'expense', '#000000', 'HOME')")
        conn.execute("INSERT INTO accounts (name, kind, color) VALUES ('Main', 'checking', '#000000')")
        conn.execute(
            "INSERT INTO transactions (amount_cents, type, account_id, category_id, occurred_on) "
            "SELECT 500, 'expense', a.id, c.id, '2026-03-01' FROM accounts a, categories c "
            "WHERE a.name = 'Main' AND c.name = 'Food'"
        )
        conn.commit()

        migrate(conn)

        self.assertEqual(schema_version(conn), len(MIGRATIONS))
        row = conn.execute("SELECT amount_cents, split_group FROM transactions").fetchone()
        self.assertEqual((row["amount_cents"], row["split_group"]), (500, None))

    def test_parts_share_a_group_and_count_toward_their_own_categories(self):
        parts = self.split()

        self.assertEqual({p.split_group for p in parts}, {parts[0].id})
        self.assertEqual([p.id for p in self.repo.split_parts(parts[1])], [p.id for p in parts])
        totals = {t.name: t.total_cents for t in self.repo.totals_by_category(MONTH, TransactionType.EXPENSE)}
        self.assertEqual(totals, {"Groceries": 14830, "Shopping": 4445, "Other": 2000})
        self.assertEqual(self.repo.summary(MONTH).expense_cents, 21275)

    def test_budget_progress_sees_only_its_own_part(self):
        self.repo.set_budget(Budget(self.expense["Shopping"].id, MONTH, 10000))
        self.split()

        [progress] = self.repo.budget_progress(MONTH)
        self.assertEqual(progress.spent_cents, 4445)

    def test_replacing_a_split_removes_the_old_rows(self):
        parts = self.split()

        self.repo.save_split(
            [self.part("Groceries", 20000), self.part("Dining Out", 1275)],
            replace_ids=[p.id for p in parts],
        )

        rows = self.repo.list_transactions()
        self.assertEqual(sorted(r.amount_cents for r in rows), [1275, 20000])
        self.assertEqual(len({r.split_group for r in rows}), 1)

    def test_one_part_is_stored_as_a_plain_transaction(self):
        parts = self.split()

        [single] = self.repo.save_split([self.part("Groceries", 21275)], replace_ids=[p.id for p in parts])

        self.assertIsNone(single.split_group)
        self.assertEqual(len(self.repo.list_transactions()), 1)

    def test_invalid_splits_are_rejected_and_nothing_is_written(self):
        with self.assertRaisesRegex(RepositoryError, "each category once"):
            self.repo.save_split([self.part("Groceries", 100), self.part("Groceries", 200)])
        transfer = Transaction(
            100, TransactionType.TRANSFER, None, DAY,
            account_id=self.accounts["Checking"].id, transfer_account_id=self.accounts["Cash"].id,
        )
        with self.assertRaisesRegex(RepositoryError, "Only expenses"):
            self.repo.save_split([transfer, transfer])
        other_day = self.part("Shopping", 100)
        other_day.occurred_on = date(2026, 3, 22)
        with self.assertRaisesRegex(RepositoryError, "share its type"):
            self.repo.save_split([self.part("Groceries", 100), other_day])
        with self.assertRaises(RepositoryError):
            self.repo.save_split([])
        self.assertEqual(self.repo.list_transactions(), [])

    def test_delete_and_restore_keep_the_group_together(self):
        parts = self.split()
        plain = self.repo.add_transaction(self.part("Health", 900, "Pharmacy"))

        self.repo.delete_transactions([p.id for p in parts] + [plain.id])
        self.assertEqual(self.repo.list_transactions(), [])

        self.repo.restore_transactions(parts + [plain])

        rows = self.repo.list_transactions()
        self.assertEqual(len(rows), 4)
        grouped = [r for r in rows if r.split_group is not None]
        self.assertEqual(sorted(r.amount_cents for r in grouped), [2000, 4445, 14830])
        self.assertEqual(len({r.split_group for r in grouped}), 1)
        self.assertIsNone(next(r for r in rows if r.description == "Pharmacy").split_group)

    def test_statement_matching_recognises_a_split_by_its_total(self):
        parts = self.split()
        checking = self.accounts["Checking"].id

        found = self.repo.find_transaction(checking, DAY, 21275, "pricesmart")

        self.assertEqual(found.id, parts[0].id)
        self.assertIsNone(self.repo.find_transaction(checking, DAY, 21275, "Someone else"))
        self.assertIsNone(self.repo.find_transaction(checking, DAY, 99999, "PriceSmart"))


class TestSplitDisplay(Base):
    def test_listed_parts_collapse_into_one_row(self):
        self.split()
        self.repo.add_transaction(self.part("Health", 900, "Pharmacy"))

        groups = collapse_splits(self.repo.list_transactions())

        self.assertEqual(sorted(len(g) for g in groups), [1, 3])
        summary = split_summary(next(g for g in groups if len(g) == 3))
        self.assertEqual((summary.amount_cents, summary.category_name), (21275, "Split · 3 categories"))
        self.assertIn("Split · 3 categories", _transaction_subtitle(summary))

    def test_a_filtered_part_is_marked_as_part_of_a_split(self):
        self.split()

        [part] = self.repo.list_transactions(category_id=self.expense["Shopping"].id)

        self.assertEqual(collapse_splits([part]), [[part]])
        self.assertIn("Shopping (part of a split)", _transaction_subtitle(part))


class TestEditorSplit(Base):
    def editor(self, tx=None):
        from budget_tracker.ui.views.transactions import TransactionEditor

        return TransactionEditor(self.ctx, tx)

    def test_a_new_transaction_can_be_split(self):
        editor = self.editor()
        editor.amount.value = "120"
        editor.account.value = str(self.accounts["Checking"].id)
        editor.category.value = str(self.expense["Groceries"].id)
        editor.description.value = "PriceSmart"

        editor._start_split()

        self.assertTrue(editor.is_split)
        self.assertFalse(editor.category.visible)
        self.assertTrue(editor.split_section.visible)
        self.assertEqual(editor.split_remaining.value, "Enter an amount for each part")
        (first_category, first_amount), (second_category, second_amount) = editor.split_rows
        self.assertEqual(first_category.value, str(self.expense["Groceries"].id))
        first_amount.value = "80"
        editor._refresh_split()
        self.assertEqual(editor.split_remaining.value, "$40.00 left to assign")
        second_category.value = str(self.expense["Shopping"].id)
        second_amount.value = "40"
        editor._refresh_split()
        self.assertEqual(editor.split_remaining.value, "Fully assigned")

        editor._save(None)

        rows = self.repo.list_transactions()
        self.assertEqual(sorted((r.category_name, r.amount_cents) for r in rows), [("Groceries", 8000), ("Shopping", 4000)])
        self.assertEqual(len({r.split_group for r in rows}), 1)
        self.assertEqual({r.description for r in rows}, {"PriceSmart"})

    def test_parts_that_do_not_add_up_are_not_saved(self):
        editor = self.editor()
        editor.dialog.update = lambda: None
        editor.amount.value = "120"
        editor.account.value = str(self.accounts["Checking"].id)
        editor._start_split()
        editor.split_rows[0][1].value = "80"
        editor.split_rows[1][1].value = "30"

        editor._save(None)

        self.assertEqual(editor.amount.error, "The parts add up to $110.00")
        self.assertEqual(self.repo.list_transactions(), [])

    def test_the_same_category_twice_is_flagged(self):
        editor = self.editor()
        editor.dialog.update = lambda: None
        editor.amount.value = "100"
        editor.account.value = str(self.accounts["Checking"].id)
        editor._start_split()
        for dropdown, field in editor.split_rows:
            dropdown.value = str(self.expense["Groceries"].id)
            field.value = "50"

        editor._save(None)

        self.assertEqual(editor.split_rows[1][0].error_text, "Already used above")
        self.assertEqual(self.repo.list_transactions(), [])

    def test_editing_a_split_loads_every_part_and_can_merge_it_back(self):
        parts = self.split()

        editor = self.editor(self.repo.get_transaction(parts[1].id))

        self.assertEqual(editor.amount.value, "212.75")
        self.assertEqual([field.value for _, field in editor.split_rows], ["148.30", "44.45", "20.00"])
        editor._remove_split_row(editor.split_rows[2])
        editor._remove_split_row(editor.split_rows[1])
        self.assertFalse(editor.is_split)
        self.assertTrue(editor.category.visible)
        self.assertEqual(editor.category.value, str(self.expense["Groceries"].id))

        editor._save(None)

        [row] = self.repo.list_transactions()
        self.assertEqual((row.amount_cents, row.category_name, row.split_group), (21275, "Groceries", None))

    def test_transfers_and_debt_payments_offer_no_split(self):
        editor = self.editor()
        editor._type_changed(SimpleNamespace(control=SimpleNamespace(selected=[TransactionType.TRANSFER.value])))
        self.assertFalse(editor.split_button.visible)

        linked = self.part("Groceries", 500)
        linked.debt_id = 1
        self.assertFalse(self.editor(linked).split_button.visible)


class TestTransactionsView(Base):
    def view(self):
        from budget_tracker.ui.views.transactions import TransactionsView

        with mock.patch.object(BudgetService, "current_month", return_value=MONTH):
            return TransactionsView(self.ctx)

    def test_a_split_is_listed_and_counted_once(self):
        self.split()
        with mock.patch.object(BudgetService, "current_month", return_value=MONTH):
            view = self.view()
            self.assertEqual(len(view.list_column.controls), 1)
            self.assertEqual(view.footer.controls[0].value, "1 transaction(s)")
            self.assertIn("$212.75", view.footer.controls[2].value)

    def test_deleting_a_split_removes_every_part_and_undo_restores_them(self):
        parts = self.split()
        with mock.patch.object(BudgetService, "current_month", return_value=MONTH):
            view = self.view()

            view._delete(self.repo.get_transaction(parts[2].id))

            self.assertEqual(self.repo.list_transactions(), [])
            self.assertEqual(self.page.snackbars[-1].content.value, "Deleted PriceSmart ($212.75)")
            self.assertTrue(self.ctx.undo_last())
            self.assertEqual(len(self.repo.list_transactions()), 3)
            self.assertEqual(len(view.list_column.controls), 1)

    def test_drill_down_filters_and_shows_removable_chips(self):
        self.split()
        with mock.patch.object(BudgetService, "current_month", return_value="2026-04"):
            view = self.view()
            self.assertFalse(view.filter_chips.visible)

            view.show_filtered(category_id=self.expense["Shopping"].id, month=MONTH)

            self.assertEqual(
                [chip.label.value for chip in view.filter_chips.controls], ["Shopping", "March 2026"]
            )
            self.assertEqual(view.footer.controls[0].value, "1 transaction(s)")

            view.filter_chips.controls[0].on_delete(None)
            self.assertEqual(view.category_filter.value, "all")
            self.assertEqual(view.footer.controls[0].value, "1 transaction(s)")  # the whole split, once

            view.filter_chips.controls[0].on_delete(None)
            self.assertEqual(view.month_filter.value, "2026-04")
            self.assertFalse(view.filter_chips.visible)


class TestUndo(Base):
    def test_undo_runs_once(self):
        calls: list[int] = []
        self.ctx.offer_undo("Deleted", lambda: calls.append(1))

        snack = self.page.snackbars[-1]
        self.assertEqual(snack.action.label, "Undo")
        snack.on_action(None)

        self.assertEqual(calls, [1])
        self.assertFalse(self.ctx.undo_last())

    def test_undo_expires(self):
        from budget_tracker.ui import context

        calls: list[int] = []
        with mock.patch.object(context.time, "monotonic", return_value=100.0):
            self.ctx.offer_undo("Deleted", lambda: calls.append(1))
        with mock.patch.object(context.time, "monotonic", return_value=100.0 + 60):
            self.assertFalse(self.ctx.undo_last())
        self.assertEqual(calls, [])

    def test_a_failed_restore_is_reported(self):
        from budget_tracker.ui.views.transactions import TransactionsView

        tx = self.repo.add_transaction(self.part("Health", 900, "Pharmacy"))
        view = TransactionsView(self.ctx)
        view._delete(self.repo.get_transaction(tx.id))
        self.repo.conn.execute("DELETE FROM categories WHERE id = ?", (self.expense["Health"].id,))

        self.assertTrue(self.ctx.undo_last())

        self.assertIn("Could not restore", self.page.snackbars[-1].content.value)
        self.assertEqual(self.repo.list_transactions(), [])


class TestOnboarding(Base):
    def test_an_empty_ledger_starts_the_checklist(self):
        state = self.service.onboarding()

        self.assertEqual((state.accounts_done, state.transactions_done, state.budgets_done), (False, False, False))
        self.assertEqual(self.repo.get_setting(ONBOARDING_SETTING), "active")

    def test_steps_tick_off_and_the_checklist_finishes_itself(self):
        self.service.onboarding()
        account = self.accounts["Checking"]
        account.opening_balance_cents = 50000
        self.repo.update_account(account)
        self.assertEqual(self.service.onboarding().done_count, 1)

        self.repo.add_transaction(self.part("Groceries", 500))
        self.assertEqual(self.service.onboarding().done_count, 2)

        self.repo.set_budget(Budget(self.expense["Groceries"].id, MONTH, 10000))
        self.assertIsNone(self.service.onboarding())
        self.assertEqual(self.repo.get_setting(ONBOARDING_SETTING), "done")

    def test_a_ledger_with_data_never_sees_it(self):
        self.repo.add_transaction(self.part("Groceries", 500))

        self.assertIsNone(self.service.onboarding())
        self.repo.delete_transaction(self.repo.list_transactions()[0].id)
        self.assertIsNone(self.service.onboarding())

    def test_skipping_hides_it_for_good(self):
        self.service.onboarding()
        self.service.dismiss_onboarding()

        self.assertIsNone(self.service.onboarding())


class TestDashboard(Base):
    def test_welcome_card_drives_the_shell_and_can_be_skipped(self):
        from budget_tracker.ui.views.dashboard import DashboardView

        steps: list[str] = []
        view = DashboardView(self.ctx, on_onboarding=steps.append)
        welcome = view.body.controls[0].content
        self.assertEqual(welcome.controls[0].controls[0].controls[0].value, "Welcome to Budget Tracker")

        for row in welcome.controls[2:]:
            for control in row.controls:
                if isinstance(control, ft.FilledTonalButton):
                    control.on_click(None)
        self.assertEqual(steps, ["accounts", "transaction", "import", "budgets"])

        welcome.controls[0].controls[1].on_click(None)  # Skip for now
        self.assertEqual(len(view.body.controls), 2)

    def test_no_welcome_card_without_a_shell_handler(self):
        from budget_tracker.ui.views.dashboard import DashboardView

        self.assertEqual(len(DashboardView(self.ctx).body.controls), 2)
        self.assertIsNone(self.repo.get_setting(ONBOARDING_SETTING))

    def test_category_rows_drill_down_with_the_shown_month(self):
        from budget_tracker.models import BudgetProgress, CategoryTotal
        from budget_tracker.ui.views.dashboard import DashboardView

        chosen: list[int] = []
        breakdown = DashboardView._breakdown([CategoryTotal(7, "Groceries", "#43A047", 5000)], chosen.append)
        breakdown.controls[-1].on_click(None)
        budgets = DashboardView._budget_alerts(
            [BudgetProgress(1, 9, "Dining", "#FB8C00", "RESTAURANT", 10000, 2500)], chosen.append
        )
        budgets.controls[-1].on_click(None)
        self.assertEqual(chosen, [7, 9])

        opened: list[tuple[int, str]] = []
        self.repo.add_transaction(self.part("Groceries", 500))
        view = DashboardView(self.ctx, on_view_category=lambda cid, month: opened.append((cid, month)))
        view.month_selector.month = MONTH
        view.refresh()
        view.body.controls[0].controls[0].content.controls[-1].on_click(None)
        self.assertEqual(opened, [(self.expense["Groceries"].id, MONTH)])


class TestShell(unittest.TestCase):
    def test_flat_page_order_follows_the_groups(self):
        from budget_tracker import main as shell

        labels = [item[0] for item in shell.NAV_ITEMS]
        self.assertEqual(
            labels,
            ["Dashboard", "Year", "Reports", "Transactions", "Accounts", "Bills",
             "Budgets", "Goals", "Debts", "Categories", "Help"],
        )
        self.assertEqual(shell.RAIL_PAGE_COUNT, 9)
        for name in ("REPORTS", "TRANSACTIONS", "ACCOUNTS", "BILLS", "BUDGETS", "GOALS", "DEBTS", "CATEGORIES", "HELP"):
            self.assertEqual(labels[getattr(shell, f"{name}_INDEX")].upper(), name)

    def test_shortcuts(self):
        from budget_tracker.main import shortcut_action

        self.assertEqual(shortcut_action("k", ctrl=True), ("palette", None))
        self.assertEqual(shortcut_action("N", ctrl=True), ("add", None))
        self.assertEqual(shortcut_action("Z", ctrl=True), ("undo", None))
        self.assertEqual(shortcut_action("1", ctrl=True), ("page", 0))
        self.assertEqual(shortcut_action("9", ctrl=True), ("page", 8))
        self.assertIsNone(shortcut_action("0", ctrl=True))
        self.assertIsNone(shortcut_action("K", ctrl=False))
        self.assertIsNone(shortcut_action("Enter", ctrl=True))

    def test_shortcuts_wait_for_dialogs_but_not_snackbars(self):
        from budget_tracker.main import blocking_dialog_open

        page = SimpleNamespace(_dialogs=SimpleNamespace(controls=[]))
        self.assertFalse(blocking_dialog_open(page))
        self.assertFalse(blocking_dialog_open(SimpleNamespace()))
        snack = ft.SnackBar(content=ft.Text("x"))
        snack.open = True
        page._dialogs.controls.append(snack)
        self.assertFalse(blocking_dialog_open(page))
        dialog = ft.AlertDialog()
        dialog.open = True
        page._dialogs.controls.append(dialog)
        self.assertTrue(blocking_dialog_open(page))
        dialog.open = False
        self.assertFalse(blocking_dialog_open(page))

    def rail(self, **handlers):
        from budget_tracker.ui.shell import NavRail

        noop = {name: (lambda *_: None) for name in ("on_select", "on_add", "on_search", "on_settings", "on_help", "on_toggle")}
        return NavRail(version="1.0", **{**noop, **handlers})

    @staticmethod
    def texts(control) -> list[str]:
        found: list[str] = []
        if isinstance(control, ft.Text):
            found.append(control.value)
        children = list(getattr(control, "controls", None) or [])
        child = getattr(control, "content", None)
        if child is not None and not isinstance(child, str):
            children.append(child)
        for child in children:
            found += TestShell.texts(child)
        return found

    def test_rail_groups_pages_and_collapses_to_icons(self):
        from budget_tracker.ui.shell import RAIL_COLLAPSED_WIDTH, RAIL_WIDTH

        selected: list[int] = []
        rail = self.rail(on_select=selected.append)
        texts = self.texts(rail.control)
        for label in ("OVERVIEW", "MONEY", "PLANNING", "Dashboard", "Debts", "v1.0"):
            self.assertIn(label, texts)
        self.assertNotIn("Categories", texts)
        self.assertEqual(rail.control.width, RAIL_WIDTH)

        entries = [c for c in rail.control.content.controls[0].controls if isinstance(c, ft.Container) and c.on_click and c.tooltip and "Ctrl+" in c.tooltip and "(" in c.tooltip]
        pages = [c for c in entries if not c.tooltip.startswith("Find")]
        self.assertEqual(len(pages), 9)
        pages[5].on_click(None)
        self.assertEqual(selected, [5])
        self.assertEqual(pages[0].bgcolor, ft.Colors.PRIMARY_CONTAINER)

        rail.render(None, collapsed=True, pinned=True)
        self.assertEqual(rail.control.width, RAIL_COLLAPSED_WIDTH)
        self.assertNotIn("Dashboard", self.texts(rail.control.content.controls[0]))
        footer = rail.control.content.controls[1]
        self.assertEqual(footer.controls[2].tooltip, "Expand navigation")

        rail.render(0, collapsed=True, pinned=False)  # collapsed by a narrow window
        self.assertFalse(rail.control.content.controls[1].controls[2].visible)

    def palette(self, ran: list[str]):
        from budget_tracker.ui.shell import Command, CommandPalette

        commands = [
            Command("Go to Dashboard", "Ctrl+1", ft.Icons.DASHBOARD, lambda: ran.append("dashboard")),
            Command("Go to Debts", "Ctrl+9", ft.Icons.CREDIT_SCORE, lambda: ran.append("debts")),
            Command("Pay card…", "Accounts", ft.Icons.CREDIT_CARD, lambda: ran.append("pay")),
        ]
        page = _PageStub()
        return CommandPalette(page, lambda: commands), page

    def test_palette_filters_moves_and_runs(self):
        from budget_tracker.ui.shell import match_commands

        ran: list[str] = []
        palette, page = self.palette(ran)
        self.assertEqual([c.label for c in match_commands(palette._commands(), "go de")], ["Go to Debts"])
        self.assertEqual([c.label for c in match_commands(palette._commands(), "accounts")], ["Pay card…"])

        palette.open()
        palette.open()  # a second Ctrl+K does not stack another dialog
        self.assertEqual(len(page.open_dialogs), 1)
        self.assertTrue(palette.is_open)

        palette.filter("go")
        palette.move(1)
        palette.move(1)
        self.assertEqual(palette.index, 0)  # wraps around two matches
        palette.move(-1)
        with mock.patch.object(ft.AlertDialog, "update"):
            palette.run()
        self.assertEqual(ran, ["debts"])
        self.assertFalse(palette.is_open)

        palette.filter("zzz")
        palette.run()
        self.assertEqual(ran, ["debts"])
        self.assertEqual(TestShell.texts(palette._rows), ["Nothing matches"])


if __name__ == "__main__":
    unittest.main()
