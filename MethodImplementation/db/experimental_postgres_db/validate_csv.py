#!/usr/bin/env python3
"""Validate the generated CSV dataset before it is loaded into PostgreSQL.

This is an additional pre-load check. PostgreSQL SQL validators must still be
run after importing the files because CSV validation does not replace DB tests.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
from collections import Counter, defaultdict
from datetime import date, datetime, time, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

AGE_AS_OF_DATE = date(2026, 1, 1)
UTC = timezone.utc
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
PHONE_RE = re.compile(r"^[+0-9 ().-]+$")

EXPECTED_HEADERS = {
    "customers": ["id", "full_name", "email", "phone", "birth_date", "age_years"],
    "accounts": ["id", "customer_id", "opened_at", "initial_balance", "balance"],
    "orders": ["id", "customer_id", "opened_at", "closed_at", "status", "total"],
    "payments": ["id", "order_id", "amount", "status"],
    "transactions": ["id", "account_id", "occurred_at", "amount", "status"],
}


def read_csv(path: Path, expected_header: list[str]) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8", newline="") as file:
        reader = csv.DictReader(file)
        if reader.fieldnames != expected_header:
            raise AssertionError(f"{path.name}: expected header {expected_header}, got {reader.fieldnames}")
        return list(reader)


def age_on(birth_date: date) -> int:
    return AGE_AS_OF_DATE.year - birth_date.year - (
        (birth_date.month, birth_date.day) > (AGE_AS_OF_DATE.month, AGE_AS_OF_DATE.day)
    )


def require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def validate(data_dir: Path) -> dict[str, Any]:
    tables = {name: read_csv(data_dir / f"{name}.csv", header) for name, header in EXPECTED_HEADERS.items()}
    with (data_dir / "manifest.json").open("r", encoding="utf-8") as file:
        manifest = json.load(file)

    for name, rows in tables.items():
        require(len(rows) == manifest["row_counts"][name], f"{name}: CSV row count differs from manifest")

    snapshot_date = date.fromisoformat(manifest["data_snapshot_date"])
    customers = tables["customers"]
    accounts = tables["accounts"]
    orders = tables["orders"]
    payments = tables["payments"]
    transactions = tables["transactions"]

    mandatory_columns = {
        "customers": EXPECTED_HEADERS["customers"],
        "accounts": EXPECTED_HEADERS["accounts"],
        "orders": ["id", "customer_id", "opened_at", "status", "total"],
        "payments": EXPECTED_HEADERS["payments"],
        "transactions": EXPECTED_HEADERS["transactions"],
    }
    for table_name, required_fields in mandatory_columns.items():
        for row_number, row in enumerate(tables[table_name], start=2):
            for field in required_fields:
                require(row[field] != "", f"{table_name} CSV row {row_number}: {field} is empty")

    customer_ids = {int(r["id"]) for r in customers}
    account_ids = {int(r["id"]) for r in accounts}
    order_ids = {int(r["id"]) for r in orders}
    require(len(customer_ids) == len(customers), "customers: duplicate primary key")
    require(len(account_ids) == len(accounts), "accounts: duplicate primary key")
    require(len(order_ids) == len(orders), "orders: duplicate primary key")
    require(len({int(r["id"]) for r in payments}) == len(payments), "payments: duplicate primary key")
    require(len({int(r["id"]) for r in transactions}) == len(transactions), "transactions: duplicate primary key")

    require(all(int(r["customer_id"]) in customer_ids for r in accounts), "accounts: orphan customer_id")
    require(all(int(r["customer_id"]) in customer_ids for r in orders), "orders: orphan customer_id")
    require(all(int(r["order_id"]) in order_ids for r in payments), "payments: orphan order_id")
    require(all(int(r["account_id"]) in account_ids for r in transactions), "transactions: orphan account_id")

    emails = [r["email"] for r in customers]
    require(len(emails) == len(set(emails)), "customers: duplicate email")
    require(all(EMAIL_RE.fullmatch(email) and len(email) <= 255 for email in emails), "customers: invalid email shape/length")
    require(all(len(r["full_name"]) <= 200 for r in customers), "customers: full_name exceeds VARCHAR(200)")
    require(all(len(r["phone"]) <= 30 and len(phone_digits(r["phone"])) in range(7, 16) and PHONE_RE.fullmatch(r["phone"]) for r in customers),
            "customers: invalid phone display value")
    accounts_by_id = {int(r["id"]): r for r in accounts}
    payment_totals: dict[int, Decimal] = defaultdict(Decimal)
    payment_counts: Counter[int] = Counter()
    for p in payments:
        order_id = int(p["order_id"])
        payment_counts[order_id] += 1
        amount = Decimal(p["amount"])
        require(amount >= 0, "payments: negative amount")
        require(p["status"] in {"posted", "pending", "cancelled"}, "payments: unknown status")
        if p["status"] == "posted":
            payment_totals[order_id] += amount

    order_statuses = {"open", "closed", "paid_closed", "cancelled"}
    i1_applicable = i1_violations = 0
    i2_applicable = i2_violations = 0
    i3_applicable = i3_violations = 0
    for o in orders:
        status = o["status"]
        require(status in order_statuses, "orders: unknown status")
        opened = date.fromisoformat(o["opened_at"])
        closed = date.fromisoformat(o["closed_at"]) if o["closed_at"] else None
        require(opened <= snapshot_date, "orders: opening date after dataset snapshot")
        require(closed is None or closed <= snapshot_date, "orders: closing date after dataset snapshot")
        total = Decimal(o["total"])
        require(total >= 0, "orders: negative total")
        completed = status in {"closed", "paid_closed"}
        if completed:
            i3_applicable += 1
            if closed is None:
                i3_violations += 1
            if closed is not None:
                i1_applicable += 1
                if closed < opened:
                    i1_violations += 1
        if status == "paid_closed":
            i2_applicable += 1
            if total != payment_totals[int(o["id"])]:
                i2_violations += 1

    transaction_totals: dict[int, Decimal] = defaultdict(Decimal)
    i4_applicable = i4_violations = 0
    transaction_statuses = {"posted", "pending", "cancelled"}
    for t in transactions:
        require(t["status"] in transaction_statuses, "transactions: unknown status")
        occurred = datetime.fromisoformat(t["occurred_at"])
        require(occurred.tzinfo is not None, "transactions: occurred_at must include a timezone")
        amount = Decimal(t["amount"])
        account = accounts_by_id[int(t["account_id"])]
        opening_date = date.fromisoformat(account["opened_at"])
        require(occurred.date() <= snapshot_date, "transactions: operation after dataset snapshot")
        opening = datetime.combine(opening_date, time(0, 0), tzinfo=UTC)
        if t["status"] == "posted":
            i4_applicable += 1
            if occurred.astimezone(UTC) < opening:
                i4_violations += 1
            transaction_totals[int(t["account_id"])] += amount

    i5_applicable = len(customers)
    i5_violations = 0
    for c in customers:
        birth = date.fromisoformat(c["birth_date"])
        if int(c["age_years"]) != age_on(birth):
            i5_violations += 1

    i6_applicable = len(accounts)
    i6_violations = 0
    account_balance_changes: list[Decimal] = []
    for a in accounts:
        initial = Decimal(a["initial_balance"])
        balance = Decimal(a["balance"])
        require(initial >= 0, "accounts: negative initial_balance")
        account_balance_changes.append(balance - initial)
        if balance != initial + transaction_totals[int(a["id"])]:
            i6_violations += 1
    require(any(change > 0 for change in account_balance_changes),
            "DATA-05: no account with a positive balance change")
    require(any(change < 0 for change in account_balance_changes),
            "DATA-05: no account with a negative balance change")
    require(any(change == 0 for change in account_balance_changes),
            "DATA-05: no account with an unchanged balance")

    metrics = {
        "I1": (i1_applicable, i1_violations), "I2": (i2_applicable, i2_violations),
        "I3": (i3_applicable, i3_violations), "I4": (i4_applicable, i4_violations),
        "I5": (i5_applicable, i5_violations), "I6": (i6_applicable, i6_violations),
    }
    for invariant_id, (applicable, violations) in metrics.items():
        require(applicable > 0, f"{invariant_id}: no applicable records")
        require(violations == 0, f"{invariant_id}: found {violations} violations")

    require(any(Decimal(o["total"]) == 0 for o in orders), "DATA-04: no zero total")
    require(Decimal("0.01") in {Decimal(o["total"]) for o in orders}, "DATA-04: no 0.01 total")
    require(any(date.fromisoformat(c["birth_date"]).month == 2 and date.fromisoformat(c["birth_date"]).day == 29 for c in customers),
            "DATA-09: no February 29 birthday")
    require(any(n == 1 for n in payment_counts.values()), "DATA-01: no single-payment order")
    require(any(n > 1 for n in payment_counts.values()), "DATA-02: no multiple-payment order")
    require({"open", "closed", "paid_closed", "cancelled"}.issubset({o["status"] for o in orders}),
            "DATA-03: one or more order statuses are missing")
    require({"posted", "pending", "cancelled"}.issubset({p["status"] for p in payments}),
            "Payment status variety is incomplete")
    require({"posted", "pending", "cancelled"}.issubset({t["status"] for t in transactions}),
            "Transaction status variety is incomplete")
    posted_tx_amounts = [Decimal(t["amount"]) for t in transactions if t["status"] == "posted"]
    require(any(x > 0 for x in posted_tx_amounts), "DATA-05: no positive posted transaction")
    require(any(x < 0 for x in posted_tx_amounts), "DATA-05: no negative posted transaction")
    require(any(x == 0 for x in posted_tx_amounts), "DATA-05: no zero posted transaction")
    transaction_account_ids = {int(t["account_id"]) for t in transactions}
    posted_transaction_account_ids = {
        int(t["account_id"]) for t in transactions if t["status"] == "posted"
    }
    require(any(aid not in transaction_account_ids for aid in account_ids),
            "DATA-06: no account without transaction rows")
    require(any(aid not in posted_transaction_account_ids for aid in account_ids),
            "DATA-06: no account without posted transactions")
    account_open_dates = {int(a["id"]): date.fromisoformat(a["opened_at"]) for a in accounts}
    require(any(datetime.fromisoformat(t["occurred_at"]).date() == account_open_dates[int(t["account_id"])] for t in transactions),
            "DATA-07: no transaction on the account opening date")
    boundary_dates = {
        date(2022, 1, 1), date(2022, 2, 28), date(2022, 12, 31),
        date(2023, 1, 1), date(2023, 3, 31), date(2023, 12, 31),
        date(2024, 1, 1), date(2024, 2, 29), date(2024, 6, 30),
        date(2024, 12, 31), date(2025, 1, 1), date(2025, 5, 31),
        date(2025, 12, 31), date(2026, 1, 1), date(2026, 1, 31),
        date(2026, 3, 31), date(2026, 6, 30), date(2026, 9, 30),
    }
    used_dates = [date.fromisoformat(o["opened_at"]) for o in orders] + list(account_open_dates.values())
    require(any(d in boundary_dates for d in used_dates), "DATA-08: no month/year boundary date")
    account_owner_counts = Counter(int(a["customer_id"]) for a in accounts)
    require(any(n > 1 for n in account_owner_counts.values()) and len(account_owner_counts) < len(customers),
            "Expected one-to-many and zero-account customer cases")
    diversity = manifest["data_diversity"]
    require(diversity["unique_full_names"] == len({r["full_name"] for r in customers}),
            "manifest: unique_full_names does not match CSV")
    require(diversity["unique_emails"] == len(set(emails)),
            "manifest: unique_emails does not match CSV")
    require(diversity["unique_phones"] == len({r["phone"] for r in customers}),
            "manifest: unique_phones does not match CSV")
    require(diversity["accounts_without_posted_transactions"] == len(account_ids - posted_transaction_account_ids),
            "manifest: accounts_without_posted_transactions does not match CSV")
    require(len(diversity["email_templates"]) >= 8, "Not enough email template variety in manifest")
    require(len(diversity["email_domains"]) >= 5, "Not enough email domain variety in manifest")
    require(len(diversity["phone_formats"]) >= 5, "Not enough phone format variety in manifest")

    return {
        "data_dir": str(data_dir),
        "row_counts": {name: len(rows) for name, rows in tables.items()},
        "email_unique": len(emails),
        "phone_unique": len({r["phone"] for r in customers}),
        "accounts_without_posted_transactions": len(account_ids - posted_transaction_account_ids),
        "invariants": {key: {"applicable": v[0], "violations": v[1]} for key, v in metrics.items()},
    }


def phone_digits(value: str) -> str:
    return re.sub(r"\D", "", value)


def main() -> None:
    parser = argparse.ArgumentParser(description="Check generated CSVs before PostgreSQL import.")
    parser.add_argument("--data-dir", default="data/1000", help="Dataset folder, for example data/10000")
    args = parser.parse_args()
    result = validate(Path(args.data_dir))
    print("CSV validation PASSED")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
