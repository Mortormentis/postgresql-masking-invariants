"""Загрузка параметров подключения libpq из локального файла."""

import os


PG_KEYS = frozenset(("PGHOST", "PGPORT", "PGDATABASE", "PGUSER", "PGPASSWORD", "PGPASSFILE", "PGSSLMODE"))


class ConfigError(ValueError):
    """Ошибка чтения или разбора файла настроек."""


def load_pg_env(path):
    """Добавляет параметры из .env, отсутствующие в окружении процесса."""
    try:
        contents = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return
    except (OSError, UnicodeError):
        raise ConfigError("Не удалось прочитать .env с параметрами PostgreSQL.") from None

    settings = {}
    for number, line in enumerate(contents.split("\n"), 1):
        key, separator, value = line.partition("=")
        fields = key.split(maxsplit=1)
        if not fields or fields[0] not in PG_KEYS:
            continue
        if not separator or key != fields[0] or "\0" in value:
            raise ConfigError(f"Некорректная запись {fields[0]} в .env, строка {number}. Ожидается KEY=value.")
        settings[key] = value

    try:
        for key, value in settings.items():
            os.environ.setdefault(key, value)
    except (OSError, ValueError):
        raise ConfigError("Не удалось применить параметры подключения из .env.") from None
