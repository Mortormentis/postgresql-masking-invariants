"""Командная строка пилота, сравнения S1–S3 и дополнительной S2R."""

import argparse
import json
import math
import os
import platform
import sys
from collections import Counter
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter

from experiment_config import ConfigError, load_pg_env
from experiment_diagnostics import Diagnostics, block_id, reference_row
from experiment_reports import DURATIONS, EXTENDED_ROTATION, NA, RULES, SCENARIOS, Reports, blank_attempt, execution_matrix, percent
from experiment_temporal import T4_THRESHOLD_DAYS
from masking_policy import DATA_SEED, MASK_SEED, SHIFT_ARMS, TARGETS, CandidateExhausted, InfeasibleShift, Policy

try:
    import experiment_db as db
    import experiment_repair as repair
    from experiment_mask import mask
except ImportError:
    db = None


SIZES = (1000, 10000)
SENSITIVITY_SIZE = 10000
SENSITIVITY_DATA_SEEDS = (42, 43, 44)
SENSITIVITY_MASK_SEEDS = (20261124, 20261125, 20261126)
SENSITIVITY_STRATEGIES = ("S2", "S3", "S2R")
RESULTS_ROOT = Path(__file__).resolve().parent / "results"
PG_SETTINGS = ("server_encoding", "TimeZone", "fsync", "synchronous_commit",
               "shared_buffers", "work_mem", "max_parallel_workers_per_gather", "jit",
               "session_replication_role", "default_transaction_isolation", "DateStyle")
ERROR_MESSAGES = {
    "connection": "Подключение к PostgreSQL или чтение его конфигурации не удалось.",
    "reference": "Подготовка или проверка эталона не удалась.",
    "reference_cleanup": "Не удалось удалить эталонную схему.",
    "prepare": "Подготовка рабочей копии не удалась.",
    "snapshot_prepare": "Не удалось сохранить снимок S2 перед сценариями.",
    "snapshot_cleanup": "Не удалось удалить снимок S2.",
    "baseline": "Исходная рабочая копия не прошла проверку.",
    "fault_control": "Контрольное вмешательство не прошло проверку.",
    "mask": "Транзакция маскирования завершилась ошибкой.",
    "repair": "Транзакция восстановления завершилась ошибкой.",
    "repair_effects": "Не удалось измерить эффекты восстановления.",
    "rollback": "Не удалось подтвердить откат транзакции.",
    "validation": "Не удалось завершить независимую проверку итоговой копии.",
    "policy": "Не удалось проверить политику замен.",
    "coverage": "Не удалось рассчитать охват замены.",
    "scenario": "Не удалось выполнить SQL-сценарий.",
    "cleanup": "Не удалось удалить изолированную схему.",
}


def elapsed(start):
    return round(perf_counter() - start, 9)


def error_record(reports, run_id, stage, error, run=None):
    sqlstate = getattr(error, "sqlstate", None) or NA
    error_class = type(error).__name__
    constraint = getattr(getattr(error, "diag", None), "constraint_name", None) or NA
    constraint_class = {"23503": "FK", "23514": "CHECK", "23502": "NOT_NULL"}.get(sqlstate, NA)
    if sqlstate == "23505":
        constraint_class = "PK" if constraint.endswith("_pkey") else "UNIQUE"
    message = ERROR_MESSAGES[stage]
    if stage != "connection" and isinstance(error, (CandidateExhausted, InfeasibleShift, db.BaselineError, repair.RepairRejected)):
        message = str(error)
    elif sqlstate == "23505":
        message += " PostgreSQL отклонил дублирующее значение по ограничению уникальности."
    elif sqlstate == "23514":
        message += " PostgreSQL отклонил значение по ограничению CHECK."
    diagnostic = message if stage == "connection" else str(error)
    for name in ("PGPASSWORD", "PGSSLPASSWORD"):
        secret = os.environ.get(name)
        if secret:
            diagnostic = diagnostic.replace(secret, "[скрыто]")
    reports.details("errors", [(run_id, stage, error_class, sqlstate, constraint_class, constraint, message, diagnostic)])
    print(f"{run_id} — {message}" + (f" SQLSTATE={sqlstate}." if sqlstate != NA else ""), flush=True)
    if run is not None and run["error_stage"] == NA:
        run.update(error_stage=stage, error_class=error_class, SQLSTATE=sqlstate,
                   constraint_name=constraint, constraint_class=constraint_class)
    return error_class, sqlstate


def baseline(conn, schema, size, manifest, reports, run_id, run=None, reference=None, *, data_seed=DATA_SEED):
    failures = db.check_structure(conn, schema, reference)
    summary = db.invariant_summary(conn, schema)
    if run is not None:
        run["baseline_structure"] = "FAIL" if failures else "PASS"
        for rule, _, applicable, violations, _, _ in summary:
            run[f"{rule}_baseline_applicable"] = applicable
            run[f"{rule}_baseline_violations"] = violations
    reports.details("structure_failures", [(run_id, "baseline", *row) for row in failures])
    if any(row[3] for row in summary):
        reports.details("violations", [(run_id, "baseline", *row[:2]) for row in db.invariant_details(conn, schema)])
    db.assert_baseline(summary, failures, manifest, data_seed=run["data_seed"] if run is not None else data_seed)
    if manifest["orders_requested"] != size:
        raise db.BaselineError("Масштаб эталона отличается от запрошенного числа заказов.")
    return {rule: applicable for rule, _, applicable, _, _, _ in summary}


def apply_mask(conn, schema, reference, run, reports, policy):
    """Замеряет генерацию и запись, включая COMMIT либо ROLLBACK."""
    write = lambda: mask(conn, schema, run["strategy"], policy, run)
    apply_transaction(conn, schema, reference, run, reports, write, "mask_duration_s", "mask")


def rollback_matches(conn, schema, reference, stage):
    if db.check_difference(conn, schema, reference, compare_all=True):
        return False
    return stage != "repair" or db.sequence_state(conn, schema) == db.sequence_state(conn, reference)


def apply_transaction(conn, schema, reference, run, reports, write, duration, stage):
    """Замеряет работу одной транзакции и отдельно проверяет её откат."""
    started = perf_counter()
    closed_before_begin = conn.closed
    begun = commit_sent = rollback_acknowledged = False
    try:
        conn.execute("BEGIN")
        begun = True
        write()
        commit_sent = True
        completion = conn.execute("COMMIT").statusmessage
        if completion != "COMMIT":
            rollback_acknowledged = completion == "ROLLBACK"
            raise RuntimeError("PostgreSQL не подтвердил COMMIT.")
    except Exception as error:
        rollback_error = None
        transaction_status = db.TransactionStatus.UNKNOWN if conn.closed else conn.info.transaction_status
        not_started = not begun and (closed_before_begin or transaction_status == db.TransactionStatus.IDLE)
        if not not_started and not conn.closed and not rollback_acknowledged:
            try:
                rollback_acknowledged = conn.execute("ROLLBACK").statusmessage == "ROLLBACK"
                if not rollback_acknowledged:
                    raise RuntimeError("PostgreSQL не подтвердил ROLLBACK.")
            except Exception as failure:
                rollback_error = failure
        observed_time = elapsed(started)
        if not_started or rollback_acknowledged:
            run[duration] = observed_time
        else:
            reason = "transaction_end_unacknowledged" if begun else "begin_unacknowledged"
            reports.incomplete_time(run["run_id"], duration, observed_time, reason)

        rollback = "not_started" if not_started else "acknowledged" if rollback_acknowledged else "unconfirmed"
        run.update(rollback=rollback, success="FAIL",
                   status="commit_unknown" if commit_sent and not rollback_acknowledged else "mask_failed")
        error_record(reports, run["run_id"], stage, error, run)
        if rollback_error is not None:
            error_record(reports, run["run_id"], "rollback", rollback_error, run)
        if not not_started and (rollback_acknowledged or conn.closed):
            try:
                if conn.closed:
                    with db.connect() as check_conn:
                        matches = rollback_matches(check_conn, schema, reference, stage)
                else:
                    matches = rollback_matches(conn, schema, reference, stage)
                run["rollback"] = "verified" if matches else "failed"
            except Exception as failure:
                error_record(reports, run["run_id"], "rollback", failure, run)
        return error
    run.update(status="committed")
    run[duration] = elapsed(started)
    return None


def validate_output(conn, schema, reference, run, reports):
    started = perf_counter()
    structure = error = None
    try:
        structure = db.check_structure(conn, schema, reference)
        invariants = db.invariant_summary(conn, schema)
        violations = db.invariant_details(conn, schema)
    except Exception as failure:
        error = failure
        reports.incomplete_time(run["run_id"], "validation_duration_s", elapsed(started), "validation_query_error")
    else:
        run["validation_duration_s"] = elapsed(started)
    if structure is not None:
        run["structure"] = "FAIL" if structure else "PASS"
        reports.details("structure_failures", [(run["run_id"], "post", *row) for row in structure])
    if error is not None:
        error_record(reports, run["run_id"], "validation", error, run)
        return
    run["semantics"] = "FAIL" if violations else "PASS"
    run["hidden_semantic_failure"] = "YES" if violations and not structure else "NO"
    for rule, _, applicable, count, rate, result in invariants:
        run.update({f"{rule}_applicable": applicable, f"{rule}_violations": count,
                    f"{rule}_violation_percent": NA if rate is None else rate, f"{rule}_result": result})
    reports.details("violations", [(run["run_id"], "post", *row[:2]) for row in violations])


def read_expected(conn, scenario, expected_id, expected_ids):
    query = {"T1": "SELECT * FROM pg_temp.scenario_t1(%s)", "T2": "SELECT * FROM pg_temp.scenario_t2(%s)"}
    observed = conn.execute(query[scenario], (expected_id,)).fetchone()
    actual_id, actual_ids, actual_count = observed if observed is not None else (None, None, None)
    return {"expected_object_id": expected_id, "expected_ids": expected_ids, "expected_count": len(expected_ids),
            "actual_object_id": actual_id, "actual_ids": actual_ids, "actual_count": actual_count,
            "passed": (actual_id, actual_ids, actual_count) == (expected_id, expected_ids, len(expected_ids))}


def run_scenarios(conn, fixture, run, reports):
    order, payment_ids, mixed, operation_ids, empty = fixture
    tests = (
        ("T1", lambda: read_expected(conn, "T1", order, payment_ids)),
        ("T2", lambda: [read_expected(conn, "T2", mixed, operation_ids), read_expected(conn, "T2", empty, [])]),
        ("T3", lambda: conn.execute("CALL pg_temp.scenario_t3(%s, NULL)", (mixed,)).fetchone()[0]),
    )
    result_rows, errors = [], []
    started = perf_counter()
    for scenario, execute in tests:
        try:
            details = execute()
            passed = all(item["passed"] for item in details) if scenario == "T2" else details["passed"]
            run[scenario] = "PASS" if passed else "FAIL"
        except Exception as error:
            errors.append((scenario, error))
            details = {"error_class": type(error).__name__, "SQLSTATE": getattr(error, "sqlstate", None) or NA}
            run[scenario] = "FAIL"
        result_rows.append((scenario, run[scenario], details))
    observed_time = elapsed(started)
    if errors:
        reports.incomplete_time(run["run_id"], "scenarios_duration_s", observed_time, "scenario_query_error")
    else:
        run["scenarios_duration_s"] = observed_time
    run["scenarios"] = "PASS" if all(run[scenario] == "PASS" for scenario in SCENARIOS) else "FAIL"
    for _, error in errors:
        error_record(reports, run["run_id"], "scenario", error, run)
    reports.details("scenarios", [(run["run_id"], code, result, json.dumps(details, ensure_ascii=False))
                                  for code, result, details in result_rows])


def measure_replacements(conn, schema, reference, run, reports):
    try:
        violations = list(db.policy_violations(conn, schema, reference, run["strategy"]))
    except Exception as error:
        error_record(reports, run["run_id"], "policy", error, run)
    else:
        reports.details("policy_violations", [(run["run_id"], *row) for row in violations])
        run["policy_status"] = "FAIL" if violations else "PASS"
    try:
        coverage = list(db.coverage(conn, schema, reference))
    except Exception as error:
        error_record(reports, run["run_id"], "coverage", error, run)
        return
    reports.details("coverage", [(run["run_id"], *row, percent(row[-2], row[-1])) for row in coverage])
    run["coverage"] = "COMPLETE" if all(row[-2] == row[-1] for row in coverage) else "INCOMPLETE"


def measure_scenarios_and_success(conn, fixture, run, reports):
    run_scenarios(conn, fixture, run, reports)
    run["success"] = "PASS" if all(
        run[key] == "PASS" for key in ("structure", "semantics", "policy_status", "scenarios")
    ) else "FAIL"


def record_repair_changes(run, reports, changes, error):
    """Записывает зафиксированные исправления и отделяет следы отката."""
    run_id = run["run_id"]
    if isinstance(error, repair.RepairRejected):
        reports.details("structure_failures", [(run_id, "precommit", *row) for row in error.structure])
        reports.details("violations", [(run_id, "precommit", *row[:2]) for row in error.violations])
        reports.details("repair_precommit_bounds", [(run_id, *row) for row in error.bounds])
    if run["status"] == "commit_unknown":
        return
    committed_changes = changes if run["status"] == "committed" else []
    run["repair_cells_committed"] = len(committed_changes)
    if run["rollback"] == "verified":
        run["repair_cells_rolled_back"] = len(changes)
    totals = Counter(change[0] for change in committed_changes)
    for rule in RULES:
        run[f"{rule}_repaired_cells"] = totals[rule]
    reports.details("repair_log", [(run_id, *row) for row in sorted(committed_changes)])


def run_repair_attempt(run, parent, parent_schema, reports, reference, fixture):
    """Восстанавливает отдельную копию по сохранённому снимку S2."""
    run.update(s2_duration_s=parent["mask_duration_s"], baseline_structure=parent["structure"])
    for rule in RULES:
        run[f"{rule}_baseline_applicable"] = parent[f"{rule}_applicable"]
        run[f"{rule}_baseline_violations"] = parent[f"{rule}_violations"]
    if run["status"] == "prepare_failed":
        return
    if parent["status"] != "committed":
        run.update(status="blocked", success="FAIL", repair_block_reason="parent_unavailable")
        return
    if parent["structure"] != "PASS":
        run.update(status="blocked", success="FAIL", repair_block_reason="parent_structure_not_passed")
        return
    if parent_schema is None:
        run.update(status="blocked", success="FAIL", repair_block_reason="parent_unavailable")
        return

    run_id = run["run_id"]
    print(f"{run['execution_order']}/{len(reports.matrix)} — {run_id}. Восстановление снимка {parent['run_id']}.", flush=True)
    stage = "prepare"
    try:
        with db.isolated_copy(run["dataset_size"], parent_schema, copy_sequences=True) as (conn, schema):
            changes = []
            write = lambda: repair.apply_repair(conn, schema, parent_schema, changes)
            stage = "repair"
            error = apply_transaction(conn, schema, parent_schema, run, reports, write, "repair_duration_s", stage)
            if NA in (run["s2_duration_s"], run["repair_duration_s"]):
                reports.incomplete_time(run_id, "mask_duration_s", NA, "incomplete_component")
            else:
                run["mask_duration_s"] = round(run["s2_duration_s"] + run["repair_duration_s"], 9)
            record_repair_changes(run, reports, changes, error)
            if run["status"] == "committed":
                validate_output(conn, schema, reference, run, reports)
                measure_replacements(conn, schema, reference, run, reports)
                try:
                    restored, eligible, boundaries = repair.effects(conn, schema, parent_schema, reference)
                    run.update(restored_cells=restored, eligible_cells=eligible, restored_percent=percent(restored, eligible))
                    for rule, counts in boundaries.items():
                        for suffix, count in zip(("before", "after", "new"), counts, strict=True):
                            run[f"{rule}_boundary_{suffix}"] = count
                except Exception as failure:
                    error_record(reports, run_id, "repair_effects", failure, run)
                if reports.diagnostics is not None:
                    reports.diagnostics.measure(conn, schema, run, reference)
                measure_scenarios_and_success(conn, fixture, run, reports)
            stage = "cleanup"
        run["cleanup"] = "PASS"
    except Exception as error:
        if stage == "cleanup":
            run["cleanup"] = "FAIL"
        if run["status"] == NA:
            run.update(status="prepare_failed", success="FAIL")
        error_record(reports, run_id, stage, error, run)


class RepairSnapshot:
    """Хранит снимок до назначенного прогона S2R и учитывает ошибки очистки."""

    def __init__(self, child, reports):
        self.child = child
        self.reports = reports
        self.schema = None
        self.resources = ExitStack()
        self.cleanup_errors = []

    def capture(self, parent_schema):
        try:
            _, self.schema = self.resources.enter_context(db.isolated_copy(
                self.child["dataset_size"], parent_schema, copy_sequences=True,
                on_cleanup_error=self.cleanup_errors.append,
            ))
        except Exception as error:
            self.child.update(status="prepare_failed", success="FAIL")
            error_record(self.reports, self.child["run_id"], "snapshot_prepare", error, self.child)

    def close(self):
        try:
            self.resources.close()
        except Exception as error:
            self.cleanup_errors.append(error)
        self.schema = None
        for error in self.cleanup_errors:
            self.child["cleanup"] = "FAIL"
            error_record(self.reports, self.child["run_id"], "snapshot_cleanup", error, self.child)
        self.cleanup_errors.clear()


def run_attempt(run, reports, policy, reference, manifest, fixture, *, snapshot=None):
    run_id = run["run_id"]
    print(f"{run['execution_order']}/{len(reports.matrix)} — {run_id}. Подготовка копии.", flush=True)
    stage = "prepare"
    try:
        with db.isolated_copy(run["dataset_size"], reference) as (conn, schema):
            stage = "baseline"
            baseline(conn, schema, run["dataset_size"], manifest, reports, run_id, run, reference)
            apply_mask(conn, schema, reference, run, reports, policy)
            if run["status"] == "committed":
                validate_output(conn, schema, reference, run, reports)
                measure_replacements(conn, schema, reference, run, reports)
                if snapshot is not None and run["structure"] == "PASS":
                    snapshot.capture(schema)
                if reports.diagnostics is not None:
                    reports.diagnostics.measure(conn, schema, run, reference)
                measure_scenarios_and_success(conn, fixture, run, reports)
            stage = "cleanup"
        run["cleanup"] = "PASS"
    except Exception as error:
        if stage == "cleanup":
            run["cleanup"] = "FAIL"
        if run["status"] == NA:
            run.update(status=f"{stage}_failed", success="FAIL")
        error_record(reports, run_id, stage, error, run)
    reports.attempt(run)
    print_outcome(run)


def run_dataset(size, reports, policy, reference, manifest, fixture):
    attempts = [blank_attempt(size, repeat, strategy, position, policy.seed)
                for position, (planned_size, repeat, strategy) in enumerate(reports.matrix, 1) if planned_size == size]
    run_planned_attempts(attempts, reports, reference, manifest, fixture, policy=policy)


def run_planned_attempts(attempts, reports, reference, manifest, fixture, *, policy=None):
    """Выполняет объявленный порядок, удерживая снимки только до их обработки."""
    attempts = [dict(run) for run in attempts]
    parents = {run["run_id"]: run for run in attempts if run["strategy"] == "S2"}
    snapshots = {run["parent_s2_run_id"]: RepairSnapshot(run, reports) for run in attempts if run["strategy"] == "S2R"}
    with ExitStack() as pending:
        for snapshot in snapshots.values():
            pending.callback(snapshot.close)
        for run in attempts:
            if run["strategy"] == "S2R":
                parent_id = run["parent_s2_run_id"]
                snapshot = snapshots[parent_id]
                try:
                    run_repair_attempt(run, parents[parent_id], snapshot.schema, reports, reference, fixture)
                finally:
                    snapshot.close()
                reports.attempt(run)
                print_outcome(run)
            else:
                run_attempt(run, reports, policy if policy is not None else Policy(run["mask_seed"]),
                            reference, manifest, fixture,
                            snapshot=snapshots.get(run["run_id"]))


def print_outcome(run):
    run_id = run["run_id"]
    if run["status"] == "blocked":
        reason = ("копия S2 недоступна" if run["repair_block_reason"] == "parent_unavailable"
                  else "копия S2 не прошла структурный контроль")
        print(f"{run_id} — восстановление пропущено, {reason}.", flush=True)
        return
    labels = {"committed": "Копия зафиксирована", "mask_failed": "Маскирование завершилось ошибкой",
              "commit_unknown": "Итог фиксации неизвестен", "prepare_failed": "Подготовка копии не удалась",
              "baseline_failed": "Копия не прошла предварительную проверку"}
    print(f"{run_id} — {labels[run['status']]}. Структура {run['structure']}, "
          f"инварианты {run['semantics']}, политика {run['policy_status']}, сценарии {run['scenarios']}, "
          f"охват {run['coverage']}.", flush=True)


def controls(reference, reports):
    failures = 0
    with db.isolated_copy(1000, reference) as (conn, schema):
        conn.execute(db.db_sql("fault_controls.sql", schema))
        for rule in (*RULES, "CHECK"):
            try:
                row = conn.execute("CALL pg_temp.fault_control(%s, NULL)", (rule,)).fetchone()[0]
                if row["result"] != "PASS":
                    failures += 1
                values = [row[key] if row[key] is not None else NA for key in (
                    "rule_id", "intervention", "object_id", "before_violations", "injected_violations",
                    "after_rollback_violations", "summary_before_violations", "summary_injected_violations",
                    "summary_after_rollback_violations", "SQLSTATE", "result"
                )]
                diagnostic = row["constraint_name"] or NA
            except Exception as error:
                failures += 1
                error_class, sqlstate = error_record(reports, rule, "fault_control", error)
                values = [rule, *([NA] * 8), sqlstate, "FAIL"]
                diagnostic = error_class
            reports.details("fault_controls", [(*values, diagnostic)])
            print(f"Контроль {rule} — {values[-1]}.", flush=True)
    if failures:
        raise db.BaselineError(f"Контроль валидаторов не пройден. Число неудач: {failures}.")


def dataset_info(size, directory=None):
    directory = directory or db.dataset_dir(size)
    files = ("manifest.json", "load_data.sql", *(f"{table}.csv" for table in TARGETS))
    return {"manifest": json.loads((directory / "manifest.json").read_text(encoding="utf-8")),
            "sha256": {name: db.sha256(directory / name) for name in files}}


def record_environment(conn, metadata):
    collation, character_type = conn.execute(
        "SELECT datcollate, datctype FROM pg_database WHERE datname = current_database()"
    ).fetchone()
    metadata["postgresql"] = {"version": conn.execute("SELECT version()").fetchone()[0],
                              "database_locale": {"collation": collation, "character_type": character_type},
                              "settings": {name: conn.execute("SELECT current_setting(%s)", (name,)).fetchone()[0]
                                           for name in PG_SETTINGS}}


class RussianParser(argparse.ArgumentParser):
    def format_help(self):
        return super().format_help().replace("usage:", "Использование:", 1)

    def error(self, message):
        self.exit(2, "Ошибка в аргументах. Используйте --help для справки.\n")


def parse(argv):
    parser = RussianParser(add_help=False, description="Пилот и сравнение статического маскирования PostgreSQL.")
    parser._positionals.title = "Режим"
    parser._optionals.title = "Параметры"
    parser.add_argument("mode", choices=("pilot", "full", "shift-control", "sensitivity"),
                        help="pilot — пилот. full — основная серия. shift-control — контроль сдвигов. "
                             "sensitivity — серия S2, S3 и S2R по девяти парам seed")
    parser.add_argument("--out", metavar="КАТАЛОГ", required=True, type=Path,
                        help="Новый подкаталог внутри MethodImplementation/results")
    parser.add_argument("--repeats", metavar="ЧИСЛО", type=int, default=3, help="Повторы full, минимум 3 по умолчанию")
    parser.add_argument("--s3-prep-minutes", metavar="МИНУТЫ", type=float,
                        help="Фактически затраченное время подготовки ручных правил S3")
    parser.add_argument("--s2r", action="store_true", help="Выполнить восстановление после каждого S2")
    parser.add_argument("--diagnostics", action="store_true",
                        help="Измерить границы, денежные отклонения, классы T4 и сохранение интервалов")
    parser.add_argument("--mask-seeds", metavar="SEED", type=int, nargs="+",
                        help=f"Уникальные значения mask_seed для shift-control. По умолчанию {MASK_SEED}")
    parser.add_argument("-h", "--help", action="help", help="Показать справку")
    args = parser.parse_args(argv)
    output = args.out.resolve()
    if output == RESULTS_ROOT or not output.is_relative_to(RESULTS_ROOT):
        parser.exit(2, "Каталог результатов должен находиться внутри MethodImplementation/results.\n")
    if args.repeats < 3:
        parser.exit(2, "Для полной серии требуется минимум три повтора.\n")
    if args.s3_prep_minutes is not None and (not math.isfinite(args.s3_prep_minutes) or args.s3_prep_minutes < 0):
        parser.exit(2, "Время подготовки S3 должно быть конечным неотрицательным числом.\n")
    if args.mode == "shift-control":
        if args.s2r:
            parser.exit(2, "Флаг --s2r применяется к режимам pilot и full.\n")
        if args.mask_seeds and len(set(args.mask_seeds)) != len(args.mask_seeds):
            parser.exit(2, "Для shift-control укажите уникальные значения --mask-seeds.\n")
    elif args.mask_seeds is not None:
        parser.exit(2, "Параметр --mask-seeds применяется к режиму shift-control.\n")
    return args


def shift_matrix(sizes, seeds):
    """Чередует порядок рукавов между блоками каждого размера."""
    for size in sizes:
        for index, _ in enumerate(seeds, 1):
            arms = SHIFT_ARMS if index % 2 else reversed(SHIFT_ARMS)
            for arm in arms:
                yield size, index, arm


def sensitivity_plan():
    """Назначает одну попытку каждой стратегии на пару исходного и маскирующего seed."""
    planned = []
    matrix = []
    for data_seed in SENSITIVITY_DATA_SEEDS:
        for mask_seed in SENSITIVITY_MASK_SEEDS:
            key = block_id(SENSITIVITY_SIZE, mask_seed, data_seed)
            reference = reference_row(SENSITIVITY_SIZE, data_seed, sensitivity=True)
            for strategy in SENSITIVITY_STRATEGIES:
                matrix.append((SENSITIVITY_SIZE, 1, strategy))
                run = blank_attempt(SENSITIVITY_SIZE, 1, strategy, len(matrix), mask_seed)
                run.update(run_id=f"{key}-{strategy}", reference_id=reference["run_id"], data_seed=data_seed)
                if strategy == "S2R":
                    run["parent_s2_run_id"] = f"{key}-S2"
                planned.append(run)
    return matrix, planned


def sensitivity_input(out, size, seed):
    from db.experimental_postgres_db.generate_data import generate

    directory = out / "inputs" / f"data{seed}"
    generate(size, seed, directory, directory)
    return directory


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    args = parse(argv)
    try:
        load_pg_env(Path(__file__).resolve().parent / ".env")
    except ConfigError as error:
        print(error, file=sys.stderr)
        return 2
    if db is None:
        print("Не удалось загрузить драйвер PostgreSQL. Установите зависимости из requirements.txt.", file=sys.stderr)
        return 2
    pilot = args.mode == "pilot"
    shift_control = args.mode == "shift-control"
    sensitivity = args.mode == "sensitivity"
    with_s2r = args.s2r or sensitivity
    seeds = SENSITIVITY_MASK_SEEDS if sensitivity else args.mask_seeds or [MASK_SEED]
    sizes = (SENSITIVITY_SIZE,) if sensitivity else (1000,) if pilot else SIZES
    data_seeds = SENSITIVITY_DATA_SEEDS if sensitivity else (DATA_SEED,)
    repeats = 1 if pilot or sensitivity else args.repeats
    references = [reference_row(size, data_seed, sensitivity=sensitivity) for size in sizes for data_seed in data_seeds]
    if sensitivity:
        matrix, planned = sensitivity_plan()
    else:
        source = shift_matrix(sizes, seeds) if shift_control else execution_matrix(sizes, repeats, with_s2r=with_s2r)
        matrix = list(source)
        planned = [blank_attempt(size, repeat, strategy, position, seeds[repeat - 1] if shift_control else MASK_SEED)
                   for position, (size, repeat, strategy) in enumerate(matrix, 1)]
    try:
        reports = Reports(args.out, matrix, shift_control=shift_control)
    except OSError:
        print("Не удалось создать новый каталог результатов. Укажите свободный путь в --out.", file=sys.stderr)
        return 2
    if args.diagnostics or shift_control or sensitivity:
        reports.diagnostics = Diagnostics(reports, temporal=not shift_control)
    policy_config = Policy(MASK_SEED).describe()
    if shift_control or sensitivity:
        del policy_config["mask_seed"]
        policy_config["mask_seeds"] = seeds
    if shift_control:
        policy_config["independent_shift_key"] = "BLAKE2b-128(seed|table.column.shift_days|id|0), остаток по числу допустимых дней группы"
    if with_s2r:
        policy_config["s2r"] = {"steps": repair.REPAIR_STEPS,
                                "sql_sha256": db.sha256(db.DB_DIR / "repair_s2r.sql"),
                                "source": "Зафиксированная структурно корректная копия того же прогона S2"}
    reports.json("policy.json", policy_config)
    metadata = {"mode": args.mode, "started_utc": datetime.now(UTC).isoformat(), "matrix_status": "started",
                "command": ["python", "MethodImplementation/masking_experiment.py", *argv],
                "execution_plan": [run["run_id"] for run in planned],
                "s3_prep_minutes_approx": args.s3_prep_minutes if args.s3_prep_minutes is not None else NA,
                "python": platform.python_version(), "psycopg": db.psycopg.__version__,
                "platform": platform.platform(), "processor": platform.processor(), "logical_cpus": os.cpu_count(),
                "timer": "time.perf_counter", "repeats": 1 if shift_control else repeats, "datasets": {}}
    if reports.diagnostics is not None:
        metadata["diagnostics"] = {"median": "Середина упорядоченного ряда или среднее двух центральных значений",
                                   "p95": "Значение с рангом ceil(0.95 × n) в порядке возрастания"}
        if reports.diagnostics.temporal is not None:
            metadata["diagnostics"].update(t4_threshold_days=T4_THRESHOLD_DAYS, interval_mean_decimal_places=6)
    if shift_control:
        for run in planned:
            run["block_id"] = block_id(run["dataset_size"], run["mask_seed"])
        metadata["shift_control"] = {"mask_seeds": seeds, "plan": [
            {key: run[key] for key in ("block_id", "dataset_size", "data_seed", "mask_seed", "strategy",
                                       "execution_order", "run_id")} for run in planned]}
    if sensitivity:
        metadata["sensitivity"] = {"data_seeds": data_seeds, "mask_seeds": seeds,
                                   "strategy_order": SENSITIVITY_STRATEGIES,
                                   "generator_sha256": db.sha256(db.DB_DIR / "generate_data.py")}
    if with_s2r:
        metadata["s2r"] = {"rotation": EXTENDED_ROTATION,
                           "pair_order": "Маскирование и проверка S2, снимок, сценарии S2, ремонт по расписанию",
                           "mask_duration": "Сумма времени S2 и транзакции восстановления"}
        if sensitivity:
            metadata["s2r"]["rotation"] = [SENSITIVITY_STRATEGIES]
    reports.json("metadata.json", metadata)
    reference_failures = 0
    reference_cleanup_failures = 0
    try:
        with db.connect() as conn:
            record_environment(conn, metadata)
    except Exception as error:
        error_record(reports, NA, "connection", error)
    else:
        controls_passed = False
        for base in references:
            size, data_seed, reference_id = base["dataset_size"], base["data_seed"], base["run_id"]
            if not sensitivity and size != 1000 and not controls_passed:
                break
            cleanup_errors = []
            try:
                directory = sensitivity_input(args.out, size, data_seed) if sensitivity else None
                entry = dataset_info(size, directory) if sensitivity else dataset_info(size)
                if sensitivity:
                    entry["input_directory"] = directory.relative_to(args.out).as_posix()
                metadata["datasets"][reference_id if sensitivity else str(size)] = entry
                with db.isolated_copy(size, on_cleanup_error=cleanup_errors.append, directory=directory) as (conn, reference):
                    manifest = entry["manifest"]
                    entry["baseline_applicable"] = baseline(conn, reference, size, manifest, reports, reference_id,
                                                            data_seed=data_seed)
                    row_counts = {table: conn.execute(f"SELECT COUNT(*) FROM {reference}.{table}").fetchone()[0]
                                  for table in TARGETS}
                    if row_counts != manifest["row_counts"]:
                        raise db.BaselineError("Число строк в эталоне отличается от манифеста.")
                    fixture = conn.execute("SELECT * FROM pg_temp.scenario_fixture()").fetchone()
                    if fixture is None:
                        raise db.BaselineError("В эталоне отсутствуют контрольные записи для T1–T3.")
                    entry["fixtures"] = dict(zip(("order_id", "payment_ids", "mixed_account_id", "operation_ids",
                                                  "empty_account_id"), fixture))
                    if reports.diagnostics is not None:
                        reports.diagnostics.measure(conn, reference, base)
                    reports.json("metadata.json", metadata)
                    print(f"Эталон на {size} заказов прошёл проверку PostgreSQL и I1–I6.", flush=True)
                    if size == 1000:
                        controls(reference, reports)
                        controls_passed = True
                    if shift_control:
                        for run in planned:
                            if run["dataset_size"] == size:
                                run_attempt(run, reports, Policy(run["mask_seed"]), reference, manifest, fixture)
                    else:
                        attempts = [run for run in planned if (run["dataset_size"], run["data_seed"]) == (size, data_seed)]
                        run_planned_attempts(attempts, reports, reference, manifest, fixture)
            except Exception as error:
                reference_failures += 1
                error_record(reports, reference_id, "reference", error)
            finally:
                reference_cleanup_failures += len(cleanup_errors)
                for error in cleanup_errors:
                    error_record(reports, reference_id, "reference_cleanup", error)
    if reports.diagnostics is not None:
        recorded = {run["run_id"]: run for run in reports.rows}
        for base in references:
            reports.diagnostics.unavailable(base, "Проверенный эталон недоступен.")
        for plan in planned:
            run = recorded.get(plan["run_id"], plan)
            if (shift_control or sensitivity) and run["status"] == NA:
                run.update(status="blocked", success="FAIL")
                if sensitivity and run["strategy"] == "S2R":
                    run["repair_block_reason"] = "reference_unavailable"
                reports.attempt(run)
            reports.diagnostics.unavailable(run, f"Измерение копии недоступно. Статус — {run['status']}.")
        metadata["diagnostics"]["failed_measurements"] = reports.diagnostics.failures
        if shift_control:
            reports.diagnostics.paired_results(reports.rows)
    statuses = Counter(row["status"] for row in reports.rows)
    timing_fields = (*DURATIONS, "s2_duration_s", "repair_duration_s") if with_s2r else DURATIONS
    timing_counts = {field: sum(row[field] != NA for row in reports.rows) for field in timing_fields}
    measurements = timing_counts["mask_duration_s"]
    missing = len(matrix) - len(reports.rows)
    outcomes_complete = missing == 0 and not statuses["commit_unknown"]
    operational_errors = reference_failures or reference_cleanup_failures or any(
        row["cleanup"] == "FAIL" or row["status"] in ("prepare_failed", "baseline_failed")
        or (row["status"] == "committed" and row["error_stage"] != NA)
        or (row["status"] == "mask_failed" and row["rollback"] not in ("verified", "not_started"))
        for row in reports.rows)
    blocked = statuses["blocked"]
    operational_errors = (operational_errors or ((shift_control or sensitivity) and blocked)
                          or (reports.diagnostics is not None and reports.diagnostics.failures))
    complete = outcomes_complete and not operational_errors
    timing_status = "incomplete" if reports.incomplete_intervals else "complete" if any(timing_counts.values()) else "not_measured"
    metadata.update(matrix_status="complete" if complete else "incomplete", expected_attempts=len(matrix),
                    recorded_attempts=len(reports.rows), missing_attempts=missing,
                    outcome_status="complete" if outcomes_complete else "incomplete",
                    timing_status=timing_status, incomplete_intervals=reports.incomplete_intervals,
                    standard_timing_counts=timing_counts, measured_masking_attempts=measurements, statuses=statuses,
                    rollback_outcomes=Counter(row["rollback"] for row in reports.rows if row["rollback"] != NA),
                    reference_failures=reference_failures, reference_cleanup_failures=reference_cleanup_failures,
                    ended_utc=datetime.now(UTC).isoformat())
    reports.json("metadata.json", metadata)
    label = "завершена" if complete else "неполная"
    skipped = f", пропущено восстановлений {blocked}" if blocked else ""
    print(f"Серия {label}. Измерено {measurements}/{len(matrix)}, зафиксировано копий {statuses['committed']}{skipped}. "
          f"Результаты в каталоге {args.out}.", flush=True)
    return 0 if complete else 1


if __name__ == "__main__":
    raise SystemExit(main())
