"""Сырые CSV, сводки и план порядка прогонов."""

import csv
import json
from decimal import Decimal
from statistics import median

from masking_policy import DATA_SEED


NA = "N/A"
RULES = tuple(f"I{i}" for i in range(1, 7))
SCENARIOS = ("T1", "T2", "T3")
ROTATION = (("S1", "S2", "S3"), ("S2", "S3", "S1"), ("S3", "S1", "S2"))
EXTENDED_ROTATION = (("S1", "S2", "S3", "S2R"), ("S2", "S2R", "S3", "S1"), ("S3", "S1", "S2", "S2R"))
DURATIONS = ("mask_duration_s", "validation_duration_s", "scenarios_duration_s")
REPAIR_COUNTS = tuple(f"{rule}_repaired_cells" for rule in RULES)
BOUNDARY_COUNTS = tuple(f"{rule}_boundary_{phase}" for rule in ("I1", "I4") for phase in ("before", "after", "new"))
REPAIR_FIELDS = ("parent_s2_run_id", "repair_block_reason", "s2_duration_s", "repair_duration_s",
                 "repair_cells_committed", "repair_cells_rolled_back", *REPAIR_COUNTS,
                 "restored_cells", "eligible_cells", "restored_percent", *BOUNDARY_COUNTS)
RUN_FIELDS = (
    "run_id", "dataset_size", "data_seed", "mask_seed", "repeat", "strategy", "execution_order",
    "status", "baseline_structure", "structure", "semantics", "hidden_semantic_failure", "scenarios",
    "policy_status", "coverage", "success", "rollback", "cleanup", "error_stage", "error_class", "SQLSTATE",
    "constraint_class", "constraint_name", "email_retries",
    *DURATIONS, *SCENARIOS,
    *(f"{rule}_{metric}" for rule in RULES for metric in (
        "baseline_applicable", "baseline_violations", "applicable", "violations", "violation_percent", "result"
    )),
)
DETAIL_FIELDS = {
    "incomplete_times": ("run_id", "interval", "elapsed_s", "reason"),
    "coverage": ("run_id", "table_name", "column_name", "changed", "eligible", "percent"),
    "policy_violations": ("run_id", "table_name", "column_name", "object_id", "check_id"),
    "violations": ("run_id", "stage", "invariant_id", "object_id"),
    "scenarios": ("run_id", "scenario_id", "result", "details"),
    "structure_failures": ("run_id", "stage", "check_id", "object", "details"),
    "errors": ("run_id", "stage", "error_class", "SQLSTATE", "constraint_class", "constraint_name",
               "message_ru", "diagnostic"),
    "fault_controls": ("rule_id", "intervention", "object_id", "before_violations", "injected_violations",
                       "after_rollback_violations", "summary_before_violations", "summary_injected_violations",
                       "summary_after_rollback_violations", "SQLSTATE", "result", "diagnostic"),
}
REPAIR_DETAIL_FIELDS = {
    "repair_log": ("run_id", "invariant_id", "table_name", "object_id", "column_name"),
    "repair_precommit_bounds": DETAIL_FIELDS["policy_violations"],
}


def execution_matrix(sizes, repeats, *, with_s2r=False):
    """Фиксирует циклический порядок стратегий отдельно для каждого масштаба."""
    rotation = EXTENDED_ROTATION if with_s2r else ROTATION
    for size in sizes:
        for repeat in range(1, repeats + 1):
            for strategy in rotation[(repeat - 1) % len(rotation)]:
                yield size, repeat, strategy


def blank_attempt(size, repeat, strategy, position, seed):
    row = dict.fromkeys((*RUN_FIELDS, *REPAIR_FIELDS), NA)
    row.update(run_id=f"{size}-r{repeat:02d}-{strategy}", dataset_size=size, repeat=repeat,
               strategy=strategy, execution_order=position, data_seed=DATA_SEED, mask_seed=seed)
    if strategy == "S2R":
        row["parent_s2_run_id"] = f"{size}-r{repeat:02d}-S2"
    return row


def percent(numerator, denominator):
    if not denominator:
        return NA
    return (Decimal(100) * numerator / denominator).quantize(Decimal("0.0001"))


def timing_stats(result, label, values):
    measured = [value for value in values if value != NA]
    result.update({f"{label}_n": len(measured),
                   f"{label}_median_s": round(median(measured), 9) if measured else NA,
                   f"{label}_min_s": min(measured, default=NA),
                   f"{label}_max_s": max(measured, default=NA)})


def summarize(rows, matrix):
    """Считает доли исходов по попыткам и доли правил по измеренным копиям."""
    summary = []
    extended = any(strategy == "S2R" for _, _, strategy in matrix)
    for size, strategy in sorted({(size, strategy) for size, _, strategy in matrix}):
        group = [row for row in rows if row["dataset_size"] == size and row["strategy"] == strategy]
        committed = [row for row in group if row["status"] == "committed"]
        expected = sum((planned_size, planned_strategy) == (size, strategy)
                       for planned_size, _, planned_strategy in matrix)
        success = sum(row["success"] == "PASS" for row in group)
        mask_failures = [row for row in group if row["status"] == "mask_failed"]
        result = {
            "dataset_size": size, "strategy": strategy, "expected": expected, "attempts": len(group),
            "missing": expected - len(group),
            "committed": len(committed), "commit_percent": percent(len(committed), len(group)),
            "successful": success, "success_percent": percent(success, len(group)),
            "prep_or_baseline_failed": sum(row["status"] in ("prepare_failed", "baseline_failed") for row in group),
            "mask_failed": len(mask_failures),
            "rollback_verified": sum(row["rollback"] == "verified" for row in mask_failures),
            "rollback_unverified": sum(row["rollback"] not in ("verified", "not_started") for row in mask_failures),
            "commit_unknown": sum(row["status"] == "commit_unknown" for row in group),
            "cleanup_failed": sum(row["cleanup"] == "FAIL" for row in group),
            "structure_failed": sum(row["structure"] == "FAIL" for row in committed),
            "semantic_failed": sum(row["semantics"] == "FAIL" for row in committed),
            "hidden_semantic_failed": sum(row["hidden_semantic_failure"] == "YES" for row in committed),
            "scenarios_failed": sum(row["scenarios"] == "FAIL" for row in committed),
            "policy_passed": sum(row["policy_status"] == "PASS" for row in committed),
            "policy_failed": sum(row["policy_status"] == "FAIL" for row in committed),
            "coverage_incomplete": sum(row["coverage"] == "INCOMPLETE" for row in committed),
            "incomplete_checks": sum(NA in (row["structure"], row["semantics"], row["scenarios"],
                                            row["policy_status"], row["coverage"]) for row in committed),
        }
        for kind in ("PK", "FK", "UNIQUE", "CHECK", "NOT_NULL"):
            result[f"mask_errors_{kind}"] = sum(row["constraint_class"] == kind for row in mask_failures)
        for scenario in SCENARIOS:
            result[f"{scenario}_pass"] = sum(row[scenario] == "PASS" for row in committed)
            result[f"{scenario}_fail"] = sum(row[scenario] == "FAIL" for row in committed)
        timings = {
            "mask": [row["mask_duration_s"] for row in group],
            "successful_mask": [row["mask_duration_s"] for row in committed],
            "failed_mask": [row["mask_duration_s"] for row in mask_failures],
            "unknown_mask": [row["mask_duration_s"] for row in group if row["status"] == "commit_unknown"],
            "validation": [row["validation_duration_s"] for row in committed],
            "scenarios": [row["scenarios_duration_s"] for row in committed],
        }
        for label, values in timings.items():
            timing_stats(result, label, values)
        for rule in RULES:
            measured = [row for row in committed if row[f"{rule}_applicable"] != NA]
            applicable = sum(row[f"{rule}_applicable"] for row in measured)
            violations = sum(row[f"{rule}_violations"] for row in measured)
            result[f"{rule}_measured_copies"] = len(measured)
            result[f"{rule}_applicable"] = applicable if measured else NA
            result[f"{rule}_violations"] = violations if measured else NA
            result[f"{rule}_violation_percent"] = percent(violations, applicable)
        if extended:
            result["repair_blocked"] = sum(row["status"] == "blocked" for row in group) if strategy == "S2R" else NA
            for label, field in (("s2_phase", "s2_duration_s"), ("repair", "repair_duration_s")):
                timing_stats(result, label, [row[field] for row in group])
            for field in ("repair_cells_committed", "repair_cells_rolled_back", *REPAIR_COUNTS,
                          "restored_cells", "eligible_cells", *BOUNDARY_COUNTS):
                values = [row[field] for row in group if row[field] != NA]
                result[field] = sum(values) if values else NA
            denominator = result["eligible_cells"]
            result["restored_percent"] = (percent(result["restored_cells"], denominator) if denominator != NA else NA)
        summary.append(result)
    return summary


class Reports:
    def __init__(self, directory, matrix, *, shift_control=False):
        self.directory = directory
        self.matrix = matrix
        self.rows = []
        self.incomplete_intervals = 0
        self.diagnostics = None
        self.run_csv = "shift_arms" if shift_control else "runs"
        extended = any(strategy == "S2R" for _, _, strategy in matrix)
        self.run_fields = (*RUN_FIELDS, *REPAIR_FIELDS) if extended else RUN_FIELDS
        if shift_control:
            self.run_fields += ("block_id",)
        detail_fields = DETAIL_FIELDS | REPAIR_DETAIL_FIELDS if extended else DETAIL_FIELDS
        directory.mkdir(parents=True, exist_ok=False)
        for name, fields in {self.run_csv: self.run_fields, **detail_fields}.items():
            self.create_csv(name, fields)
        if not shift_control:
            self.refresh_summary()

    def create_csv(self, name, fields):
        with (self.directory / f"{name}.csv").open("x", encoding="utf-8", newline="") as stream:
            csv.writer(stream).writerow(fields)

    def json(self, name, data):
        target = self.directory / name
        temp = target.with_suffix(".tmp")
        temp.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
        temp.replace(target)

    def details(self, name, rows):
        with (self.directory / f"{name}.csv").open("a", encoding="utf-8", newline="") as stream:
            csv.writer(stream).writerows(rows)

    def attempt(self, row):
        self.details(self.run_csv, ([row[field] for field in self.run_fields],))
        self.rows.append(row)
        if self.run_csv == "runs":
            self.refresh_summary()

    def incomplete_time(self, run_id, interval, elapsed_s, reason):
        self.details("incomplete_times", [(run_id, interval, elapsed_s, reason)])
        self.incomplete_intervals += 1

    def refresh_summary(self):
        summary = summarize(self.rows, self.matrix)
        temp = self.directory / "summary.tmp"
        with temp.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(summary[0]))
            writer.writeheader()
            writer.writerows(summary)
        temp.replace(self.directory / "summary.csv")
