"""Проверки загрузки локальных параметров подключения в CLI."""

import io
import os
import runpy
import traceback
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import masking_experiment as experiment


SECRET_MARKER = "test-dotenv-secret-92841"
PASSWORD = f" {SECRET_MARKER}#='\"= пароль "
HOST_MARKER = "test-dotenv-host-92841"


class DotenvCliTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.implementation = self.root / "MethodImplementation"
        self.implementation.mkdir()
        self.dotenv = self.implementation / ".env"
        self.output = self.implementation / "results" / "test-run"
        self.cli = Path(experiment.__file__).resolve()
        self.enterContext(patch.object(experiment, "__file__", str(self.implementation / self.cli.name)))
        self.enterContext(patch.object(experiment, "RESULTS_ROOT", self.output.parent))
        environment = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
        self.enterContext(patch.dict(os.environ, environment, clear=True))
        self.stdout = self.enterContext(redirect_stdout(io.StringIO()))
        self.stderr = self.enterContext(redirect_stderr(io.StringIO()))
        self.connect = Mock(side_effect=RuntimeError(f"Отказ подключения: {HOST_MARKER}, {PASSWORD!r}"))
        self.enterContext(patch.object(experiment, "db", SimpleNamespace(
            connect=self.connect, psycopg=SimpleNamespace(__version__="test"), BaselineError=type("BaselineError", (Exception,), {}),
        )))
        self.enterContext(patch.object(experiment, "repair", SimpleNamespace(
            RepairRejected=type("RepairRejected", (Exception,), {}),
        ), create=True))

    def run_cli(self, mode="pilot"):
        return experiment.main([mode, "--out", str(self.output)])

    def assert_no_config_values(self):
        contents = [self.stdout.getvalue(), self.stderr.getvalue()]
        contents.extend(path.read_text(encoding="utf-8") for path in self.output.glob("*") if path.is_file())
        for marker in (SECRET_MARKER, HOST_MARKER):
            self.assertFalse(any(marker in source for source in contents), "Значение настройки попало в вывод или отчёт")

    def test_missing_file_preserves_environment_and_libpq_defaults(self):
        os.environ["PGUSER"] = "shell-role"
        os.environ["PGSERVICE"] = "shell-service"
        self.assertEqual(self.run_cli(), 1)
        self.connect.assert_called_once_with()
        self.assertEqual(os.environ["PGUSER"], "shell-role")
        self.assertEqual(os.environ["PGSERVICE"], "shell-service")
        self.assertFalse("PGHOST" in os.environ)

    def test_root_file_is_ignored_when_cli_file_is_missing(self):
        (self.root / ".env").write_text("PGHOST=другой_сервер\n", encoding="utf-8")
        self.assertEqual(self.run_cli(), 1)
        self.connect.assert_called_once_with()
        self.assertFalse("PGHOST" in os.environ)

    def test_cli_file_resolution_bom_crlf_allowlist_and_literal_values(self):
        self.dotenv.write_bytes((
            f"  # Комментарий\r\n\r\nPGHOST={HOST_MARKER}\r\nPGPORT=5439\r\nPGDATABASE=тест\r\n"
            f"PGUSER=role\r\nPGPASSWORD={PASSWORD}\r\nPGPASSFILE=C:\\локальные данные\\pgpass.conf\r\n"
            "PGSSLMODE=require\r\nPGSERVICE=ignore\r\nPGOPTIONS=ignore\r\nOTHER_KEY=ignore\r\n"
        ).encode("utf-8-sig"))
        other_directory = self.root / "elsewhere"
        other_directory.mkdir()
        db_directory = self.implementation / "db"
        db_directory.mkdir()
        for directory in (self.root, db_directory, other_directory):
            (directory / ".env").write_text("PGHOST ошибочная запись\n", encoding="utf-8")
        with chdir(other_directory):
            self.assertEqual(self.run_cli(), 1)
        expected = {
            "PGHOST": HOST_MARKER, "PGPORT": "5439", "PGDATABASE": "тест", "PGUSER": "role",
            "PGPASSWORD": PASSWORD, "PGPASSFILE": r"C:\локальные данные\pgpass.conf", "PGSSLMODE": "require",
        }
        self.assertTrue(all(os.environ.get(key) == value for key, value in expected.items()),
                        "CLI должен загрузить параметры из файла рядом со скриптом и сохранить значения буквально")
        self.assertTrue({"PGSERVICE", "PGOPTIONS", "OTHER_KEY"}.isdisjoint(os.environ))
        self.assert_no_config_values()

    def test_explicit_environment_including_empty_values_takes_precedence_in_all_modes(self):
        self.dotenv.write_text(f"PGHOST={HOST_MARKER}\nPGUSER=file-role\nPGPASSWORD={PASSWORD}\n", encoding="utf-8")
        for mode in ("pilot", "full", "shift-control"):
            with self.subTest(mode=mode), patch.dict(os.environ, {"PGUSER": "shell-role", "PGPASSWORD": ""}):
                self.output = self.output.parent / mode
                seen_settings = []

                def fail_connection():
                    seen_settings.append(tuple(os.environ.get(key) for key in ("PGHOST", "PGUSER", "PGPASSWORD")))
                    raise RuntimeError(f"Отказ подключения: {HOST_MARKER}")

                self.connect.side_effect = fail_connection
                self.connect.reset_mock()
                self.assertEqual(self.run_cli(mode), 1)
                self.connect.assert_called_once_with()
                self.assertTrue(seen_settings == [(HOST_MARKER, "shell-role", "")],
                                "До подключения загружаются только отсутствующие параметры")
                self.assertIn("Подключение к PostgreSQL", self.stdout.getvalue())
                self.assert_no_config_values()

    def test_malformed_file_exits_before_loading_values_or_creating_reports(self):
        for form, bad_line in (("без знака равенства", f"PGPASSWORD {PASSWORD}"),
                               ("пробел в ключе", f"PGPASSWORD ={PASSWORD}"),
                               ("нулевой символ", f"PGPASSWORD={PASSWORD}\0")):
            with self.subTest(form=form):
                self.dotenv.write_text(f"PGHOST={HOST_MARKER}\n{bad_line}\n", encoding="utf-8")
                self.assertEqual(self.run_cli(), 2)
                self.assertIn("PGPASSWORD", self.stderr.getvalue())
                self.assertIn("2", self.stderr.getvalue())
                self.assertFalse("PGHOST" in os.environ)
                self.assertFalse(self.output.parent.exists())
                self.connect.assert_not_called()
                self.assert_no_config_values()

    def test_unreadable_or_invalid_utf8_file_exits_without_reports(self):
        self.dotenv.mkdir()
        self.assertEqual(self.run_cli(), 2)
        self.dotenv.rmdir()
        self.dotenv.write_bytes(f"PGPASSWORD={PASSWORD}".encode("utf-8") + b"\xff")
        self.assertEqual(self.run_cli(), 2)
        self.assertIn("прочитать .env", self.stderr.getvalue())
        self.assertFalse(self.output.parent.exists())
        self.connect.assert_not_called()
        self.assert_no_config_values()

    def test_help_and_invalid_arguments_do_not_load_configuration(self):
        self.dotenv.write_text(f"PGHOST={HOST_MARKER}\nPGPASSWORD {PASSWORD}", encoding="utf-8")
        for arguments, status in ((["--help"], 0), (["pilot"], 2)):
            with self.subTest(arguments=arguments), self.assertRaises(SystemExit) as caught:
                experiment.main(arguments)
            self.assertEqual(caught.exception.code, status)
        self.assertFalse("PGHOST" in os.environ)
        self.assertNotIn(".env", self.stderr.getvalue())
        self.assertFalse(self.output.parent.exists())
        self.connect.assert_not_called()

    def test_import_does_not_load_configuration(self):
        with patch.object(Path, "read_text", side_effect=AssertionError("При импорте чтение настроек не требуется")):
            runpy.run_path(str(self.cli))
        self.connect.assert_not_called()


@unittest.skipIf(experiment.db is None, "Требуется драйвер PostgreSQL")
class ConnectionErrorTests(unittest.TestCase):
    def test_later_connections_do_not_expose_driver_diagnostics_or_traceback(self):
        db = experiment.db
        failure = db.psycopg.OperationalError(f"Отказ подключения: {HOST_MARKER}, {PASSWORD!r}")
        with patch.object(db.psycopg, "connect", side_effect=failure), self.assertRaises(Exception) as caught:
            db.connect()
        formatted = "".join(traceback.format_exception(caught.exception))
        self.assertFalse(SECRET_MARKER in formatted or HOST_MARKER in formatted,
                         "Ошибка драйвера содержит данные подключения")


if __name__ == "__main__":
    unittest.main()
