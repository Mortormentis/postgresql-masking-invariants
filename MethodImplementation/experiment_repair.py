"""Локальные исправления S2R и измерение их побочных эффектов."""

import experiment_db as db
from masking_policy import AGE_AS_OF, TARGETS


REPAIR_STEPS = (
    ("I3", "orders", "closed_at"),
    ("I1", "orders", "closed_at"),
    ("I4", "transactions", "occurred_at"),
    ("I5", "customers", "age_years"),
    ("I2", "orders", "total"),
    ("I6", "accounts", "balance"),
)
BOUNDARY_RULES = ("I1", "I4")


class RepairRejected(ValueError):
    """Независимая проверка запретила фиксацию восстановления."""

    def __init__(self, structure, violations, bounds):
        self.structure = structure
        self.violations = violations
        self.bounds = bounds
        super().__init__(f"Восстановление отклонено. Ошибки структуры — {len(structure)}, нарушения I1–I6 — "
                         f"{len(violations)}, выходы за границы — {len(bounds)}.")


def apply_repair(conn, schema, parent, changes):
    """Исправляет замаскированные значения и проверяет результат перед COMMIT."""
    statements = db.db_sql("repair_s2r.sql", schema).strip().removesuffix(";").split(";")
    for (rule, table, column), statement in zip(REPAIR_STEPS, statements, strict=True):
        params = (AGE_AS_OF, AGE_AS_OF) if rule == "I5" else None
        changes.extend((rule, table, row_id, column) for (row_id,) in conn.execute(statement, params))

    structure = db.check_structure(conn, schema, parent, allow_closed_date_fill=True)
    summary = db.invariant_summary(conn, schema)
    bounds = list(db.bound_violations(conn, schema))
    if structure or bounds or any(row[3] for row in summary):
        raise RepairRejected(structure, db.invariant_details(conn, schema), bounds)


def boundary_objects(conn, schema):
    """Возвращает множества идентификаторов с точным равенством на границе."""
    rows = conn.execute(db.in_schema("""
        SELECT invariant_id, object_id FROM public.invariant_objects WHERE at_boundary
    """, schema))
    objects = {rule: set() for rule in BOUNDARY_RULES}
    for rule, row_id in rows:
        objects[rule].add(row_id)
    return objects


def effects(conn, schema, parent, reference):
    """Считает возвраты к исходным значениям и изменения граничных совпадений."""
    restored = eligible_total = 0
    for table, columns in TARGETS.items():
        counts = []
        for column in columns:
            eligible = f"r.{column} IS NOT NULL" if column == "closed_at" else "TRUE"
            matched = (f"{eligible} AND b.id IS NOT NULL AND m.id IS NOT NULL "
                       f"AND b.{column} IS DISTINCT FROM r.{column} AND m.{column} IS NOT DISTINCT FROM r.{column}")
            counts.extend((f"COUNT(*) FILTER (WHERE {matched})", f"COUNT(*) FILTER (WHERE {eligible})"))
        row = conn.execute(f"SELECT {', '.join(counts)} FROM {reference}.{table} r "
                           f"LEFT JOIN {parent}.{table} b USING (id) LEFT JOIN {schema}.{table} m USING (id)").fetchone()
        restored += sum(row[::2])
        eligible_total += sum(row[1::2])

    before = boundary_objects(conn, parent)
    after = boundary_objects(conn, schema)
    boundaries = {rule: (len(before[rule]), len(after[rule]), len(after[rule] - before[rule]))
                  for rule in BOUNDARY_RULES}
    return restored, eligible_total, boundaries
