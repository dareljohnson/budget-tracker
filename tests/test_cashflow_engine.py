"""Pure cash-flow engine tests: hand-built models only, no database or UI (task 2)."""

import unittest
from datetime import date, timedelta

from budget_tracker.cashflow import (
    CardMinimum,
    CashFlowForecast,
    ForecastBill,
    forecast,
    income_dates,
)
from budget_tracker.models import (
    Account,
    AccountKind,
    Bill,
    BillFrequency,
    IncomeFrequency,
    IncomeSchedule,
    Transaction,
    TransactionType,
)

TODAY = date(2026, 11, 14)

CHECKING = Account("Checking", AccountKind.CHECKING, id=1)
SAVINGS = Account("Savings", AccountKind.SAVINGS, id=2)
CASH = Account("Cash", AccountKind.CASH, id=3)
CARD = Account("Credit Card", AccountKind.CREDIT_CARD, id=4)
LOAN = Account("Loan", AccountKind.LOAN, id=5)
CARD_B = Account("Card B", AccountKind.CREDIT_CARD, id=6)
ACCOUNTS = [CHECKING, SAVINGS, CASH, CARD, LOAN, CARD_B]


def schedule(
    *,
    name="Paycheck",
    amount_cents=100_000,
    frequency=IncomeFrequency.BIWEEKLY,
    next_date=TODAY,
    anchor_day=None,
    second_day=None,
    account_id=CHECKING.id,
    active=True,
):
    return IncomeSchedule(
        name=name,
        amount_cents=amount_cents,
        frequency=frequency,
        next_date=next_date,
        anchor_day=anchor_day if anchor_day is not None else next_date.day,
        account_id=account_id,
        second_day=second_day,
        active=active,
    )


def bill(
    *,
    name="Bill",
    amount_cents=10_000,
    frequency=BillFrequency.MONTHLY,
    next_due=TODAY,
    account_id=CHECKING.id,
    anchor_day=None,
    second_day=None,
    pay_to_account_id=None,
    active=True,
):
    return Bill(
        name=name,
        amount_cents=amount_cents,
        frequency=frequency,
        next_due=next_due,
        account_id=account_id,
        anchor_day=anchor_day if anchor_day is not None else next_due.day,
        second_day=second_day,
        pay_to_account_id=pay_to_account_id,
        active=active,
    )


def transaction(
    *,
    amount_cents,
    type_,
    occurred_on,
    account_id=CHECKING.id,
    transfer_account_id=None,
    description="",
):
    return Transaction(
        amount_cents=amount_cents,
        type=type_,
        category_id=None,
        occurred_on=occurred_on,
        description=description,
        account_id=account_id,
        transfer_account_id=transfer_account_id,
    )


def run(
    *,
    today=TODAY,
    horizon_days=90,
    accounts=ACCOUNTS,
    balances=None,
    bills=(),
    card_owed=None,
    card_minimums=(),
    incomes=(),
    transactions=(),
):
    return forecast(
        today=today,
        horizon_days=horizon_days,
        accounts=accounts,
        balances=balances if balances is not None else {CHECKING.id: 100_000},
        bills=bills,
        card_owed=card_owed or {},
        card_minimums=card_minimums,
        incomes=incomes,
        scheduled_transactions=transactions,
    )


class TestIncomeDates(unittest.TestCase):
    def test_weekly(self):
        s = schedule(frequency=IncomeFrequency.WEEKLY, next_date=date(2026, 11, 2))
        self.assertEqual(
            income_dates(s, date(2026, 11, 1), date(2026, 11, 23)),
            [date(2026, 11, 2), date(2026, 11, 9), date(2026, 11, 16), date(2026, 11, 23)],
        )

    def test_weekly_skips_occurrences_before_start(self):
        s = schedule(frequency=IncomeFrequency.WEEKLY, next_date=date(2026, 11, 2))
        self.assertEqual(
            income_dates(s, date(2026, 11, 5), date(2026, 11, 23)),
            [date(2026, 11, 9), date(2026, 11, 16), date(2026, 11, 23)],
        )

    def test_biweekly(self):
        s = schedule(frequency=IncomeFrequency.BIWEEKLY, next_date=date(2026, 11, 3))
        self.assertEqual(
            income_dates(s, date(2026, 11, 1), date(2026, 12, 1)),
            [date(2026, 11, 3), date(2026, 11, 17), date(2026, 12, 1)],
        )

    def test_monthly_anchor_31_clamps_through_february_and_returns_to_31(self):
        s = schedule(
            frequency=IncomeFrequency.MONTHLY,
            next_date=date(2027, 1, 31),
            anchor_day=31,
        )
        self.assertEqual(
            income_dates(s, date(2027, 1, 1), date(2027, 4, 30)),
            [date(2027, 1, 31), date(2027, 2, 28), date(2027, 3, 31), date(2027, 4, 30)],
        )

    def test_monthly_past_next_date_starts_after_start(self):
        s = schedule(
            frequency=IncomeFrequency.MONTHLY,
            next_date=date(2026, 1, 31),
            anchor_day=31,
        )
        self.assertEqual(
            income_dates(s, date(2026, 3, 1), date(2026, 4, 30)),
            [date(2026, 3, 31), date(2026, 4, 30)],
        )

    def test_monthly_future_next_date_is_not_back_dated(self):
        s = schedule(
            frequency=IncomeFrequency.MONTHLY,
            next_date=date(2026, 11, 20),
            anchor_day=20,
        )
        self.assertEqual(
            income_dates(s, date(2026, 11, 1), date(2026, 12, 31)),
            [date(2026, 11, 20), date(2026, 12, 20)],
        )

    def test_semimonthly(self):
        s = schedule(
            frequency=IncomeFrequency.SEMIMONTHLY,
            next_date=date(2026, 11, 1),
            anchor_day=15,
            second_day=1,
        )
        self.assertEqual(
            income_dates(s, date(2026, 11, 1), date(2026, 12, 31)),
            [date(2026, 11, 1), date(2026, 11, 15), date(2026, 12, 1), date(2026, 12, 15)],
        )

    def test_semimonthly_same_day_deduplicates(self):
        s = schedule(
            frequency=IncomeFrequency.SEMIMONTHLY,
            next_date=date(2027, 2, 28),
            anchor_day=31,
            second_day=30,
        )
        self.assertEqual(
            income_dates(s, date(2027, 2, 1), date(2027, 2, 28)),
            [date(2027, 2, 28)],
        )

    def test_boundaries_are_inclusive(self):
        s = schedule(frequency=IncomeFrequency.WEEKLY, next_date=date(2026, 11, 1))
        self.assertEqual(
            income_dates(s, date(2026, 11, 1), date(2026, 11, 1)),
            [date(2026, 11, 1)],
        )
        self.assertEqual(income_dates(s, date(2026, 11, 2), date(2026, 11, 7)), [])


class TestForecastBasics(unittest.TestCase):
    def test_starting_total_and_today_point(self):
        result = run(balances={CHECKING.id: 100_000, SAVINGS.id: 50_000, CARD.id: -500_000})

        self.assertIsInstance(result, CashFlowForecast)
        self.assertEqual(result.starting_cents, 150_000)
        self.assertEqual(len(result.points), 91)
        self.assertEqual(result.points[0].date, TODAY)
        self.assertEqual(result.points[0].balance_cents, 150_000)
        self.assertEqual(result.points[-1].date, TODAY + timedelta(days=90))
        self.assertEqual(result.lowest_date, TODAY)
        self.assertEqual(result.lowest_cents, 150_000)
        self.assertEqual((result.at_30, result.at_60, result.at_90), (150_000, 150_000, 150_000))
        self.assertEqual(
            result.endings_by_account,
            {
                CHECKING.id: (100_000, 100_000, 100_000),
                SAVINGS.id: (50_000, 50_000, 50_000),
                CASH.id: (0, 0, 0),
            },
        )
        self.assertFalse(result.has_income)
        self.assertEqual(result.events, [])

    def test_a_point_exists_for_every_day(self):
        result = run(horizon_days=30)
        self.assertEqual(len(result.points), 31)
        self.assertEqual(
            [point.date for point in result.points],
            [TODAY + timedelta(days=offset) for offset in range(31)],
        )

    def test_bill_recurs(self):
        b = bill(amount_cents=30_000, next_due=TODAY, anchor_day=14)
        result = run(bills=[ForecastBill(b, 30_000)])

        self.assertEqual(
            [event.date for event in result.events],
            [TODAY, date(2026, 12, 14), date(2027, 1, 14)],
        )
        self.assertTrue(all(event.kind == "bill" for event in result.events))
        self.assertTrue(all(event.amount_cents == -30_000 for event in result.events))
        self.assertEqual(result.points[0].balance_cents, 70_000)
        self.assertEqual(result.at_30, 40_000)  # Dec 14 event lands on day 30
        self.assertEqual(result.at_60, 40_000)  # Jan 13, before the Jan 14 bill
        self.assertEqual(result.at_90, 10_000)
        self.assertEqual(result.lowest_cents, 10_000)
        self.assertEqual(result.lowest_date, date(2027, 1, 14))

    def test_biweekly_bill_recurs_every_two_weeks(self):
        b = bill(frequency=BillFrequency.BIWEEKLY, next_due=TODAY, anchor_day=14)
        result = run(bills=[ForecastBill(b, 10_000)], horizon_days=30)

        self.assertEqual(
            [event.date for event in result.events],
            [TODAY, date(2026, 11, 28), date(2026, 12, 12)],
        )

    def test_semimonthly_bill_uses_both_days(self):
        b = bill(
            frequency=BillFrequency.SEMIMONTHLY,
            next_due=TODAY,
            anchor_day=14,
            second_day=28,
        )
        result = run(bills=[ForecastBill(b, 10_000)], horizon_days=46)

        self.assertEqual(
            [event.date for event in result.events],
            [TODAY, date(2026, 11, 28), date(2026, 12, 14), date(2026, 12, 28)],
        )

    def test_overdue_bill_collapses_to_today_once(self):
        b = bill(amount_cents=10_000, next_due=date(2026, 10, 1), anchor_day=1)
        result = run(bills=[ForecastBill(b, 10_000)], horizon_days=40)

        self.assertEqual([event.date for event in result.events], [TODAY, date(2026, 12, 1)])
        self.assertEqual(result.points[0].balance_cents, 90_000)

    def test_overdue_one_time_bill_emits_once_at_today(self):
        b = bill(frequency=BillFrequency.ONCE, next_due=date(2026, 10, 1))
        result = run(bills=[ForecastBill(b, 10_000)])
        self.assertEqual([event.date for event in result.events], [TODAY])

    def test_non_liquid_bill_source_is_skipped(self):
        b = bill(account_id=CARD.id)
        result = run(bills=[ForecastBill(b, 10_000)])
        self.assertEqual(result.events, [])

    def test_inactive_bill_is_skipped(self):
        b = bill(active=False)
        result = run(bills=[ForecastBill(b, 10_000)])
        self.assertEqual(result.events, [])

    def test_event_on_last_horizon_day_is_included_and_the_next_is_not(self):
        included = bill(name="Included", frequency=BillFrequency.ONCE, next_due=TODAY + timedelta(days=90))
        excluded = bill(name="Excluded", frequency=BillFrequency.ONCE, next_due=TODAY + timedelta(days=91))
        result = run(bills=[ForecastBill(included, 1_000), ForecastBill(excluded, 2_000)])
        self.assertEqual([event.description for event in result.events], ["Included"])


class TestCardBills(unittest.TestCase):
    def test_open_amount_bill_projects_once(self):
        b = bill(amount_cents=0, next_due=TODAY, pay_to_account_id=CARD.id)
        result = run(
            bills=[ForecastBill(b, 12_345)],
            card_owed={CARD.id: 50_000},
        )

        self.assertEqual(len(result.events), 1)
        event = result.events[0]
        self.assertEqual((event.date, event.account_id, event.kind), (TODAY, CHECKING.id, "card_payment"))
        self.assertEqual(event.amount_cents, -12_345)
        self.assertEqual(event.counter_account_id, CARD.id)
        self.assertEqual(result.points[0].balance_cents, 87_655)

    def test_open_amount_bill_with_nothing_owed_is_skipped(self):
        b = bill(amount_cents=0, next_due=TODAY, pay_to_account_id=CARD.id)
        result = run(bills=[ForecastBill(b, 0)], card_owed={CARD.id: 0})
        self.assertEqual(result.events, [])

    def test_open_amount_overdue_bill_emits_once_at_today(self):
        b = bill(amount_cents=0, next_due=date(2026, 10, 1), pay_to_account_id=CARD.id)
        result = run(bills=[ForecastBill(b, 7_000)], card_owed={CARD.id: 7_000})
        self.assertEqual([(event.date, event.amount_cents) for event in result.events], [(TODAY, -7_000)])

    def test_fixed_card_payments_are_capped_across_occurrences(self):
        b = bill(amount_cents=15_000, next_due=TODAY, anchor_day=14, pay_to_account_id=CARD.id)
        result = run(
            bills=[ForecastBill(b, 15_000)],
            card_owed={CARD.id: 20_000},
            horizon_days=70,
        )

        self.assertEqual([event.amount_cents for event in result.events], [-15_000, -5_000])
        self.assertEqual([event.kind for event in result.events], ["card_payment", "card_payment"])

    def test_fixed_card_payment_on_a_card_owing_nothing_is_skipped(self):
        b = bill(amount_cents=15_000, pay_to_account_id=CARD.id)
        result = run(bills=[ForecastBill(b, 15_000)], card_owed={CARD.id: 0})
        self.assertEqual(result.events, [])

    def test_open_bill_reduces_the_remaining_owed_for_fixed_bills(self):
        open_bill = bill(
            name="Pay card",
            amount_cents=0,
            next_due=TODAY,
            pay_to_account_id=CARD.id,
        )
        fixed = bill(
            name="Extra card payment",
            amount_cents=10_000,
            next_due=TODAY + timedelta(days=1),
            frequency=BillFrequency.ONCE,
            pay_to_account_id=CARD.id,
        )
        result = run(
            bills=[ForecastBill(open_bill, 8_000), ForecastBill(fixed, 10_000)],
            card_owed={CARD.id: 8_000},
        )
        self.assertEqual([event.amount_cents for event in result.events], [-8_000])

    def test_card_payments_are_allocated_chronologically_across_bills(self):
        later = bill(
            name="Later",
            amount_cents=5_000,
            frequency=BillFrequency.ONCE,
            next_due=TODAY + timedelta(days=10),
            pay_to_account_id=CARD.id,
        )
        sooner = bill(
            name="Sooner",
            amount_cents=5_000,
            frequency=BillFrequency.ONCE,
            next_due=TODAY,
            pay_to_account_id=CARD.id,
        )
        # Input order is deliberately reversed: allocation must follow due dates, not list order.
        result = run(
            bills=[ForecastBill(later, 5_000), ForecastBill(sooner, 5_000)],
            card_owed={CARD.id: 7_000},
        )

        self.assertEqual(
            [(event.date, event.description, event.amount_cents) for event in result.events],
            [(TODAY, "Sooner", -5_000), (TODAY + timedelta(days=10), "Later", -2_000)],
        )
        self.assertEqual(result.points[0].balance_cents, 95_000)
        self.assertEqual(result.points[10].balance_cents, 93_000)

    def test_future_card_transfer_reduces_the_cap_without_double_counting(self):
        b = bill(amount_cents=5_000, next_due=TODAY, anchor_day=14, pay_to_account_id=CARD.id)
        transfer = transaction(
            amount_cents=5_000,
            type_=TransactionType.TRANSFER,
            occurred_on=date(2026, 12, 14),
            account_id=CHECKING.id,
            transfer_account_id=CARD.id,
        )
        result = run(
            bills=[ForecastBill(b, 5_000)],
            card_owed={CARD.id: 10_000},
            transactions=[transfer],
        )

        # The recorded 5,000 pays the December occurrence and lowers the cap to 5,000, so only
        # today's occurrence is projected; January is not overpaid.
        self.assertEqual(
            [
                (event.date, event.kind, event.amount_cents, event.counter_account_id)
                for event in result.events
            ],
            [
                (TODAY, "card_payment", -5_000, CARD.id),
                (date(2026, 12, 14), "transfer_out", -5_000, None),
            ],
        )
        self.assertEqual(sum(event.amount_cents for event in result.events), -10_000)

    def test_future_card_transfer_does_not_cancel_an_earlier_payment(self):
        b = bill(
            amount_cents=10_000,
            frequency=BillFrequency.ONCE,
            next_due=TODAY + timedelta(days=5),
            pay_to_account_id=CARD.id,
        )
        transfer = transaction(
            amount_cents=10_000,
            type_=TransactionType.TRANSFER,
            occurred_on=TODAY + timedelta(days=80),
            account_id=CHECKING.id,
            transfer_account_id=CARD.id,
        )
        result = run(
            bills=[ForecastBill(b, 10_000)],
            card_owed={CARD.id: 10_000},
            transactions=[transfer],
        )

        self.assertEqual(
            [(event.date, event.kind, event.amount_cents) for event in result.events],
            [(TODAY + timedelta(days=5), "card_payment", -10_000),
             (TODAY + timedelta(days=80), "transfer_out", -10_000)],
        )

    def test_future_card_expense_does_not_reduce_the_cap(self):
        b = bill(amount_cents=10_000, frequency=BillFrequency.ONCE, next_due=TODAY, pay_to_account_id=CARD.id)
        purchase = transaction(
            amount_cents=5_000,
            type_=TransactionType.EXPENSE,
            occurred_on=TODAY + timedelta(days=5),
            account_id=CARD.id,
            description="New charge",
        )
        result = run(
            bills=[ForecastBill(b, 10_000)],
            card_owed={CARD.id: 10_000},
            transactions=[purchase],
        )

        # A card purchase is not a payment and must not lower the payment cap.
        self.assertEqual([event.amount_cents for event in result.events if event.kind == "card_payment"], [-10_000])


class TestCardMinimums(unittest.TestCase):
    def test_minimum_is_due_at_the_end_of_the_following_month(self):
        minimum = CardMinimum(
            account_id=CARD.id,
            month="2026-11",
            remaining_cents=5_000,
            source_account_id=CHECKING.id,
        )
        result = run(today=date(2026, 12, 15), card_minimums=[minimum], horizon_days=30)

        self.assertEqual(len(result.events), 1)
        event = result.events[0]
        self.assertEqual((event.date, event.account_id, event.kind), (date(2026, 12, 31), CHECKING.id, "minimum"))
        self.assertEqual(event.amount_cents, -5_000)
        self.assertEqual(event.counter_account_id, CARD.id)

    def test_past_due_minimum_is_projected_today(self):
        minimum = CardMinimum(
            account_id=CARD.id,
            month="2026-09",
            remaining_cents=4_000,
            source_account_id=SAVINGS.id,
        )
        result = run(today=date(2026, 12, 15), card_minimums=[minimum])

        self.assertEqual([(event.date, event.account_id, event.amount_cents) for event in result.events],
                         [(date(2026, 12, 15), SAVINGS.id, -4_000)])

    def test_minimum_from_a_non_liquid_account_is_skipped(self):
        minimum = CardMinimum(
            account_id=CARD.id,
            month="2026-11",
            remaining_cents=5_000,
            source_account_id=CARD.id,
        )
        result = run(today=date(2026, 12, 15), card_minimums=[minimum])
        self.assertEqual(result.events, [])


class TestIncomeForecast(unittest.TestCase):
    def test_income_starts_strictly_after_today(self):
        s = schedule(
            frequency=IncomeFrequency.BIWEEKLY,
            next_date=TODAY,
            amount_cents=100_000,
        )
        result = run(incomes=[s])

        self.assertTrue(result.has_income)
        self.assertEqual(
            [event.date for event in result.events],
            [date(2026, 11, 28), date(2026, 12, 12), date(2026, 12, 26), date(2027, 1, 9), date(2027, 1, 23), date(2027, 2, 6)],
        )
        self.assertTrue(all(event.kind == "income" and event.amount_cents == 100_000 for event in result.events))

    def test_monthly_income_uses_anchor_day(self):
        s = schedule(
            frequency=IncomeFrequency.MONTHLY,
            next_date=date(2026, 11, 30),
            anchor_day=31,
        )
        result = run(incomes=[s])
        self.assertEqual(
            [event.date for event in result.events],
            [date(2026, 11, 30), date(2026, 12, 31), date(2027, 1, 31)],
        )

    def test_inactive_income_is_skipped(self):
        result = run(incomes=[schedule(active=False)])
        self.assertFalse(result.has_income)
        self.assertEqual(result.events, [])

    def test_income_on_a_non_liquid_account_is_skipped(self):
        result = run(incomes=[schedule(account_id=CARD.id)])
        self.assertEqual(result.events, [])


class TestTransactions(unittest.TestCase):
    def test_future_expense_and_refund(self):
        expense = transaction(
            amount_cents=1_000,
            type_=TransactionType.EXPENSE,
            occurred_on=TODAY + timedelta(days=5),
            description="Groceries",
        )
        refund = transaction(
            amount_cents=400,
            type_=TransactionType.REFUND,
            occurred_on=TODAY + timedelta(days=6),
            description="Return",
        )
        result = run(transactions=[expense, refund])

        self.assertEqual(
            [(event.date, event.kind, event.amount_cents) for event in result.events],
            [(TODAY + timedelta(days=5), "bill", -1_000), (TODAY + timedelta(days=6), "refund", 400)],
        )

    def test_todays_transactions_are_not_applied(self):
        today_expense = transaction(
            amount_cents=1_000,
            type_=TransactionType.EXPENSE,
            occurred_on=TODAY,
        )
        result = run(transactions=[today_expense])
        self.assertEqual(result.events, [])
        self.assertEqual(result.points[0].balance_cents, result.starting_cents)

    def test_adjustments_are_skipped(self):
        adjustment = transaction(
            amount_cents=-5_000,
            type_=TransactionType.ADJUSTMENT,
            occurred_on=TODAY + timedelta(days=2),
        )
        result = run(transactions=[adjustment])
        self.assertEqual(result.events, [])

    def test_transactions_after_the_horizon_are_skipped(self):
        later = transaction(
            amount_cents=1_000,
            type_=TransactionType.EXPENSE,
            occurred_on=TODAY + timedelta(days=91),
        )
        result = run(transactions=[later])
        self.assertEqual(result.events, [])

    def test_transfer_is_expanded_both_sides(self):
        transfer = transaction(
            amount_cents=4_000,
            type_=TransactionType.TRANSFER,
            occurred_on=TODAY + timedelta(days=3),
            account_id=CHECKING.id,
            transfer_account_id=SAVINGS.id,
            description="Move to savings",
        )
        result = run(transactions=[transfer])

        self.assertEqual(
            [(event.account_id, event.kind, event.amount_cents) for event in result.events],
            [(SAVINGS.id, "transfer_in", 4_000), (CHECKING.id, "transfer_out", -4_000)],
        )
        self.assertEqual(result.points[-1].balance_cents, result.starting_cents)
        self.assertEqual(result.endings_by_account[CHECKING.id], (96_000, 96_000, 96_000))
        self.assertEqual(result.endings_by_account[SAVINGS.id], (4_000, 4_000, 4_000))

    def test_transfer_into_a_card_only_applies_the_liquid_side(self):
        transfer = transaction(
            amount_cents=3_000,
            type_=TransactionType.TRANSFER,
            occurred_on=TODAY + timedelta(days=3),
            account_id=CHECKING.id,
            transfer_account_id=CARD.id,
        )
        result = run(transactions=[transfer])
        self.assertEqual(
            [(event.account_id, event.kind, event.amount_cents) for event in result.events],
            [(CHECKING.id, "transfer_out", -3_000)],
        )


class TestDeduplication(unittest.TestCase):
    def test_a_bill_due_today_is_cancelled_by_a_transaction_today(self):
        b = bill(amount_cents=50_000, frequency=BillFrequency.ONCE, next_due=TODAY)
        recorded = transaction(
            amount_cents=50_000,
            type_=TransactionType.EXPENSE,
            occurred_on=TODAY,
        )
        result = run(bills=[ForecastBill(b, 50_000)], transactions=[recorded])

        self.assertEqual(result.events, [])
        self.assertEqual(result.points[0].balance_cents, result.starting_cents)

    def test_one_transaction_cancels_only_one_matching_event(self):
        first = schedule(name="Pay A", frequency=IncomeFrequency.MONTHLY, next_date=TODAY + timedelta(days=1))
        second = schedule(name="Pay B", frequency=IncomeFrequency.MONTHLY, next_date=TODAY + timedelta(days=1))
        recorded = transaction(
            amount_cents=100_000,
            type_=TransactionType.INCOME,
            occurred_on=TODAY + timedelta(days=1),
            description="Deposit",
        )
        result = run(incomes=[first, second], transactions=[recorded], horizon_days=2)

        self.assertEqual(len(result.events), 2)
        self.assertTrue(all(event.kind == "income" for event in result.events))
        self.assertEqual(sum(event.amount_cents for event in result.events), 200_000)

    def test_matching_tolerates_one_day_and_requires_account_amount_and_direction(self):
        b = bill(amount_cents=10_000, frequency=BillFrequency.ONCE, next_due=TODAY + timedelta(days=2))
        near = transaction(
            amount_cents=10_000,
            type_=TransactionType.EXPENSE,
            occurred_on=TODAY + timedelta(days=1),
        )
        result = run(bills=[ForecastBill(b, 10_000)], transactions=[near])
        self.assertEqual([event.kind for event in result.events], ["bill"])

        wrong_amount = transaction(
            amount_cents=9_000,
            type_=TransactionType.EXPENSE,
            occurred_on=TODAY + timedelta(days=1),
        )
        result = run(bills=[ForecastBill(b, 10_000)], transactions=[wrong_amount])
        self.assertEqual(len(result.events), 2)

        wrong_account = transaction(
            amount_cents=10_000,
            type_=TransactionType.EXPENSE,
            occurred_on=TODAY + timedelta(days=1),
            account_id=SAVINGS.id,
        )
        result = run(bills=[ForecastBill(b, 10_000)], transactions=[wrong_account])
        self.assertEqual(len(result.events), 2)

        wrong_direction = transaction(
            amount_cents=10_000,
            type_=TransactionType.INCOME,
            occurred_on=TODAY + timedelta(days=1),
        )
        result = run(bills=[ForecastBill(b, 10_000)], transactions=[wrong_direction])
        self.assertEqual(len(result.events), 2)

    def test_far_apart_dates_do_not_match(self):
        b = bill(
            amount_cents=10_000,
            frequency=BillFrequency.ONCE,
            next_due=TODAY + timedelta(days=5),
        )
        recorded = transaction(
            amount_cents=10_000,
            type_=TransactionType.EXPENSE,
            occurred_on=TODAY + timedelta(days=2),
        )
        result = run(bills=[ForecastBill(b, 10_000)], transactions=[recorded])
        self.assertEqual(len(result.events), 2)

    def test_dedup_prefers_the_exact_date_occurrence(self):
        later = schedule(
            name="A Later", amount_cents=10_000, frequency=IncomeFrequency.MONTHLY,
            next_date=TODAY + timedelta(days=31),
        )
        earlier = schedule(
            name="B Earlier", amount_cents=10_000, frequency=IncomeFrequency.MONTHLY,
            next_date=TODAY + timedelta(days=30),
        )
        recorded = transaction(
            amount_cents=10_000,
            type_=TransactionType.INCOME,
            occurred_on=TODAY + timedelta(days=30),
            description="Recorded",
        )
        result = run(incomes=[later, earlier], transactions=[recorded], horizon_days=40)

        dates = [event.date for event in result.events]
        self.assertEqual(dates.count(TODAY + timedelta(days=30)), 1)
        self.assertIn(TODAY + timedelta(days=31), dates)

    def test_a_recorded_transfer_cancels_a_card_payment_bill(self):
        b = bill(amount_cents=5_000, next_due=TODAY + timedelta(days=2), pay_to_account_id=CARD.id)
        recorded = transaction(
            amount_cents=5_000,
            type_=TransactionType.TRANSFER,
            occurred_on=TODAY + timedelta(days=2),
            account_id=CHECKING.id,
            transfer_account_id=CARD.id,
        )
        result = run(
            bills=[ForecastBill(b, 5_000)],
            card_owed={CARD.id: 5_000},
            transactions=[recorded],
        )

        self.assertEqual(
            [(event.kind, event.amount_cents) for event in result.events],
            [("transfer_out", -5_000)],
        )

    def test_a_transfer_does_not_cancel_a_regular_bill(self):
        b = bill(
            name="Rent",
            amount_cents=10_000,
            frequency=BillFrequency.ONCE,
            next_due=TODAY + timedelta(days=2),
        )
        recorded = transaction(
            amount_cents=10_000,
            type_=TransactionType.TRANSFER,
            occurred_on=TODAY + timedelta(days=2),
            account_id=CHECKING.id,
            transfer_account_id=SAVINGS.id,
        )
        result = run(bills=[ForecastBill(b, 10_000)], transactions=[recorded])

        self.assertEqual([event.kind for event in result.events], ["transfer_in", "bill", "transfer_out"])

    def test_a_refund_does_not_cancel_scheduled_income(self):
        s = schedule(name="Pay", frequency=IncomeFrequency.MONTHLY, next_date=TODAY + timedelta(days=2))
        recorded = transaction(
            amount_cents=100_000,
            type_=TransactionType.REFUND,
            occurred_on=TODAY + timedelta(days=2),
            description="Refund",
        )
        result = run(incomes=[s], transactions=[recorded], horizon_days=5)

        self.assertEqual(
            [(event.kind, event.amount_cents) for event in result.events],
            [("income", 100_000), ("refund", 100_000)],
        )

    def test_a_paycheck_recorded_a_day_early_and_a_cent_off_is_not_projected_again(self):
        s = schedule(name="Pay", amount_cents=332_583, next_date=TODAY + timedelta(days=1))
        recorded = transaction(
            amount_cents=332_584, type_=TransactionType.INCOME, occurred_on=TODAY, description="M3 PAYROLL"
        )
        result = run(incomes=[s], transactions=[recorded], horizon_days=5)

        # Today's deposit is already in the starting balance; tomorrow's scheduled copy is cancelled.
        self.assertEqual([event for event in result.events if event.kind == "income"], [])
        self.assertEqual({point.balance_cents for point in result.points}, {result.starting_cents})

    def test_income_far_from_the_scheduled_amount_does_not_cancel_the_paycheck(self):
        s = schedule(name="Pay", amount_cents=332_583, next_date=TODAY + timedelta(days=1))
        bonus = transaction(
            amount_cents=65_360, type_=TransactionType.INCOME, occurred_on=TODAY, description="Bonus"
        )
        result = run(incomes=[s], transactions=[bonus], horizon_days=5)

        self.assertEqual(
            [(event.kind, event.amount_cents) for event in result.events if event.kind == "income"],
            [("income", 332_583)],
        )

    def test_income_tolerance_is_five_percent_and_prefers_the_closest_amount(self):
        s = schedule(name="Pay", amount_cents=100_000, next_date=TODAY + timedelta(days=1))
        inside = transaction(amount_cents=95_000, type_=TransactionType.INCOME, occurred_on=TODAY + timedelta(days=1))
        outside = transaction(amount_cents=94_999, type_=TransactionType.INCOME, occurred_on=TODAY + timedelta(days=1))

        cancelled = run(incomes=[s], transactions=[inside], horizon_days=5)
        kept = run(incomes=[s], transactions=[outside], horizon_days=5)

        self.assertEqual([e.amount_cents for e in cancelled.events if e.kind == "income"], [95_000])
        self.assertEqual([e.amount_cents for e in kept.events if e.kind == "income"], [94_999, 100_000])

    def test_a_bill_still_needs_the_exact_amount_to_cancel(self):
        b = bill(name="Rent", amount_cents=10_000, frequency=BillFrequency.ONCE, next_due=TODAY + timedelta(days=2))
        near = transaction(
            amount_cents=10_001, type_=TransactionType.EXPENSE, occurred_on=TODAY + timedelta(days=2)
        )
        result = run(bills=[ForecastBill(b, 10_000)], transactions=[near], horizon_days=5)

        self.assertEqual(sorted(event.amount_cents for event in result.events), [-10_001, -10_000])

    def test_card_payment_dedup_uses_the_transfer_target_not_list_order(self):
        bill_a = bill(
            name="Card A payment",
            amount_cents=5_000,
            frequency=BillFrequency.ONCE,
            next_due=TODAY + timedelta(days=2),
            pay_to_account_id=CARD.id,
        )
        bill_b = bill(
            name="Card B payment",
            amount_cents=5_000,
            frequency=BillFrequency.ONCE,
            next_due=TODAY + timedelta(days=2),
            pay_to_account_id=CARD_B.id,
        )
        transfer_to_b = transaction(
            amount_cents=5_000,
            type_=TransactionType.TRANSFER,
            occurred_on=TODAY + timedelta(days=2),
            account_id=CHECKING.id,
            transfer_account_id=CARD_B.id,
        )
        owed = {CARD.id: 5_000, CARD_B.id: 5_000}
        for ordered in ((bill_a, bill_b), (bill_b, bill_a)):
            with self.subTest(order=[b.name for b in ordered]):
                result = run(
                    bills=[ForecastBill(b, 5_000) for b in ordered],
                    card_owed=owed,
                    transactions=[transfer_to_b],
                )
                card_events = [event for event in result.events if event.kind == "card_payment"]
                self.assertEqual(
                    [(event.counter_account_id, event.amount_cents) for event in card_events],
                    [(CARD.id, -5_000)],
                )

    def test_a_transfer_to_savings_does_not_cancel_a_card_payment(self):
        b = bill(
            name="Card payment",
            amount_cents=5_000,
            frequency=BillFrequency.ONCE,
            next_due=TODAY + timedelta(days=2),
            pay_to_account_id=CARD.id,
        )
        transfer = transaction(
            amount_cents=5_000,
            type_=TransactionType.TRANSFER,
            occurred_on=TODAY + timedelta(days=2),
            account_id=CHECKING.id,
            transfer_account_id=SAVINGS.id,
        )
        result = run(bills=[ForecastBill(b, 5_000)], card_owed={CARD.id: 5_000}, transactions=[transfer])

        self.assertEqual(
            [(event.kind, event.amount_cents) for event in result.events if event.kind == "card_payment"],
            [("card_payment", -5_000)],
        )

    def test_an_expense_does_not_cancel_a_card_payment_or_minimum(self):
        b = bill(
            name="Card payment",
            amount_cents=5_000,
            frequency=BillFrequency.ONCE,
            next_due=TODAY + timedelta(days=2),
            pay_to_account_id=CARD.id,
        )
        expense = transaction(
            amount_cents=5_000,
            type_=TransactionType.EXPENSE,
            occurred_on=TODAY + timedelta(days=2),
            description="Purchase",
        )
        result = run(
            bills=[ForecastBill(b, 5_000)],
            card_owed={CARD.id: 5_000},
            transactions=[expense],
        )
        self.assertEqual(sorted(event.kind for event in result.events), ["bill", "card_payment"])
        self.assertEqual(sum(event.amount_cents for event in result.events), -10_000)

        minimum = CardMinimum(
            account_id=CARD.id,
            month="2026-09",  # due today
            remaining_cents=5_000,
            source_account_id=CHECKING.id,
        )
        expense_today = transaction(
            amount_cents=5_000,
            type_=TransactionType.EXPENSE,
            occurred_on=TODAY,
            description="Purchase",
        )
        result = run(card_minimums=[minimum], transactions=[expense_today])
        self.assertEqual([(event.kind, event.amount_cents) for event in result.events], [("minimum", -5_000)])

    def test_a_recorded_card_transfer_today_does_not_cancel_the_residual(self):
        # The service passes the amount still owed after today's transfers, so the residual must
        # stay projected; today's transfer is already in the starting balance.
        b = bill(amount_cents=0, next_due=TODAY, pay_to_account_id=CARD.id)
        transfer = transaction(
            amount_cents=5_000,
            type_=TransactionType.TRANSFER,
            occurred_on=TODAY,
            account_id=CHECKING.id,
            transfer_account_id=CARD.id,
        )
        result = run(
            bills=[ForecastBill(b, 5_000)],
            card_owed={},
            transactions=[transfer],
        )
        self.assertEqual(
            [(event.kind, event.amount_cents) for event in result.events],
            [("card_payment", -5_000)],
        )

    def test_a_recorded_transfer_cancels_a_matching_card_minimum(self):
        minimum = CardMinimum(
            account_id=CARD.id,
            month="2026-09",  # due today
            remaining_cents=5_000,
            source_account_id=CHECKING.id,
        )
        # A transfer dated today is already reflected in the minimum's remaining amount, so the
        # future transfer (tolerated one day away) is what the engine de-duplicates.
        transfer = transaction(
            amount_cents=5_000,
            type_=TransactionType.TRANSFER,
            occurred_on=TODAY + timedelta(days=1),
            account_id=CHECKING.id,
            transfer_account_id=CARD.id,
        )
        result = run(card_minimums=[minimum], transactions=[transfer])
        self.assertEqual(
            [(event.kind, event.amount_cents) for event in result.events],
            [("transfer_out", -5_000)],
        )
        self.assertEqual(result.points[0].balance_cents, result.starting_cents)

        other_card = transaction(
            amount_cents=5_000,
            type_=TransactionType.TRANSFER,
            occurred_on=TODAY,
            account_id=CHECKING.id,
            transfer_account_id=CARD_B.id,
        )
        result = run(card_minimums=[minimum], transactions=[other_card])
        self.assertEqual(
            [(event.kind, event.counter_account_id) for event in result.events],
            [("minimum", CARD.id)],
        )

    def test_dedup_uses_the_full_simulation_horizon_for_checkpoints(self):
        b = bill(
            name="Day 40",
            amount_cents=10_000,
            frequency=BillFrequency.ONCE,
            next_due=TODAY + timedelta(days=40),
        )
        recorded = transaction(
            amount_cents=10_000,
            type_=TransactionType.EXPENSE,
            occurred_on=TODAY + timedelta(days=40),
        )
        result = run(bills=[ForecastBill(b, 10_000)], transactions=[recorded], horizon_days=30)

        self.assertEqual(result.at_30, 100_000)
        self.assertEqual(result.at_60, 90_000)  # the bill and the transaction must not both apply
        self.assertEqual(result.events, [])

    def test_todays_occurrence_is_projected_from_the_remaining_owed(self):
        b = bill(amount_cents=5_000, next_due=TODAY, anchor_day=14, pay_to_account_id=CARD.id)
        recorded = transaction(
            amount_cents=5_000,
            type_=TransactionType.TRANSFER,
            occurred_on=TODAY,
            account_id=CHECKING.id,
            transfer_account_id=CARD.id,
        )
        result = run(
            bills=[ForecastBill(b, 5_000)],
            card_owed={CARD.id: 5_000},
            transactions=[recorded],
        )

        # Callers pass the owed amount after today's transfers. Today's occurrence is projected
        # from that residual, so the transfer is counted once and the cap is consumed once.
        self.assertEqual(
            [(event.date, event.amount_cents) for event in result.events],
            [(TODAY, -5_000)],
        )

    def test_a_transaction_after_the_horizon_does_not_cancel_a_last_day_bill(self):
        b = bill(
            name="Last day",
            amount_cents=10_000,
            frequency=BillFrequency.ONCE,
            next_due=TODAY + timedelta(days=90),
        )
        recorded = transaction(
            amount_cents=10_000,
            type_=TransactionType.EXPENSE,
            occurred_on=TODAY + timedelta(days=91),
        )
        result = run(bills=[ForecastBill(b, 10_000)], transactions=[recorded])

        self.assertEqual(
            [(event.date, event.kind) for event in result.events],
            [(TODAY + timedelta(days=90), "bill")],
        )


class TestOrderingAndSummary(unittest.TestCase):
    def test_inflows_sort_before_outflows_within_a_day(self):
        # The bill name sorts before the income name, so description order alone would put the
        # outflow first. The assertion fails unless inflow kinds are prioritised.
        b = bill(name="AAA Rent", amount_cents=50_000, next_due=TODAY + timedelta(days=1))
        s = schedule(
            name="Zzz Pay",
            frequency=IncomeFrequency.WEEKLY,
            next_date=TODAY + timedelta(days=1),
        )
        result = run(bills=[ForecastBill(b, 50_000)], incomes=[s])

        self.assertEqual([event.kind for event in result.events[:2]], ["income", "bill"])

    def test_lowest_point_is_negative_when_outflows_exceed_the_balance(self):
        b = bill(
            amount_cents=10_000,
            frequency=BillFrequency.ONCE,
            next_due=TODAY + timedelta(days=1),
        )
        result = run(balances={CHECKING.id: 5_000}, bills=[ForecastBill(b, 10_000)])

        self.assertEqual(result.lowest_cents, -5_000)
        self.assertEqual(result.lowest_date, TODAY + timedelta(days=1))

    def test_checkpoints_and_endings_come_from_the_full_horizon(self):
        b = bill(
            amount_cents=10_000,
            frequency=BillFrequency.ONCE,
            next_due=TODAY + timedelta(days=40),
        )
        result = run(
            balances={CHECKING.id: 100_000, SAVINGS.id: 20_000},
            bills=[ForecastBill(b, 10_000)],
        )

        self.assertEqual((result.at_30, result.at_60, result.at_90), (120_000, 110_000, 110_000))
        self.assertEqual(
            result.endings_by_account,
            {
                CHECKING.id: (100_000, 90_000, 90_000),
                SAVINGS.id: (20_000, 20_000, 20_000),
                CASH.id: (0, 0, 0),
            },
        )
        self.assertEqual(result.lowest_cents, 110_000)
        self.assertEqual(result.lowest_date, TODAY + timedelta(days=40))

    def test_checkpoints_beyond_the_requested_horizon_are_still_genuine(self):
        b = bill(
            name="Day 40",
            amount_cents=10_000,
            frequency=BillFrequency.ONCE,
            next_due=TODAY + timedelta(days=40),
        )
        result = run(bills=[ForecastBill(b, 10_000)], horizon_days=30)

        self.assertEqual(len(result.points), 31)
        self.assertEqual(result.points[-1].date, TODAY + timedelta(days=30))
        self.assertEqual((result.at_30, result.at_60, result.at_90), (100_000, 90_000, 90_000))
        self.assertEqual(result.endings_by_account[CHECKING.id], (100_000, 90_000, 90_000))
        # The day-40 event is outside the requested horizon but still informs the checkpoints.
        self.assertEqual(result.events, [])


if __name__ == "__main__":
    unittest.main()
