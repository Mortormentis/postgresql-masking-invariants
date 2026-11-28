"""Детерминированная политика кандидатов для всех трёх стратегий."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from hashlib import blake2b


MASK_SEED = 20261124
DATA_SEED = 42
AGE_AS_OF = date(2026, 1, 1)
EMAIL_ATTEMPT_LIMIT = 16
EMAIL_SPACE = 10**9
CENT = Decimal("0.01")
MONEY_MAX = Decimal("999999999999.99")
BIRTH_RANGE = (date(1940, 1, 1), date(2007, 12, 31))
DATE_RANGE = (date(2015, 1, 1), date(2026, 10, 31))
INSTANT_START = datetime(2015, 1, 1, tzinfo=UTC)
INSTANT_END = datetime(2026, 10, 31, 23, 59, 59, tzinfo=UTC)
SHIFT_DAYS = 365
SHIFT_ARMS = ("S3", "S3-independent")
CONTACT_FORMATS = {"customers.full_name": ("Клиент Тестовый ", 12), "customers.phone": ("+7000", 7)}
REQUIRED_CHANGES = {"customers": ("full_name", "email", "phone")}
SHIFTED_FIELDS = {"accounts": ("opened_at",), "orders": ("opened_at", "closed_at"),
                  "transactions": ("occurred_at",)}

TARGETS = {
    "customers": ("full_name", "email", "phone", "birth_date", "age_years"),
    "accounts": ("opened_at", "initial_balance", "balance"),
    "orders": ("opened_at", "closed_at", "total"),
    "payments": ("amount",),
    "transactions": ("occurred_at", "amount"),
}
PRESERVED = {
    "customers": (), "accounts": ("customer_id",),
    "orders": ("customer_id", "status"), "payments": ("order_id", "status"),
    "transactions": ("account_id", "status"),
}
MONEY_MILLS = {
    "accounts.initial_balance": (0, 10_000_000),
    "accounts.balance": (-2_000_000, 20_000_000),
    "orders.total": (0, 20_000_000),
    "payments.amount": (0, 5_000_000),
    "transactions.amount": (-2_000_000, 2_000_000),
}
S3_RULES = {
    "I1": "Единый ненулевой сдвиг дат заказа в целых днях.",
    "I2": "Итог paid_closed из записанных платежей posted, пустая сумма равна нулю.",
    "I4": "Единый ненулевой сдвиг даты счёта и времени его операций в днях UTC.",
    "I5": "Полные годы на 2026-01-01 по новой дате рождения.",
    "I6": "Начальный остаток плюс записанные операции posted со знаком.",
}


class CandidateExhausted(ValueError):
    """Исчерпан лимит подбора email."""

    def __init__(self, message, retries):
        super().__init__(message)
        self.retries = retries


class InfeasibleShift(ValueError):
    """Все общие ненулевые сдвиги группы выходят за допустимые границы."""


def round_money(amount):
    """Округляет до копейки, при равенстве расстояний от нуля."""
    return amount.quantize(CENT, rounding=ROUND_HALF_UP)


def completed_years(birth, as_of=AGE_AS_OF):
    """29 февраля в невисокосный год наступает после 28 февраля."""
    return as_of.year - birth.year - ((as_of.month, as_of.day) < (birth.month, birth.day))


def feasible_shift_bounds(table, row_id, dates, instants=()):
    """Возвращает границы допустимых целых дней. Ноль пропускается при выборе."""
    low, high = -SHIFT_DAYS, SHIFT_DAYS
    values = [(value, *DATE_RANGE) for value in dates if value is not None]
    values.extend((value.astimezone(UTC), INSTANT_START, INSTANT_END) for value in instants)
    for value, start, end in values:
        # days округляет вниз. Смена знака округляет нижнюю границу вверх.
        low = max(low, -(value - start).days)
        high = min(high, (end - value).days)
    if high - low + 1 <= (low <= 0 <= high):
        raise InfeasibleShift(
            f"Группа {table}, id={row_id} — допустимый ненулевой сдвиг отсутствует "
            f"(целые границы от {low} до {high} дней)."
        )
    return low, high


class Policy:
    email_attempt_limit = EMAIL_ATTEMPT_LIMIT

    def __init__(self, seed):
        self.seed = seed

    def integer(self, field, row_id, low, high, attempt=0):
        """Выбирает число в замкнутом диапазоне по ключу одной ячейки."""
        key = f"{self.seed}|{field}|{row_id}|{attempt}".encode("ascii")
        value = int.from_bytes(blake2b(key, digest_size=16).digest(), "big")
        return low + value % (high - low + 1)

    def email(self, row_id, attempt):
        number = self.integer("customers.email", row_id, 0, EMAIL_SPACE - 1, attempt)
        return f"client{number:09d}@mask.invalid"

    def select_email(self, row_id, occupied, *, source=None):
        """Возвращает кандидат и число повторных попыток для этой строки."""
        for attempt in range(self.email_attempt_limit):
            candidate = self.email(row_id, attempt)
            if candidate != source and (occupied is None or candidate not in occupied):
                if occupied is not None:
                    occupied.add(candidate)
                return candidate, attempt
        raise CandidateExhausted(
            f"Клиент {row_id} — исчерпаны {self.email_attempt_limit} попыток подбора email.",
            self.email_attempt_limit - 1,
        )

    def candidate(self, field, row_id, *, source=None):
        if field in MONEY_MILLS:
            low, high = MONEY_MILLS[field]
            return round_money(Decimal(self.integer(field, row_id, low, high)).scaleb(-3))
        if field in CONTACT_FORMATS:
            prefix, digits = CONTACT_FORMATS[field]
            space = 10**digits
            number = self.integer(field, row_id, 0, space - 1)
            candidate = f"{prefix}{number:0{digits}d}"
            if candidate == source:
                number = (number + 1) % space
                candidate = f"{prefix}{number:0{digits}d}"
            return candidate
        if field == "customers.age_years":
            return self.integer(field, row_id, 18, 86)
        if field == "transactions.occurred_at":
            seconds = (INSTANT_END - INSTANT_START) // timedelta(seconds=1)
            return INSTANT_START + timedelta(seconds=self.integer(field, row_id, 0, seconds))
        if field == "customers.birth_date":
            start, end = BIRTH_RANGE
        elif field in ("accounts.opened_at", "orders.opened_at", "orders.closed_at"):
            start, end = DATE_RANGE
        else:
            raise KeyError(f"Неизвестное целевое поле: {field}")
        return start + timedelta(days=self.integer(field, row_id, 0, (end - start).days))

    def shift(self, table, row_id, dates, instants=()):
        """Выбирает целый ненулевой сдвиг из пересечения границ исходной группы."""
        return self.draw_shift(table, row_id, feasible_shift_bounds(table, row_id, dates, instants))

    def draw_shift(self, key, row_id, bounds):
        """Выбирает по ключу индекс среди допустимых дней группы."""
        low, high = bounds
        contains_zero = low <= 0 <= high
        count = high - low + 1 - contains_zero
        days = low + self.integer(f"{key}.shift_days", row_id, 0, count - 1)
        return timedelta(days=days + (contains_zero and days >= 0))

    def describe(self):
        """Формирует машиночитаемую политику перед началом измерений."""
        return {
            "mask_seed": self.seed,
            "candidate_key": "BLAKE2b-128(seed|field|id|attempt), big-endian, остаток по размеру диапазона",
            "row_order": "id по возрастанию",
            "target_columns": TARGETS,
            "formats_and_ranges": {
                "customers.full_name": "Клиент Тестовый {12 десятичных цифр}",
                "customers.email": "client{9 десятичных цифр}@mask.invalid",
                "customers.phone": "+7000{7 десятичных цифр}",
                "customers.birth_date": [value.isoformat() for value in BIRTH_RANGE],
                "customers.age_years": [18, 86],
                "accounts.opened_at,orders.opened_at,orders.closed_at": [
                    value.isoformat() for value in DATE_RANGE
                ],
                "transactions.occurred_at": [INSTANT_START.isoformat(), INSTANT_END.isoformat()],
                "money_mills_inclusive": MONEY_MILLS,
                "money_rounding": "До 0.01, на середине от нуля. Хранение NUMERIC(14,2).",
            },
            "required_changes": REQUIRED_CHANGES,
            "s3_required_shifts": SHIFTED_FIELDS,
            "source_matches": ("Совпадения допустимы в остальных целевых полях. NULL в closed_at сохраняется. "
                               "При совпадении ФИО или телефона номер увеличивается на один по модулю диапазона. "
                               "Все стратегии отклоняют свой исходный email, S2/S3 также исключают все исходные "
                               "и уже выбранные email."),
            "email_attempt_limit_including_first": self.email_attempt_limit,
            "s3_shift_days": [[-SHIFT_DAYS, -1], [1, SHIFT_DAYS]],
            "s3_shift_selection": ("По исходным значениям всей группы пересекаются допустимые целые дни "
                                   "в пределах общих включительных границ. Для счетов учтены операции всех "
                                   "статусов и полное время в UTC. Ноль исключается. Индекс в упорядоченном "
                                   "списке выбирается по seed, ключу orders.shift_days или accounts.shift_days "
                                   "и id. Пустой список приводит к откату."),
            "s3_rules": S3_RULES,
            "s3_manual_rule_count": len(S3_RULES),
            "control_rule_I3": "Общая политика сохраняет заполненность closed_at во всех стратегиях.",
            "s3_year_reference": AGE_AS_OF.isoformat(),
        }
