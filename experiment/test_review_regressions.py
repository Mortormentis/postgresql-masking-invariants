"""Регрессии по итогам ревью протокола и обработки отказов."""

import csv
import json
import os
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import masking_experiment as experiment
from experiment_reports import NA, Reports, blank_attempt, execution_matrix, summarize
from masking_policy import MASK_SEED, Policy


def read_csv(directory, name):
    with (directory / f"{name}.csv").open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


class ReviewReportingTests(unittest.TestCase):
    def test_cli_requires_run_directory_inside_results(self):
        root = Path(experiment.__file__).resolve().parent / "results"
        fresh = root / "test-run"
        outside = root / ".." / "elsewhere" / "test-run"
        old = root.parent.parent / "reports"
        for mode in ("pilot", "full", "shift-control"):
            with self.subTest(mode=mode):
                self.assertEqual(experiment.parse([mode, "--out", str(fresh)]).out, fresh)
            for path in (root, old, old / "test-run", outside):
                with self.subTest(mode=mode, path=path), self.assertRaises(SystemExit):
                    experiment.parse([mode, "--out", str(path)])

    def test_existing_run_directory_is_not_overwritten(self):
        with TemporaryDirectory() as directory:
            output = Path(directory) / "results" / "run"
            output.mkdir(parents=True)
            marker = output / "metadata.json"
            marker.write_text("{}", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                Reports(output, [(1000, 1, "S1")])
            self.assertEqual(list(output.iterdir()), [marker])
            self.assertEqual(marker.read_text(encoding="utf-8"), "{}")

    def test_extended_order_varies_while_core_relative_order_stays_fixed(self):
        matrix = list(execution_matrix((1000, 10000), 3, with_s2r=True))
        self.assertEqual(len(matrix), 24)
        for size in (1000, 10000):
            observed = [strategy for planned_size, _, strategy in matrix if size == planned_size]
            self.assertEqual(observed, "S1 S2 S3 S2R S2 S2R S3 S1 S3 S1 S2 S2R".split())
        self.assertEqual([row for row in matrix if row[2] != "S2R"], list(execution_matrix((1000, 10000), 3)))

    def test_partial_summary_distinguishes_plans_from_percentage_denominator(self):
        matrix = [(1000, repeat, "S3") for repeat in range(1, 4)]
        row = blank_attempt(1000, 1, "S3", 1, MASK_SEED)
        row.update(status="committed", success="PASS", I1_applicable=500, I1_violations=0)
        summary, = summarize([row], matrix)
        self.assertEqual((summary["expected"], summary["attempts"], summary["missing"]), (3, 1, 2))
        self.assertEqual(summary["success_percent"], Decimal("100.0000"))
        self.assertEqual(summary["I1_applicable"], 500)
        no_records, = summarize([], matrix)
        self.assertEqual(no_records["missing"], 3)
        self.assertEqual((no_records["success_percent"], no_records["commit_percent"]), (NA, NA))


@unittest.skipUnless(experiment.db is not None, "Требуется драйвер PostgreSQL")
class TimingRegressionTests(unittest.TestCase):
    def test_lost_connection_after_begin_has_no_standard_duration(self):
        for strategy, phase, stage, aggregate in (("S1", "mask_duration_s", "mask", "failed_mask_n"),
                                                   ("S2R", "repair_duration_s", "repair", "repair_n")):
            with self.subTest(stage=stage), TemporaryDirectory() as directory:
                reports = Reports(Path(directory) / "times", [(1000, 1, strategy)])
                run = blank_attempt(1000, 1, strategy, 1, MASK_SEED)
                conn = MagicMock(closed=False)

                def disconnect():
                    conn.closed = True
                    raise experiment.db.psycopg.OperationalError("Контрольный обрыв после BEGIN")

                with patch.object(experiment.db, "connect"), patch.object(experiment, "rollback_matches", return_value=True):
                    experiment.apply_transaction(conn, "copy", "source", run, reports, disconnect, phase, stage)
                self.assertEqual(run["rollback"], "verified")
                self.assertEqual(run[phase], NA)
                self.assertEqual(run["status"], "mask_failed")
                conn.execute.assert_called_once_with("BEGIN")
                reports.attempt(run)
                self.assertEqual(read_csv(reports.directory, "summary")[0][aggregate], "0")
                issue, = read_csv(reports.directory, "incomplete_times")
                self.assertEqual((issue["interval"], issue["reason"]), (phase, "transaction_end_unacknowledged"))
                self.assertGreaterEqual(float(issue["elapsed_s"]), 0)

    def test_acknowledged_rollback_and_rejected_begin_preserve_standard_duration(self):
        for fail_begin in (False, True):
            with self.subTest(fail_begin=fail_begin), TemporaryDirectory() as directory:
                reports = Reports(Path(directory) / "times", [(1000, 1, "S1")])
                run = blank_attempt(1000, 1, "S1", 1, MASK_SEED)
                conn = MagicMock(closed=False, info=SimpleNamespace(transaction_status=experiment.db.TransactionStatus.IDLE))
                conn.execute.return_value.statusmessage = "ROLLBACK"
                refusal = experiment.db.psycopg.errors.CheckViolation("Контрольный отказ SQL")
                write = MagicMock(side_effect=refusal)
                if fail_begin:
                    conn.execute.side_effect = refusal
                with patch.object(experiment, "rollback_matches", return_value=True):
                    experiment.apply_transaction(conn, "copy", "source", run, reports, write, "mask_duration_s", "mask")
                self.assertEqual(run["rollback"], "not_started" if fail_begin else "verified")
                self.assertIsInstance(run["mask_duration_s"], float)
                reports.attempt(run)
                self.assertEqual(read_csv(reports.directory, "summary")[0]["failed_mask_n"], "1")
                self.assertEqual(read_csv(reports.directory, "incomplete_times"), [])

    def test_failed_postcondition_and_query_exception_have_different_timing(self):
        for query_error in (True, False):
            with self.subTest(query_error=query_error), TemporaryDirectory() as directory:
                reports = Reports(Path(directory) / "times", [(1000, 1, "S1")])
                run = blank_attempt(1000, 1, "S1", 1, MASK_SEED)
                run["status"] = "committed"
                conn = MagicMock()
                conn.execute.return_value.fetchone.return_value = ({"passed": True},)
                t1 = ValueError("Контрольный отказ запроса T1") if query_error else {"passed": False}
                with patch.object(experiment, "read_expected", side_effect=(t1, {"passed": True}, {"passed": True})):
                    experiment.run_scenarios(conn, (1, [1], 2, [2], 3), run, reports)
                self.assertEqual((run["T1"], run["T2"], run["T3"]), ("FAIL", "PASS", "PASS"))
                reports.attempt(run)
                self.assertEqual(read_csv(reports.directory, "summary")[0]["scenarios_n"], "0" if query_error else "1")
                issues = read_csv(reports.directory, "incomplete_times")
                if query_error:
                    self.assertEqual([(x["interval"], x["reason"]) for x in issues],
                                     [("scenarios_duration_s", "scenario_query_error")])
                    self.assertEqual(run["scenarios_duration_s"], NA)
                else:
                    self.assertIsInstance(run["scenarios_duration_s"], float)
                    self.assertEqual(issues, [])


@unittest.skipUnless(os.environ.get("MASK_TEST_POSTGRES") == "1", "Требуется подключение к PostgreSQL")
class ReviewPostgreSQLTests(unittest.TestCase):
    def test_reference_cleanup_retains_rows_and_records_each_failure(self):
        db = experiment.db
        for status in ("normal", "cleanup", "both"):
            with self.subTest(status=status), TemporaryDirectory() as directory:
                output = Path(directory) / "pilot"
                load, drop, baseline = db.load, db.drop_schema, experiment.baseline
                references = []

                def observe_load(conn, schema, size, reference_schema=None, **kwargs):
                    if reference_schema is None:
                        references.append(schema)
                    return load(conn, schema, size, reference_schema, **kwargs)

                def observe_drop(conn, schema):
                    if schema in references:
                        self.assertEqual(len(read_csv(output, "runs")), 0 if status == "both" else 3)
                        if status != "normal":
                            raise db.psycopg.errors.InsufficientPrivilege("Контрольный отказ DROP SCHEMA")
                    return drop(conn, schema)

                def observe_baseline(conn, schema, *args, **kwargs):
                    if status == "both" and schema in references:
                        raise db.BaselineError("Контрольный отказ исходной проверки")
                    return baseline(conn, schema, *args, **kwargs)

                try:
                    with patch.object(experiment, "RESULTS_ROOT", output.parent.resolve()), \
                            patch.object(db, "load", side_effect=observe_load), patch.object(db, "drop_schema", side_effect=observe_drop), \
                            patch.object(experiment, "baseline", side_effect=observe_baseline):
                        code = experiment.main(["pilot", "--out", str(output)])
                    meta = json.loads((output / "metadata.json").read_text(encoding="utf-8"))
                    self.assertEqual(code, 0 if status == "normal" else 1)
                    self.assertEqual(meta["matrix_status"], "complete" if status == "normal" else "incomplete")
                    self.assertEqual(meta["outcome_status"], "incomplete" if status == "both" else "complete")
                    self.assertEqual(len(read_csv(output, "runs")), 0 if status == "both" else 3)
                    errors = read_csv(output, "errors")
                    expected = {"normal": [], "cleanup": ["reference_cleanup"], "both": ["reference", "reference_cleanup"]}
                    self.assertEqual([r["stage"] for r in errors], expected[status])
                    if errors:
                        self.assertEqual(errors[-1]["SQLSTATE"], "42501")
                        self.assertIn("DROP SCHEMA", errors[-1]["diagnostic"])
                    with db.connect() as conn:
                        present = conn.execute("SELECT to_regnamespace(%s)", (references[0],)).fetchone()[0]
                        self.assertEqual(present is None, status == "normal")
                finally:
                    if status != "normal" and references:
                        with db.connect() as conn:
                            drop(conn, references[0])

    def test_exhausted_email_retries_include_preceding_rows(self):
        db = experiment.db
        manifest = json.loads((db.dataset_dir(1000) / "manifest.json").read_text(encoding="utf-8"))
        with TemporaryDirectory() as directory, db.isolated_copy(1000) as (conn, reference):
            fixture = conn.execute("SELECT * FROM pg_temp.scenario_fixture()").fetchone()
            row_id, old_email = conn.execute(f"SELECT id, email FROM {reference}.customers ORDER BY id LIMIT 1").fetchone()
            chosen = "client112233445@mask.invalid"
            reports = Reports(Path(directory) / "email", [(1000, 1, "S2")])
            run = blank_attempt(1000, 1, "S2", 1, MASK_SEED)

            def generate_email(customer_id, attempt):
                return old_email if customer_id == row_id and attempt == 0 else chosen

            with patch.object(Policy, "email", side_effect=generate_email) as candidate:
                experiment.run_attempt(run, reports, Policy(MASK_SEED), reference, manifest, fixture)
            self.assertEqual(candidate.call_count, 18)
            self.assertEqual(run["email_retries"], 16)
            self.assertEqual((run["status"], run["error_class"], run["rollback"]),
                             ("mask_failed", "CandidateExhausted", "verified"))

    def test_real_lost_repair_connection_keeps_both_incomplete_times_out(self):
        db = experiment.db
        with TemporaryDirectory() as directory, db.isolated_copy(1000) as (conn, reference):
            manifest = json.loads((db.dataset_dir(1000) / "manifest.json").read_text(encoding="utf-8"))
            fixture = conn.execute("SELECT * FROM pg_temp.scenario_fixture()").fetchone()
            reports = Reports(Path(directory) / "repair", [(1000, 1, "S2"), (1000, 1, "S2R")])

            def disconnect(connection, schema, parent_schema, changes):
                connection.execute(f"UPDATE {schema}.customers SET age_years = age_years + 1 WHERE id = 1")
                changes.append(("I5", "customers", 1, "age_years"))
                connection.close()
                raise db.psycopg.OperationalError("Контрольный обрыв соединения после записи")

            with patch("experiment_repair.apply_repair", side_effect=disconnect):
                experiment.run_dataset(1000, reports, Policy(MASK_SEED), reference, manifest, fixture)
            parent, child = reports.rows
            self.assertEqual((child["status"], child["rollback"], child["repair_cells_committed"]),
                             ("mask_failed", "verified", 0))
            self.assertEqual((child["repair_duration_s"], child["mask_duration_s"]), (NA, NA))
            self.assertEqual(child["s2_duration_s"], parent["mask_duration_s"])
            self.assertEqual([(r["interval"], r["reason"]) for r in read_csv(reports.directory, "incomplete_times")], [
                ("repair_duration_s", "transaction_end_unacknowledged"), ("mask_duration_s", "incomplete_component"),
            ])
            result = read_csv(reports.directory, "summary")[-1]
            self.assertEqual((result["repair_n"], result["failed_mask_n"]), ("0", "0"))
