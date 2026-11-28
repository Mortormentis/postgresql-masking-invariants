"""Подготовка изолированных схем, исходных данных и независимых SQL-проверок."""

import re
from contextlib import contextmanager
from hashlib import file_digest
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.pq import TransactionStatus

from masking_policy import (
    DATA_SEED, DATE_RANGE, INSTANT_END, INSTANT_START, PRESERVED, REQUIRED_CHANGES, SHIFT_ARMS, SHIFT_DAYS,
    SHIFTED_FIELDS, TARGETS, feasible_shift_bounds,
)


DB_DIR = Path(__file__).resolve().parent / "db" / "experimental_postgres_db"
COPY_LINE = re.compile(r"\\copy (public\.\w+ \([a-z_, ]+\)) FROM '([^']+)' (WITH \(.+\))")


class BaselineError(ValueError):
    """Исходная копия не прошла условия допуска к измерениям."""


def connect():
    """Читает параметры подключения libpq из окружения."""
    try:
        conn = psycopg.connect(autocommit=True, prepare_threshold=None, connect_timeout=8,
                               application_name="postgresql-masking-experiment")
        try:
            conn.execute("SET TIME ZONE 'UTC'; SET DateStyle TO 'ISO, YMD'; SET client_encoding TO 'UTF8'")
            replication_role = conn.execute("SHOW session_replication_role").fetchone()[0]
        except BaseException:
            conn.close()
            raise
    except Exception:
        raise ConnectionError("Не удалось открыть или настроить подключение к PostgreSQL.") from None
    if replication_role != "origin":
        conn.close()
        raise ValueError("Для эксперимента требуется session_replication_role = origin.")
    return conn


def dataset_dir(size):
    return DB_DIR / "data" / str(size)


def sha256(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def in_schema(statement, schema):
    """Перенаправляет явные ссылки SQL стенда на собственную случайную схему."""
    if not re.fullmatch(r"mask_exp_[0-9a-f]{32}", schema):
        raise ValueError("Недопустимый идентификатор рабочей схемы.")
    return statement.replace("public.", f"{schema}.").replace("'public'", f"'{schema}'")


def db_sql(filename, schema):
    return in_schema((DB_DIR / filename).read_text(encoding="utf-8"), schema)


def loader(size, directory=None):
    """Использует списки столбцов, параметры COPY и сброс последовательностей из загрузчика psql."""
    copies, sequences = [], []
    script = (directory or dataset_dir(size)) / "load_data.sql"
    for line in script.read_text(encoding="utf-8").splitlines():
        if line.startswith("\\copy "):
            match = COPY_LINE.fullmatch(line)
            if not match:
                raise ValueError(f"Не удалось прочитать команду COPY в {script.name}: {line}")
            copies.append(match.groups())
        elif line.startswith("SELECT setval("):
            sequences.append(line)
    table_names = [target.split(".", 1)[1].split(" ", 1)[0] for target, _, _ in copies]
    if table_names != list(TARGETS) or len(sequences) != len(TARGETS):
        raise ValueError(f"Неполный загрузчик для набора {size}.")
    return copies, sequences


def sequence_state(conn, schema):
    """Читает состояние последовательностей без выдачи новых идентификаторов."""
    return {table: conn.execute(sql.SQL("SELECT last_value, is_called FROM {}").format(
        sql.Identifier(schema, f"{table}_id_seq")
    )).fetchone() for table in TARGETS}


def load(conn, schema, size, reference_schema=None, *, copy_sequences=False, directory=None):
    copies, sequences = loader(size, directory)
    with conn.transaction(), conn.cursor() as cur:
        for target, relative_path, options in copies:
            if reference_schema is None:
                statement = in_schema(f"COPY {target} FROM STDIN {options}", schema)
                with ((directory or DB_DIR) / relative_path).open("rb") as stream, cur.copy(statement) as copy:
                    for block in iter(lambda: stream.read(1 << 20), b""):
                        copy.write(block)
            else:
                table = target.split(" ", 1)[0]
                destination = in_schema(target, schema)
                source = in_schema(table, reference_schema)
                columns = target.partition(" (")[2].removesuffix(")")
                cur.execute(f"INSERT INTO {destination} SELECT {columns} FROM {source} ORDER BY id")
        if copy_sequences:
            for table, (value, called) in sequence_state(conn, reference_schema).items():
                target = sql.Identifier(schema, f"{table}_id_seq").as_string(conn)
                cur.execute("SELECT setval(%s::regclass, %s, %s)", (target, value, called))
        else:
            for statement in sequences:
                cur.execute(in_schema(statement, schema))
    for table in TARGETS:
        conn.execute(in_schema(f"ANALYZE public.{table}", schema))


def drop_schema(conn, schema):
    """Удаляет созданную схему даже после потери исходного соединения."""
    drop = sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema))
    if conn.closed:
        with connect() as cleanup:
            cleanup.execute(drop)
    else:
        if conn.info.transaction_status in (TransactionStatus.INTRANS, TransactionStatus.INERROR):
            conn.execute("ROLLBACK")
        conn.execute(drop)


@contextmanager
def isolated_copy(size, reference_schema=None, *, copy_sequences=False, on_cleanup_error=None, directory=None):
    """Открывает отдельную сессию и удаляет только созданную ею схему."""
    schema = f"mask_exp_{uuid4().hex}"
    with connect() as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            conn.execute(db_sql("schema.sql", schema))
            load(conn, schema, size, reference_schema, copy_sequences=copy_sequences, directory=directory)
            conn.execute(db_sql("invariant_objects.sql", schema))
            conn.execute(db_sql("scenario_queries.sql", schema))
            yield conn, schema
        finally:
            try:
                drop_schema(conn, schema)
            except Exception as error:
                if on_cleanup_error is None:
                    raise
                on_cleanup_error(error)


def check_difference(conn, schema, reference, compare_all=False, *, allow_closed_date_fill=False):
    """Сверяет состав ключей и защищённые атрибуты или все ячейки после отката."""
    rows = []
    for table, preserved in PRESERVED.items():
        columns = (*preserved, *TARGETS[table]) if compare_all else preserved
        conditions = ["r.id IS NULL", "m.id IS NULL",
                      *(f"r.{column} IS DISTINCT FROM m.{column}" for column in columns)]
        if table == "orders" and not compare_all:
            null_pattern = "(r.closed_at IS NULL) <> (m.closed_at IS NULL)"
            if allow_closed_date_fill:
                null_pattern += (" AND NOT (r.closed_at IS NULL AND m.closed_at IS NOT NULL "
                                 "AND r.status IN ('closed', 'paid_closed'))")
            conditions.append(f"({null_pattern})")
        count = conn.execute(
            f"SELECT COUNT(*) FROM {reference}.{table} r FULL JOIN {schema}.{table} m USING (id) "
            f"WHERE {' OR '.join(conditions)}"
        ).fetchone()[0]
        if count:
            rows.append((table, count))
    return rows


def check_structure(conn, schema, reference=None, *, allow_closed_date_fill=False):
    errors = [(kind, obj, explanation) for kind, obj, status, explanation in
              conn.execute(db_sql("validate_schema.sql", schema)) if status != "PASS"]
    errors += [(check_id, "N/A", f"{description} ({count})") for check_id, description, count, status in
               conn.execute(db_sql("validate_structure.sql", schema)) if status != "PASS"]
    if reference is not None:
        errors.extend(("PRESERVED", table, f"Изменены ключи, статусы или заполненность: {count}")
                      for table, count in check_difference(conn, schema, reference,
                                                           allow_closed_date_fill=allow_closed_date_fill))
    return errors


def invariant_summary(conn, schema):
    return conn.execute(db_sql("validate_summary.sql", schema)).fetchall()


def invariant_details(conn, schema):
    return conn.execute(db_sql("validate_details.sql", schema)).fetchall()


def assert_baseline(summary, failures, manifest, *, data_seed=DATA_SEED):
    if manifest["seed"] != data_seed:
        raise BaselineError(f"Требуется эталон с seed={data_seed}.")
    if failures:
        raise BaselineError("Исходная копия не прошла структурную проверку.")
    actual = {rule: {"applicable": applicable, "violations": violations}
              for rule, _, applicable, violations, _, _ in summary}
    if (actual != manifest["invariants_before_export"]
            or any(applicable <= 0 or violations for _, _, applicable, violations, _, _ in summary)):
        raise BaselineError("Число применимых объектов или нарушений в исходной копии отличается от эталона.")


def coverage(conn, schema, reference):
    """Считает изменения по ключам, исключая исходные NULL в дате закрытия."""
    for table, columns in TARGETS.items():
        counts = []
        for column in columns:
            eligible = f"r.{column} IS NOT NULL" if column == "closed_at" else "TRUE"
            changed = f"{eligible} AND m.id IS NOT NULL AND r.{column} IS DISTINCT FROM m.{column}"
            counts.extend((f"COUNT(*) FILTER (WHERE {changed})", f"COUNT(*) FILTER (WHERE {eligible})"))
        row = conn.execute(f"SELECT {', '.join(counts)} FROM {reference}.{table} r "
                           f"LEFT JOIN {schema}.{table} m USING (id)").fetchone()
        for column, changed, eligible in zip(columns, row[::2], row[1::2]):
            yield table, column, changed, eligible


def policy_violations(conn, schema, reference, strategy):
    """Проверяет обязательные замены по исходному id и общие границы в итоговой копии."""
    required = REQUIRED_CHANGES | SHIFTED_FIELDS if strategy in SHIFT_ARMS else REQUIRED_CHANGES
    for table, columns in required.items():
        for column in columns:
            for (row_id,) in conn.execute(f"""
                SELECT r.id FROM {reference}.{table} r LEFT JOIN {schema}.{table} m USING (id)
                WHERE r.{column} IS NOT NULL AND (m.{column} IS NULL OR m.{column} = r.{column})
                ORDER BY r.id
            """):
                yield table, column, row_id, "mandatory_change"
    yield from bound_violations(conn, schema)
    if strategy == "S3":
        yield from shift_violations(conn, schema, reference)
    elif strategy == "S3-independent":
        yield from independent_shift_violations(conn, schema, reference)


def shift_group_bounds(conn, schema):
    """Собирает допустимые дни по исходным заказам и счетам."""
    orders = conn.execute(in_schema("SELECT id, opened_at, closed_at FROM public.orders ORDER BY id", schema))
    order_bounds = {row_id: feasible_shift_bounds("orders", row_id, (opened, closed))
                    for row_id, opened, closed in orders}
    # Минимум и максимум дают те же границы пересечения, что и все операции счёта.
    accounts = conn.execute(in_schema("""
        SELECT a.id, a.opened_at, MIN(t.occurred_at), MAX(t.occurred_at)
        FROM public.accounts a LEFT JOIN public.transactions t ON t.account_id = a.id
        GROUP BY a.id, a.opened_at ORDER BY a.id
    """, schema))
    account_bounds = {row_id: feasible_shift_bounds("accounts", row_id, (opened,),
                                                   () if first is None else (first, last))
                      for row_id, opened, first, last in accounts}
    return {"orders": order_bounds, "accounts": account_bounds}


def independent_shift_violations(conn, schema, reference):
    """Сверяет фактические сдвиги полей с диапазонами исходных групп."""
    bounds = shift_group_bounds(conn, reference)
    for table, columns in SHIFTED_FIELDS.items():
        group = "accounts" if table == "transactions" else table
        group_key = "r.account_id" if table == "transactions" else "r.id"
        for column in columns:
            shifts = conn.execute(f"""
                SELECT r.id, {group_key}, m.{column} - r.{column}
                FROM {reference}.{table} r JOIN {schema}.{table} m USING (id)
                WHERE r.{column} IS NOT NULL AND m.{column} IS NOT NULL ORDER BY r.id
            """)
            for row_id, group_id, value in shifts:
                low, high = bounds[group][group_id]
                if table == "transactions":
                    if value.seconds or value.microseconds:
                        yield table, column, row_id, "shift_mismatch"
                        continue
                    value = value.days
                if value == 0 or not low <= value <= high:
                    yield table, column, row_id, "shift_mismatch"


def bound_violations(conn, schema):
    """Сверяет общие включительные границы дат и времени в копии."""
    for table, columns in SHIFTED_FIELDS.items():
        bounds = (INSTANT_START, INSTANT_END) if table == "transactions" else DATE_RANGE
        for column in columns:
            for (row_id,) in conn.execute(f"""
                SELECT id FROM {schema}.{table} WHERE {column} NOT BETWEEN %s AND %s ORDER BY id
            """, bounds):
                yield table, column, row_id, "out_of_bounds"


def shift_violations(conn, schema, reference):
    """Сверяет фактические сдвиги участников с изменением даты открытия группы."""
    mismatches = conn.execute(f"""
        WITH account_shifts AS (
            SELECT r.id, m.opened_at - r.opened_at AS days
            FROM {reference}.accounts r JOIN {schema}.accounts m USING (id)
        ), order_shifts AS (
            SELECT r.id, m.opened_at - r.opened_at AS days, m.closed_at - r.closed_at AS closing_days
            FROM {reference}.orders r JOIN {schema}.orders m USING (id)
        )
        SELECT 'accounts', 'opened_at', id FROM account_shifts WHERE ABS(days) > %s
        UNION ALL
        SELECT 'orders', 'opened_at', id FROM order_shifts WHERE ABS(days) > %s
        UNION ALL
        SELECT 'orders', 'closed_at', id FROM order_shifts WHERE closing_days <> days
        UNION ALL
        SELECT 'transactions', 'occurred_at', r.id
        FROM {reference}.transactions r JOIN {schema}.transactions m USING (id)
        JOIN account_shifts a ON a.id = r.account_id
        WHERE m.occurred_at - r.occurred_at <> a.days * INTERVAL '1 day'
        ORDER BY 1, 2, 3
    """, (SHIFT_DAYS, SHIFT_DAYS))
    for table, column, row_id in mismatches:
        yield table, column, row_id, "shift_mismatch"
