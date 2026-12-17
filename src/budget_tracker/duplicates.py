"""Find transactions that were probably recorded twice.

A duplicate usually arrives by two routes: typed in by hand and then imported from a statement,
or entered once as a transfer and once as a card purchase. The two copies rarely share a date,
a description or even a type, but they always move the same amount in or out of the same
account within a few days. That is the test used here.

This module only proposes groups; it never deletes anything.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date

from .matching import description_similarity
from .models import Transaction, TransactionType

WINDOW_DAYS = 5
SIMILAR_DESCRIPTION = 0.6
_REFERENCE = re.compile(r"\d{8,}")


@dataclass(frozen=True, slots=True)
class DuplicateEntry:
    """One recorded purchase: a single row, or every part of a split."""

    transactions: tuple[Transaction, ...]

    @property
    def first(self) -> Transaction:
        return self.transactions[0]

    @property
    def ids(self) -> tuple[int, ...]:
        return tuple(tx.id for tx in self.transactions)

    @property
    def key(self) -> int:
        return min(self.ids)

    @property
    def occurred_on(self) -> date:
        return self.first.occurred_on

    @property
    def description(self) -> str:
        return self.first.description

    @property
    def amount_cents(self) -> int:
        return sum(tx.amount_cents for tx in self.transactions)

    @property
    def is_split(self) -> bool:
        return len(self.transactions) > 1


@dataclass(frozen=True, slots=True)
class DuplicateGroup:
    """Entries that moved the same amount on the same account within a few days."""

    account_id: int
    account_name: str
    signed_cents: int  # the effect on the account: negative is money out
    entries: tuple[DuplicateEntry, ...]
    likely: bool

    @property
    def signature(self) -> str:
        """Identifies this exact set of entries, for remembering "these are not duplicates"."""
        return "-".join(str(key) for key in sorted(entry.key for entry in self.entries))


def _entries(transactions: Iterable[Transaction]) -> list[DuplicateEntry]:
    singles: list[DuplicateEntry] = []
    splits: dict[int, list[Transaction]] = {}
    for tx in transactions:
        if tx.type == TransactionType.ADJUSTMENT or tx.id is None:
            continue  # a balance correction is never a duplicate purchase
        if tx.split_group is None:
            singles.append(DuplicateEntry((tx,)))
        else:
            splits.setdefault(tx.split_group, []).append(tx)
    return singles + [
        DuplicateEntry(tuple(sorted(parts, key=lambda part: part.id))) for parts in splits.values()
    ]


def _sides(entry: DuplicateEntry) -> list[tuple[int, str, int]]:
    """(account id, account name, signed effect) for each account the entry touches."""
    tx = entry.first
    amount = entry.amount_cents
    if tx.type == TransactionType.TRANSFER:
        return [
            (tx.account_id, tx.account_name or "", -amount),
            (tx.transfer_account_id, tx.transfer_account_name or "", amount),
        ]
    return [(tx.account_id, tx.account_name or "", amount * tx.flow_sign)]


def _references(text: str) -> set[str]:
    """Long digit runs, such as the purchase timestamp a bank prints after a merchant name."""
    return set(_REFERENCE.findall(text or ""))


def _likely(entries: list[DuplicateEntry]) -> bool:
    """Strong signs that two of the entries are one event rather than a repeat purchase.

    A shared merchant name alone is not one: the same snack bought twice in a week looks
    exactly like that, so it stays a "possible" duplicate.
    """
    for index, left in enumerate(entries):
        for right in entries[index + 1:]:
            if left.first.type != right.first.type:
                return True  # e.g. a transfer and a card purchase of the same amount
            if (left.first.source == "import") != (right.first.source == "import"):
                return True  # typed in, then imported
            if _references(left.description) & _references(right.description):
                return True  # the bank's own reference appears on both
            if (
                left.occurred_on == right.occurred_on
                and left.description.strip()
                and right.description.strip()
                and description_similarity(left.description, right.description) >= SIMILAR_DESCRIPTION
            ):
                return True
    return False


def find_duplicates(
    transactions: Iterable[Transaction],
    *,
    window_days: int = WINDOW_DAYS,
    ignored: frozenset[str] = frozenset(),
    account_id: int | None = None,
) -> list[DuplicateGroup]:
    """Group entries with the same effect on an account that fall within ``window_days`` of each other.

    Entries are chained: three payments two days apart form one group. Groups whose signature is
    in ``ignored`` were dismissed by the owner and are left out. Likely duplicates come first,
    then larger amounts.
    """
    buckets: dict[tuple[int, int], list[tuple[DuplicateEntry, str]]] = {}
    for entry in _entries(transactions):
        for side_account, name, signed in _sides(entry):
            if side_account is None or (account_id is not None and side_account != account_id):
                continue
            buckets.setdefault((side_account, signed), []).append((entry, name))

    groups: list[DuplicateGroup] = []
    seen: set[str] = set()
    for (side_account, signed), members in buckets.items():
        members.sort(key=lambda member: (member[0].occurred_on, member[0].key))
        cluster: list[tuple[DuplicateEntry, str]] = []
        for member in [*members, None]:
            if member is not None and (
                not cluster or (member[0].occurred_on - cluster[-1][0].occurred_on).days <= window_days
            ):
                cluster.append(member)
                continue
            if len(cluster) > 1:
                entries = [entry for entry, _ in cluster]
                group = DuplicateGroup(side_account, cluster[0][1], signed, tuple(entries), _likely(entries))
                # A transfer sits on two accounts; report a pair of transfers once.
                if group.signature not in seen and group.signature not in ignored:
                    seen.add(group.signature)
                    groups.append(group)
            cluster = [member] if member is not None else []
    groups.sort(key=lambda group: (not group.likely, -abs(group.signed_cents), group.entries[0].occurred_on))
    return groups
