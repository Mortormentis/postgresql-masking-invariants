"""Атомарная запись кандидатов S1–S3 с действующими ограничениями PostgreSQL."""

from datetime import UTC, date, datetime
from decimal import Decimal

from experiment_db import in_schema, shift_group_bounds
from masking_policy import MONEY_MAX, MONEY_MILLS, REQUIRED_CHANGES, SHIFT_ARMS, TARGETS, CandidateExhausted, completed_years


WRITE_ORDER = ("customers", "payments", "transactions", "orders", "accounts")
SOURCE_COLUMNS = {
    "customers": REQUIRED_CHANGES["customers"], "payments": (), "transactions": ("account_id", "occurred_at"),
    "orders": ("opened_at", "closed_at", "status"), "accounts": ("opened_at",),
}
STRING_LENGTHS = {"customers.full_name": 200, "customers.email": 255, "customers.phone": 30}
NONNEGATIVE = {"customers.age_years", "accounts.initial_balance", "orders.total", "payments.amount"}


def validate_candidate(field, value):
    """Проверяет тип, обязательность и локальный домен подбираемого значения."""
    if field in STRING_LENGTHS:
        valid = isinstance(value, str) and len(value) <= STRING_LENGTHS[field]
    elif field in MONEY_MILLS:
        valid = (isinstance(value, Decimal) and value.is_finite()
                 and value.as_tuple().exponent == -2 and abs(value) <= MONEY_MAX)
    elif field == "customers.age_years":
        valid = type(value) is int and 0 <= value <= 2**31 - 1
    elif field == "transactions.occurred_at":
        valid = isinstance(value, datetime) and value.utcoffset() is not None
    else:
        valid = type(value) is date or (field == "orders.closed_at" and value is None)
    if not valid or (field in NONNEGATIVE and value < 0):
        raise ValueError(f"Кандидат для {field} не соответствует схемному домену.")


def prepare_shifts(conn, schema, policy, *, independent):
    """Устанавливает диапазоны всех групп до обновления первой строки."""
    bounds = shift_group_bounds(conn, schema)
    if independent:
        return lambda group, group_id, field, row_id: policy.draw_shift(field, row_id, bounds[group][group_id])
    shared = {group: {row_id: policy.draw_shift(group, row_id, allowed) for row_id, allowed in rows.items()}
              for group, rows in bounds.items()}
    return lambda group, group_id, field, row_id: shared[group][group_id]


def business_values(policy, table, row_id, source, shifts):
    """Возвращает значения S3 для полей, к которым применяются связанные правила."""
    if table == "customers":
        birth = policy.candidate("customers.birth_date", row_id)
        return {"birth_date": birth, "age_years": completed_years(birth)}
    if table == "orders":
        closed_at = source["closed_at"]
        values = {"opened_at": source["opened_at"] + shifts("orders", row_id, "orders.opened_at", row_id),
                  "closed_at": None}
        if closed_at is not None:
            values["closed_at"] = closed_at + shifts("orders", row_id, "orders.closed_at", row_id)
        if source["status"] == "paid_closed":
            values["total"] = None  # Агрегат вычисляется по уже записанным платежам.
        return values
    if table == "accounts":
        return {"opened_at": source["opened_at"] + shifts("accounts", row_id, "accounts.opened_at", row_id),
                "balance": None}  # Остаток вычисляется после записи начальной суммы.
    if table == "transactions":
        shift = shifts("accounts", source["account_id"], "transactions.occurred_at", row_id)
        return {"occurred_at": source["occurred_at"].astimezone(UTC) + shift}
    return {}


def candidate_row(policy, strategy, table, source_row, emails, shifts):
    """Подбирает значения для одной строки. Повтор email локален для строки."""
    row_id, *source_values = source_row
    source = dict(zip(SOURCE_COLUMNS[table], source_values))
    dependent = business_values(policy, table, row_id, source, shifts) if strategy in SHIFT_ARMS else {}
    values = []
    retries = 0
    for column in TARGETS[table]:
        field = f"{table}.{column}"
        if column in dependent:
            value = dependent[column]
        elif column == "email":
            value, retries = policy.select_email(row_id, emails, source=source[column])
        elif column == "closed_at" and source[column] is None:
            value = None
        else:
            value = policy.candidate(field, row_id, source=source.get(column))
        deferred_money = column in dependent and column in ("total", "balance")
        if strategy != "S1" and not deferred_money:
            validate_candidate(field, value)
        values.append(value)
    return (row_id, *values), retries


def update_from_stage(conn, schema, strategy, table, expected):
    commands = []
    assignments = {column: f"s.{column}" for column in TARGETS[table]}
    from_clause = f"pg_temp.mask_{table} s"
    if strategy in SHIFT_ARMS and table == "orders":
        from_clause += """
            LEFT JOIN (
                SELECT order_id, SUM(amount) AS amount FROM public.payments
                WHERE status = 'posted' GROUP BY order_id
            ) p ON p.order_id = s.id
        """
        assignments["total"] = "COALESCE(s.total, p.amount, 0::numeric)"
    if strategy in SHIFT_ARMS and table == "accounts":
        del assignments["balance"]
        commands.append("""
            UPDATE public.accounts a
            SET balance = a.initial_balance + COALESCE(p.amount, 0::numeric)
            FROM pg_temp.mask_accounts s
            LEFT JOIN (
                SELECT account_id, SUM(amount) AS amount FROM public.transactions
                WHERE status = 'posted' GROUP BY account_id
            ) p ON p.account_id = s.id
            WHERE a.id = s.id
        """)
    set_clause = ", ".join(f"{column} = {expression}" for column, expression in assignments.items())
    commands.insert(0, f"UPDATE public.{table} m SET {set_clause} FROM {from_clause} WHERE m.id = s.id")
    for statement in commands:
        if conn.execute(in_schema(statement, schema)).rowcount != expected:
            raise ValueError(f"В таблице {table} обновлено неожиданное число строк.")


def mask(conn, schema, strategy, policy, run):
    """В открытой транзакции копирует кандидатов и обновляет целевые таблицы."""
    run["email_retries"] = 0
    shifts = prepare_shifts(conn, schema, policy, independent=strategy == "S3-independent") if strategy in SHIFT_ARMS else None
    for table in WRITE_ORDER:
        source_fields = ", ".join(("id", *SOURCE_COLUMNS[table]))
        source_rows = conn.execute(in_schema(f"SELECT {source_fields} FROM public.{table} ORDER BY id", schema))
        source_rows = source_rows.fetchall()
        emails = None
        if table == "customers" and strategy != "S1":
            email_position = 1 + SOURCE_COLUMNS[table].index("email")
            emails = {row[email_position] for row in source_rows}
        columns = ", ".join(("id", *TARGETS[table]))
        conn.execute(in_schema(f"CREATE TEMP TABLE mask_{table} ON COMMIT DROP AS "
                               f"SELECT {columns} FROM public.{table} WITH NO DATA", schema))
        with conn.cursor() as cur, cur.copy(f"COPY pg_temp.mask_{table} ({columns}) FROM STDIN") as copy:
            for source_row in source_rows:
                try:
                    row, retries = candidate_row(policy, strategy, table, source_row, emails, shifts)
                except CandidateExhausted as error:
                    run["email_retries"] += error.retries
                    raise
                run["email_retries"] += retries
                copy.write_row(row)
        update_from_stage(conn, schema, strategy, table, len(source_rows))
