"""Domain models. Monetary values are stored as integer cents to avoid float errors."""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum


class TransactionType(StrEnum):
    INCOME = "income"
    EXPENSE = "expense"
    REFUND = "refund"  # money back for an earlier expense; reduces spending in its category
    TRANSFER = "transfer"  # moves money between accounts, e.g. paying off a credit card
    ADJUSTMENT = "adjustment"  # signed balance correction; excluded from income, spending and budgets

    @property
    def label(self) -> str:
        return self.value.title()

    @property
    def category_type(self) -> TransactionType | None:
        """The kind of category this transaction type uses (None for transfers)."""
        return {
            TransactionType.INCOME: TransactionType.INCOME,
            TransactionType.EXPENSE: TransactionType.EXPENSE,
            TransactionType.REFUND: TransactionType.EXPENSE,
        }.get(self)


class AccountKind(StrEnum):
    CHECKING = "checking"
    SAVINGS = "savings"
    CREDIT_CARD = "credit_card"
    LOAN = "loan"
    CASH = "cash"
    REAL_ESTATE = "real_estate"
    OTHER = "other"

    @property
    def label(self) -> str:
        return self.value.replace("_", " ").title()

    @property
    def is_liability(self) -> bool:
        return self in (AccountKind.CREDIT_CARD, AccountKind.LOAN)

    @property
    def default_liquid(self) -> bool:
        """Whether a new account of this kind starts marked liquid.

        Checking, savings and cash are liquid by default. Other assets — a home, a car, a
        brokerage account — start non-liquid; the owner can mark one liquid in the account
        editor. Liabilities are never liquid.
        """
        return self in (AccountKind.CHECKING, AccountKind.SAVINGS, AccountKind.CASH)

    @property
    def is_real_estate(self) -> bool:
        """Whether this account holds property, whose balance is its market value."""
        return self is AccountKind.REAL_ESTATE

    @property
    def icon(self) -> str:
        return {
            AccountKind.CHECKING: "ACCOUNT_BALANCE",
            AccountKind.SAVINGS: "SAVINGS",
            AccountKind.CREDIT_CARD: "CREDIT_CARD",
            AccountKind.LOAN: "REQUEST_QUOTE",
            AccountKind.CASH: "PAYMENTS",
            AccountKind.REAL_ESTATE: "HOME",
            AccountKind.OTHER: "ACCOUNT_BALANCE_WALLET",
        }[self]


class LoanType(StrEnum):
    REVOLVING = "revolving"
    INSTALLMENT = "installment"
    SAME_AS_CASH = "same_as_cash"
    OTHER = "other"

    @property
    def label(self) -> str:
        return {
            LoanType.REVOLVING: "Revolving",
            LoanType.INSTALLMENT: "Installment",
            LoanType.SAME_AS_CASH: "Same as cash",
            LoanType.OTHER: "Other",
        }[self]


class DebtKind(StrEnum):
    CREDIT_CARD = "credit_card"
    AUTO = "auto"
    STUDENT = "student"
    PERSONAL = "personal"
    MORTGAGE = "mortgage"
    OTHER = "other"

    @property
    def label(self) -> str:
        return {
            DebtKind.CREDIT_CARD: "Credit card",
            DebtKind.AUTO: "Auto loan",
            DebtKind.STUDENT: "Student loan",
            DebtKind.PERSONAL: "Personal loan",
            DebtKind.MORTGAGE: "Mortgage",
            DebtKind.OTHER: "Other",
        }[self]


@dataclass(slots=True)
class Account:
    name: str
    kind: AccountKind
    opening_balance_cents: int = 0  # negative for money owed (e.g. an existing card balance)
    color: str = "#3949AB"
    id: int | None = None
    number_last4: str | None = None
    liquid: bool | None = None  # None -> the kind's default; liabilities are always non-liquid
    apr_bps: int | None = None  # annual percentage rate, for liability accounts
    loan_type: LoanType | None = None  # revolving, installment, same-as-cash, other
    promo_apr_bps: int | None = None  # rate during a same-as-cash promotion
    promo_end_date: date | None = None  # when a same-as-cash promotion ends
    storage_location: str | None = None  # where cash is kept, Cash accounts only
    credit_limit_cents: int | None = None  # revolving credit line limit
    statement_day: int | None = None  # credit-card statement day of month
    grace_period_days: int | None = None  # days from statement close to payment due

    def next_statement_date(self, today: date) -> date | None:
        """The next statement close for a credit card, or None when no day is set."""
        if self.kind is not AccountKind.CREDIT_CARD or self.statement_day is None:
            return None
        day = min(self.statement_day, calendar.monthrange(today.year, today.month)[1])
        candidate = date(today.year, today.month, day)
        if candidate < today:
            index = today.year * 12 + today.month
            year, month = divmod(index, 12)
            candidate = date(
                year,
                month + 1,
                min(self.statement_day, calendar.monthrange(year, month + 1)[1]),
            )
        return candidate

    def statement_due_date(self, today: date) -> date | None:
        statement = self.next_statement_date(today)
        if statement is None or self.grace_period_days is None:
            return None
        return statement + timedelta(days=max(0, self.grace_period_days))

    def credit_utilization(self, owed_cents: int) -> float | None:
        """Owed divided by the credit limit, or None when no usable limit is set."""
        if self.credit_limit_cents is None or self.credit_limit_cents <= 0:
            return None
        return max(0, owed_cents) / self.credit_limit_cents

    def __post_init__(self) -> None:
        if self.kind.is_liability:
            self.liquid = False
            if self.loan_type is None:
                self.loan_type = (
                    LoanType.REVOLVING
                    if self.kind is AccountKind.CREDIT_CARD
                    else LoanType.INSTALLMENT
                )
            if self.loan_type is not LoanType.SAME_AS_CASH:
                self.promo_apr_bps = None
                self.promo_end_date = None
        else:
            if self.liquid is None:
                self.liquid = self.kind.default_liquid
            self.apr_bps = None
            self.loan_type = None
            self.promo_apr_bps = None
            self.promo_end_date = None
        if self.kind is not AccountKind.CASH:
            self.storage_location = None
        if not self.kind.is_liability:
            self.credit_limit_cents = None
        if self.kind is not AccountKind.CREDIT_CARD:
            self.statement_day = None
            self.grace_period_days = None


@dataclass(slots=True, frozen=True)
class AccountBalance:
    account: Account
    balance_cents: int

    @property
    def owed_cents(self) -> int:
        """Amount owed on a liability account (0 if it is in credit)."""
        return max(0, -self.balance_cents)


@dataclass(slots=True)
class Category:
    name: str
    type: TransactionType
    color: str = "#607D8B"
    icon: str = "CATEGORY"
    id: int | None = None


@dataclass(slots=True)
class Transaction:
    amount_cents: int
    type: TransactionType
    category_id: int | None
    occurred_on: date
    description: str = ""
    id: int | None = None
    account_id: int | None = None
    transfer_account_id: int | None = None  # destination account, transfers only
    category_name: str | None = None
    category_color: str | None = None
    category_icon: str | None = None
    account_name: str | None = None
    transfer_account_name: str | None = None
    statement_id: int | None = None  # statement this row was imported from
    import_ref: str | None = None  # source reference within the imported statement
    goal_id: int | None = None  # savings goal this transfer contributes to
    debt_id: int | None = None  # debt this payment is applied to
    receipt_path: str | None = None  # stored receipt image, relative to the app data folder
    source: str = "manual"  # how the row entered the ledger: manual, import, receipt or bill
    confirmation_number: str | None = None  # bill payment reference, e.g. the bank's confirmation
    split_group: int | None = None  # shared by the rows of one purchase split across categories

    @property
    def flow_sign(self) -> int:
        """+1 money in, -1 money out, 0 for transfers (net-neutral overall)."""
        return {TransactionType.INCOME: 1, TransactionType.REFUND: 1, TransactionType.EXPENSE: -1}.get(self.type, 0)


@dataclass(slots=True)
class Debt:
    name: str
    kind: DebtKind
    balance_cents: int
    apr_bps: int
    minimum_cents: int = 0
    original_balance_cents: int | None = None
    account_id: int | None = None  # set only for a debt linked to a credit card or loan
    property_account_id: int | None = None  # real estate account securing this debt, if any
    maturity_date: date | None = None  # mortgage maturity, used to derive the scheduled P&I
    pi_payment_cents: int | None = None  # principal-and-interest payment, optional override
    minimum_after_cents: int | None = None  # payment after a temporary reduced period
    minimum_after_date: date | None = None  # first date at the later payment
    id: int | None = None

    @property
    def is_secured_by_property(self) -> bool:
        return self.property_account_id is not None


class IncomeFrequency(StrEnum):
    WEEKLY = "weekly"
    BIWEEKLY = "biweekly"
    MONTHLY = "monthly"
    SEMIMONTHLY = "semimonthly"

    @property
    def label(self) -> str:
        return {
            IncomeFrequency.WEEKLY: "Weekly",
            IncomeFrequency.BIWEEKLY: "Every 2 weeks",
            IncomeFrequency.MONTHLY: "Monthly",
            IncomeFrequency.SEMIMONTHLY: "Twice a month",
        }[self]


@dataclass(slots=True)
class IncomeSchedule:
    name: str
    amount_cents: int
    frequency: IncomeFrequency
    next_date: date
    anchor_day: int
    account_id: int
    second_day: int | None = None
    active: bool = True
    id: int | None = None


@dataclass(slots=True)
class SavingsGoal:
    name: str
    target_cents: int
    target_date: date
    start_date: date
    account_id: int  # account the saved money lives in
    initial_cents: int = 0  # already saved when the goal was created
    id: int | None = None


@dataclass(slots=True)
class Statement:
    account_id: int
    institution: str
    account_label: str
    period_start: date
    period_end: date
    beginning_cents: int
    deposits_cents: int
    withdrawals_cents: int
    fees_cents: int
    ending_cents: int
    file_sha256: str
    account_last4: str | None = None
    id: int | None = None


@dataclass(slots=True)
class Reconciliation:
    account_id: int
    as_of: date
    stated_cents: int
    computed_cents: int
    difference_cents: int
    note: str = ""
    statement_id: int | None = None
    id: int | None = None
    created_at: str | None = None


@dataclass(slots=True, frozen=True)
class MinimumPayment:
    """The minimum payment printed on one credit card statement."""

    account_id: int
    month: str  # 'YYYY-MM'
    amount_cents: int
    id: int | None = None


@dataclass(slots=True, frozen=True)
class MinimumPaymentStatus:
    """One month's minimum plus how much of it has been paid."""

    month: str
    amount_cents: int
    paid_cents: int = 0

    @property
    def state(self) -> str:
        if self.paid_cents >= self.amount_cents:
            return "paid"
        return "partial" if self.paid_cents else "unpaid"


@dataclass(slots=True, frozen=True)
class CategoryRule:
    match_text: str
    category_id: int
    priority: int = 0
    id: int | None = None


@dataclass(slots=True)
class Budget:
    category_id: int
    month: str  # YYYY-MM
    limit_cents: int
    id: int | None = None


@dataclass(slots=True, frozen=True)
class BudgetProgress:
    budget_id: int
    category_id: int
    category_name: str
    category_color: str
    category_icon: str
    limit_cents: int
    spent_cents: int

    @property
    def ratio(self) -> float:
        """Progress toward the limit, floored at zero.

        Refunds can push a category's net spending below zero. Progress cannot go below zero, and a
        negative ratio would be rejected by Flet's progress bar.
        """
        if not self.limit_cents:
            return 0.0
        return max(0.0, self.spent_cents / self.limit_cents)

    @property
    def remaining_cents(self) -> int:
        return self.limit_cents - self.spent_cents

    @property
    def status(self) -> str:
        if self.ratio > 1:
            return "over"
        if self.ratio >= 0.8:
            return "warning"
        return "ok"


@dataclass(slots=True, frozen=True)
class Summary:
    income_cents: int
    expense_cents: int

    @property
    def net_cents(self) -> int:
        return self.income_cents - self.expense_cents

    @property
    def savings_rate(self) -> float:
        return self.net_cents / self.income_cents if self.income_cents else 0.0


@dataclass(slots=True, frozen=True)
class CategoryTotal:
    category_id: int
    name: str
    color: str
    total_cents: int


@dataclass(slots=True, frozen=True)
class MonthTotal:
    month: str
    income_cents: int
    expense_cents: int


@dataclass(slots=True, frozen=True)
class DailySpend:
    """One day's spending total, net of refunds, and how many entries it has."""

    day: date
    total_cents: int
    transaction_count: int


class BillFrequency(StrEnum):
    ONCE = "once"
    WEEKLY = "weekly"
    BIWEEKLY = "biweekly"
    MONTHLY = "monthly"
    SEMIMONTHLY = "semimonthly"
    YEARLY = "yearly"

    @property
    def label(self) -> str:
        return {
            BillFrequency.ONCE: "One time",
            BillFrequency.BIWEEKLY: "Every 2 weeks",
            BillFrequency.SEMIMONTHLY: "Twice a month",
        }.get(self, self.value.title())


def _month_date(year: int, month: int, day: int) -> date:
    return date(year, month, min(day, calendar.monthrange(year, month)[1]))


def next_due_date(
    current: date,
    frequency: BillFrequency,
    anchor_day: int,
    second_day: int | None = None,
) -> date | None:
    """The due date after ``current``.

    Monthly/yearly bills keep their day (e.g. the 31st), clamped to month end.
    Semimonthly bills use ``anchor_day`` and ``second_day`` as the two monthly dates.
    """
    if frequency is BillFrequency.ONCE:
        return None
    if frequency is BillFrequency.WEEKLY:
        return current + timedelta(weeks=1)
    if frequency is BillFrequency.BIWEEKLY:
        return current + timedelta(weeks=2)
    if frequency is BillFrequency.SEMIMONTHLY:
        second = second_day if second_day is not None else anchor_day + 15
        first_day, last_day = sorted((anchor_day, second))
        first_this = _month_date(current.year, current.month, first_day)
        second_this = _month_date(current.year, current.month, last_day)
        if current < first_this:
            return first_this
        if current < second_this:
            return second_this
        index = current.year * 12 + current.month
        year, month = divmod(index, 12)
        return _month_date(year, month + 1, first_day)
    months = 1 if frequency is BillFrequency.MONTHLY else 12
    index = current.year * 12 + current.month - 1 + months
    year, month = divmod(index, 12)
    month += 1
    return _month_date(year, month, anchor_day)


@dataclass(slots=True)
class Bill:
    name: str
    amount_cents: int  # 0 on a card payment means "pay the full amount owed"
    frequency: BillFrequency
    next_due: date
    account_id: int  # account the payment comes from
    category_id: int | None = None  # set for regular bills (paid as an expense)
    pay_to_account_id: int | None = None  # set for card payments (paid as a transfer)
    anchor_day: int | None = None
    second_day: int | None = None  # second monthly day for a semi-monthly bill
    active: bool = True
    id: int | None = None
    account_name: str | None = None
    category_name: str | None = None
    category_color: str | None = None
    category_icon: str | None = None
    pay_to_account_name: str | None = None
    pay_to_account_kind: AccountKind | None = None
    amount_after_cents: int | None = None  # amount after a temporary reduced period
    reduced_until: date | None = None  # last due date at the temporary amount

    @property
    def is_card_payment(self) -> bool:
        return self.pay_to_account_id is not None


@dataclass(slots=True, frozen=True)
class DueBill:
    bill: Bill
    days_until: int  # negative when overdue
    amount_cents: int  # amount to pay now (card payments resolve to the current amount owed)

    @property
    def status(self) -> str:
        if self.days_until < 0:
            return "overdue"
        if self.days_until == 0:
            return "today"
        return "soon"

    @property
    def due_text(self) -> str:
        d = self.days_until
        if d < 0:
            return f"Overdue by {-d} day{'s' if d != -1 else ''}"
        if d == 0:
            return "Due today"
        return "Due tomorrow" if d == 1 else f"Due in {d} days"
