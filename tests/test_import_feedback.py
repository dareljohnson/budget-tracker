"""Statement import feedback: adapter choice for bank statements that mention Wise, and progress."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import flet as ft
from statement_fixture import generic_statement_words, make_generic_statement_pdf

from budget_tracker.db import connect
from budget_tracker.repository import Repository
from budget_tracker.services import BudgetService
from budget_tracker.statements import _parse_adapters
from budget_tracker.statements.model import UnsupportedStatementError, Word
from budget_tracker.ui.context import ERROR_SECONDS, AppContext
from budget_tracker.ui.theme import EXPENSE_COLOR


class TestBankStatementMentioningWise(unittest.TestCase):
    def test_a_payment_to_wise_does_not_make_it_a_wise_statement(self):
        words = generic_statement_words() + [Word("Card Purchase Wise US Inc. New York", 40, 700)]

        parsed = _parse_adapters(words)

        self.assertNotEqual(parsed.institution, "Wise US Inc.")
        plain = _parse_adapters(generic_statement_words())
        self.assertEqual(parsed.institution, plain.institution)
        self.assertEqual(
            [t.amount_cents for t in parsed.transactions], [t.amount_cents for t in plain.transactions]
        )

    def test_the_wise_error_is_kept_when_no_bank_adapter_accepts_it(self):
        with self.assertRaisesRegex(UnsupportedStatementError, "Wise"):
            _parse_adapters([Word("Wise US Inc.", 40, 10), Word("Nothing else here", 40, 30)])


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


class TestImportProgress(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = Repository(connect(":memory:"))
        self.page = _PageStub()
        self.ctx = AppContext(page=self.page, repo=self.repo, service=BudgetService(self.repo))
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.pdf = Path(folder.name) / "statement.pdf"
        make_generic_statement_pdf(self.pdf)

    def open_dialog(self, *, prepare=None):
        from budget_tracker.ui.views.statement_import import StatementImportDialog

        closed: list[bool] = []
        dialog = StatementImportDialog(self.ctx, on_close=lambda: closed.append(True))
        dialog._file_picker = SimpleNamespace(
            pick_files=mock.AsyncMock(return_value=[SimpleNamespace(path=str(self.pdf))])
        )
        seen_during: list[tuple[str, bool]] = []
        real = self.ctx.service.prepare_import

        def recording(path, account_id):
            progress = self.page.shown[-1]
            seen_during.append((progress.title.value, progress.open))
            return (prepare or real)(path, account_id)

        with mock.patch.object(self.ctx.service, "prepare_import", side_effect=recording):
            asyncio.run(dialog.open())
        return dialog, closed, seen_during

    def test_progress_is_shown_while_reading_and_replaced_by_the_review(self):
        dialog, closed, seen_during = self.open_dialog()

        self.assertEqual(seen_during[0], ("Reading statement", True))
        progress = self.page.shown[0]
        self.assertTrue(progress.modal)
        self.assertFalse(progress.open)
        self.assertIs(self.page.shown[-1], dialog.dialog)
        self.assertTrue(dialog.dialog.open)
        self.assertEqual(closed, [])

    def test_a_refused_file_closes_progress_and_leaves_a_lasting_error(self):
        def refuse(_path, _account_id):
            raise UnsupportedStatementError("Unrecognized statement layout")

        dialog, closed, _ = self.open_dialog(prepare=refuse)

        self.assertFalse(self.page.shown[0].open)
        error = self.page.shown[-1]
        self.assertIsInstance(error, ft.SnackBar)
        self.assertIn("Nothing was imported", error.content.value)
        self.assertEqual((error.bgcolor, error.show_close_icon), (EXPENSE_COLOR, True))
        self.assertEqual(error.duration, ft.Duration(seconds=ERROR_SECONDS))
        self.assertFalse(dialog.dialog.open)
        self.assertEqual(closed, [True])

    def test_an_unexpected_failure_still_releases_the_import_button(self):
        def crash(_path, _account_id):
            raise ZeroDivisionError("boom")

        from budget_tracker.ui.views.statement_import import StatementImportDialog

        closed: list[bool] = []
        dialog = StatementImportDialog(self.ctx, on_close=lambda: closed.append(True))
        dialog._file_picker = SimpleNamespace(
            pick_files=mock.AsyncMock(return_value=[SimpleNamespace(path=str(self.pdf))])
        )
        with mock.patch.object(self.ctx.service, "prepare_import", side_effect=crash):
            with self.assertRaises(ZeroDivisionError):
                asyncio.run(dialog.open())

        self.assertFalse(self.page.shown[0].open)
        self.assertEqual(closed, [True])


if __name__ == "__main__":
    unittest.main()
