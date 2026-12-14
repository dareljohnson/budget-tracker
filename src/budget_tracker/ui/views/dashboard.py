"""Dashboard: KPIs, spending breakdown, monthly trend, budget alerts and recent activity."""

from __future__ import annotations

from collections.abc import Callable

import flet as ft

from ...formatting import format_money, month_label, short_month_label
from ...models import BudgetProgress, CategoryTotal, DailySpend, MonthTotal
from ...services import DashboardData, OnboardingState
from ..components import (
    MonthSelector,
    account_avatar,
    balance_text,
    card,
    empty_state,
    page_header,
    section_title,
    stat_card,
    transaction_row,
)
from ..context import AppContext
from ..theme import EXPENSE_COLOR, GAP, INCOME_COLOR, WARNING_COLOR, readable, fs
from .bills import bill_avatar, status_chip

TREND_HEIGHT = 170
CHART_CARD_HEIGHT = 300


class DashboardView:
    def __init__(
        self,
        ctx: AppContext,
        on_view_bills: Callable[[], None] | None = None,
        on_view_category: Callable[[int, str], None] | None = None,
        on_onboarding: Callable[[str], None] | None = None,
    ) -> None:
        self.ctx = ctx
        self.on_view_bills = on_view_bills
        # Drill-down: (category id, month) -> that category's transactions.
        self.on_view_category = on_view_category
        # First-run checklist: "accounts", "transaction", "import" or "budgets".
        self.on_onboarding = on_onboarding
        self.month_selector = MonthSelector(ctx.service.current_month(), lambda _: self.refresh())
        self.kpis = ft.ResponsiveRow(spacing=GAP, run_spacing=GAP)
        self.body = ft.Column(spacing=GAP)
        # The header and the four KPI cards stay pinned while the rest scrolls.
        self.control = ft.Column(
            [
                page_header("Dashboard", "Your financial overview at a glance", [self.month_selector.control]),
                self.kpis,
                self.body,
            ],
            spacing=GAP + 8,
            expand=True,
        )
        self.control._pinned_count = 2
        ctx.on_data_changed(self.refresh)
        self.refresh()

    def refresh(self) -> None:
        data = self.ctx.service.dashboard(self.month_selector.month)
        self.kpis.controls = self._kpis(data).controls
        select = (lambda category_id: self.on_view_category(category_id, data.month)) if self.on_view_category else None
        onboarding = self.ctx.service.onboarding() if self.on_onboarding else None
        self.body.controls = [
            *([card(self._welcome(onboarding))] if onboarding is not None else []),
            ft.ResponsiveRow(
                [
                    card(self._breakdown(data.expense_by_category, select), col={"xs": 12, "lg": 6}, height=CHART_CARD_HEIGHT),
                    card(self._trend(data.trend), col={"xs": 12, "lg": 6}, height=CHART_CARD_HEIGHT),
                ],
                spacing=GAP,
                run_spacing=GAP,
            ),
            ft.ResponsiveRow(
                [
                    ft.Column(
                        [card(self._upcoming(data)), card(self._accounts(data)), card(self._budget_alerts(data.budgets, select))],
                        spacing=GAP,
                        col={"xs": 12, "lg": 6},
                    ),
                    ft.Column(
                        [card(self._recent(data)), card(self._top_days(data))],
                        spacing=GAP,
                        col={"xs": 12, "lg": 6},
                    ),
                ],
                spacing=GAP,
                run_spacing=GAP,
                vertical_alignment=ft.CrossAxisAlignment.START,
            ),
        ]

    def _kpis(self, data: DashboardData) -> ft.ResponsiveRow:
        month = data.month_summary
        net = month.net_cents
        return ft.ResponsiveRow(
            [
                stat_card("Net Worth", format_money(data.net_worth_cents), ft.Icons.ACCOUNT_BALANCE_WALLET, "#3949AB", "All accounts, cards included"),
                stat_card("Income", format_money(month.income_cents), ft.Icons.ARROW_DOWNWARD, INCOME_COLOR, month_label(data.month)),
                stat_card("Spending", format_money(month.expense_cents), ft.Icons.ARROW_UPWARD, EXPENSE_COLOR, f"{month_label(data.month)}, net of refunds"),
                stat_card(
                    "Savings Rate",
                    f"{month.savings_rate:.0%}" if month.income_cents else "—",
                    ft.Icons.SAVINGS,
                    INCOME_COLOR if net >= 0 else EXPENSE_COLOR,
                    f"Net {format_money(net, signed=True)}",
                ),
            ],
            spacing=GAP,
            run_spacing=GAP,
        )

    def _welcome(self, state: OnboardingState) -> ft.Column:
        """First-run checklist. It disappears when every step is done or the owner skips it."""

        def dismiss(_: ft.Event) -> None:
            self.ctx.service.dismiss_onboarding()
            self.ctx.data_changed()

        def step(number: int, done: bool, title: str, hint: str, actions: list[tuple[str, str]]) -> ft.Row:
            marker = (
                ft.Icon(ft.Icons.CHECK_CIRCLE, color=INCOME_COLOR, size=fs(28))
                if done
                else ft.Container(
                    ft.Text(str(number), weight=ft.FontWeight.BOLD, color=ft.Colors.ON_PRIMARY_CONTAINER),
                    width=fs(28),
                    height=fs(28),
                    border_radius=fs(14),
                    bgcolor=ft.Colors.PRIMARY_CONTAINER,
                    alignment=ft.Alignment.CENTER,
                )
            )
            trailing: list[ft.Control] = (
                [ft.Text("Done", color=INCOME_COLOR, weight=ft.FontWeight.W_600)]
                if done
                else [
                    ft.FilledTonalButton(content=label, on_click=lambda _, key=key: self.on_onboarding(key))
                    for label, key in actions
                ]
            )
            return ft.Row(
                [
                    marker,
                    ft.Column(
                        [
                            ft.Text(title, size=fs(15), weight=ft.FontWeight.W_600),
                            ft.Text(hint, size=fs(13), color=ft.Colors.ON_SURFACE_VARIANT),
                        ],
                        spacing=0,
                        expand=True,
                    ),
                    *trailing,
                ],
                spacing=14,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            )

        return ft.Column(
            [
                ft.Row(
                    [
                        ft.Column(
                            [
                                ft.Text("Welcome to Budget Tracker", size=fs(20), weight=ft.FontWeight.BOLD),
                                ft.Text(
                                    f"Three steps to a useful dashboard · {state.done_count} of 3 done",
                                    size=fs(13),
                                    color=ft.Colors.ON_SURFACE_VARIANT,
                                ),
                            ],
                            spacing=2,
                            expand=True,
                        ),
                        ft.TextButton(content="Skip for now", on_click=dismiss),
                    ]
                ),
                ft.ProgressBar(
                    value=state.done_count / 3,
                    bar_height=6,
                    border_radius=3,
                    bgcolor=ft.Colors.SURFACE_CONTAINER_HIGHEST,
                ),
                step(
                    1,
                    state.accounts_done,
                    "Set up your accounts",
                    "Rename the starter accounts, add your own, and enter what each one holds today",
                    [("Open Accounts", "accounts")],
                ),
                step(
                    2,
                    state.transactions_done,
                    "Record your first transactions",
                    "Add one by hand, or import a bank statement and review it before it is saved",
                    [("Add transaction", "transaction"), ("Import statement", "import")],
                ),
                step(
                    3,
                    state.budgets_done,
                    "Set monthly budgets",
                    "Give your main spending categories a monthly limit",
                    [("Open Budgets", "budgets")],
                ),
            ],
            spacing=14,
        )

    @staticmethod
    def _drill_row(row: ft.Control, label: str, on_click: Callable[[], None] | None) -> ft.Control:
        """Make a summary row open its transactions; without a handler the row is left as it is."""
        if on_click is None:
            return row
        return ft.Container(
            row,
            border_radius=8,
            ink=True,
            tooltip=f"Show {label} transactions",
            on_click=lambda _: on_click(),
        )

    @staticmethod
    def _breakdown(totals: list[CategoryTotal], on_select: Callable[[int], None] | None = None) -> ft.Column:
        header = section_title("Spending by Category")
        if not totals:
            return ft.Column([header, empty_state(ft.Icons.PIE_CHART_OUTLINE, "No spending yet", "Expenses for this month will appear here.")])

        positive = [t for t in totals if t.total_cents > 0]
        denominator = sum(t.total_cents for t in positive)
        stacked = None
        if denominator:
            stacked = ft.Container(
                content=ft.Row(
                    [
                        ft.Container(
                            bgcolor=readable(t.color),
                            expand=max(1, round(t.total_cents / denominator * 1000)),
                            tooltip=t.name,
                            on_click=(lambda _, cid=t.category_id: on_select(cid)) if on_select else None,
                        )
                        for t in positive
                    ],
                    spacing=2,
                ),
                height=14,
                border_radius=7,
                clip_behavior=ft.ClipBehavior.ANTI_ALIAS,
            )
        legend = [
            DashboardView._drill_row(
                ft.Row(
                    [
                        ft.Container(width=10, height=10, border_radius=5, bgcolor=readable(t.color)),
                        ft.Text(t.name, expand=True, size=fs(13)),
                        ft.Text(
                            f"{t.total_cents / denominator:.0%}" if denominator and t.total_cents > 0 else "—",
                            size=fs(13),
                            color=ft.Colors.ON_SURFACE_VARIANT,
                            width=44,
                            text_align=ft.TextAlign.RIGHT,
                        ),
                        ft.Text(format_money(t.total_cents), size=fs(13), weight=ft.FontWeight.W_600, width=100, text_align=ft.TextAlign.RIGHT),
                    ],
                    spacing=10,
                ),
                t.name,
                (lambda cid=t.category_id: on_select(cid)) if on_select else None,
            )
            for t in totals[:6]
        ]
        controls = [header]
        if stacked is not None:
            controls.append(stacked)
        controls += [ft.Container(height=4), *legend]
        return ft.Column(controls, spacing=10)

    @staticmethod
    def _trend(trend: list[MonthTotal]) -> ft.Column:
        peak = max([max(m.income_cents, m.expense_cents) for m in trend] + [1])

        def bar(value: int, color: str, label: str) -> ft.Container:
            return ft.Container(
                width=16,
                height=max(3, value / peak * TREND_HEIGHT),
                bgcolor=color,
                border_radius=ft.BorderRadius.only(top_left=4, top_right=4),
                tooltip=f"{label}: {format_money(value)}",
            )

        columns = [
            ft.Column(
                [
                    ft.Row(
                        [bar(m.income_cents, INCOME_COLOR, "Income"), bar(m.expense_cents, EXPENSE_COLOR, "Expenses")],
                        spacing=4,
                        vertical_alignment=ft.CrossAxisAlignment.END,
                    ),
                    ft.Text(short_month_label(m.month), size=fs(13), color=ft.Colors.ON_SURFACE_VARIANT),
                ],
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                alignment=ft.MainAxisAlignment.END,
                spacing=6,
            )
            for m in trend
        ]

        def legend(color: str, text: str) -> ft.Row:
            return ft.Row([ft.Container(width=10, height=10, border_radius=2, bgcolor=color), ft.Text(text, size=fs(13))], spacing=6)

        return ft.Column(
            [
                section_title("Income vs Expenses", ft.Row([legend(INCOME_COLOR, "Income"), legend(EXPENSE_COLOR, "Expenses")], spacing=12)),
                ft.Container(
                    content=ft.Row(columns, alignment=ft.MainAxisAlignment.SPACE_AROUND, vertical_alignment=ft.CrossAxisAlignment.END),
                    height=TREND_HEIGHT + 36,
                    alignment=ft.Alignment.BOTTOM_CENTER,
                ),
            ],
            spacing=12,
        )

    def _upcoming(self, data: DashboardData) -> ft.Column:
        view_all = ft.TextButton(content="View bills", on_click=lambda _: self.on_view_bills()) if self.on_view_bills else None
        if not data.upcoming_bills:
            return ft.Column(
                [
                    section_title("Upcoming Payments", view_all),
                    ft.Row(
                        [ft.Icon(ft.Icons.CHECK_CIRCLE_OUTLINE, color=INCOME_COLOR, size=fs(18)), ft.Text("Nothing due soon", size=fs(13))],
                        spacing=8,
                    ),
                ],
                spacing=10,
            )
        rows = [
            ft.Row(
                [
                    bill_avatar(d.bill, 32),
                    ft.Column([ft.Text(d.bill.name, size=fs(13), weight=ft.FontWeight.W_500), status_chip(d)], spacing=4, expand=True),
                    ft.Text(format_money(d.amount_cents), size=fs(14), weight=ft.FontWeight.W_600),
                ],
                spacing=10,
            )
            for d in data.upcoming_bills[:6]
        ]
        return ft.Column([section_title("Upcoming Payments", view_all), *rows], spacing=10)

    @staticmethod
    def _accounts(data: DashboardData) -> ft.Column:
        header = section_title("Accounts", ft.Text(format_money(data.net_worth_cents), weight=ft.FontWeight.BOLD))
        if not data.accounts:
            return ft.Column([header, empty_state(ft.Icons.ACCOUNT_BALANCE, "No accounts", "Add accounts on the Accounts page.")])
        rows = [
            ft.Row(
                [
                    account_avatar(b.account, 32),
                    ft.Column(
                        [
                            ft.Text(b.account.name, size=fs(13), weight=ft.FontWeight.W_500),
                            ft.Text(
                                "Owed" if b.account.kind.is_liability and b.owed_cents else b.account.kind.label,
                                size=fs(12),
                                color=ft.Colors.ON_SURFACE_VARIANT,
                            ),
                        ],
                        spacing=0,
                        expand=True,
                    ),
                    balance_text(b, size=fs(14)),
                ],
                spacing=10,
            )
            for b in data.accounts
        ]
        return ft.Column([header, *rows], spacing=10)

    @staticmethod
    def _budget_alerts(budgets: list[BudgetProgress], on_select: Callable[[int], None] | None = None) -> ft.Column:
        header = section_title("Budget Health")
        if not budgets:
            return ft.Column([header, empty_state(ft.Icons.TRACK_CHANGES, "No budgets set", "Create budgets on the Budgets page to track your limits.")])
        rows: list[ft.Control] = []
        for b in sorted(budgets, key=lambda x: x.ratio, reverse=True)[:6]:
            color = {"over": EXPENSE_COLOR, "warning": WARNING_COLOR}.get(b.status, INCOME_COLOR)
            rows.append(
                DashboardView._drill_row(
                    ft.Column(
                        [
                            ft.Row(
                                [
                                    ft.Text(b.category_name, size=fs(13), weight=ft.FontWeight.W_500, expand=True),
                                    ft.Text(f"{format_money(b.spent_cents)} / {format_money(b.limit_cents)}", size=fs(13), color=ft.Colors.ON_SURFACE_VARIANT),
                                ]
                            ),
                            ft.ProgressBar(value=min(b.ratio, 1.0), color=color, bgcolor=ft.Colors.with_opacity(0.15, color), bar_height=8, border_radius=4),
                        ],
                        spacing=6,
                    ),
                    b.category_name,
                    (lambda cid=b.category_id: on_select(cid)) if on_select else None,
                )
            )
        over = sum(1 for b in budgets if b.status == "over")
        status = (
            ft.Text(f"{over} budget(s) exceeded", color=EXPENSE_COLOR, size=fs(13), weight=ft.FontWeight.W_600)
            if over
            else ft.Text("All budgets on track", color=INCOME_COLOR, size=fs(13), weight=ft.FontWeight.W_600)
        )
        return ft.Column([section_title("Budget Health", status), *rows], spacing=14)

    @staticmethod
    def _recent(data: DashboardData) -> ft.Column:
        header = section_title("Recent Transactions")
        if not data.recent:
            return ft.Column([header, empty_state(ft.Icons.RECEIPT_LONG, "No transactions", "Add your first transaction to get started.")])
        return ft.Column([header, *[transaction_row(t) for t in data.recent]], spacing=2)

    @staticmethod
    def _top_days(data: DashboardData) -> ft.Column:
        """The five days in the selected month with the most net spending."""
        header = section_title(
            "Highest spending days",
            ft.Text(month_label(data.month), size=fs(12), color=ft.Colors.ON_SURFACE_VARIANT),
        )
        if not data.top_days:
            return ft.Column(
                [
                    header,
                    empty_state(
                        ft.Icons.CALENDAR_MONTH_OUTLINED,
                        "No spending yet",
                        "Days with expenses in this month will be ranked here.",
                    ),
                ]
            )
        peak = max(day.total_cents for day in data.top_days)
        rows: list[ft.Control] = []
        for index, day in enumerate(data.top_days):
            rows.append(
                ft.Row(
                    [
                        ft.Column(
                            [
                                ft.Text(
                                    day.day.strftime("%a, %b %d"),
                                    size=fs(13),
                                    weight=ft.FontWeight.W_600,
                                ),
                                ft.Text(
                                    f"{day.transaction_count} entr{'y' if day.transaction_count == 1 else 'ies'}",
                                    size=fs(11),
                                    color=ft.Colors.ON_SURFACE_VARIANT,
                                ),
                            ],
                            spacing=0,
                            width=96,
                        ),
                        ft.ProgressBar(
                            value=day.total_cents / peak if peak else 0,
                            color=EXPENSE_COLOR if index == 0 else ft.Colors.SECONDARY,
                            bgcolor=ft.Colors.SURFACE_CONTAINER_LOW,
                            expand=True,
                        ),
                        ft.Text(
                            format_money(day.total_cents),
                            size=fs(13),
                            weight=ft.FontWeight.W_600,
                            width=88,
                            text_align=ft.TextAlign.RIGHT,
                        ),
                    ],
                    spacing=10,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                )
            )
        return ft.Column([header, *rows], spacing=8)
