"""Проверки диагностик и парного контроля временных сдвигов."""

import csv
import os
import unittest
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from experiment_diagnostics import Diagnostics, boundary_metrics, percentage_points, severity
from experiment_reports import NA, Reports, blank_attempt
from masking_policy import DATE_RANGE, INSTANT_END, MASK_SEED, InfeasibleShift, Policy, feasible_shift_bounds


class DiagnosticTests(unittest.TestCase):
    def test_exact_quantiles_and_zero_violations(self):
        self.assertEqual(severity([]), (0, NA, NA))
        self.assertEqual(severity([Decimal("0.02"), Decimal("0.01")]), (2, Decimal("0.015"), Decimal("0.02")))
        self.assertEqual(severity([Decimal(i) / 100 for i in range(20, 0, -1)]),
                         (20, Decimal("0.105"), Decimal("0.19")))
        self.assertEqual(percentage_points(1, 3, 2, 3), Decimal("33.3333"))
        self.assertEqual(percentage_points(0, 0, 2, 3), NA)

    def test_bounds_include_every_instant_and_reuse_s3_draw(self):
        start, end = DATE_RANGE
        policy = Policy(MASK_SEED)
        self.assertEqual(policy.shift("orders", 1, (date(2020, 2, 1), None)), timedelta(days=-108))
        self.assertEqual(feasible_shift_bounds("orders", 1, (start, end - timedelta(days=1))), (0, 1))
        self.assertEqual(feasible_shift_bounds("accounts", 2, (end,), (INSTANT_END,)), (-365, 0))
        with self.assertRaises(InfeasibleShift):
            feasible_shift_bounds("accounts", 2, (start,), (INSTANT_END,))

    def test_missing_and_partial_observations_preserve_s2r_lineage(self):
        with TemporaryDirectory() as directory:
            reports = Reports(Path(directory) / "run", [(1000, 1, "S2"), (1000, 1, "S2R")])
            diagnostic = Diagnostics(reports)
            parent = blank_attempt(1000, 1, "S2", 1, MASK_SEED)
            child = blank_attempt(1000, 1, "S2R", 2, MASK_SEED)
            parent["status"] = "committed"
            child["status"] = "blocked"
            with patch("experiment_diagnostics.boundary_metrics", side_effect=[(0, 3), ValueError("Сбой замера")]), \
                    patch("experiment_diagnostics.monetary_deltas", return_value=[]):
                diagnostic.measure(None, "schema", parent)
            diagnostic.unavailable(child, "Копия заблокирована")
            with (reports.directory / "boundary_metrics.csv").open(encoding="utf-8", newline="") as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual([(r["rule"], r["boundary_percent"], r["status"]) for r in rows[:2]],
                             [("I1", "0.0000", "measured"), ("I4", NA, "unavailable")])
            self.assertEqual(rows[2]["parent_s2_run_id"], parent["run_id"])
            self.assertEqual(rows[2]["eligible_count"], NA)
            self.assertEqual(diagnostic.failures, 1)

    def test_a_failed_control_arm_has_a_paired_row(self):
        with TemporaryDirectory() as directory:
            matrix = [(1000, 1, "S3"), (1000, 1, "S3-independent")]
            reports = Reports(Path(directory) / "run", matrix, shift_control=True)
            diagnostic = Diagnostics(reports)
            shared, independent = [blank_attempt(size, repeat, strategy, index, MASK_SEED)
                                   for index, (size, repeat, strategy) in enumerate(matrix, 1)]
            shared.update(status="committed", I1_applicable=3, I1_violations=0, I1_violation_percent=Decimal(0))
            independent.update(status="mask_failed", rollback="verified")
            with patch("experiment_diagnostics.boundary_metrics", return_value=(0, 3)), \
                    patch("experiment_diagnostics.monetary_deltas", return_value=[]):
                diagnostic.measure(None, "schema", shared)
            diagnostic.unavailable(independent, "Транзакция отменена")
            diagnostic.paired_results([shared, independent])
            with (reports.directory / "shift_comparisons.csv").open(encoding="utf-8", newline="") as stream:
                row = next(csv.DictReader(stream))
            self.assertEqual((row["shared_violation_count"], row["independent_status"], row["violation_difference_pp"]),
                             ("0", "mask_failed", NA))
            self.assertFalse((reports.directory / "summary.csv").exists())

    def test_unavailable_temporal_rows_and_zero_pairs(self):
        from experiment_temporal import interval_summary

        self.assertEqual(interval_summary([]), (0, 0, 0, 0, 0, 0, NA, NA))
        with TemporaryDirectory() as directory:
            reports = Reports(Path(directory) / "run", [(1000, 1, "S2R")])
            diagnostic = Diagnostics(reports, temporal=True)
            child = blank_attempt(1000, 1, "S2R", 1, MASK_SEED)
            diagnostic.unavailable(child, "Копия недоступна")
            for name, count in (("t4_classes", 4), ("t4_retention", 1),
                                ("t4_transitions", 16), ("interval_preservation", 2)):
                with (reports.directory / f"{name}.csv").open(encoding="utf-8", newline="") as stream:
                    rows = list(csv.DictReader(stream))
                self.assertEqual(len(rows), count)
                self.assertEqual({(r["status"], r["reason"], r["parent_s2_run_id"]) for r in rows},
                                 {("unavailable", "Копия недоступна", child["parent_s2_run_id"])})


@unittest.skipUnless(os.environ.get("MASK_TEST_POSTGRES") == "1", "Требуется PostgreSQL")
class PostgreSQLDiagnosticTests(unittest.TestCase):
    def test_temporal_boundaries_transitions_id_matching_and_utc_seconds(self):
        from experiment_db import isolated_copy
        from experiment_temporal import interval_groups, interval_summary

        with isolated_copy(1000) as (conn, reference):
            order_ids = [row_id for row_id, in conn.execute(
                f"SELECT object_id FROM {reference}.invariant_objects WHERE invariant_id = 'I1' ORDER BY 1 LIMIT 6"
            )]
            for row_id, days in zip(order_ids, (-1, 0, 1, 7, 8, 8), strict=True):
                conn.execute(f"UPDATE {reference}.orders SET opened_at = DATE '2020-01-01', "
                             "closed_at = DATE '2020-01-01' + %s WHERE id = %s", (days, row_id))
            operation_id, account_id = conn.execute(
                f"SELECT id, account_id FROM {reference}.transactions WHERE status = 'posted' ORDER BY id LIMIT 1"
            ).fetchone()
            conn.execute(f"UPDATE {reference}.accounts SET opened_at = DATE '2020-01-01' WHERE id = %s", (account_id,))
            conn.execute(f"UPDATE {reference}.transactions SET occurred_at = '2020-01-01 05:00:00+05' WHERE id = %s",
                         (operation_id,))
            with isolated_copy(1000, reference) as (copy, schema):
                for row_id, days in zip(order_ids, (8, -1, 7, 0, 1, None), strict=True):
                    copy.execute(f"UPDATE {schema}.orders SET closed_at = opened_at + %s::integer WHERE id = %s",
                                 (days, row_id))
                copy.execute(f"UPDATE {schema}.transactions SET occurred_at = '2019-12-31 18:59:58.75-05' WHERE id = %s",
                             (operation_id,))
                copy.execute("SET TIME ZONE 'Asia/Yekaterinburg'")
                order_groups = interval_groups(copy, reference, schema, "I1")
                transitions = {(before, after): count for before, after, count, _, _ in order_groups}
                for pair in (("invalid", "long_running"), ("same_day", "invalid"), ("within_week", "same_day"),
                             ("long_running", "within_week"), ("long_running", None)):
                    self.assertEqual(transitions[pair], 1)
                self.assertEqual(interval_summary(order_groups), (500, 499, 499, 1, 0, 494,
                                                                  Decimal("98.9980"), Decimal("0.060120")))
                operation_groups = interval_groups(copy, reference, schema, "I4")
                self.assertEqual(operation_groups, [("eligible", "eligible", 1200, 1199, Decimal("1.25"))])
                self.assertEqual(interval_summary(operation_groups)[-1], Decimal("0.001042"))

    def test_pilot_records_repair_rejection_without_postcommit_measurements(self):
        import masking_experiment as experiment
        from experiment_repair import RepairRejected

        with TemporaryDirectory() as directory:
            output = Path(directory) / "run"
            run_scenarios = experiment.run_scenarios

            def check_before_scenarios(conn, fixture, run, reports):
                self.assertIn(run["run_id"], reports.diagnostics.measured_ids)
                with (output / "interval_preservation.csv").open(encoding="utf-8", newline="") as stream:
                    self.assertTrue(any(row["run_id"] == run["run_id"] for row in csv.DictReader(stream)))
                run_scenarios(conn, fixture, run, reports)

            rejection = RepairRejected([], [("I2", 1)], [])
            with patch.object(experiment, "RESULTS_ROOT", output.parent.resolve()), \
                    patch.object(experiment, "run_scenarios", side_effect=check_before_scenarios), \
                    patch.object(experiment.repair, "apply_repair", side_effect=rejection):
                self.assertEqual(experiment.main(["pilot", "--s2r", "--diagnostics", "--out", str(output)]), 0)
            with (output / "monetary_severity.csv").open(encoding="utf-8", newline="") as stream:
                rows = list(csv.DictReader(stream))
            parent = [row for row in rows if row["strategy"] == "S2"]
            child = [row for row in rows if row["strategy"] == "S2R"]
            self.assertTrue(all(row["status"] == "measured" and int(row["violation_count"]) > 0 for row in parent))
            with (output / "runs.csv").open(encoding="utf-8", newline="") as stream:
                self.assertEqual({r["strategy"]: r["success"] for r in csv.DictReader(stream)},
                                 {"S1": "FAIL", "S2": "FAIL", "S3": "PASS", "S2R": "FAIL"})
            self.assertEqual({(row["parent_s2_run_id"], row["violation_count"], row["status"]) for row in child},
                             {(parent[0]["run_id"], NA, "unavailable")})
            with (output / "violations.csv").open(encoding="utf-8", newline="") as stream:
                self.assertIn({"run_id": child[0]["run_id"], "stage": "precommit", "invariant_id": "I2", "object_id": "1"},
                              list(csv.DictReader(stream)))

    def test_validator_boundaries_and_monetary_values(self):
        from experiment_db import in_schema, isolated_copy
        from experiment_diagnostics import monetary_deltas

        with isolated_copy(1000) as (conn, schema):
            conn.execute(in_schema("""
                TRUNCATE public.customers, public.accounts, public.orders, public.payments, public.transactions;
                INSERT INTO public.customers VALUES (1, 'Имя', 'x@example.com', '+79000000000', '2000-01-01', 26);
                INSERT INTO public.accounts VALUES (1, 1, '2021-01-01', 0.10, 0.14);
                INSERT INTO public.orders VALUES
                    (1, 1, '2021-01-01', '2021-01-01', 'closed', 0),
                    (2, 1, '2021-01-01', NULL, 'closed', 0),
                    (3, 1, '2021-01-01', '2021-01-01', 'open', 0),
                    (4, 1, '2021-01-01', '2021-01-02', 'paid_closed', 0.03),
                    (5, 1, '2021-01-01', '2021-01-02', 'paid_closed', 0.01);
                INSERT INTO public.payments VALUES (1, 4, 0.01, 'posted'), (2, 4, 1.00, 'pending');
                INSERT INTO public.transactions VALUES
                    (1, 1, '2021-01-01 05:00+05', 0.01, 'posted'),
                    (2, 1, '2021-01-01 00:01+00', 0.01, 'posted'),
                    (3, 1, '2021-01-01 00:00+00', 10.00, 'pending');
            """, schema))
            conn.execute("SET TIME ZONE 'Asia/Yekaterinburg'")
            self.assertEqual(boundary_metrics(conn, schema, "I1"), (1, 3))
            self.assertEqual(boundary_metrics(conn, schema, "I4"), (1, 2))
            self.assertEqual(severity(monetary_deltas(conn, schema, "I2")), (2, Decimal("0.015"), Decimal("0.02")))
            self.assertEqual(severity(monetary_deltas(conn, schema, "I6")), (1, Decimal("0.02"), Decimal("0.02")))
            with conn.transaction(force_rollback=True):
                conn.execute(f"UPDATE {schema}.orders SET total = 1 WHERE id = 5")
            self.assertEqual(severity(monetary_deltas(conn, schema, "I2"))[2], Decimal("0.02"))
            conn.execute(f"DELETE FROM {schema}.transactions")
            self.assertEqual(boundary_metrics(conn, schema, "I4"), (0, 0))

    def test_shift_arms_preserve_non_dates_and_validate_their_own_policy(self):
        from experiment_db import check_difference, in_schema, invariant_summary, isolated_copy, policy_violations
        from experiment_mask import mask
        from masking_policy import SHIFTED_FIELDS, TARGETS

        with isolated_copy(1000) as (source, reference):
            source.execute(in_schema("""
                TRUNCATE public.customers, public.accounts, public.orders, public.payments, public.transactions;
                INSERT INTO public.customers VALUES (1, 'Имя', 'x@example.com', '+79000000000', '2000-01-01', 26);
                INSERT INTO public.accounts VALUES (1, 1, '2026-10-30', 0.10, 0.11);
                INSERT INTO public.orders VALUES
                    (1, 1, '2015-01-01', NULL, 'open', 0),
                    (2, 1, '2020-02-01', '2020-02-01', 'paid_closed', 0.01);
                INSERT INTO public.payments VALUES (1, 2, 0.01, 'posted');
                INSERT INTO public.transactions VALUES
                    (1, 1, '2026-10-30 00:00+00', 0.01, 'posted'),
                    (2, 1, '2026-10-31 23:59:59+00', 0.01, 'cancelled');
            """, reference))
            policy = Policy(MASK_SEED)
            with isolated_copy(1000, reference) as (shared, left), isolated_copy(1000, reference) as (control, right):
                with shared.transaction():
                    mask(shared, left, "S3", policy, {})
                with control.transaction():
                    mask(control, right, "S3-independent", policy, {})

                self.assertEqual(list(policy_violations(control, right, reference, "S3-independent")), [])
                self.assertEqual(list(policy_violations(shared, left, reference, "S3")), [])
                self.assertEqual(check_difference(control, right, left), [])
                for table, columns in TARGETS.items():
                    unchanged = [column for column in columns if column not in SHIFTED_FIELDS.get(table, ())]
                    for column in unchanged:
                        same = control.execute(f"SELECT BOOL_AND(l.{column} IS NOT DISTINCT FROM r.{column}) "
                                               f"FROM {left}.{table} l JOIN {right}.{table} r USING (id)").fetchone()[0]
                        self.assertTrue(same, f"{table}.{column}")

                left_stats = {rule: (eligible, count) for rule, _, eligible, count, _, _ in invariant_summary(shared, left)}
                right_stats = {rule: (eligible, count) for rule, _, eligible, count, _, _ in invariant_summary(control, right)}
                self.assertEqual([left_stats[rule] for rule in ("I1", "I4")], [(1, 0), (1, 0)])
                self.assertEqual([right_stats[rule] for rule in ("I1", "I4")], [(1, 1), (1, 1)])
                self.assertEqual(boundary_metrics(shared, left, "I1"), (1, 1))
                self.assertEqual(boundary_metrics(shared, left, "I4"), (1, 1))
                self.assertIsNone(control.execute(f"SELECT closed_at FROM {right}.orders WHERE id = 1").fetchone()[0])

                dates = control.execute(f"SELECT opened_at, closed_at FROM {right}.orders WHERE id = 2").fetchone()
                self.assertEqual(dates, (date(2020, 2, 1) + timedelta(days=260), date(2020, 2, 1) - timedelta(days=253)))
                with isolated_copy(1000, reference) as (replay, replay_schema):
                    with replay.transaction():
                        mask(replay, replay_schema, "S3-independent", policy, {})
                    self.assertEqual(check_difference(replay, replay_schema, right, compare_all=True), [])

                control.execute(f"UPDATE {right}.transactions SET occurred_at = '2026-10-31 00:00+00' WHERE id = 1")
                self.assertIn(("transactions", "occurred_at", 1, "shift_mismatch"),
                              list(policy_violations(control, right, reference, "S3-independent")))
                control.execute(f"UPDATE {right}.transactions SET occurred_at = occurred_at - INTERVAL '1 second' WHERE id = 1")
                self.assertIn(("transactions", "occurred_at", 1, "shift_mismatch"),
                              list(policy_violations(control, right, reference, "S3-independent")))

    def test_no_feasible_group_records_rollback_in_both_arms(self):
        from experiment_db import isolated_copy
        from masking_experiment import apply_mask
        from masking_policy import SHIFT_ARMS

        with TemporaryDirectory() as directory, isolated_copy(1000) as (source, reference):
            customer, = source.execute(f"SELECT MIN(id) FROM {reference}.customers").fetchone()
            order, = source.execute(f"""
                INSERT INTO {reference}.orders (customer_id, opened_at, closed_at, status, total)
                VALUES (%s, %s, %s, 'closed', 0) RETURNING id
            """, (customer, *DATE_RANGE)).fetchone()
            reports = Reports(Path(directory) / "run", [(1000, 1, strategy) for strategy in SHIFT_ARMS], shift_control=True)
            for index, strategy in enumerate(SHIFT_ARMS, 1):
                run = blank_attempt(1000, 1, strategy, index, MASK_SEED)
                with isolated_copy(1000, reference) as (conn, schema):
                    apply_mask(conn, schema, reference, run, reports, Policy(MASK_SEED))
                self.assertEqual((run["status"], run["rollback"], run["error_class"]),
                                 ("mask_failed", "verified", "InfeasibleShift"))
            self.assertIn(f"Группа orders, id={order}", (reports.directory / "errors.csv").read_text(encoding="utf-8"))
