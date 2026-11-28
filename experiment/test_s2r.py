"""Проверки отдельной стадии восстановления S2R."""

import csv
import json
import os
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from experiment_reports import NA, Reports, blank_attempt, execution_matrix
from masking_policy import MASK_SEED, Policy


class PairPlanTests(unittest.TestCase):
    def test_extended_plan_pairs_each_parent_without_reordering_core(self):
        core = list(execution_matrix((1000, 10000), 3))
        extended = list(execution_matrix((1000, 10000), 3, with_s2r=True))
        self.assertEqual([item for item in extended if item[2] != "S2R"], core)
        self.assertEqual(len(extended), 24)
        for index, (size, repeat, strategy) in enumerate(extended):
            if strategy == "S2R":
                self.assertIn((size, repeat, "S2"), extended[:index])
                child = blank_attempt(size, repeat, strategy, index + 1, MASK_SEED)
                self.assertEqual(child["parent_s2_run_id"], f"{size}-r{repeat:02d}-S2")
                self.assertEqual(child["repair_duration_s"], NA)


def read_csv(reports, name):
    with (reports.directory / f"{name}.csv").open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


@unittest.skipUnless(os.environ.get("MASK_TEST_POSTGRES") == "1", "Требуется подключение к PostgreSQL")
class S2RPostgreSQLTests(unittest.TestCase):
    def test_all_rules_restore_known_values_and_measure_boundaries(self):
        from experiment_db import in_schema, invariant_summary, isolated_copy
        from experiment_repair import apply_repair, effects

        with isolated_copy(1000) as (source, reference):
            source.execute(in_schema("""
                TRUNCATE public.customers, public.accounts, public.orders, public.payments, public.transactions;
                INSERT INTO public.customers VALUES (1, 'Имя', 'source@example.com', '+79000000000', '2000-02-29', 25);
                INSERT INTO public.accounts VALUES
                    (1, 1, '2020-01-05', 0.10, 0.08), (2, 1, '2020-01-01', 0.11, 0.11);
                INSERT INTO public.orders VALUES
                    (1, 1, '2020-01-05', '2020-01-05', 'paid_closed', 0.03),
                    (2, 1, '2020-02-01', '2020-02-01', 'closed', 0.50),
                    (3, 1, '2020-02-01', '2020-02-01', 'paid_closed', 0.00),
                    (4, 1, '2020-02-01', NULL, 'open', 0.01);
                INSERT INTO public.payments VALUES
                    (1, 1, 0.01, 'posted'), (2, 1, 0.02, 'posted'), (3, 1, 9.99, 'pending');
                INSERT INTO public.transactions VALUES
                    (1, 1, '2020-01-05 00:00:00+00', 0.02, 'posted'),
                    (2, 1, '2020-01-06 00:00:00+00', -0.04, 'posted'),
                    (3, 1, '2020-01-03 00:00:00+00', 9.99, 'cancelled');
            """, reference))
            with isolated_copy(1000, reference) as (before, parent):
                before.execute(in_schema("""
                    UPDATE public.customers SET age_years = 24 WHERE id = 1;
                    UPDATE public.orders SET closed_at = '2020-01-04', total = 0.40 WHERE id = 1;
                    UPDATE public.orders SET closed_at = NULL WHERE id = 2;
                    UPDATE public.orders SET total = 0.40 WHERE id = 3;
                    UPDATE public.transactions SET occurred_at = '2020-01-04 23:59:59.99+00' WHERE id = 1;
                    UPDATE public.accounts SET balance = 0.99 WHERE id = 1;
                """, parent))
                with isolated_copy(1000, parent, copy_sequences=True) as (conn, schema):
                    changes = []
                    with conn.transaction():
                        apply_repair(conn, schema, parent, changes)
                    self.assertCountEqual(changes, [
                        ("I3", "orders", 2, "closed_at"), ("I1", "orders", 1, "closed_at"),
                        ("I4", "transactions", 1, "occurred_at"), ("I5", "customers", 1, "age_years"),
                        ("I2", "orders", 1, "total"), ("I2", "orders", 3, "total"),
                        ("I6", "accounts", 1, "balance"),
                    ])
                    self.assertTrue(all(row[3] == 0 for row in invariant_summary(conn, schema)))
                    self.assertEqual(conn.execute(f"SELECT total FROM {schema}.orders ORDER BY id").fetchall(),
                                     [(Decimal(x),) for x in ("0.03", "0.50", "0.00", "0.01")])
                    self.assertEqual(conn.execute(f"SELECT balance FROM {schema}.accounts ORDER BY id").fetchall(),
                                     [(Decimal("0.08"),), (Decimal("0.11"),)])
                    self.assertEqual(effects(conn, schema, parent, reference), (7, 31, {"I1": (1, 3, 2), "I4": (0, 1, 1)}))
                    clean_changes = []
                    with conn.transaction():
                        apply_repair(conn, schema, schema, clean_changes)
                    self.assertEqual(clean_changes, [])

    def test_pair_repairs_pre_t3_snapshot_after_parent_and_scheduled_scenarios(self):
        from experiment_db import check_difference, dataset_dir, isolated_copy
        from experiment_mask import mask
        from experiment_repair import apply_repair
        from masking_experiment import run_dataset, run_scenarios

        with TemporaryDirectory() as directory, isolated_copy(1000) as (conn, reference):
            manifest = json.loads((dataset_dir(1000) / "manifest.json").read_text(encoding="utf-8"))
            fixture = conn.execute("SELECT * FROM pg_temp.scenario_fixture()").fetchone()
            reports = Reports(Path(directory) / "pair", [(1000, 1, "S2"), (1000, 1, "S3"), (1000, 1, "S2R")])
            finished_scenarios = []
            parent_schemas = []
            snapshots = []

            def stamp_mask(conn, schema, strategy, policy, run):
                mask(conn, schema, strategy, policy, run)
                if strategy == "S2":
                    parent_schemas.append(schema)
                    conn.execute(f"UPDATE {schema}.customers SET full_name = 'Клиент для проверки пары' WHERE id = 1")
                    conn.execute("SELECT setval(%s::regclass, 9000, false)", (f"{schema}.transactions_id_seq",))

            def observe_scenarios(conn, fixture, run, reports):
                run_scenarios(conn, fixture, run, reports)
                finished_scenarios.append(run["strategy"])
                if run["strategy"] == "S2":
                    sequence = f"{parent_schemas[0]}.transactions_id_seq"
                    self.assertEqual(conn.execute(f"SELECT last_value, is_called FROM {sequence}").fetchone(), (9000, True))

            def inspect_repair(conn, schema, parent_schema, changes):
                self.assertEqual(finished_scenarios, ["S2", "S3"])
                self.assertNotEqual(parent_schema, parent_schemas[0])
                snapshots.append(parent_schema)
                self.assertFalse(check_difference(conn, schema, parent_schema, compare_all=True))
                for current in (schema, parent_schema):
                    self.assertEqual(conn.execute(f"SELECT last_value, is_called FROM {current}.transactions_id_seq").fetchone(),
                                     (9000, False))
                self.assertEqual(conn.execute(f"SELECT full_name FROM {schema}.customers WHERE id = 1").fetchone()[0],
                                 "Клиент для проверки пары")
                return apply_repair(conn, schema, parent_schema, changes)

            with patch("masking_experiment.mask", side_effect=stamp_mask), \
                    patch("masking_experiment.run_scenarios", side_effect=observe_scenarios), \
                    patch("experiment_repair.apply_repair", side_effect=inspect_repair) as applied:
                run_dataset(1000, reports, Policy(MASK_SEED), reference, manifest, fixture)
            self.assertEqual(applied.call_count, 1)
            parent, _, child = reports.rows
            self.assertIsNone(conn.execute("SELECT to_regnamespace(%s)", (snapshots[0],)).fetchone()[0])
            rows = read_csv(reports, "runs")
            self.assertEqual([r["strategy"] for r in rows], ["S2", "S3", "S2R"])
            self.assertEqual(child["parent_s2_run_id"], parent["run_id"])
            self.assertEqual((parent["semantics"], child["semantics"], child["success"]), ("FAIL", "PASS", "PASS"))
            self.assertEqual(child["s2_duration_s"], parent["mask_duration_s"])
            self.assertEqual(child["mask_duration_s"], round(child["s2_duration_s"] + child["repair_duration_s"], 9))
            self.assertEqual(child["repair_cells_committed"], len(read_csv(reports, "repair_log")))

    def test_failed_or_structurally_invalid_parent_blocks_repair(self):
        from experiment_db import dataset_dir, isolated_copy
        from experiment_mask import mask
        from masking_experiment import run_dataset

        with TemporaryDirectory() as directory, isolated_copy(1000) as (conn, reference):
            manifest = json.loads((dataset_dir(1000) / "manifest.json").read_text(encoding="utf-8"))
            fixture = conn.execute("SELECT * FROM pg_temp.scenario_fixture()").fetchone()
            for parent_fails, reason in ((True, "parent_unavailable"), (False, "parent_structure_not_passed")):
                with self.subTest(reason=reason):
                    reports = Reports(Path(directory) / reason, [(1000, 1, "S2"), (1000, 1, "S2R")])

                    def faulty_mask(conn, schema, strategy, policy, run):
                        mask(conn, schema, strategy, policy, run)
                        if parent_fails:
                            raise RuntimeError("Контрольный отказ S2")
                        conn.execute(f"UPDATE {schema}.customers SET phone = 'нет' WHERE id = 1")

                    with patch("masking_experiment.mask", side_effect=faulty_mask), \
                            patch("masking_experiment.RepairSnapshot.capture") as capture, \
                            patch("experiment_repair.apply_repair") as skipped:
                        run_dataset(1000, reports, Policy(MASK_SEED), reference, manifest, fixture)
                    parent, child = reports.rows
                    capture.assert_not_called()
                    skipped.assert_not_called()
                    self.assertEqual(child["parent_s2_run_id"], parent["run_id"])
                    self.assertEqual((child["status"], child["repair_block_reason"]), ("blocked", reason))
                    self.assertEqual(child["s2_duration_s"], parent["mask_duration_s"])
                    for field in ("mask_duration_s", "repair_duration_s", "validation_duration_s", "policy_status",
                                  "coverage", "T3", "repair_cells_committed"):
                        self.assertEqual(child[field], NA)

    def test_sql_error_or_residual_rule_rolls_back_all_repair_changes(self):
        from experiment_db import dataset_dir, isolated_copy
        from experiment_repair import apply_repair
        from masking_experiment import run_dataset

        with TemporaryDirectory() as directory, isolated_copy(1000) as (conn, reference):
            manifest = json.loads((dataset_dir(1000) / "manifest.json").read_text(encoding="utf-8"))
            fixture = conn.execute("SELECT * FROM pg_temp.scenario_fixture()").fetchone()
            for sql_error in (True, False):
                with self.subTest(sql_error=sql_error):
                    reports = Reports(Path(directory) / str(sql_error), [(1000, 1, "S2"), (1000, 1, "S2R")])
                    snapshots = []

                    def faulty_repair(conn, schema, parent_schema, changes):
                        snapshots.append(parent_schema)
                        trigger_body = "NEW.initial_balance := -1; RETURN NEW;" if sql_error else "RETURN NULL;"
                        conn.execute(f"""
                            CREATE FUNCTION {schema}.reject_account_repair() RETURNS trigger
                            LANGUAGE plpgsql AS $$ BEGIN {trigger_body} END; $$;
                            CREATE TRIGGER reject_account_repair BEFORE UPDATE ON {schema}.accounts
                            FOR EACH ROW EXECUTE FUNCTION {schema}.reject_account_repair();
                        """)
                        apply_repair(conn, schema, parent_schema, changes)

                    with patch("experiment_repair.apply_repair", side_effect=faulty_repair):
                        run_dataset(1000, reports, Policy(MASK_SEED), reference, manifest, fixture)
                    parent, child = reports.rows
                    self.assertIsNone(conn.execute("SELECT to_regnamespace(%s)", (snapshots[0],)).fetchone()[0])
                    self.assertEqual((parent["status"], child["status"], child["rollback"]),
                                     ("committed", "mask_failed", "verified"))
                    self.assertEqual(child["SQLSTATE"], "23514" if sql_error else NA)
                    self.assertEqual(child["error_class"], "CheckViolation" if sql_error else "RepairRejected")
                    self.assertGreater(child["repair_cells_rolled_back"], 0)
                    self.assertEqual(child["repair_cells_committed"], 0)
                    self.assertEqual(read_csv(reports, "repair_log"), [])
                    self.assertEqual((child["policy_status"], child["coverage"], child["T3"]), (NA, NA, NA))
                    residual = [row for row in read_csv(reports, "violations") if row["stage"] == "precommit"]
                    self.assertEqual({row["invariant_id"] for row in residual}, set() if sql_error else {"I6"})

    def test_committed_clean_parent_records_zero_repairs(self):
        from experiment_db import dataset_dir, isolated_copy
        from experiment_mask import mask
        from masking_experiment import run_dataset

        with TemporaryDirectory() as directory, isolated_copy(1000) as (conn, reference):
            manifest = json.loads((dataset_dir(1000) / "manifest.json").read_text(encoding="utf-8"))
            fixture = conn.execute("SELECT * FROM pg_temp.scenario_fixture()").fetchone()
            reports = Reports(Path(directory) / "clean", [(1000, 1, "S2"), (1000, 1, "S2R")])

            def clean_mask(conn, schema, strategy, policy, run):
                mask(conn, schema, "S3", policy, run)

            with patch("masking_experiment.mask", side_effect=clean_mask):
                run_dataset(1000, reports, Policy(MASK_SEED), reference, manifest, fixture)
            parent, child = reports.rows
            self.assertEqual(parent["semantics"], "PASS")
            self.assertEqual((child["status"], child["success"], child["repair_cells_committed"]), ("committed", "PASS", 0))
            self.assertEqual(read_csv(reports, "repair_log"), [])

    def test_a_separate_parent_semantic_check_error_does_not_block_repair(self):
        from experiment_db import dataset_dir, invariant_summary, isolated_copy
        from masking_experiment import run_dataset

        with TemporaryDirectory() as directory, isolated_copy(1000) as (conn, reference):
            manifest = json.loads((dataset_dir(1000) / "manifest.json").read_text(encoding="utf-8"))
            fixture = conn.execute("SELECT * FROM pg_temp.scenario_fixture()").fetchone()
            reports = Reports(Path(directory) / "no-semantic-report", [(1000, 1, "S2"), (1000, 1, "S2R")])
            checked = []

            def faulty_summary(conn, schema):
                checked.append(schema)
                if len(checked) == 2:
                    raise ValueError("Контрольный отказ сводки I1–I6 у зафиксированного S2")
                return invariant_summary(conn, schema)

            with patch("experiment_db.invariant_summary", side_effect=faulty_summary):
                run_dataset(1000, reports, Policy(MASK_SEED), reference, manifest, fixture)
            parent, child = reports.rows
            self.assertEqual((parent["status"], parent["structure"], parent["semantics"]), ("committed", "PASS", NA))
            self.assertEqual(parent["error_stage"], "validation")
            self.assertEqual((child["status"], child["success"]), ("committed", "PASS"))
