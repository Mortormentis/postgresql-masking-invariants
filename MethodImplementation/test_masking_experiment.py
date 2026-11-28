"""Проверки воспроизводимости политики и протокола отчётности."""

import csv
import json
import os
import subprocess
import unittest
from datetime import date, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from masking_policy import DATE_RANGE, INSTANT_END, INSTANT_START, CandidateExhausted, Policy, completed_years, round_money
from experiment_reports import NA, RULES, Reports, execution_matrix, blank_attempt, summarize


class PolicyTests(unittest.TestCase):
    def test_money_rounding_and_leap_day(self):
        self.assertEqual(round_money(Decimal("0.005")), Decimal("0.01"))
        self.assertEqual(round_money(Decimal("-0.005")), Decimal("-0.01"))
        self.assertEqual(completed_years(date(2000, 2, 29), date(2025, 2, 28)), 24)
        self.assertEqual(completed_years(date(2000, 2, 29), date(2025, 3, 1)), 25)

    def test_candidates_are_stable_and_email_retries_are_local(self):
        policy = Policy(20261124)
        first_email = policy.email(8, 0)
        first_payment = policy.candidate("payments.amount", 8)
        self.assertEqual(policy.select_email(8, None), (first_email, 0))
        self.assertEqual(policy.select_email(8, set()), (first_email, 0))
        self.assertEqual(policy.select_email(8, {first_email}), (policy.email(8, 1), 1))
        self.assertEqual(Policy(20261124).candidate("payments.amount", 8), first_payment)
        with patch.object(Policy, "email", return_value=first_email) as email:
            with self.assertRaises(CandidateExhausted):
                policy.select_email(8, {first_email})
        self.assertEqual(email.call_count, policy.email_attempt_limit)

    def test_group_shift_preserves_inclusive_bounds_for_dates_and_null(self):
        shift = Policy(20261124).shift
        start, end = DATE_RANGE
        towards_end = shift("orders", 1, (start, None))
        towards_start = shift("orders", 2, (end, None))
        self.assertTrue(timedelta(days=1) <= towards_end <= timedelta(days=365))
        self.assertTrue(timedelta(days=-365) <= towards_start <= timedelta(days=-1))
        self.assertEqual(shift("orders", 1, (start, None)), towards_end)
        self.assertEqual(shift("orders", 3, (start, end - timedelta(days=1))), timedelta(days=1))
        self.assertGreater(shift("accounts", 4, (start,)), timedelta(0))

    def test_complete_utc_timestamp_sets_the_whole_day_bounds(self):
        shift = Policy(20261124).shift
        day = timedelta(days=1)
        date_at_end = DATE_RANGE[1] - day
        late = (INSTANT_END - day).astimezone(timezone(timedelta(hours=5)))
        self.assertEqual(shift("accounts", 5, (date_at_end,), (INSTANT_START, late)), day)
        self.assertEqual(shift("accounts", 5, (DATE_RANGE[0] + day,), (INSTANT_END,)), -day)
        almost_end = (INSTANT_END - day).replace(microsecond=1)
        with self.assertRaisesRegex(ValueError, r"accounts.*5.*ненулев"):
            shift("accounts", 5, (date_at_end,), (INSTANT_START, almost_end))
        with self.assertRaisesRegex(ValueError, r"orders.*3.*ненулев"):
            shift("orders", 3, DATE_RANGE)

    def test_contact_candidates_change_even_if_the_first_value_matches_source(self):
        policy = Policy(20261124)
        for field in ("customers.full_name", "customers.phone"):
            first = policy.candidate(field, 1)
            self.assertNotEqual(policy.candidate(field, 1, source=first), first)
        first_email = policy.email(1, 0)
        self.assertEqual(policy.select_email(1, None, source=first_email), (policy.email(1, 1), 1))
        self.assertEqual(policy.select_email(1, {first_email}, source=first_email), (policy.email(1, 1), 1))


class ReportTests(unittest.TestCase):
    def test_rotation_and_missing_results(self):
        matrix = list(execution_matrix((1000, 10000), 3))
        self.assertEqual(len(matrix), 18)
        self.assertEqual([item[2] for item in matrix[:9]],
                         ["S1", "S2", "S3", "S2", "S3", "S1", "S3", "S1", "S2"])
        failed = blank_attempt(1000, 1, "S1", 1, 20261124)
        failed.update(status="mask_failed", mask_duration_s=0.25, rollback="verified")
        self.assertEqual(failed["validation_duration_s"], NA)
        self.assertEqual(failed["T3"], NA)
        self.assertEqual(failed["policy_status"], NA)
        self.assertEqual(failed["coverage"], NA)
        group = summarize([failed], matrix)[0]
        self.assertEqual(group["attempts"], 1)
        self.assertEqual(group["committed"], 0)
        self.assertEqual(group["successful_mask_median_s"], NA)
        self.assertEqual(group["failed_mask_median_s"], 0.25)
        self.assertEqual(group["I2_violation_percent"], NA)


@unittest.skipUnless(os.environ.get("MASK_TEST_POSTGRES") == "1", "Требуется подключение к PostgreSQL")
class PostgreSQLTests(unittest.TestCase):
    def test_active_unique_rolls_back_and_downstream_is_unavailable(self):
        from experiment_db import dataset_dir, isolated_copy
        from masking_experiment import run_attempt, validate_output

        manifest = json.loads((dataset_dir(1000) / "manifest.json").read_text(encoding="utf-8"))
        with TemporaryDirectory() as directory, isolated_copy(1000) as (conn, reference):
            reports = Reports(Path(directory) / "collision", [(1000, 1, "S1"), (1000, 1, "S2")])
            fixture = conn.execute("SELECT * FROM pg_temp.scenario_fixture()").fetchone()
            customer_rows = conn.execute(f"SELECT id, email FROM {reference}.customers ORDER BY id").fetchall()
            first_id, second_id = (row[0] for row in customer_rows[:2])
            original_email = Policy.email
            policy = Policy(20261124)
            first_draws = {policy.email(row_id, 0) for row_id, _ in customer_rows}
            self.assertEqual(len(first_draws), len(customer_rows))
            original_values = {email for _, email in customer_rows}
            self.assertTrue(first_draws.isdisjoint(original_values))
            available = [f"client{number:09d}@mask.invalid" for number in range(999999999, 999999990, -1)]
            shared, retry = [email for email in available if email not in first_draws | original_values][:2]

            def injected_email(instance, row_id, attempt):
                if row_id in (first_id, second_id) and attempt == 0:
                    return shared
                if row_id == second_id and attempt == 1:
                    return retry
                return original_email(instance, row_id, attempt)

            observed = []

            def capture_emails(copy_conn, schema, reference_schema, run, reports):
                observed.extend(copy_conn.execute(
                    f"SELECT email FROM {schema}.customers WHERE id IN (%s, %s) ORDER BY id",
                    (first_id, second_id)))
                validate_output(copy_conn, schema, reference_schema, run, reports)

            # Оба рукава получают один и тот же первый кандидат ровно для двух клиентов.
            with patch.object(Policy, "email", injected_email), \
                    patch("masking_experiment.validate_output", side_effect=capture_emails):
                for position, strategy in enumerate(("S1", "S2"), 1):
                    run = blank_attempt(1000, 1, strategy, position, policy.seed)
                    run_attempt(run, reports, policy, reference, manifest, fixture)
            with (reports.directory / "runs.csv").open(encoding="utf-8", newline="") as stream:
                result, repaired = csv.DictReader(stream)
            self.assertEqual(result["status"], "mask_failed")
            self.assertEqual(result["SQLSTATE"], "23505")
            self.assertEqual(result["constraint_class"], "UNIQUE")
            self.assertEqual(result["constraint_name"], "uq_customers_email")
            self.assertEqual(result["rollback"], "verified")
            self.assertEqual(result["email_retries"], "0")
            self.assertEqual(result["cleanup"], "PASS")
            self.assertGreater(float(result["mask_duration_s"]), 0)
            for key in ("validation_duration_s", "scenarios_duration_s", "structure", "policy_status", "coverage",
                        "I2_applicable", "T1", "T2", "T3"):
                self.assertEqual(result[key], NA)
            self.assertEqual(result["I2_baseline_applicable"], "300")
            self.assertEqual(observed, [(shared,), (retry,)])
            self.assertEqual([repaired[key] for key in ("status", "email_retries", "structure", "policy_status",
                                                       "scenarios", "semantics", "success")],
                             ["committed", "1", "PASS", "PASS", "PASS", "FAIL", "FAIL"])
            print("Контроль коллизии: S1 — 23505, uq_customers_email, откат подтверждён. "
                  "S2 — фиксация, один повтор, адреса различны, структура и политика PASS, success=FAIL.", flush=True)

    def test_invariants_without_applicable_rows_report_na(self):
        from experiment_db import invariant_details, invariant_summary, isolated_copy
        from masking_policy import TARGETS

        with isolated_copy(1000) as (conn, schema), conn.transaction(force_rollback=True):
            conn.execute("TRUNCATE " + ", ".join(f"{schema}.{table}" for table in TARGETS))
            rows = invariant_summary(conn, schema)
            self.assertEqual(tuple(row[0] for row in rows), RULES)
            self.assertTrue(all(row[2:] == (0, 0, None, NA) for row in rows))
            self.assertEqual(invariant_details(conn, schema), [])

    def test_committed_policy_can_pass_with_matches_and_fail_on_mandatory_match(self):
        from experiment_db import dataset_dir, isolated_copy
        from masking_experiment import run_attempt

        class UnchangedName(Policy):
            def candidate(self, field, row_id, *, source=None):
                if field == "customers.full_name" and row_id == 1:
                    return source
                return super().candidate(field, row_id, source=source)

        manifest = json.loads((dataset_dir(1000) / "manifest.json").read_text(encoding="utf-8"))
        with TemporaryDirectory() as directory, isolated_copy(1000) as (conn, reference):
            fixture = conn.execute("SELECT * FROM pg_temp.scenario_fixture()").fetchone()
            for policy_class, policy_result in ((Policy, "PASS"), (UnchangedName, "FAIL")):
                with self.subTest(policy=policy_class.__name__):
                    reports = Reports(Path(directory) / policy_result, [(1000, 1, "S3")])
                    run = blank_attempt(1000, 1, "S3", 1, 20261124)
                    run_attempt(run, reports, policy_class(20261124), reference, manifest, fixture)
                    self.assertEqual(run["status"], "committed")
                    self.assertEqual(run["I1_result"], "PASS")
                    self.assertEqual(run["I4_result"], "PASS")
                    self.assertEqual(run["coverage"], "INCOMPLETE")
                    self.assertEqual(run["policy_status"], policy_result)
                    self.assertEqual(run["success"], policy_result)
                    with (reports.directory / "policy_violations.csv").open(encoding="utf-8", newline="") as stream:
                        violations = list(csv.DictReader(stream))
                    self.assertEqual([(r["table_name"], r["column_name"], r["object_id"], r["check_id"])
                                      for r in violations], [] if policy_result == "PASS" else
                                     [("customers", "full_name", "1", "mandatory_change")])

    def test_no_feasible_shift_rolls_back_and_records_group(self):
        from experiment_db import dataset_dir, isolated_copy
        from masking_experiment import run_attempt

        manifest = json.loads((dataset_dir(1000) / "manifest.json").read_text(encoding="utf-8"))
        with TemporaryDirectory() as directory, isolated_copy(1000) as (conn, reference):
            fixture = conn.execute("SELECT * FROM pg_temp.scenario_fixture()").fetchone()
            account = fixture[2]
            conn.execute(f"UPDATE {reference}.accounts SET opened_at = %s WHERE id = %s", (DATE_RANGE[0], account))
            self.assertGreater(conn.execute(f"UPDATE {reference}.transactions SET occurred_at = %s "
                                            "WHERE account_id = %s AND status <> 'posted'",
                                            (INSTANT_END, account)).rowcount, 0)
            reports = Reports(Path(directory) / "infeasible", [(1000, 1, "S3")])
            run = blank_attempt(1000, 1, "S3", 1, 20261124)
            run_attempt(run, reports, Policy(20261124), reference, manifest, fixture)
            self.assertEqual((run["status"], run["rollback"]), ("mask_failed", "verified"))
            self.assertEqual((run["policy_status"], run["coverage"]), (NA, NA))
            self.assertGreater(run["mask_duration_s"], 0)
            self.assertEqual(run["error_class"], "InfeasibleShift")
            with (reports.directory / "errors.csv").open(encoding="utf-8", newline="") as stream:
                self.assertIn(f"accounts, id={account}", next(csv.DictReader(stream))["diagnostic"])

    def test_s3_shifts_every_member_and_policy_detects_bad_bounds(self):
        from experiment_db import invariant_summary, isolated_copy, policy_violations
        from experiment_mask import mask

        with isolated_copy(1000) as (_, reference), isolated_copy(1000, reference) as (conn, schema):
            with conn.transaction():
                mask(conn, schema, "S3", Policy(20261124), {})
            checks = {row[0]: row[3] for row in invariant_summary(conn, schema)}
            self.assertEqual((checks["I1"], checks["I4"]), (0, 0))
            self.assertEqual(list(policy_violations(conn, schema, reference, "S3")), [])
            self.assertEqual(conn.execute(f"""
                SELECT COUNT(*) FROM {reference}.transactions r
                JOIN {schema}.transactions t USING (id)
                JOIN {reference}.accounts a ON a.id = r.account_id
                JOIN {schema}.accounts b ON b.id = t.account_id
                WHERE t.occurred_at - r.occurred_at <> (b.opened_at - a.opened_at) * INTERVAL '1 day'
            """).fetchone()[0], 0)
            self.assertEqual(conn.execute(f"""
                SELECT COUNT(*) FROM {reference}.orders r JOIN {schema}.orders m USING (id)
                WHERE (m.closed_at IS NULL) <> (r.closed_at IS NULL)
                   OR m.closed_at - r.closed_at <> m.opened_at - r.opened_at
            """).fetchone()[0], 0)
            with conn.transaction(force_rollback=True):
                (row_id,) = conn.execute(f"""
                    UPDATE {schema}.transactions SET occurred_at = occurred_at + INTERVAL '1 hour'
                    WHERE id = (SELECT MIN(id) FROM {schema}.transactions
                                WHERE status = 'pending' AND occurred_at <= %s - INTERVAL '1 hour')
                    RETURNING id
                """, (INSTANT_END,)).fetchone()
                self.assertEqual(list(policy_violations(conn, schema, reference, "S3")),
                                 [("transactions", "occurred_at", row_id, "shift_mismatch")])
            conn.execute(f"UPDATE {schema}.accounts SET opened_at = %s WHERE id = 1", (DATE_RANGE[0],))
            conn.execute(f"UPDATE {schema}.transactions SET occurred_at = %s WHERE id = 1",
                         (INSTANT_END + timedelta(microseconds=1),))
            self.assertEqual(list(policy_violations(conn, schema, reference, "S1")),
                             [("transactions", "occurred_at", 1, "out_of_bounds")])


@unittest.skipUnless(os.environ.get("MASK_TEST_PSQL"), "Требуется путь к psql и право CREATEDB")
class PsqlScenarioTests(unittest.TestCase):
    def test_saved_expectations_pass_and_psql_rejects_missing_rows(self):
        from psycopg import sql
        from experiment_db import DB_DIR, connect

        database = f"mask_scenarios_{uuid4().hex}"
        saved_metadata = Path(__file__).resolve().parent / "results" / "full-s2r-reviewed" / "metadata.json"
        metadata_path = Path(os.environ.get("MASK_TEST_METADATA", saved_metadata))
        fixture = json.loads(metadata_path.read_text(encoding="utf-8"))["datasets"]["1000"]["fixtures"]
        arguments = []
        for key, value in fixture.items():
            literal = "{" + ",".join(map(str, value)) + "}" if isinstance(value, list) else str(value)
            arguments.extend(("-v", f"fixture_{key}={literal}"))

        def psql(*params):
            return subprocess.run([os.environ["MASK_TEST_PSQL"], "-X", "-w", "-qAt", "-d", database,
                                   "-v", "ON_ERROR_STOP=1", *params], cwd=DB_DIR,
                                  env={**os.environ, "PGCLIENTENCODING": "UTF8"},
                                  capture_output=True, text=True, encoding="utf-8", timeout=30)

        def expect(exit_code, *params, error=""):
            result = psql(*params)
            self.assertEqual(result.returncode, exit_code, result.stderr)
            self.assertIn(error, result.stderr)
            return result.stdout

        scenarios = ("-f", "test_scenarios.sql")
        load = ("-f", "data/1000/load_data.sql")
        with connect() as conn:
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
            try:
                expect(0, "-f", "schema.sql", *load)
                output = expect(0, *arguments, *scenarios)
                self.assertTrue(json.loads(output.splitlines()[-1])["passed"])
                expect(3, *arguments[:-2], *scenarios, error="ожидания эталона")
                expect(0, "-c", f"DELETE FROM public.payments WHERE id = {fixture['payment_ids'][0]}")
                expect(3, *arguments, *scenarios, error="T1")
                expect(0, *load, "-c", f"DELETE FROM public.transactions WHERE id = {fixture['operation_ids'][0]}")
                expect(3, *arguments, *scenarios, error="T2")
                expect(0, *load, "-c", f"UPDATE public.orders SET status = 'closed' WHERE id = {fixture['order_id']}")
                expect(3, *arguments, *scenarios, error="T1")
                expect(0, *load, "-c", """
                    CREATE FUNCTION public.keep_balance() RETURNS trigger LANGUAGE plpgsql AS $$
                    BEGIN RETURN OLD; END; $$;
                    CREATE TRIGGER keep_balance BEFORE UPDATE ON public.accounts
                    FOR EACH ROW EXECUTE FUNCTION public.keep_balance();
                """)
                expect(3, *arguments, *scenarios, error="T3")
            finally:
                conn.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(database)))


if __name__ == "__main__":
    unittest.main()
