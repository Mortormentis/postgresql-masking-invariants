"""T4 и сохранение знаковых интервалов по объектам независимого валидатора."""

from collections import Counter
from decimal import Decimal
from itertools import product

from experiment_reports import NA, percent


T4_THRESHOLD_DAYS = 7
T4_CLASSES = ("invalid", "same_day", "within_week", "long_running")
INTERVALS = {
    "I1": ("days", "actual_value::date - expected_or_reference::date"),
    "I4": ("seconds", "EXTRACT(EPOCH FROM (actual_value::timestamptz - expected_or_reference::timestamptz))"),
}
PAIR_FIELDS = ("reference_eligible_count", "observed_eligible_count", "paired_count",
               "reference_unmatched_count", "observed_unmatched_count")
SCHEMAS = {
    "t4_classes": ("class", "reference_count", "reference_percent", "observed_count", "observed_percent"),
    "t4_retention": (*PAIR_FIELDS, "same_class_count", "same_class_percent"),
    "t4_transitions": ("reference_class", "observed_class", "transition_count"),
    "interval_preservation": ("rule", "unit", *PAIR_FIELDS, "unchanged_count", "unchanged_percent",
                              "mean_absolute_change"),
}


def classify(value):
    return f"""CASE WHEN {value} IS NULL THEN NULL
                     WHEN {value} < 0 THEN 'invalid' WHEN {value} = 0 THEN 'same_day'
                     WHEN {value} <= {T4_THRESHOLD_DAYS} THEN 'within_week'
                     ELSE 'long_running' END"""


def interval_groups(conn, reference, schema, rule):
    """Сопоставляет применимые объекты по id и агрегирует отклонения до округления."""
    _, interval = INTERVALS[rule]
    labels = [classify(value) if rule == "I1" else f"CASE WHEN {value} IS NOT NULL THEN 'eligible' END"
              for value in ("before_value", "after_value")]
    return conn.execute(f"""
        WITH baseline AS (
            SELECT object_id, {interval} AS before_value
            FROM {reference}.invariant_objects WHERE invariant_id = %(rule)s
        ), observed AS (
            SELECT object_id, {interval} AS after_value
            FROM {schema}.invariant_objects WHERE invariant_id = %(rule)s
        )
        SELECT {labels[0]}, {labels[1]}, COUNT(*),
               COUNT(*) FILTER (WHERE before_value = after_value),
               SUM(ABS(after_value - before_value))
        FROM baseline FULL JOIN observed USING (object_id)
        GROUP BY 1, 2
    """, {"rule": rule}).fetchall()


def interval_summary(groups):
    reference_only = sum(count for before, after, count, _, _ in groups if after is None)
    observed_only = sum(count for before, after, count, _, _ in groups if before is None)
    pairs = sum(count for before, after, count, _, _ in groups if before is not None and after is not None)
    unchanged = sum(count for _, _, _, count, _ in groups)
    total = sum((Decimal(delta) for _, _, _, _, delta in groups if delta is not None), Decimal(0))
    mean = (total / pairs).quantize(Decimal("0.000001")) if pairs else NA
    return (pairs + reference_only, pairs + observed_only, pairs, reference_only, observed_only,
            unchanged, percent(unchanged, pairs), mean)


class TemporalDiagnostics:
    """Записывает все классы и переходы, включая нулевые и недоступные наблюдения."""

    def __init__(self, reports, context_fields):
        self.reports = reports
        for name, fields in SCHEMAS.items():
            reports.create_csv(name, (*context_fields, *fields, "status", "reason"))

    def record(self, run_id, context, conn, schema, reference, reason):
        failures = 0
        for rule, (unit, _) in INTERVALS.items():
            status, detail = "unavailable", reason
            groups = []
            if conn is not None:
                try:
                    groups = interval_groups(conn, reference, schema, rule)
                except Exception as error:
                    failures += 1
                    detail = f"Ошибка измерения интервалов ({type(error).__name__})."
                    print(f"{run_id} — интервалы {rule} недоступны ({type(error).__name__}).", flush=True)
                else:
                    status = "measured"
            measured = status == "measured"
            summary = interval_summary(groups) if measured else (NA,) * 8
            self.reports.details("interval_preservation", [(*context, rule, unit, *summary, status, detail)])
            if rule == "I1":
                self.record_t4(context, groups, summary, status, detail)
        return failures

    def record_t4(self, context, groups, summary, status, detail):
        measured = status == "measured"
        reference_total, observed_total, paired, *_ = summary
        reference, observed = Counter(), Counter()
        transitions = {}
        for before, after, count, _, _ in groups:
            reference[before] += count
            observed[after] += count
            transitions[before, after] = count
        same = sum(transitions.get((label, label), 0) for label in T4_CLASSES)
        self.reports.details("t4_retention", [
            (*context, *summary[:len(PAIR_FIELDS)], same if measured else NA,
             percent(same, paired) if measured else NA, status, detail)
        ])
        classes = [(label, reference[label], percent(reference[label], reference_total),
                    observed[label], percent(observed[label], observed_total)) if measured else (label, NA, NA, NA, NA)
                   for label in T4_CLASSES]
        self.reports.details("t4_classes", [(*context, *entry, status, detail) for entry in classes])
        self.reports.details("t4_transitions", [
            (*context, before, after, transitions.get((before, after), 0) if measured else NA, status, detail)
            for before, after in product(T4_CLASSES, repeat=2)
        ])
