"""Диагностические наблюдения и попарные разности внутри блоков."""

from decimal import Decimal

from experiment_reports import NA, percent
from experiment_temporal import TemporalDiagnostics
from masking_policy import DATA_SEED, SHIFT_ARMS


BOUNDARY_RULES = ("I1", "I4")
MONEY_RULES = ("I2", "I6")
CONTEXT = ("run_id", "reference_id", "block_id", "dataset_size", "data_seed", "mask_seed", "repeat", "strategy",
           "execution_order", "parent_s2_run_id")
BOUNDARY_FIELDS = ("boundary_count", "eligible_count", "boundary_percent")
SEVERITY_FIELDS = ("violation_count", "median_rub", "p95_rub")
ARM_METRICS = ("eligible_count", "violation_count", "violation_percent", "boundary_count", "boundary_percent")


def block_id(size, seed, data_seed=DATA_SEED):
    prefix = f"{size}-data{data_seed}"
    return prefix if seed == NA else f"{prefix}-mask{seed}"


def reference_row(size, data_seed=DATA_SEED, *, sensitivity=False):
    run_id = f"base-{size}-data{data_seed}" if sensitivity else f"base-{size}"
    return {"run_id": run_id, "reference_id": run_id, "dataset_size": size,
            "data_seed": data_seed, "strategy": "reference"}


def boundary_metrics(conn, schema, rule):
    """Считает границы на множестве применимых объектов независимого валидатора."""
    return conn.execute(f"""
        SELECT COUNT(*) FILTER (WHERE at_boundary), COUNT(*)
        FROM {schema}.invariant_objects WHERE invariant_id = %s
    """, (rule,)).fetchone()


def monetary_deltas(conn, schema, rule):
    """Возвращает денежные отклонения нарушителей из независимого валидатора."""
    rows = conn.execute(f"""
        SELECT ABS(actual_value::numeric - expected_or_reference::numeric)
        FROM {schema}.invariant_details WHERE invariant_id = %s
    """, (rule,))
    return [delta for delta, in rows]


def severity(deltas):
    """Считает точную медиану и дискретный 95-й процентиль в рублях."""
    values = sorted(deltas)
    count = len(values)
    if not count:
        return 0, NA, NA
    middle = count // 2
    median = values[middle] if count % 2 else (values[middle - 1] + values[middle]) / 2
    rank = (95 * count + 99) // 100
    return count, median, values[rank - 1]


def percentage_points(shared_count, shared_total, independent_count, independent_total):
    if NA in (shared_count, shared_total, independent_count, independent_total) or not shared_total or not independent_total:
        return NA
    difference = Decimal(independent_count) / independent_total - Decimal(shared_count) / shared_total
    return (100 * difference).quantize(Decimal("0.0001"))


class Diagnostics:
    """Записывает измерения независимо от статусов транзакций и сценариев."""

    def __init__(self, reports, *, temporal=False):
        self.reports = reports
        self.measured_ids = set()
        self.boundaries = {}
        self.failures = 0
        self.temporal = TemporalDiagnostics(reports, CONTEXT) if temporal else None
        reports.create_csv("boundary_metrics", (*CONTEXT, "rule", *BOUNDARY_FIELDS, "status", "reason"))
        reports.create_csv("monetary_severity", (*CONTEXT, "rule", *SEVERITY_FIELDS, "status", "reason"))

    def measure(self, conn, schema, row, reference=None):
        def measure_boundary(rule):
            count, eligible = boundary_metrics(conn, schema, rule)
            return count, eligible, percent(count, eligible)

        self.record(row, measure_boundary, lambda rule: severity(monetary_deltas(conn, schema, rule)),
                    temporal_source=(conn, schema, reference or schema))

    def unavailable(self, row, reason):
        self.record(row, None, None, reason)

    def record(self, row, boundary, money, reason=NA, *, temporal_source=(None, None, None)):
        run_id, size = row["run_id"], row["dataset_size"]
        if run_id in self.measured_ids:
            return
        identified = dict(row, reference_id=row.get("reference_id", f"base-{size}"),
                          block_id=block_id(size, row.get("mask_seed", NA), row["data_seed"]))
        context = tuple(identified.get(key, NA) for key in CONTEXT)
        for name, rules, measure in (("boundary_metrics", BOUNDARY_RULES, boundary),
                                     ("monetary_severity", MONEY_RULES, money)):
            entries = []
            for rule in rules:
                status, detail = "unavailable", reason
                values = (NA, NA, NA)
                if measure is not None:
                    try:
                        values = measure(rule)
                    except Exception as error:
                        self.failures += 1
                        detail = f"Ошибка измерения ({type(error).__name__}). {error}"
                        print(f"{run_id} — диагностика {rule} недоступна ({type(error).__name__}).", flush=True)
                    else:
                        status = "measured"
                entries.append((*context, rule, *values, status, detail))
                if name == "boundary_metrics":
                    self.boundaries[run_id, rule] = values
            self.reports.details(name, entries)
        if self.temporal is not None:
            self.failures += self.temporal.record(run_id, context, *temporal_source, reason)
        self.measured_ids.add(run_id)

    def paired_results(self, rows):
        """Сопоставляет рукава внутри блока с разностью «независимый минус общий»."""
        fields = ("block_id", "dataset_size", "data_seed", "mask_seed", "rule",
                  "shared_run_id", "independent_run_id", "shared_status", "independent_status",
                  *(f"{arm}_{metric}" for arm in ("shared", "independent") for metric in ARM_METRICS),
                  "violation_difference_pp", "boundary_difference_pp")
        self.reports.create_csv("shift_comparisons", fields)
        blocks = {}
        for row in rows:
            key = row["dataset_size"], row["mask_seed"]
            blocks.setdefault(key, {})[row["strategy"]] = row
        results = []
        for (size, seed), arms in blocks.items():
            shared, independent = (arms[arm] for arm in SHIFT_ARMS)
            for rule in BOUNDARY_RULES:
                left, right = (self.arm_metrics(arm, rule) for arm in (shared, independent))
                results.append((block_id(size, seed), size, DATA_SEED, seed, rule,
                                shared["run_id"], independent["run_id"], shared["status"], independent["status"],
                                *left, *right,
                                percentage_points(left[1], shared[f"{rule}_applicable"],
                                                  right[1], independent[f"{rule}_applicable"]),
                                percentage_points(left[3], self.boundaries[shared["run_id"], rule][1],
                                                  right[3], self.boundaries[independent["run_id"], rule][1])))
        self.reports.details("shift_comparisons", results)

    def arm_metrics(self, row, rule):
        count, eligible, rate = self.boundaries[row["run_id"], rule]
        return (row[f"{rule}_applicable"] if row[f"{rule}_applicable"] != NA else eligible,
                row[f"{rule}_violations"], row[f"{rule}_violation_percent"], count, rate)
