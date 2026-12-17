"""Application services that sit between the UI and the repository."""

from __future__ import annotations

import calendar
import csv
import hashlib
import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from .cashflow import (
    CardMinimum,
    CashFlowForecast,
    ForecastBill,
    clamped_day,
    forecast,
    income_dates,
)
from .debt_planner import (
    DebtInput,
    DebtPlan,
    DebtStrategy,
    monthly_interest_cents,
    next_month_extra_allocation,
    plan_payoff,
)
from .duplicates import DuplicateGroup, find_duplicates as _find_duplicates
from .formatting import format_money, month_key, shift_month
from .matching import MatchCandidate, match_candidates as _match_candidates
from .models import (
    Account,
    AccountBalance,
    AccountKind,
    Bill,
    BudgetProgress,
    CategoryTotal,
    DailySpend,
    Debt,
    DebtKind,
    DueBill,
    IncomeFrequency,
    IncomeSchedule,
    LoanType,
    MonthTotal,
    MinimumPayment,
    MinimumPaymentStatus,
    Reconciliation,
    Statement,
    Summary,
    SavingsGoal,
    Transaction,
    TransactionType,
)
from .receipts.parser import ReceiptDraft
from .receipts.storage import delete_receipt_file, store_receipt
from .repository import Repository, RepositoryError
from .statements import load_statement
from .statements.model import ImportPreview, ImportRow
from .velocity_planner import (
    VelocityComparison,
    VelocityInput,
    VelocityResult,
    VelocityTarget,
    compare_velocity,
    rate_scenarios,
)
from .workbook_export import export_workbook

# The Debts payoff plan's extra and strategy are shared with the Bills page.
DEBT_EXTRA_SETTING = "debt_extra_cents"
DEBT_STRATEGY_SETTING = "debt_strategy"
VELOCITY_SETTING = "velocity_plan"
VELOCITY_REMINDER_SENT_SETTING = "velocity_reminder_sent"


RECEIPT_CATEGORY_KEYWORDS: list[tuple[tuple[str, ...], str]] = [
    (("fuel", "gas", "station", "shell", "chevron", "exxon"), "Transportation"),
    (("grocery", "groceries", "market", "supermarket", "kroger", "publix"), "Groceries"),
    (("restaurant", "cafe", "coffee", "diner", "pizza", "grill"), "Dining Out"),
    (("pharmacy", "drugstore", "cvs", "walgreens"), "Health"),
]


def _csv_safe(value: str) -> str:
    """Neutralize spreadsheet formula injection in user-provided text."""
    return f"'{value}" if value[:1] in ("=", "+", "-", "@", "\t", "\r") else value


def _fees_are_separate(statement: Statement) -> bool:
    """Whether the printed fee is an extra subtraction outside the printed withdrawals total.

    The import gate accepts two ending-balance identities: fees inside withdrawals, and fees
    separate from them. Only the second leaves a fee that no parsed row accounts for.
    """
    if statement.fees_cents <= 0:
        return False
    plain = statement.beginning_cents + statement.deposits_cents - statement.withdrawals_cents
    return plain != statement.ending_cents and plain - statement.fees_cents == statement.ending_cents


@dataclass(slots=True, frozen=True)
class DashboardData:
    month: str
    month_summary: Summary
    accounts: list[AccountBalance]
    expense_by_category: list[CategoryTotal]
    trend: list[MonthTotal]
    recent: list[Transaction]
    budgets: list[BudgetProgress]
    upcoming_bills: list[DueBill]
    top_days: list[DailySpend]

    @property
    def net_worth_cents(self) -> int:
        return sum(a.balance_cents for a in self.accounts)

    @property
    def alerts(self) -> list[BudgetProgress]:
        return [b for b in self.budgets if b.status != "ok"]


@dataclass(slots=True, frozen=True)
class YearMonth:
    month: str
    budget_cents: int
    has_budget: bool
    income_cents: int
    spending_cents: int

    @property
    def difference_cents(self) -> int:
        return self.budget_cents - self.spending_cents

    @property
    def net_cents(self) -> int:
        return self.income_cents - self.spending_cents


@dataclass(slots=True, frozen=True)
class YearOverview:
    year: int
    months: list[YearMonth]
    elapsed_months: int
    elapsed_fraction: float
    ytd_budget_cents: int
    ytd_spending_cents: int
    ytd_income_cents: int
    budgeted_months: int
    forecast_spending_cents: int | None
    prior_spending_cents: int | None
    prior_income_cents: int | None

    @property
    def ytd_difference_cents(self) -> int:
        return self.ytd_budget_cents - self.ytd_spending_cents

    @property
    def has_data(self) -> bool:
        return any(month.income_cents or month.spending_cents or month.has_budget for month in self.months)


@dataclass(slots=True, frozen=True)
class GoalScheduleMonth:
    """One month of a goal's original fixed plan."""

    month: str  # YYYY-MM
    required_cents: int
    cumulative_cents: int


@dataclass(slots=True, frozen=True)
class SavingsGoalProgress:
    goal: SavingsGoal
    account_name: str
    contributed_cents: int
    progress_cents: int
    remaining_cents: int
    required_monthly_cents: int
    months_left: int
    contributed_this_month_cents: int
    state: str  # active | reached | overdue
    plan: list[GoalScheduleMonth]


@dataclass(slots=True, frozen=True)
class DebtSummary:
    debt: Debt
    balance_cents: int
    effective_minimum_cents: int
    minimum_from_statement: bool
    statement_month: str | None
    monthly_interest_cents: int
    minimum_below_interest: bool
    account_name: str | None
    apr_bps: int = 0
    loan_type: LoanType | None = None
    property_name: str | None = None
    property_value_cents: int | None = None
    maturity_date: date | None = None
    pi_payment_cents: int | None = None
    minimum_after_cents: int | None = None
    minimum_after_date: date | None = None

    @property
    def property_equity_cents(self) -> int | None:
        """Market value minus this debt's unpaid principal; None when no property is linked."""
        if self.property_value_cents is None:
            return None
        return self.property_value_cents - self.balance_cents


@dataclass(frozen=True, slots=True)
class VelocitySettings:
    """The saved setup for a cycled personal line-of-credit plan."""

    target_debt_ids: tuple[int, ...]
    loc_limit_cents: int
    loc_apr_bps: int
    loc_balance_cents: int
    chunk_cents: int
    sweep_cents: int
    reserve_cents: int
    loc_account_id: int | None = None
    reminder_day: int | None = None


@dataclass(frozen=True, slots=True)
class VelocityReminder:
    title: str
    body: str
    month: str
    kind: str  # sweep | draw
    amount_cents: int = 0


@dataclass(frozen=True, slots=True)
class StatementReminder:
    account_id: int
    account_name: str
    statement_date: date
    due_date: date | None
    days_until: int
    owed_cents: int
    limit_cents: int | None
    utilization: float | None


ONBOARDING_SETTING = "onboarding"
DUPLICATES_IGNORED_SETTING = "duplicates_ignored"
_MAX_IGNORED_DUPLICATES = 500
_SEEDED_ACCOUNT_NAMES = {"Checking", "Credit Card", "Cash"}


@dataclass(slots=True, frozen=True)
class OnboardingState:
    """First-run checklist progress shown on the Dashboard."""

    accounts_done: bool
    transactions_done: bool
    budgets_done: bool

    @property
    def done_count(self) -> int:
        return sum((self.accounts_done, self.transactions_done, self.budgets_done))

    @property
    def complete(self) -> bool:
        return self.done_count == 3


class BudgetService:
    def __init__(self, repo: Repository) -> None:
        self.repo = repo

    def onboarding(self) -> OnboardingState | None:
        """The first-run checklist, or None once it is finished, dismissed or never applied.

        The checklist starts only for a ledger that is empty the first time this runs, so an
        owner who already has data is never shown it.
        """
        status = self.repo.get_setting(ONBOARDING_SETTING)
        if status == "done":
            return None
        has_transactions = self.repo.has_any_transactions()
        has_budgets = self.repo.has_any_budgets()
        if status is None:
            status = "done" if (has_transactions or has_budgets) else "active"
            self.repo.set_setting(ONBOARDING_SETTING, status)
            if status == "done":
                return None
        accounts = self.repo.list_accounts()
        accounts_done = (
            has_transactions
            or any(account.opening_balance_cents for account in accounts)
            or {account.name for account in accounts} != _SEEDED_ACCOUNT_NAMES
        )
        state = OnboardingState(accounts_done, has_transactions, has_budgets)
        if state.complete:
            self.dismiss_onboarding()
            return None
        return state

    def dismiss_onboarding(self) -> None:
        self.repo.set_setting(ONBOARDING_SETTING, "done")

    # ---------- duplicates ----------
    def _ignored_duplicates(self) -> list[str]:
        try:
            stored = json.loads(self.repo.get_setting(DUPLICATES_IGNORED_SETTING) or "[]")
        except ValueError:
            return []
        return [item for item in stored if isinstance(item, str)] if isinstance(stored, list) else []

    def find_duplicates(self, *, since: date | None = None, account_id: int | None = None) -> list[DuplicateGroup]:
        """Entries that were probably recorded twice, leaving out groups the owner dismissed."""
        transactions = self.repo.list_transactions()
        if since is not None:
            transactions = [tx for tx in transactions if tx.occurred_on >= since]
        return _find_duplicates(
            transactions, ignored=frozenset(self._ignored_duplicates()), account_id=account_id
        )

    def ignore_duplicates(self, group: DuplicateGroup) -> None:
        """Remember that these entries are separate purchases, so the group is not shown again.

        The memory is tied to this exact set of entries: if another matching entry appears
        later, the larger group is shown.
        """
        ignored = self._ignored_duplicates()
        if group.signature not in ignored:
            ignored.append(group.signature)
        self.repo.set_setting(DUPLICATES_IGNORED_SETTING, json.dumps(ignored[-_MAX_IGNORED_DUPLICATES:]))

    @staticmethod
    def current_month(today: date | None = None) -> str:
        return month_key(today or date.today())

    def dashboard(self, month: str, *, trend_months: int = 6) -> DashboardData:
        months = [shift_month(month, -i) for i in range(trend_months - 1, -1, -1)]
        return DashboardData(
            month=month,
            month_summary=self.repo.summary(month),
            accounts=self.repo.account_balances(),
            expense_by_category=self.repo.totals_by_category(month, TransactionType.EXPENSE),
            trend=self.repo.monthly_totals(months),
            recent=self.repo.list_transactions(limit=6),
            budgets=self.repo.budget_progress(month),
            upcoming_bills=self.due_bills(),
            top_days=self.repo.top_spending_days(month),
        )

    def available_years(self) -> list[int]:
        return self.repo.data_years()

    def year_overview(
        self,
        year: int,
        today: date | None = None,
        *,
        through: date | None = None,
    ) -> YearOverview:
        """Monthly budget-vs-spending and cash flow for one year.

        The YTD figures cover January through the chosen month for the current year, all twelve
        months for a past year, and nothing for a future year. The year-end projection is a simple
        run-rate: YTD spending divided by the fraction of the year elapsed, times twelve. The
        current month counts only its elapsed days, so a mid-month estimate is not divided by a
        whole month. ``through`` limits the aggregates to transactions on or before that date;
        callers use it so a future-dated transaction in the current month does not appear as
        actual spending.
        """
        today = today or date.today()
        if year < today.year:
            elapsed = 12
            elapsed_fraction = 12.0
        elif year == today.year:
            elapsed = today.month
            elapsed_fraction = (today.month - 1) + today.day / calendar.monthrange(
                today.year, today.month
            )[1]
        else:
            elapsed = 0
            elapsed_fraction = 0.0
        months = [f"{year:04d}-{month:02d}" for month in range(1, 13)]
        totals = {total.month: total for total in self.repo.monthly_totals(months, through=through)}
        budgets = self.repo.budget_totals(months)
        year_months: list[YearMonth] = []
        for month in months:
            total = totals.get(month)
            limit, count = budgets.get(month, (0, 0))
            year_months.append(
                YearMonth(
                    month=month,
                    budget_cents=limit,
                    has_budget=count > 0,
                    income_cents=total.income_cents if total else 0,
                    spending_cents=total.expense_cents if total else 0,
                )
            )
        elapsed_months = year_months[:elapsed]
        ytd_budget = sum(month.budget_cents for month in elapsed_months)
        ytd_spending = sum(month.spending_cents for month in elapsed_months)
        ytd_income = sum(month.income_cents for month in elapsed_months)
        budgeted_months = sum(1 for month in elapsed_months if month.has_budget)
        forecast = None
        if elapsed and year == today.year and elapsed_fraction and (ytd_budget or ytd_spending or ytd_income):
            forecast = round(ytd_spending / elapsed_fraction * 12)
        prior_spending = prior_income = None
        if elapsed:
            prior_months = [f"{year - 1:04d}-{month:02d}" for month in range(1, elapsed + 1)]
            prior_through = None
            if through is not None and through.year == year:
                # Compare the same slice of the prior year, not a full final month on one side
                # and a partial one on the other.
                prior_day = min(through.day, calendar.monthrange(year - 1, through.month)[1])
                prior_through = date(year - 1, through.month, prior_day)
            prior = self.repo.monthly_totals(prior_months, through=prior_through)
            if any(month.income_cents or month.expense_cents for month in prior):
                prior_spending = sum(month.expense_cents for month in prior)
                prior_income = sum(month.income_cents for month in prior)
        return YearOverview(
            year=year,
            months=year_months,
            elapsed_months=elapsed,
            elapsed_fraction=elapsed_fraction,
            ytd_budget_cents=ytd_budget,
            ytd_spending_cents=ytd_spending,
            ytd_income_cents=ytd_income,
            budgeted_months=budgeted_months,
            forecast_spending_cents=forecast,
            prior_spending_cents=prior_spending,
            prior_income_cents=prior_income,
        )

    def statement_reminders(
        self, today: date | None = None, within_days: int | None = None
    ) -> list[StatementReminder]:
        """Credit cards whose statement close is today or within the reminder window."""
        today = today or date.today()
        window = self.repo.reminder_days() if within_days is None else max(0, within_days)
        reminders: list[StatementReminder] = []
        for balance in self.repo.account_balances():
            account = balance.account
            if account.kind is not AccountKind.CREDIT_CARD or account.statement_day is None:
                continue
            statement = account.next_statement_date(today)
            if statement is None:
                continue
            days = (statement - today).days
            if days < 0 or days > window or balance.owed_cents <= 0:
                continue
            reminders.append(
                StatementReminder(
                    account_id=account.id or 0,
                    account_name=account.name,
                    statement_date=statement,
                    due_date=account.statement_due_date(today),
                    days_until=days,
                    owed_cents=balance.owed_cents,
                    limit_cents=account.credit_limit_cents,
                    utilization=account.credit_utilization(balance.owed_cents),
                )
            )
        return sorted(reminders, key=lambda item: (item.days_until, item.account_name.casefold()))

    def due_bills(self, today: date | None = None) -> list[DueBill]:
        """Bills that are overdue or due within the user's reminder window."""
        return self.repo.due_bills(today or date.today(), self.repo.reminder_days())

    # ---------- cash flow and income plan ----------
    FULL_CASH_FLOW_HORIZON = 90

    def cash_flow(self, today: date | None = None, horizon_days: int = 90) -> CashFlowForecast:
        """Assemble a daily liquid-balance forecast from bills, minimums, income and transactions.

        The forecast is always projected for the full 90 days; ``points``, ``events`` and
        ``lowest`` are then limited to ``horizon_days`` while ``at_30``/``at_60``/``at_90`` and
        ``endings_by_account`` stay full-horizon. Starting balances are as of the end of today.
        """
        today = today or date.today()
        horizon = max(0, horizon_days)
        full_end = today + timedelta(days=self.FULL_CASH_FLOW_HORIZON)
        accounts = self.repo.list_accounts()
        liquid = [account for account in accounts if account.liquid]
        if not liquid:
            return CashFlowForecast(
                points=[],
                events=[],
                starting_cents=0,
                lowest_date=today,
                lowest_cents=0,
                at_30=0,
                at_60=0,
                at_90=0,
                endings_by_account={},
                has_income=False,
            )

        liquid_ids = {account.id for account in liquid}
        balances = {
            account.id: self.repo.account_balance_as_of(account.id, today) for account in liquid
        }
        scheduled = self.repo.scheduled_transactions(today, full_end)
        bills: list[ForecastBill] = []
        card_owed: dict[int, int] = {}
        card_bill_targets: set[int] = set()
        open_bill_targets: set[int] = set()
        for bill in self.repo.list_bills(include_inactive=False):
            if not bill.is_card_payment:
                bills.append(ForecastBill(bill, bill.amount_cents))
                continue
            target = bill.pay_to_account_id
            if target is None:  # defensive: is_card_payment implies a target
                continue
            if bill.next_due <= full_end:
                # A card-payment bill replaces that card's minimums whether or not the bill's
                # own source account is liquid; paying from another card or loan still counts.
                card_bill_targets.add(target)
            owed = self.repo.amount_owed_as_of(target, today)
            if owed <= 0:
                continue
            if bill.amount_cents == 0:
                if bill.account_id not in liquid_ids:
                    # The engine only projects payments made from liquid accounts. A loan- or
                    # card-funded open bill must not claim the card's one open-bill slot and
                    # hide a later checking/savings/cash-funded bill.
                    continue
                # Only the earliest projectable open bill per card projects the balance. A later
                # open bill for the same card would subtract the same full balance a second time.
                if target in open_bill_targets:
                    continue
                open_bill_targets.add(target)
                # Open bills are fully resolved here. They are deliberately absent from
                # card_owed so the engine cannot re-cap them against later transfers.
                paid_before_due = sum(
                    abs(transaction.amount_cents)
                    for transaction in scheduled
                    if transaction.type is TransactionType.TRANSFER
                    and transaction.transfer_account_id == target
                    and today < transaction.occurred_on <= bill.next_due
                )
                amount = max(0, owed - paid_before_due)
            else:
                # Fixed bills share one remaining-owed cap per card, allocated by the engine.
                card_owed[target] = owed
                amount = min(bill.amount_cents, owed)
            bills.append(ForecastBill(bill, amount))

        source = next(
            (account for account in liquid if account.kind is AccountKind.CHECKING), liquid[0]
        )
        minimums: list[CardMinimum] = []
        for account in accounts:
            if account.kind is not AccountKind.CREDIT_CARD or account.id is None:
                continue
            if account.id in card_bill_targets:
                continue  # the card bill is the planned payment for every month
            if self.repo.amount_owed_as_of(account.id, today) <= 0:
                continue
            for status in self.minimum_payment_statuses(account.id, as_of=today):
                remaining = status.amount_cents - status.paid_cents
                if remaining > 0:
                    minimums.append(
                        CardMinimum(account.id, status.month, remaining, source.id)
                    )

        incomes = self.repo.list_income_schedules(active_only=True)
        result = forecast(
            today=today,
            horizon_days=self.FULL_CASH_FLOW_HORIZON,
            accounts=accounts,
            balances=balances,
            bills=bills,
            card_owed=card_owed,
            card_minimums=minimums,
            incomes=incomes,
            scheduled_transactions=scheduled,
        )

        slice_end = today + timedelta(days=horizon)
        points = result.points[: horizon + 1]
        events = [event for event in result.events if event.date <= slice_end]
        if points:
            lowest = min(points, key=lambda point: (point.balance_cents, point.date))
            lowest_date, lowest_cents = lowest.date, lowest.balance_cents
        else:
            lowest_date, lowest_cents = today, result.starting_cents
        has_income = any(event.kind == "income" for event in events) or any(
            schedule.account_id in liquid_ids
            and schedule.amount_cents > 0
            and bool(income_dates(schedule, today + timedelta(days=1), slice_end))
            for schedule in incomes
        )
        return CashFlowForecast(
            points=points,
            events=events,
            starting_cents=result.starting_cents,
            lowest_date=lowest_date,
            lowest_cents=lowest_cents,
            at_30=result.at_30,
            at_60=result.at_60,
            at_90=result.at_90,
            endings_by_account=result.endings_by_account,
            has_income=has_income,
        )

    def list_income_schedules(self, *, active_only: bool = False) -> list[IncomeSchedule]:
        return self.repo.list_income_schedules(active_only=active_only)

    def get_income_schedule(self, schedule_id: int) -> IncomeSchedule | None:
        return self.repo.get_income_schedule(schedule_id)

    @staticmethod
    def _validate_income_schedule_dates(schedule: IncomeSchedule) -> None:
        """Reject a next date that does not agree with the schedule's anchor days."""
        if not isinstance(schedule.frequency, IncomeFrequency):
            raise RepositoryError("Choose a valid income frequency")
        if isinstance(schedule.next_date, datetime) or not isinstance(schedule.next_date, date):
            raise RepositoryError("Choose a valid next date")
        if schedule.frequency is IncomeFrequency.MONTHLY:
            if schedule.next_date.day != clamped_day(schedule.next_date, schedule.anchor_day):
                raise RepositoryError("The next date must fall on the anchor day")
        elif schedule.frequency is IncomeFrequency.SEMIMONTHLY:
            days = {clamped_day(schedule.next_date, schedule.anchor_day)}
            if schedule.second_day is not None:
                days.add(clamped_day(schedule.next_date, schedule.second_day))
            if schedule.next_date.day not in days:
                raise RepositoryError("The next date must fall on one of the income days")

    def add_income_schedule(self, schedule: IncomeSchedule) -> IncomeSchedule:
        self._validate_income_schedule_dates(schedule)
        created = self.repo.add_income_schedule(schedule)
        # Re-read so callers see the stored values (trimmed name, normalized second_day).
        return self.repo.get_income_schedule(created.id) or created

    def update_income_schedule(self, schedule: IncomeSchedule) -> None:
        self._validate_income_schedule_dates(schedule)
        self.repo.update_income_schedule(schedule)

    def delete_income_schedule(self, schedule_id: int) -> None:
        self.repo.delete_income_schedule(schedule_id)

    def export_csv(self, path: Path, transactions: list[Transaction]) -> Path:
        """Write transactions to CSV. Amounts are signed by cash flow; transfers are unsigned."""
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(["Date", "Type", "Account", "Category", "To Account", "Description", "Amount"])
            for tx in transactions:
                amount = tx.amount_cents / 100 if tx.type is TransactionType.ADJUSTMENT else tx.amount_cents / 100 * (tx.flow_sign or 1)
                writer.writerow(
                    [
                        tx.occurred_on.isoformat(),
                        tx.type.label,
                        _csv_safe(tx.account_name or ""),
                        _csv_safe(tx.category_name or ""),
                        _csv_safe(tx.transfer_account_name or ""),
                        _csv_safe(tx.description),
                        f"{amount:.2f}",
                    ]
                )
        return path

    @staticmethod
    def export_filename(now: datetime | None = None) -> str:
        return f"transactions_{(now or datetime.now()):%Y%m%d_%H%M%S}.csv"

    # ---------- manual balance checks ----------
    def check_balance(self, account_id: int, as_of: date, stated_cents: int, note: str = "") -> Reconciliation:
        """Compare the ledger balance through ``as_of`` with a stated balance and record the check."""
        computed_cents = self.repo.account_balance_as_of(account_id, as_of)
        return self.repo.add_reconciliation(
            Reconciliation(
                account_id=account_id,
                as_of=as_of,
                stated_cents=stated_cents,
                computed_cents=computed_cents,
                difference_cents=computed_cents - stated_cents,
                note=note,
            )
        )

    # ---------- credit card minimum payments ----------
    def record_minimum_payment(self, account_id: int, month: str, amount_cents: int) -> MinimumPayment:
        """Record or update the minimum printed on one credit card statement."""
        account = self.repo.get_account(account_id)
        if account is None:
            raise RepositoryError("Account not found")
        if account.kind is not AccountKind.CREDIT_CARD:
            raise RepositoryError("Minimum payments apply to credit cards only")
        try:
            datetime.strptime(month, "%Y-%m")
        except ValueError as exc:
            raise RepositoryError("Choose a valid month") from exc
        if amount_cents <= 0:
            raise RepositoryError("Minimum payment must be greater than zero")
        return self.repo.set_minimum_payment(account_id, month, amount_cents)

    def delete_minimum_payment(self, account_id: int, month: str) -> None:
        self.repo.delete_minimum_payment(account_id, month)

    def minimum_payment_statuses(
        self, account_id: int, as_of: date | None = None
    ) -> list[MinimumPaymentStatus]:
        """Every recorded month, newest first, with payments applied oldest-unpaid first.

        A payment in the month after the statement still counts toward that statement's minimum,
        a payment above a minimum rolls into the next recorded month, and no payment is counted
        twice. Only transfers into the card count; cash advances (transfers out) do not.
        Payments after ``as_of`` are ignored so a forecast can use today's status.
        """
        minimums = self.repo.list_minimum_payments(account_id)
        if not minimums:
            return []
        first_month = minimums[0].month
        payments = [
            (day, cents)
            for day, cents in self.repo.card_payments(account_id, through=as_of)
            if day.strftime("%Y-%m") >= first_month
        ]
        paid = {minimum.month: 0 for minimum in minimums}
        index = 0
        carried = 0
        for _day, cents in payments:
            available = cents + carried
            while index < len(minimums) and available:
                minimum = minimums[index]
                outstanding = minimum.amount_cents - paid[minimum.month]
                applied = min(available, outstanding)
                paid[minimum.month] += applied
                available -= applied
                if paid[minimum.month] >= minimum.amount_cents:
                    index += 1
                else:
                    break
            carried = available
        return [
            MinimumPaymentStatus(
                month=minimum.month,
                amount_cents=minimum.amount_cents,
                paid_cents=paid[minimum.month],
            )
            for minimum in reversed(minimums)
        ]

    def current_minimum_payment(
        self, account_id: int, as_of: date | None = None
    ) -> MinimumPaymentStatus | None:
        """The current month's minimum when recorded, otherwise the most recent one."""
        today = as_of or date.today()
        statuses = self.minimum_payment_statuses(account_id, as_of=as_of)
        if not statuses:
            return None
        current = self.current_month(today)
        return next((status for status in statuses if status.month == current), statuses[0])

    def adjust_balance(self, account_id: int, as_of: date, amount_cents: int, note: str = "") -> Transaction:
        """Post a signed correction that moves the account balance only."""
        return self.repo.add_transaction(
            Transaction(
                amount_cents=amount_cents,
                type=TransactionType.ADJUSTMENT,
                category_id=None,
                occurred_on=as_of,
                description=note or "Balance adjustment",
                account_id=account_id,
            )
        )

    def last_reconciliation(self, account_id: int) -> Reconciliation | None:
        """The most recent balance check for an account, or ``None`` when it has never been checked."""
        reconciliations = self.repo.list_reconciliations(account_id)
        return reconciliations[0] if reconciliations else None

    # ---------- statement import ----------
    def _default_category_id(self, type_: TransactionType) -> int:
        """The seeded catch-all category for a transaction type (refunds share the expense default)."""
        wanted = type_.category_type or TransactionType.EXPENSE
        name = "Other Income" if wanted is TransactionType.INCOME else "Other"
        for category in self.repo.list_categories(wanted):
            if category.name == name:
                return category.id
        raise RepositoryError(f"The default '{name}' category is missing")

    @staticmethod
    def _require_import_account(account: Account) -> None:
        """Statement balances are asset balances; a card or loan statement would invert the ledger."""
        if account.kind.is_liability:
            raise RepositoryError(
                "Statements can only be imported into checking, savings, cash, or other asset accounts"
            )

    def prepare_import(self, statement_path: Path, account_id: int) -> ImportPreview:
        """Parse a statement and build an editable preview without writing anything."""
        account = self.repo.get_account(account_id)
        if account is None:
            raise RepositoryError("Select an account")
        self._require_import_account(account)
        parsed = load_statement(statement_path)
        file_sha256 = hashlib.sha256(statement_path.read_bytes()).hexdigest()
        if self.repo.statement_by_sha256(file_sha256):
            raise RepositoryError("This statement was already imported")

        statement = Statement(
            account_id=account_id,
            institution=parsed.institution,
            account_label=parsed.account_label,
            account_last4=parsed.account_last4,
            period_start=parsed.period_start,
            period_end=parsed.period_end,
            beginning_cents=parsed.beginning_cents,
            deposits_cents=parsed.deposits_cents,
            withdrawals_cents=parsed.withdrawals_cents,
            fees_cents=parsed.fees_cents,
            ending_cents=parsed.ending_cents,
            file_sha256=file_sha256,
        )

        rows: list[ImportRow] = []
        for item in parsed.transactions:
            type_ = TransactionType.INCOME if item.direction == "income" else TransactionType.EXPENSE
            category_id = self.repo.suggest_category_id(item.description, type_)
            if category_id is None:
                category_id = self._default_category_id(type_)
            rows.append(
                ImportRow(
                    transaction=Transaction(
                        amount_cents=item.amount_cents,
                        type=type_,
                        category_id=category_id,
                        occurred_on=item.occurred_on,
                        description=item.description,
                        account_id=account_id,
                    ),
                    duplicate=self.repo.find_transaction(
                        account_id, item.occurred_on, item.amount_cents, item.description
                    ) is not None,
                    direction=item.direction,
                )
            )
        parsed_expenses = sum(
            item.amount_cents for item in parsed.transactions if item.direction == "expense"
        )
        if _fees_are_separate(statement) and parsed_expenses == statement.withdrawals_cents:
            # The printed fee is subtracted from the ending balance but appears in no parsed row
            # (the parsed expenses are exactly the withdrawals total), so importing only the rows
            # would leave the ledger short by the fee. It becomes one visible, editable expense
            # row dated at the end of the period.
            rows.append(
                ImportRow(
                    transaction=Transaction(
                        amount_cents=statement.fees_cents,
                        type=TransactionType.EXPENSE,
                        category_id=self._default_category_id(TransactionType.EXPENSE),
                        occurred_on=statement.period_end,
                        description="Statement fees",
                        account_id=account_id,
                    ),
                    direction="expense",
                )
            )
        preview = ImportPreview(statement=statement, account_id=account_id, rows=rows, source=parsed.source)
        return self.match_import_preview(preview)

    def commit_import(
        self, preview: ImportPreview, rows: list[ImportRow], *, set_opening_balance: bool = False
    ) -> Statement:
        """Persist a previewed import, its opening balance (when requested) and its reconciliation."""
        if self.repo.statement_by_sha256(preview.statement.file_sha256):
            raise RepositoryError("This statement was already imported")

        account = self.repo.get_account(preview.account_id)
        if account is None:
            raise RepositoryError("Select an account")
        self._require_import_account(account)
        statement_last4 = preview.statement.account_last4
        if statement_last4 and account.number_last4:
            if not (statement_last4.endswith(account.number_last4)
                    or account.number_last4.endswith(statement_last4)):
                raise RepositoryError(
                    f"Statement account ending {statement_last4} does not match "
                    f"account '{account.name}' ending {account.number_last4}"
                )

        for row in rows:
            if row.matched is not None or not row.include:
                continue
            tx = row.transaction
            if tx.type in (TransactionType.INCOME, TransactionType.EXPENSE, TransactionType.REFUND):
                if tx.category_id is None:
                    raise RepositoryError("Choose a category for every imported transaction")
            elif tx.type is TransactionType.TRANSFER and tx.transfer_account_id is None:
                raise RepositoryError("Choose the destination account for every imported transfer")

        # Decide before writing: the imported rows themselves must not make this look like history.
        set_opening = set_opening_balance and not self.repo.has_transactions_before(
            preview.account_id, preview.statement.period_start
        )
        reconciliation = Reconciliation(
            account_id=preview.account_id,
            as_of=preview.statement.period_end,
            stated_cents=preview.statement.ending_cents,
            computed_cents=0,
            difference_cents=0,
            note="Statement import",
        )
        # A matched row already exists in the ledger; insert nothing for it even if its
        # checkbox was forced on. The existing transaction keeps its own statement tag.
        to_insert = [row for row in rows if row.matched is None]
        return self.repo.import_statement(
            preview.statement,
            to_insert,
            opening_balance_cents=preview.statement.beginning_cents if set_opening else None,
            reconciliation=reconciliation,
        )

    # ---------- duplicate matching ----------
    def match_candidates(
        self,
        transactions: list[Transaction],
        *,
        account_id: int,
        amount_cents: int,
        occurred_on: date,
        type_: TransactionType,
        description: str,
        transfer_account_id: int | None = None,
        window_days: int = 7,
    ) -> list[MatchCandidate]:
        """Rank existing transactions for an incoming receipt, bill payment or statement row."""
        return _match_candidates(
            transactions,
            account_id=account_id,
            amount_cents=amount_cents,
            occurred_on=occurred_on,
            type_=type_,
            description=description,
            transfer_account_id=transfer_account_id,
            window_days=window_days,
        )

    def receipt_match_candidates(
        self, draft: ReceiptDraft, account_id: int | None
    ) -> list[MatchCandidate]:
        """Receipts without a total never search; otherwise look for receiptless expenses."""
        if draft.total_cents is None or account_id is None:
            return []
        window = timedelta(days=7)
        rows = self.repo.transaction_candidates(
            account_id,
            draft.total_cents,
            draft.occurred_on - window,
            draft.occurred_on + window,
            TransactionType.EXPENSE,
            receiptless_only=True,
        )
        return self.match_candidates(
            rows,
            account_id=account_id,
            amount_cents=draft.total_cents,
            occurred_on=draft.occurred_on,
            type_=TransactionType.EXPENSE,
            description=draft.merchant,
        )

    def bill_match_candidates(
        self, bill: Bill, amount_cents: int, paid_on: date, account_id: int | None = None
    ) -> list[MatchCandidate]:
        """Existing payments that could stand in for this bill; card bills need the destination."""
        if amount_cents <= 0:
            return []
        source_account = account_id or bill.account_id
        type_ = TransactionType.TRANSFER if bill.is_card_payment else TransactionType.EXPENSE
        window = timedelta(days=7)
        rows = self.repo.transaction_candidates(
            source_account,
            amount_cents,
            paid_on - window,
            paid_on + window,
            type_,
            transfer_account_id=bill.pay_to_account_id if bill.is_card_payment else None,
        )
        return self.match_candidates(
            rows,
            account_id=source_account,
            amount_cents=amount_cents,
            occurred_on=paid_on,
            type_=type_,
            transfer_account_id=bill.pay_to_account_id if bill.is_card_payment else None,
            description=bill.name,
        )

    def import_row_candidates(self, preview: ImportPreview, row: ImportRow) -> list[MatchCandidate]:
        """Existing rows inside the statement period that could be this row, ranked by description."""
        tx = row.transaction
        if tx.amount_cents <= 0:
            return []
        rows = self.repo.transaction_candidates(
            preview.account_id,
            tx.amount_cents,
            preview.statement.period_start,
            preview.statement.period_end,
            tx.type,
        )
        if tx.type is TransactionType.TRANSFER:
            # A transfer row stands for a payment out of the statement account or a deposit into
            # it; matching the opposite side would exclude the row while recording the opposite
            # movement.
            if row.direction == "expense":
                rows = [candidate for candidate in rows if candidate.account_id == preview.account_id]
            elif row.direction == "income":
                rows = [
                    candidate
                    for candidate in rows
                    if candidate.transfer_account_id == preview.account_id
                ]
        return self.match_candidates(
            rows,
            account_id=preview.account_id,
            amount_cents=tx.amount_cents,
            occurred_on=tx.occurred_on,
            type_=tx.type,
            description=tx.description,
        )

    def match_import_preview(self, preview: ImportPreview) -> ImportPreview:
        """Fill every row's sorted candidates. Selecting one is the owner's job, so ``matched`` stays."""
        for row in preview.rows:
            row.match_candidates = [
                candidate.transaction for candidate in self.import_row_candidates(preview, row)
            ]
        return preview

    def match_account(self, account_last4: str | None, *, asset_only: bool = False) -> Account | None:
        """The single account whose saved suffix matches the statement's suffix (either direction).

        Receipts may match any account, including a card. Statement imports pass ``asset_only``
        because a statement balance must not be posted to a liability account.
        """
        if not account_last4 or not (statement_last4 := account_last4.strip()):
            return None
        matches = [
            account
            for account in self.repo.list_accounts()
            if account.number_last4
            and (not asset_only or not account.kind.is_liability)
            and (account.number_last4.endswith(statement_last4) or statement_last4.endswith(account.number_last4))
        ]
        return matches[0] if len(matches) == 1 else None

    # ---------- receipt capture ----------
    def _default_payment_account(self) -> Account | None:
        """The account a receipt with no printed method is most likely paid from."""
        accounts = self.repo.list_accounts()
        for account in accounts:
            if account.kind is AccountKind.CHECKING:
                return account
        for account in accounts:
            if not account.kind.is_liability:
                return account
        return None

    def receipt_account(self, draft: ReceiptDraft) -> Account | None:
        """The account a receipt was paid from, or ``None`` when its card is unknown.

        A printed card number only ever matches a saved account: falling back to checking
        would silently record the wrong account, so the review dialog can leave it blank.
        """
        if draft.card_last4:
            return self.match_account(draft.card_last4)
        if draft.paid_cash:
            for account in self.repo.list_accounts():
                if account.kind is AccountKind.CASH:
                    return account
        return self._default_payment_account()

    def receipt_category_id(self, draft: ReceiptDraft) -> int:
        """A saved category rule, then a merchant keyword, then the expense default."""
        suggested = self.repo.suggest_category_id(draft.merchant, TransactionType.EXPENSE)
        if suggested is not None:
            return suggested
        merchant = draft.merchant.casefold()
        categories = self.repo.list_categories(TransactionType.EXPENSE)
        for keywords, category_name in RECEIPT_CATEGORY_KEYWORDS:
            if not any(keyword in merchant for keyword in keywords):
                continue
            wanted = category_name.casefold()
            for category in categories:
                if category.name.casefold() == wanted:
                    return category.id
        try:
            return self._default_category_id(TransactionType.EXPENSE)
        except RepositoryError:
            if categories:
                return categories[0].id
            raise

    def create_receipt_transaction(
        self,
        *,
        amount_cents: int,
        occurred_on: date,
        description: str,
        account_id: int,
        category_id: int,
        source_path: Path,
    ) -> Transaction:
        """Store the receipt image and save the reviewed expense it belongs to."""
        if amount_cents <= 0:
            raise RepositoryError("Amount must be greater than zero")
        stored: str | None = None
        try:
            stored = store_receipt(source_path)
            return self.repo.add_transaction(
                Transaction(
                    amount_cents=amount_cents,
                    type=TransactionType.EXPENSE,
                    category_id=category_id,
                    occurred_on=occurred_on,
                    description=description,
                    account_id=account_id,
                    receipt_path=stored,
                    source="receipt",
                )
            )
        except BaseException:
            if stored is not None:
                delete_receipt_file(stored)
            raise

    def attach_receipt(self, tx_id: int, source: Path) -> str:
        """Store a receipt for an existing transaction, replacing any saved copy."""
        tx = self.repo.get_transaction(tx_id)
        if tx is None:
            raise RepositoryError("Transaction not found")
        stored = store_receipt(source)
        try:
            self.repo.set_transaction_receipt(tx_id, stored)
        except BaseException:
            delete_receipt_file(stored)
            raise
        if tx.receipt_path and tx.receipt_path != stored:
            delete_receipt_file(tx.receipt_path)
        return stored

    def remove_receipt(self, tx_id: int) -> None:
        """Unlink a transaction's receipt and delete the stored copy."""
        tx = self.repo.get_transaction(tx_id)
        if tx is None:
            raise RepositoryError("Transaction not found")
        self.repo.set_transaction_receipt(tx_id, None)
        delete_receipt_file(tx.receipt_path)

    def export_xlsx(self, path: Path, today: date | None = None) -> Path:
        """Write the full workbook (summary, transactions, accounts, budgets, bills) with live formulas."""
        return export_workbook(self.repo, path, today or date.today())

    @staticmethod
    def export_xlsx_filename(now: datetime | None = None) -> str:
        return f"budget_tracker_{(now or datetime.now()):%Y%m%d_%H%M%S}.xlsx"

    # ---------- debts ----------
    def _linked_apr(self, account_id: int | None, apr_bps: int) -> int:
        """The linked account's APR wins; copy the debt's rate onto an account that has none."""
        if account_id is None:
            return apr_bps
        account = self.repo.get_account(account_id)
        if account is None:
            return apr_bps
        if account.apr_bps is not None:
            return account.apr_bps
        account.apr_bps = apr_bps
        self.repo.update_account(account)
        return apr_bps

    def _validate_debt_record(
        self,
        name: str,
        kind: DebtKind,
        balance_cents: int,
        apr_bps: int,
        minimum_cents: int,
        original_balance_cents: int | None,
        account_id: int | None,
        *,
        property_account_id: int | None = None,
        maturity_date: date | None = None,
        pi_payment_cents: int | None = None,
        minimum_after_cents: int | None = None,
        minimum_after_date: date | None = None,
        debt_id: int | None = None,
    ) -> None:
        name = (name or "").strip()
        if not name:
            raise RepositoryError("Debt name is required")
        if len(name) > 80:
            raise RepositoryError("Debt name must be 80 characters or fewer")
        if not isinstance(kind, DebtKind):
            raise RepositoryError("Choose a debt kind")
        if balance_cents < 0:
            raise RepositoryError("Balance cannot be negative")
        if not (0 <= apr_bps <= 10_000):
            raise RepositoryError("APR must be between 0 and 100")
        if minimum_cents < 0:
            raise RepositoryError("Minimum payment cannot be negative")
        if original_balance_cents is not None and original_balance_cents < 0:
            raise RepositoryError("Original balance cannot be negative")
        if pi_payment_cents is not None and pi_payment_cents <= 0:
            raise RepositoryError("Principal and interest payment must be greater than zero")
        if (minimum_after_cents is None) != (minimum_after_date is None):
            raise RepositoryError("Set both the later minimum and the date it starts")
        if minimum_after_cents is not None and minimum_after_cents <= 0:
            raise RepositoryError("The later minimum must be greater than zero")
        if account_id is not None:
            account = self.repo.get_account(account_id)
            if account is None or not account.kind.is_liability:
                raise RepositoryError("Link a debt only to a credit-card or loan account")
            if account.kind is AccountKind.CREDIT_CARD and kind is not DebtKind.CREDIT_CARD:
                raise RepositoryError("A linked card debt must be a credit card")
            if account.kind is AccountKind.LOAN and kind is DebtKind.CREDIT_CARD:
                raise RepositoryError("Choose a loan kind for a loan account")
            linked = [d for d in self.repo.list_debts() if d.account_id == account_id and d.id != debt_id]
            if linked:
                raise RepositoryError("This account is already linked to a debt")
        if property_account_id is not None:
            property_account = self.repo.get_account(property_account_id)
            if property_account is None or property_account.kind is not AccountKind.REAL_ESTATE:
                raise RepositoryError("Link a property only to a Real Estate account")

    def _card_owed(self, account_id: int) -> int:
        for balance in self.repo.account_balances():
            if balance.account.id == account_id:
                return balance.owed_cents
        return 0

    def debt_summary(self, debt_id: int, *, as_of: date | None = None) -> DebtSummary:
        debt = self.repo.get_debt(debt_id)
        if debt is None:
            raise RepositoryError("Debt not found")
        if debt.account_id is not None:
            balance = (
                self.repo.amount_owed_as_of(debt.account_id, as_of)
                if as_of is not None
                else self._card_owed(debt.account_id)
            )
        else:
            balance = debt.balance_cents
        account_name = None
        apr_bps = debt.apr_bps
        loan_type = None
        minimum = debt.minimum_cents
        from_statement = False
        statement_month = None
        if debt.account_id is not None:
            account = self.repo.get_account(debt.account_id)
            account_name = account.name if account else None
            if account is not None:
                if account.apr_bps is not None:
                    apr_bps = account.apr_bps
                loan_type = account.loan_type
            if account is not None and account.kind is AccountKind.CREDIT_CARD:
                status = self.current_minimum_payment(debt.account_id, as_of=as_of or date.today())
                if status is not None:
                    minimum, from_statement, statement_month = status.amount_cents, True, status.month
        property_name = None
        property_value = None
        if debt.property_account_id is not None:
            property_account = self.repo.get_account(debt.property_account_id)
            if property_account is not None:
                property_name = property_account.name
                if as_of is not None:
                    property_value = self.repo.account_balance_as_of(property_account.id, as_of)
                else:
                    property_value = next(
                        (
                            item.balance_cents
                            for item in self.repo.account_balances()
                            if item.account.id == property_account.id
                        ),
                        None,
                    )
        interest = monthly_interest_cents(balance, apr_bps)
        return DebtSummary(
            debt=debt,
            balance_cents=balance,
            effective_minimum_cents=minimum,
            minimum_from_statement=from_statement,
            statement_month=statement_month,
            monthly_interest_cents=interest,
            minimum_below_interest=balance > 0 and minimum < interest,
            account_name=account_name,
            apr_bps=apr_bps,
            loan_type=loan_type,
            property_name=property_name,
            property_value_cents=property_value,
            maturity_date=debt.maturity_date,
            pi_payment_cents=debt.pi_payment_cents,
            minimum_after_cents=debt.minimum_after_cents,
            minimum_after_date=debt.minimum_after_date,
        )

    def list_debt_summaries(self, *, as_of: date | None = None) -> list[DebtSummary]:
        return [self.debt_summary(debt.id, as_of=as_of) for debt in self.repo.list_debts()]

    def create_debt(
        self,
        name: str,
        kind: DebtKind,
        balance_cents: int,
        apr_bps: int,
        minimum_cents: int = 0,
        *,
        original_balance_cents: int | None = None,
        account_id: int | None = None,
        property_account_id: int | None = None,
        maturity_date: date | None = None,
        pi_payment_cents: int | None = None,
        minimum_after_cents: int | None = None,
        minimum_after_date: date | None = None,
    ) -> Debt:
        balance = self._card_owed(account_id) if account_id is not None else balance_cents
        self._validate_debt_record(name, kind, balance, apr_bps, minimum_cents,
                                   original_balance_cents, account_id,
                                   property_account_id=property_account_id,
                                   maturity_date=maturity_date,
                                   pi_payment_cents=pi_payment_cents,
                                   minimum_after_cents=minimum_after_cents,
                                   minimum_after_date=minimum_after_date)
        apr_bps = self._linked_apr(account_id, apr_bps)
        return self.repo.add_debt(Debt(
            name=name.strip(), kind=kind, balance_cents=balance, apr_bps=apr_bps,
            minimum_cents=minimum_cents, original_balance_cents=original_balance_cents,
            account_id=account_id, property_account_id=property_account_id,
            maturity_date=maturity_date, pi_payment_cents=pi_payment_cents,
            minimum_after_cents=minimum_after_cents, minimum_after_date=minimum_after_date,
        ))

    def update_debt(
        self,
        debt_id: int,
        *,
        name: str,
        kind: DebtKind,
        balance_cents: int,
        apr_bps: int,
        minimum_cents: int,
        original_balance_cents: int | None,
        account_id: int | None,
        property_account_id: int | None = None,
        maturity_date: date | None = None,
        pi_payment_cents: int | None = None,
        minimum_after_cents: int | None = None,
        minimum_after_date: date | None = None,
    ) -> None:
        existing = self.repo.get_debt(debt_id)
        if existing is None:
            raise RepositoryError("Debt not found")
        if account_id is not None:
            balance = self._card_owed(account_id)
        elif existing.account_id is not None:
            balance = self._card_owed(existing.account_id)
        else:
            balance = balance_cents
        self._validate_debt_record(name, kind, balance, apr_bps, minimum_cents,
                                   original_balance_cents, account_id,
                                   property_account_id=property_account_id,
                                   maturity_date=maturity_date,
                                   pi_payment_cents=pi_payment_cents,
                                   minimum_after_cents=minimum_after_cents,
                                   minimum_after_date=minimum_after_date, debt_id=debt_id)
        apr_bps = self._linked_apr(account_id, apr_bps)
        if existing.account_id is None and account_id is not None:
            # Pre-link payments are superseded by the card's live balance snapshot.
            self.repo.clear_debt_payments(debt_id)
        elif existing.account_id is not None and account_id is None:
            # The card's owed balance at unlink time already reflects every tagged payment;
            # keeping the tags would let a later edit of one subtract the payment twice.
            self.repo.clear_debt_payments(debt_id)
        self.repo.update_debt(Debt(
            id=debt_id, name=name.strip(), kind=kind, balance_cents=balance, apr_bps=apr_bps,
            minimum_cents=minimum_cents, original_balance_cents=original_balance_cents,
            account_id=account_id, property_account_id=property_account_id,
            maturity_date=maturity_date, pi_payment_cents=pi_payment_cents,
            minimum_after_cents=minimum_after_cents, minimum_after_date=minimum_after_date,
        ))

    def delete_debt(self, debt_id: int) -> None:
        self.repo.delete_debt(debt_id)

    def _debt_payment_category(self, category_id: int | None) -> int:
        if category_id is not None:
            category = self.repo.get_category(category_id)
            if category is None or category.type is not TransactionType.EXPENSE:
                raise RepositoryError("Choose an expense category for the payment")
            return category.id
        preferred = next(
            (c for c in self.repo.list_categories() if c.name == "Debt payments" and c.type is TransactionType.EXPENSE),
            None,
        )
        if preferred is None:
            preferred = next((c for c in self.repo.list_categories() if c.type is TransactionType.EXPENSE), None)
        if preferred is None:
            raise RepositoryError("Add an expense category before recording a payment")
        return preferred.id

    def record_debt_payment(
        self,
        debt_id: int,
        funding_account_id: int,
        amount_cents: int,
        on_date: date,
        category_id: int | None = None,
        note: str = "",
        *,
        today: date | None = None,
    ) -> Transaction:
        today = today or date.today()
        debt = self.repo.get_debt(debt_id)
        if debt is None:
            raise RepositoryError("Debt not found")
        funding = self.repo.get_account(funding_account_id)
        if funding is None:
            raise RepositoryError("Select a funding account")
        if funding.kind.is_liability:
            raise RepositoryError("Pay from a checking, savings or cash account")
        if amount_cents <= 0:
            raise RepositoryError("Amount must be greater than zero")
        if on_date > today:
            raise RepositoryError("Payment date cannot be in the future")
        if debt.account_id is not None and funding.id == debt.account_id:
            raise RepositoryError("Choose a different account to pay from")
        description = note.strip() or f"Payment: {debt.name}"
        if debt.account_id is None:
            if amount_cents > debt.balance_cents:
                raise RepositoryError("Payment is more than the remaining balance")
            return self._describe_transaction(self.repo.add_transaction(Transaction(
                amount_cents, TransactionType.EXPENSE, self._debt_payment_category(category_id),
                on_date, description, account_id=funding.id, debt_id=debt.id,
            )))
        return self._describe_transaction(self.repo.add_transaction(Transaction(
            amount_cents, TransactionType.TRANSFER, None, on_date, description,
            account_id=funding.id, transfer_account_id=debt.account_id, debt_id=debt.id,
        )))

    def record_loan_payment(
        self,
        debt_id: int,
        funding_account_id: int,
        total_cents: int,
        interest_cents: int,
        escrow_cents: int,
        on_date: date,
        interest_category_id: int | None = None,
        escrow_category_id: int | None = None,
        note: str = "",
        *,
        extra_principal_cents: int = 0,
        today: date | None = None,
    ) -> list[Transaction]:
        """Split a loan payment: principal reduces the loan, interest and escrow are expenses."""
        today = today or date.today()
        debt = self.repo.get_debt(debt_id)
        if debt is None:
            raise RepositoryError("Debt not found")
        if debt.account_id is None:
            raise RepositoryError("Link this debt to a loan account first")
        loan = self.repo.get_account(debt.account_id)
        if loan is None or loan.kind is not AccountKind.LOAN:
            raise RepositoryError("Split payments are only for loan accounts")
        funding = self.repo.get_account(funding_account_id)
        if funding is None:
            raise RepositoryError("Select a funding account")
        if funding.kind.is_liability:
            raise RepositoryError("Pay from a checking, savings or cash account")
        if funding.id == loan.id:
            raise RepositoryError("Choose a different account to pay from")
        if total_cents <= 0:
            raise RepositoryError("Amount must be greater than zero")
        if interest_cents < 0 or escrow_cents < 0:
            raise RepositoryError("Interest and escrow cannot be negative")
        if extra_principal_cents < 0:
            raise RepositoryError("Extra principal cannot be negative")
        if on_date > today:
            raise RepositoryError("Payment date cannot be in the future")
        principal = total_cents - interest_cents - escrow_cents + extra_principal_cents
        if principal < 0:
            raise RepositoryError("Interest and escrow cannot exceed the total payment")
        if interest_cents and interest_category_id is None:
            raise RepositoryError("Choose a category for the interest portion")
        if escrow_cents and escrow_category_id is None:
            raise RepositoryError("Choose a category for the escrow portion")
        description = note.strip() or f"Payment: {debt.name}"
        rows: list[Transaction] = []
        if principal:
            rows.append(Transaction(
                amount_cents=principal,
                type=TransactionType.TRANSFER,
                category_id=None,
                occurred_on=on_date,
                description=description,
                account_id=funding.id,
                transfer_account_id=loan.id,
                debt_id=debt.id,
            ))
        if interest_cents:
            rows.append(Transaction(
                amount_cents=interest_cents,
                type=TransactionType.EXPENSE,
                category_id=interest_category_id,
                occurred_on=on_date,
                description=f"Interest: {debt.name}",
                account_id=funding.id,
            ))
        if escrow_cents:
            rows.append(Transaction(
                amount_cents=escrow_cents,
                type=TransactionType.EXPENSE,
                category_id=escrow_category_id,
                occurred_on=on_date,
                description=f"Escrow: {debt.name}",
                account_id=funding.id,
            ))
        if not rows:
            raise RepositoryError("Payment must be greater than zero")
        return self.repo.add_transactions(rows)

    def _describe_transaction(self, tx: Transaction) -> Transaction:
        """Fill the display names a freshly inserted transaction does not carry yet."""
        if tx.category_id is not None:
            category = self.repo.get_category(tx.category_id)
            tx.category_name = category.name if category else None
        if tx.account_id is not None:
            account = self.repo.get_account(tx.account_id)
            tx.account_name = account.name if account else None
        if tx.transfer_account_id is not None:
            account = self.repo.get_account(tx.transfer_account_id)
            tx.transfer_account_name = account.name if account else None
        return tx

    def debt_payments(self, debt_id: int) -> list[Transaction]:
        return self.repo.list_debt_payments(debt_id)

    def debt_plan(
        self,
        extra_cents: int,
        strategy: DebtStrategy,
        *,
        today: date | None = None,
        as_of: date | None = None,
    ) -> DebtPlan:
        if extra_cents < 0:
            raise RepositoryError("Extra payment cannot be negative")
        excluded = self.velocity_target_ids()
        inputs = [
            DebtInput(
                summary.debt,
                summary.balance_cents,
                summary.effective_minimum_cents,
                minimum_after_cents=summary.minimum_after_cents,
                minimum_after_month=(
                    month_key(summary.minimum_after_date)
                    if summary.minimum_after_date is not None
                    else None
                ),
            )
            for summary in self.list_debt_summaries(as_of=as_of)
            if summary.balance_cents > 0 and summary.debt.id not in excluded
        ]
        return plan_payoff(
            inputs, extra_cents=extra_cents, strategy=strategy, start_month=self.current_month(today)
        )

    def debt_plan_extra(self) -> int:
        """The extra-per-month setting shared by the Debts and Bills pages."""
        try:
            return max(0, int(self.repo.get_setting(DEBT_EXTRA_SETTING) or 0))
        except (TypeError, ValueError):
            return 0

    def set_debt_plan_extra(self, cents: int) -> None:
        self.repo.set_setting(DEBT_EXTRA_SETTING, str(max(0, int(cents))))

    def debt_plan_strategy(self) -> DebtStrategy:
        try:
            return DebtStrategy(
                self.repo.get_setting(DEBT_STRATEGY_SETTING)
                or DebtStrategy.AVALANCHE.value
            )
        except ValueError:
            return DebtStrategy.AVALANCHE

    def set_debt_plan_strategy(self, strategy: DebtStrategy) -> None:
        self.repo.set_setting(DEBT_STRATEGY_SETTING, strategy.value)

    def velocity_target_ids(self) -> frozenset[int]:
        """Debt IDs assigned exclusively to the Velocity plan."""
        settings = self.velocity_settings()
        if settings is None:
            return frozenset()
        eligible = {
            summary.debt.id
            for summary in self.list_debt_summaries()
            if summary.balance_cents > 0
            and summary.debt.kind
            in (DebtKind.CREDIT_CARD, DebtKind.AUTO, DebtKind.PERSONAL)
        }
        return frozenset(
            target_id for target_id in settings.target_debt_ids if target_id in eligible
        )

    def velocity_settings(self) -> VelocitySettings | None:
        """The saved cycled-PLOC setup, or None when it is absent or malformed."""
        try:
            raw = self.repo.get_setting(VELOCITY_SETTING)
        except Exception:  # pragma: no cover - a settings read must not break the page
            return None
        if not raw:
            return None
        try:
            data = json.loads(raw)
            raw_ids = data.get("target_debt_ids")
            if raw_ids is None:
                raw_ids = (
                    [data["target_debt_id"]]
                    if data.get("target_debt_id") is not None
                    else []
                )
            if not isinstance(raw_ids, (list, tuple)):
                return None
            target_ids = tuple(
                dict.fromkeys(int(target_id) for target_id in raw_ids)
            )
            raw_account_id = data.get("loc_account_id")
            loc_account_id = (
                int(raw_account_id) if raw_account_id not in (None, "", 0) else None
            )
            raw_reminder_day = data.get("reminder_day")
            reminder_day = (
                int(raw_reminder_day) if raw_reminder_day not in (None, "") else None
            )
            settings = VelocitySettings(
                target_debt_ids=target_ids,
                loc_limit_cents=int(data["loc_limit_cents"]),
                loc_apr_bps=int(data["loc_apr_bps"]),
                loc_balance_cents=int(data["loc_balance_cents"]),
                chunk_cents=int(data["chunk_cents"]),
                sweep_cents=int(data["sweep_cents"]),
                reserve_cents=int(data["reserve_cents"]),
                loc_account_id=loc_account_id,
                reminder_day=reminder_day,
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            return None
        if (
            not settings.target_debt_ids
            or any(target_id <= 0 for target_id in settings.target_debt_ids)
            or settings.loc_limit_cents <= 0
            or settings.loc_apr_bps < 0
            or (settings.loc_account_id is not None and settings.loc_account_id <= 0)
            or min(
                settings.loc_balance_cents,
                settings.chunk_cents,
                settings.sweep_cents,
                settings.reserve_cents,
            )
            < 0
        ):
            return None
        return settings

    def set_velocity_settings(self, settings: VelocitySettings) -> None:
        self.repo.set_setting(
            VELOCITY_SETTING,
            json.dumps(
                {
                    "target_debt_ids": list(settings.target_debt_ids),
                    "loc_limit_cents": settings.loc_limit_cents,
                    "loc_apr_bps": settings.loc_apr_bps,
                    "loc_balance_cents": settings.loc_balance_cents,
                    "chunk_cents": settings.chunk_cents,
                    "sweep_cents": settings.sweep_cents,
                    "reserve_cents": settings.reserve_cents,
                    "loc_account_id": settings.loc_account_id,
                    "reminder_day": settings.reminder_day,
                }
            ),
        )

    def clear_velocity_settings(self) -> None:
        self.repo.set_setting(VELOCITY_SETTING, "")

    def velocity_line(
        self, settings: VelocitySettings | None = None
    ) -> tuple[str | None, int, int, int] | None:
        """The PLOC name, amount owed, APR and effective limit.

        A linked Revolving Loan supplies its live balance and APR. Its credit limit is used
        when set; otherwise the plan's saved limit is the fallback.
        """
        settings = settings or self.velocity_settings()
        if settings is None:
            return None
        if settings.loc_account_id is None:
            return (
                None,
                settings.loc_balance_cents,
                settings.loc_apr_bps,
                settings.loc_limit_cents,
            )
        account = self.repo.get_account(settings.loc_account_id)
        if (
            account is None
            or account.kind is not AccountKind.LOAN
            or account.loan_type not in (None, LoanType.REVOLVING)
            or account.apr_bps is None
        ):
            return None
        owed = next(
            (
                balance.owed_cents
                for balance in self.repo.account_balances()
                if balance.account.id == account.id
            ),
            0,
        )
        return (
            account.name,
            owed,
            account.apr_bps,
            account.credit_limit_cents or settings.loc_limit_cents,
        )

    def velocity_input(
        self, settings: VelocitySettings | None = None
    ) -> VelocityInput | None:
        """Build the pure planner input from saved settings and the current target debt."""
        settings = settings or self.velocity_settings()
        if settings is None:
            return None
        line = self.velocity_line(settings)
        if line is None:
            return None
        _line_name, line_balance, line_apr, line_limit = line
        targets: list[VelocityTarget] = []
        for debt_id in settings.target_debt_ids:
            try:
                target = self.debt_summary(debt_id)
            except RepositoryError:
                continue
            if (
                target.balance_cents <= 0
                or target.debt.kind
                not in (DebtKind.CREDIT_CARD, DebtKind.AUTO, DebtKind.PERSONAL)
            ):
                continue
            targets.append(
                VelocityTarget(
                    target.debt.id,
                    target.balance_cents,
                    target.apr_bps,
                    target.effective_minimum_cents,
                )
            )
        if not targets:
            return None
        return VelocityInput.for_targets(
            tuple(targets),
            loc_limit_cents=line_limit,
            loc_apr_bps=line_apr,
            loc_balance_cents=line_balance,
            chunk_cents=settings.chunk_cents,
            sweep_cents=settings.sweep_cents,
            reserve_cents=settings.reserve_cents,
        )

    def velocity_comparison(
        self, settings: VelocitySettings | None = None
    ) -> VelocityComparison | None:
        inputs = self.velocity_input(settings)
        return compare_velocity(inputs) if inputs is not None else None

    def velocity_scenarios(
        self, settings: VelocitySettings | None = None
    ) -> list[tuple[int, VelocityResult]]:
        inputs = self.velocity_input(settings)
        return rate_scenarios(inputs) if inputs is not None else []

    def velocity_reminder(
        self, *, today: date | None = None, settings: VelocitySettings | None = None
    ) -> VelocityReminder | None:
        """The monthly PLOC draw or sweep reminder, if it is due and not already sent."""
        settings = settings or self.velocity_settings()
        if settings is None or settings.reminder_day is None:
            return None
        day = today or date.today()
        month = month_key(day)
        if day.day < min(settings.reminder_day, calendar.monthrange(day.year, day.month)[1]):
            return None
        if self.repo.get_setting(VELOCITY_REMINDER_SENT_SETTING) == month:
            return None
        line = self.velocity_line(settings)
        if line is None:
            return None
        line_name, owed, _apr, _limit = line
        summaries = {
            summary.debt.id: summary for summary in self.list_debt_summaries()
        }
        targets = [
            summaries[target_id]
            for target_id in settings.target_debt_ids
            if target_id in summaries
            and summaries[target_id].balance_cents > 0
            and summaries[target_id].debt.kind
            in (DebtKind.CREDIT_CARD, DebtKind.AUTO, DebtKind.PERSONAL)
        ]
        if not targets:
            return None
        account_name = line_name or "the PLOC"
        if owed > 0:
            if settings.loc_account_id is not None:
                transfers = self.repo.list_transactions(
                    month=month,
                    type_=TransactionType.TRANSFER,
                    account_id=settings.loc_account_id,
                )
                if any(
                    tx.transfer_account_id == settings.loc_account_id
                    and tx.account_id != settings.loc_account_id
                    for tx in transfers
                ):
                    return None
            amount = min(settings.sweep_cents, owed)
            return VelocityReminder(
                title="PLOC sweep due",
                body=(
                    f"Transfer {format_money(amount)} from Checking to {account_name}. "
                    f"The PLOC has {format_money(owed)} owed."
                ),
                month=month,
                kind="sweep",
                amount_cents=amount,
            )
        amount = settings.chunk_cents
        comparison = self.velocity_comparison(settings)
        if comparison is not None:
            amount = next(
                (
                    row.chunk_cents
                    for row in comparison.velocity.schedule
                    if row.chunk_cents > 0
                ),
                amount,
            )
        return VelocityReminder(
            title="PLOC ready for the next chunk",
            body=(
                f"Draw up to {format_money(amount)} from {account_name} to Checking, then pay "
                f"the target. {len(targets)} target{'s' if len(targets) != 1 else ''} remain."
            ),
            month=month,
            kind="draw",
            amount_cents=amount,
        )

    def mark_velocity_reminder_sent(self, *, today: date | None = None) -> None:
        self.repo.set_setting(
            VELOCITY_REMINDER_SENT_SETTING, month_key(today or date.today())
        )

    def debt_plans(self, extra_cents: int, *, today: date | None = None) -> dict[DebtStrategy, DebtPlan]:
        return {strategy: self.debt_plan(extra_cents, strategy, today=today) for strategy in DebtStrategy}

    def debt_extra_allocation(
        self, extra_cents: int, strategy: DebtStrategy, *, as_of: date | None = None
    ) -> dict[int, int]:
        """The plan's first-month extra for each debt, including the roll-over split."""
        excluded = self.velocity_target_ids()
        inputs = [
            DebtInput(
                summary.debt,
                summary.balance_cents,
                summary.effective_minimum_cents,
                minimum_after_cents=summary.minimum_after_cents,
                minimum_after_month=(
                    month_key(summary.minimum_after_date)
                    if summary.minimum_after_date is not None
                    else None
                ),
            )
            for summary in self.list_debt_summaries(as_of=as_of)
            if summary.balance_cents > 0 and summary.debt.id not in excluded
        ]
        return next_month_extra_allocation(
            inputs,
            extra_cents=extra_cents,
            strategy=strategy,
            start_month=self.current_month(as_of),
        )

    def debt_extra_comparison(
        self, strategy: DebtStrategy, amounts: list[int], *, today: date | None = None
    ) -> list[DebtPlan]:
        return [self.debt_plan(amount, strategy, today=today) for amount in amounts]

    # ---------- savings goals ----------
    def _validate_goal(
        self,
        name: str,
        target_cents: int,
        target_date: date,
        account_id: int,
        initial_cents: int,
    ) -> None:
        """Reject every value the schema would reject, so callers never see a raw sqlite error."""
        if not (name or "").strip():
            raise RepositoryError("Goal name is required")
        if target_cents <= 0:
            raise RepositoryError("Target amount must be greater than zero")
        if initial_cents < 0:
            raise RepositoryError("Amount already saved cannot be negative")
        if initial_cents > target_cents:
            raise RepositoryError("Amount already saved cannot exceed the target")
        if isinstance(target_date, datetime) or not isinstance(target_date, date):
            raise RepositoryError("Choose a valid target date")
        account = self.repo.get_account(account_id)
        if account is None:
            raise RepositoryError("Select a destination account")
        if account.kind is not AccountKind.SAVINGS:
            raise RepositoryError("Choose a savings account as the destination")

    @staticmethod
    def _goal_plan(goal: SavingsGoal) -> tuple[int, list[GoalScheduleMonth]]:
        """The fixed monthly amount and the month-by-month plan, both computed from the goal's terms.

        The plan does not change when contributions are recorded: it is the original schedule.
        """
        total = goal.target_cents - goal.initial_cents
        if total <= 0:
            return 0, []
        start_month = month_key(goal.start_date)
        target_month = month_key(goal.target_date)
        start_year, start_index = map(int, start_month.split("-"))
        target_year, target_index = map(int, target_month.split("-"))
        plan_months = max(1, (target_year - start_year) * 12 + (target_index - start_index) + 1)
        monthly = max(1, (total + plan_months - 1) // plan_months)
        plan: list[GoalScheduleMonth] = []
        remaining = total
        cumulative = goal.initial_cents
        month = start_month
        while remaining > 0:
            required = min(monthly, remaining)
            remaining -= required
            cumulative += required
            plan.append(GoalScheduleMonth(month, required, cumulative))
            month = shift_month(month, 1)
        return monthly, plan

    def list_goal_progress(self, today: date | None = None) -> list[SavingsGoalProgress]:
        return [self.goal_progress(goal.id, today) for goal in self.repo.list_savings_goals()]

    def goal_progress(self, goal_id: int, today: date | None = None) -> SavingsGoalProgress:
        today = today or date.today()
        goal = self.repo.get_savings_goal(goal_id)
        if goal is None:
            raise RepositoryError("Goal not found")
        contributed = self.repo.goal_contributed_cents(goal_id, through=today)
        progress = goal.initial_cents + contributed
        remaining = max(0, goal.target_cents - progress)
        account = self.repo.get_account(goal.account_id)
        monthly, plan = self._goal_plan(goal)
        if progress >= goal.target_cents:
            state, required, plan, months_left = "reached", 0, [], 0
        elif goal.target_date < today:
            state, required, plan, months_left = "overdue", remaining, [], 0
        else:
            state, required = "active", monthly
            months_left = (goal.target_date.year - today.year) * 12 + (goal.target_date.month - today.month) + 1
        return SavingsGoalProgress(
            goal=goal,
            account_name=account.name if account else "",
            contributed_cents=contributed,
            progress_cents=progress,
            remaining_cents=remaining,
            required_monthly_cents=required,
            months_left=months_left,
            contributed_this_month_cents=self.repo.goal_contributed_in_month(
                goal_id, month_key(today), through=today
            ),
            state=state,
            plan=plan,
        )

    def goal_schedule(self, goal_id: int, today: date | None = None) -> list[GoalScheduleMonth]:
        return self.goal_progress(goal_id, today).plan

    def create_savings_goal(
        self,
        name: str,
        target_cents: int,
        target_date: date,
        account_id: int,
        initial_cents: int = 0,
    ) -> SavingsGoal:
        self._validate_goal(name, target_cents, target_date, account_id, initial_cents)
        return self.repo.add_savings_goal(
            SavingsGoal(
                name=name.strip(),
                target_cents=target_cents,
                target_date=target_date,
                start_date=date.today(),
                account_id=account_id,
                initial_cents=initial_cents,
            )
        )

    def update_savings_goal(
        self,
        goal_id: int,
        *,
        name: str,
        target_cents: int,
        target_date: date,
        account_id: int,
        initial_cents: int,
    ) -> SavingsGoal:
        goal = self.repo.get_savings_goal(goal_id)
        if goal is None:
            raise RepositoryError("Goal not found")
        self._validate_goal(name, target_cents, target_date, account_id, initial_cents)
        if account_id != goal.account_id and self.repo.goal_contribution_count(goal_id) > 0:
            raise RepositoryError(
                "This goal already has contributions; remove them or create a new goal for that account"
            )
        goal.name = name.strip()
        goal.target_cents = target_cents
        goal.target_date = target_date
        goal.account_id = account_id
        goal.initial_cents = initial_cents
        self.repo.update_savings_goal(goal)
        return goal

    def delete_savings_goal(self, goal_id: int) -> None:
        self.repo.delete_savings_goal(goal_id)

    def contribute_to_goal(
        self,
        goal_id: int,
        funding_account_id: int,
        amount_cents: int,
        on_date: date,
        *,
        today: date | None = None,
    ) -> Transaction:
        today = today or date.today()
        goal = self.repo.get_savings_goal(goal_id)
        if goal is None:
            raise RepositoryError("Goal not found")
        funding = self.repo.get_account(funding_account_id)
        if funding is None:
            raise RepositoryError("Select a funding account")
        if funding.kind.is_liability:
            raise RepositoryError("Choose a non-credit account to fund this goal")
        if funding.id == goal.account_id:
            raise RepositoryError("Choose a different account to fund this goal")
        if amount_cents <= 0:
            raise RepositoryError("Amount must be greater than zero")
        if isinstance(on_date, datetime) or not isinstance(on_date, date):
            raise RepositoryError("Choose a valid contribution date")
        if on_date > today:
            raise RepositoryError("Contribution date cannot be in the future")
        return self.repo.add_transaction(
            Transaction(
                amount_cents=amount_cents,
                type=TransactionType.TRANSFER,
                category_id=None,
                occurred_on=on_date,
                description=f"Savings: {goal.name}",
                account_id=funding.id,
                transfer_account_id=goal.account_id,
                goal_id=goal.id,
            )
        )
