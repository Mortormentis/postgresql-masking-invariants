#!/usr/bin/env python3
"""Generate reproducible, varied synthetic data for the PostgreSQL masking study.

Only the Python standard library is required. The script writes CSV files,
a manifest with diversity/validation statistics, and a psql loading script.
"""

from __future__ import annotations

import argparse
import csv
import json
import random
import re
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

GENERATOR_VERSION = "2.2.0"
AGE_AS_OF_DATE = date(2026, 1, 1)
DATA_SNAPSHOT_DATE = date(2026, 10, 31)
UTC = timezone.utc

# Synthetic local parts are distributed over familiar public mail providers
# to make the dataset look realistic. Do not send email to generated records:
# a randomly generated address can theoretically coincide with a real mailbox.
EMAIL_DOMAINS = [
    "gmail.com", "yandex.ru", "mail.ru", "outlook.com", "yahoo.com",
    "icloud.com", "rambler.ru", "proton.me", "hotmail.com", "live.com",
    "bk.ru", "ya.ru", "gmx.com",
]
EMAIL_WORDS = [
    "mail", "box", "hello", "contact", "client", "account", "profile",
    "office", "inbox", "user", "online", "service", "data", "info",
    "store", "team", "member", "desk", "support", "order", "billing",
    "archive", "cloud", "login", "market", "note", "fox", "river",
    "north", "green", "silver", "blue", "orbit", "pixel", "vector",
]
EMAIL_TAGS = [
    "work", "home", "main", "personal", "shop", "orders", "news",
    "notice", "backup", "extra", "web", "mobile", "account", "contact",
]

PHONE_COUNTRY_CODES = [
    "1", "7", "20", "27", "30", "31", "33", "34", "39", "41",
    "43", "44", "48", "49", "55", "61", "62", "63", "64", "65",
    "81", "82", "86", "90", "91", "971", "972", "995", "380",
]

MALE_FIRST_NAMES = [
    "Александр", "Алексей", "Андрей", "Антон", "Аркадий", "Артём",
    "Борис", "Вадим", "Валентин", "Валерий", "Василий", "Виктор",
    "Виталий", "Владимир", "Владислав", "Всеволод", "Геннадий",
    "Георгий", "Глеб", "Григорий", "Данила", "Даниил", "Денис",
    "Дмитрий", "Евгений", "Егор", "Иван", "Игнат", "Игорь", "Илья",
    "Кирилл", "Константин", "Лев", "Леонид", "Макар", "Максим",
    "Марат", "Марк", "Матвей", "Михаил", "Назар", "Никита", "Николай",
    "Олег", "Павел", "Пётр", "Ринат", "Роман", "Руслан", "Савелий",
    "Семён", "Сергей", "Станислав", "Степан", "Тимофей", "Фёдор",
    "Эдуард", "Юрий", "Ярослав", "Арсен", "Дамир", "Тимур", "Эмиль",
]
FEMALE_FIRST_NAMES = [
    "Александра", "Алёна", "Алина", "Алиса", "Алла", "Анастасия",
    "Ангелина", "Анна", "Антонина", "Валентина", "Валерия", "Варвара",
    "Вера", "Вероника", "Виктория", "Виолетта", "Галина", "Дарья",
    "Диана", "Ева", "Евгения", "Екатерина", "Елена", "Елизавета",
    "Жанна", "Злата", "Инна", "Ирина", "Кира", "Кристина", "Лариса",
    "Лидия", "Любовь", "Людмила", "Маргарита", "Марина", "Мария",
    "Милана", "Надежда", "Наталья", "Нина", "Оксана", "Олеся",
    "Ольга", "Полина", "Светлана", "София", "Таисия", "Тамара",
    "Татьяна", "Ульяна", "Юлия", "Яна", "Гульнара", "Динара",
    "Зарина", "Лейла", "Мадина", "Самира", "Элина", "Эмилия",
]
MALE_PATRONYMICS = [
    "Александрович", "Алексеевич", "Андреевич", "Антонович", "Борисович",
    "Вадимович", "Валерьевич", "Васильевич", "Викторович", "Витальевич",
    "Владимирович", "Владиславович", "Геннадьевич", "Георгиевич",
    "Глебович", "Григорьевич", "Данилович", "Денисович", "Дмитриевич",
    "Евгеньевич", "Егорович", "Иванович", "Игоревич", "Ильич",
    "Кириллович", "Константинович", "Леонидович", "Максимович",
    "Михайлович", "Николаевич", "Олегович", "Павлович", "Петрович",
    "Романович", "Русланович", "Сергеевич", "Станиславович", "Степанович",
    "Тимофеевич", "Юрьевич", "Ярославович",
]
FEMALE_PATRONYMICS = [
    "Александровна", "Алексеевна", "Андреевна", "Антоновна", "Борисовна",
    "Вадимовна", "Валерьевна", "Васильевна", "Викторовна", "Витальевна",
    "Владимировна", "Владиславовна", "Геннадьевна", "Георгиевна",
    "Глебовна", "Григорьевна", "Даниловна", "Денисовна", "Дмитриевна",
    "Евгеньевна", "Егоровна", "Ивановна", "Игоревна", "Ильинична",
    "Кирилловна", "Константиновна", "Леонидовна", "Максимовна",
    "Михайловна", "Николаевна", "Олеговна", "Павловна", "Петровна",
    "Романовна", "Руслановна", "Сергеевна", "Станиславовна", "Степановна",
    "Тимофеевна", "Юрьевна", "Ярославовна",
]
SURNAME_PAIRS = [
    ("Иванов", "Иванова"), ("Петров", "Петрова"), ("Смирнов", "Смирнова"),
    ("Соколов", "Соколова"), ("Кузнецов", "Кузнецова"), ("Попов", "Попова"),
    ("Васильев", "Васильева"), ("Михайлов", "Михайлова"), ("Новиков", "Новикова"),
    ("Фёдоров", "Фёдорова"), ("Морозов", "Морозова"), ("Волков", "Волкова"),
    ("Алексеев", "Алексеева"), ("Лебедев", "Лебедева"), ("Семёнов", "Семёнова"),
    ("Егоров", "Егорова"), ("Павлов", "Павлова"), ("Козлов", "Козлова"),
    ("Степанов", "Степанова"), ("Николаев", "Николаева"), ("Орлов", "Орлова"),
    ("Андреев", "Андреева"), ("Макаров", "Макарова"), ("Никитин", "Никитина"),
    ("Захаров", "Захарова"), ("Зайцев", "Зайцева"), ("Соловьёв", "Соловьёва"),
    ("Борисов", "Борисова"), ("Яковлев", "Яковлева"), ("Григорьев", "Григорьева"),
    ("Романов", "Романова"), ("Воробьёв", "Воробьёва"), ("Сергеев", "Сергеева"),
    ("Кузьмин", "Кузьмина"), ("Фролов", "Фролова"), ("Александров", "Александрова"),
    ("Дмитриев", "Дмитриева"), ("Королёв", "Королёва"), ("Гусев", "Гусева"),
    ("Киселёв", "Киселёва"), ("Ильин", "Ильина"), ("Максимов", "Максимова"),
    ("Поляков", "Полякова"), ("Сорокин", "Сорокина"), ("Виноградов", "Виноградова"),
    ("Ковалёв", "Ковалёва"), ("Белов", "Белова"), ("Медведев", "Медведева"),
    ("Антонов", "Антонова"), ("Тарасов", "Тарасова"), ("Жуков", "Жукова"),
    ("Баранов", "Баранова"), ("Филиппов", "Филиппова"), ("Комаров", "Комарова"),
    ("Давыдов", "Давыдова"), ("Беляев", "Беляева"), ("Герасимов", "Герасимова"),
    ("Богданов", "Богданова"), ("Осипов", "Осипова"), ("Сидоров", "Сидорова"),
    ("Матвеев", "Матвеева"), ("Титов", "Титова"), ("Марков", "Маркова"),
    ("Миронов", "Миронова"), ("Крылов", "Крылова"), ("Куликов", "Куликова"),
    ("Карпов", "Карпова"), ("Власов", "Власова"), ("Мельников", "Мельникова"),
    ("Денисов", "Денисова"), ("Гаврилов", "Гаврилова"), ("Тихонов", "Тихонова"),
    ("Казаков", "Казакова"), ("Афанасьев", "Афанасьева"), ("Данилов", "Данилова"),
    ("Савельев", "Савельева"), ("Ершов", "Ершова"), ("Панов", "Панова"),
    ("Рыбаков", "Рыбакова"), ("Шестаков", "Шестакова"), ("Ахметов", "Ахметова"),
    ("Каримов", "Каримова"), ("Саидов", "Саидова"), ("Манукян", "Манукян"),
    ("Арутюнян", "Арутюнян"), ("Оганесян", "Оганесян"), ("Ким", "Ким"),
    ("Ли", "Ли"), ("Гусейнов", "Гусейнова"), ("Алиев", "Алиева"),
    ("Мамедов", "Мамедова"), ("Абрамов", "Абрамова"), ("Шмидт", "Шмидт"),
]

ORDER_STATUSES = ("open", "closed", "paid_closed", "cancelled")
PAYMENT_STATUSES = ("pending", "posted", "cancelled")
TRANSACTION_STATUSES = ("pending", "posted", "cancelled")

ORDER_BOUNDARY_DATES = [
    date(2022, 1, 1), date(2022, 2, 28), date(2022, 12, 31),
    date(2023, 1, 1), date(2023, 3, 31), date(2023, 12, 31),
    date(2024, 1, 1), date(2024, 2, 29), date(2024, 6, 30),
    date(2024, 12, 31), date(2025, 1, 1), date(2025, 5, 31),
    date(2025, 12, 31), date(2026, 1, 1), date(2026, 1, 31),
    date(2026, 3, 31), date(2026, 6, 30), date(2026, 9, 30),
]
ACCOUNT_BOUNDARY_DATES = [
    date(2021, 1, 1), date(2021, 12, 31), date(2022, 1, 1),
    date(2023, 6, 30), date(2023, 12, 31), date(2024, 1, 1),
    date(2024, 2, 29), date(2024, 12, 31), date(2025, 1, 1),
    date(2025, 6, 30), date(2025, 12, 31),
]

CUSTOMER_COLUMNS = ["id", "full_name", "email", "phone", "birth_date", "age_years"]
ACCOUNT_COLUMNS = ["id", "customer_id", "opened_at", "initial_balance", "balance"]
ORDER_COLUMNS = ["id", "customer_id", "opened_at", "closed_at", "status", "total"]
PAYMENT_COLUMNS = ["id", "order_id", "amount", "status"]
TRANSACTION_COLUMNS = ["id", "account_id", "occurred_at", "amount", "status"]

TRANSLITERATION = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
})


def money(cents: int) -> str:
    """Format integer kopecks as exact two-decimal text for NUMERIC."""
    sign = "-" if cents < 0 else ""
    value = abs(cents)
    return f"{sign}{value // 100}.{value % 100:02d}"


def age_on(birth_date: date, reference_date: date = AGE_AS_OF_DATE) -> int:
    """Full years; in a non-leap year a Feb-29 birthday is observed on March 1."""
    return reference_date.year - birth_date.year - (
        (birth_date.month, birth_date.day) > (reference_date.month, reference_date.day)
    )


def random_date(rng: random.Random, start: date, end: date) -> date:
    return start + timedelta(days=rng.randint(0, (end - start).days))


def random_money_cents(rng: random.Random, purpose: str) -> int:
    """Use a skewed mix of small, ordinary and large amounts, plus exact cents."""
    if purpose == "order":
        bucket = rng.choices(("small", "regular", "large"), weights=(25, 60, 15), k=1)[0]
        ranges = {"small": (1, 25_000), "regular": (25_001, 1_500_000), "large": (1_500_001, 5_000_000)}
    elif purpose == "balance":
        bucket = rng.choices(("small", "regular", "large"), weights=(15, 65, 20), k=1)[0]
        ranges = {"small": (100, 25_000), "regular": (25_001, 1_500_000), "large": (1_500_001, 8_000_000)}
    else:  # transaction
        bucket = rng.choices(("small", "regular", "large"), weights=(35, 55, 10), k=1)[0]
        ranges = {"small": (1, 10_000), "regular": (10_001, 150_000), "large": (150_001, 1_000_000)}
    low, high = ranges[bucket]
    return rng.randint(low, high)


def choose_birth_date(index: int, rng: random.Random, force_leap_day: bool = False) -> date:
    """Use a broad adult age distribution and include randomly placed leap-day examples."""
    leap_years = [year for year in range(1936, 2005) if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)]
    if force_leap_day:
        return date(rng.choice(leap_years), 2, 29)

    age = rng.choices(
        population=(20, 27, 32, 38, 43, 48, 53, 58, 63, 68, 73, 78, 83, 88),
        weights=(5, 8, 10, 10, 10, 10, 9, 8, 7, 6, 5, 4, 2, 1),
        k=1,
    )[0] + rng.randint(0, 5)
    year = AGE_AS_OF_DATE.year - age
    month = rng.randint(1, 12)
    if month == 2:
        max_day = 29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28
    elif month in (4, 6, 9, 11):
        max_day = 30
    else:
        max_day = 31
    day = rng.randint(1, max_day)
    birth_date = date(year, month, day)
    # Do not generate a future birthday relative to the fixed age date.
    if birth_date > AGE_AS_OF_DATE:
        year -= 1
        if month == 2 and day == 29 and not (year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)):
            day = 28
        birth_date = date(year, month, day)
    return birth_date


def make_full_name(rng: random.Random) -> str:
    female = rng.random() < 0.5
    male_surname, female_surname = rng.choice(SURNAME_PAIRS)
    if female:
        surname = female_surname
        first = rng.choice(FEMALE_FIRST_NAMES)
        patronymic = rng.choice(FEMALE_PATRONYMICS)
    else:
        surname = male_surname
        first = rng.choice(MALE_FIRST_NAMES)
        patronymic = rng.choice(MALE_PATRONYMICS)
    # Some realistic profiles omit patronymics.
    if rng.random() < 0.22:
        return f"{surname} {first}"
    return f"{surname} {first} {patronymic}"


def latinize(text: str) -> str:
    return text.lower().translate(TRANSLITERATION).replace(" ", "")


def make_email(customer_id: int, full_name: str, rng: random.Random, used: set[str]) -> tuple[str, str, str]:
    """Create unique, varied fake emails; most local-parts are not name-derived."""
    parts = full_name.split()
    first = latinize(parts[1]) if len(parts) > 1 else "user"
    surname = latinize(parts[0])
    initial = first[0] if first else "u"
    weights = [
        ("name_dot", 10), ("name_underscore", 8), ("initial_surname", 6),
        ("surname_first_digits", 6), ("client_reference", 12),
        ("random_alias", 14), ("numeric_alias", 8), ("hex_alias", 8),
        ("tagged_alias", 10), ("service_alias", 10), ("word_pair", 8),
    ]
    patterns, pattern_weights = zip(*weights)
    for _ in range(100):
        pattern = rng.choices(patterns, weights=pattern_weights, k=1)[0]
        digits = lambda n: "".join(str(rng.randrange(10)) for _ in range(n))
        word1, word2 = rng.sample(EMAIL_WORDS, 2)
        if pattern == "name_dot":
            local = f"{first}.{surname}{digits(rng.choice((2, 3, 4)))}"
        elif pattern == "name_underscore":
            local = f"{first}_{surname}_{digits(3)}"
        elif pattern == "initial_surname":
            local = f"{initial}.{surname}{digits(4)}"
        elif pattern == "surname_first_digits":
            local = f"{surname}.{first}.{digits(2)}"
        elif pattern == "client_reference":
            local = f"client{customer_id}.{digits(4)}"
        elif pattern == "random_alias":
            local = f"{word1}-{word2}{digits(rng.choice((3, 5, 7)))}"
        elif pattern == "numeric_alias":
            local = f"{digits(rng.choice((7, 8, 10)))}.{word1}"
        elif pattern == "hex_alias":
            local = f"{rng.getrandbits(48):012x}.{digits(2)}"
        elif pattern == "tagged_alias":
            local = f"{word1}+{rng.choice(EMAIL_TAGS)}{digits(3)}"
        elif pattern == "service_alias":
            local = f"{rng.choice(EMAIL_WORDS)}{digits(5)}"
        else:
            local = f"{word1}.{word2}.{digits(4)}"
        domain = rng.choice(EMAIL_DOMAINS)
        email = f"{local}@{domain}".lower()
        if email not in used and len(local) <= 64 and len(email) <= 255:
            used.add(email)
            return email, pattern, domain
    # Practically unreachable fallback; still deterministic and unique.
    suffix = f"{customer_id}.{rng.getrandbits(64):016x}"
    domain = rng.choice(EMAIL_DOMAINS)
    email = f"account-{suffix}@{domain}"
    while email in used:
        suffix = f"{customer_id}.{rng.getrandbits(64):016x}"
        email = f"account-{suffix}@{domain}"
    used.add(email)
    return email, "fallback_unique", domain


def make_phone(rng: random.Random) -> tuple[str, str]:
    """Create random, phone-shaped fictional strings in several display formats."""
    country_code = rng.choice(PHONE_COUNTRY_CODES)
    national = "".join(str(rng.randrange(10)) for _ in range(10))
    style = rng.choice(("e164", "spaced", "parentheses", "hyphenated", "dotted", "mixed"))
    if style == "e164":
        value = f"+{country_code}{national}"
    elif style == "spaced":
        value = f"+{country_code} {national[:3]} {national[3:6]} {national[6:]}"
    elif style == "parentheses":
        value = f"+{country_code} ({national[:3]}) {national[3:6]}-{national[6:]}"
    elif style == "hyphenated":
        value = f"+{country_code}-{national[:2]}-{national[2:6]}-{national[6:]}"
    elif style == "dotted":
        value = f"+{country_code}.{national[:3]}.{national[3:6]}.{national[6:]}"
    else:
        value = f"+{country_code} ({national[:2]}) {national[2:5]} {national[5:8]}-{national[8:]}"
    return value, style


def make_customers(count: int, rng: random.Random) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    used_emails: set[str] = set()
    leap_day_ids = set(rng.sample(range(1, count + 1), max(1, count // 97)))
    for customer_id in range(1, count + 1):
        full_name = make_full_name(rng)
        email, email_pattern, email_domain = make_email(customer_id, full_name, rng, used_emails)
        phone, phone_format = make_phone(rng)
        birth_date = choose_birth_date(customer_id, rng, force_leap_day=customer_id in leap_day_ids)
        rows.append({
            "id": customer_id,
            "full_name": full_name,
            "email": email,
            "phone": phone,
            "birth_date": birth_date,
            "age_years": age_on(birth_date),
            "_email_pattern": email_pattern,
            "_email_domain": email_domain,
            "_phone_format": phone_format,
        })
    return rows


def make_accounts(customers: list[dict[str, Any]], count: int, rng: random.Random) -> list[dict[str, Any]]:
    customer_count = len(customers)
    # Force the sample to demonstrate 1:N: one customer has multiple accounts,
    # and one customer has no account. Remaining accounts are distributed randomly.
    customer_ids = [1, 1] + [rng.choice(range(3, customer_count + 1)) for _ in range(count - 2)]
    rng.shuffle(customer_ids)
    rows: list[dict[str, Any]] = []
    for account_id, customer_id in enumerate(customer_ids, start=1):
        if rng.random() < 0.06:
            opened_at = rng.choice(ACCOUNT_BOUNDARY_DATES)
        else:
            opened_at = random_date(rng, date(2021, 1, 1), date(2025, 12, 31))
        if rng.random() < 0.025:
            initial_cents = 0
        else:
            initial_cents = random_money_cents(rng, "balance")
        rows.append({
            "id": account_id,
            "customer_id": customer_id,
            "opened_at": opened_at,
            "initial_balance_cents": initial_cents,
            "balance_cents": initial_cents,
        })
    return rows


def split_total(total_cents: int, pieces: int, rng: random.Random) -> list[int]:
    """Split exact total into nonnegative integer-cent parts."""
    if pieces == 1:
        return [total_cents]
    cuts = sorted(rng.randint(0, total_cents) for _ in range(pieces - 1))
    points = [0, *cuts, total_cents]
    return [points[i + 1] - points[i] for i in range(pieces)]


def weighted_status_pool(total: int, shares: tuple[tuple[str, float], ...], rng: random.Random) -> list[str]:
    """Build a shuffled pool with approximately the requested status proportions."""
    raw = [(name, total * weight) for name, weight in shares]
    counts = {name: int(value) for name, value in raw}
    remainder = total - sum(counts.values())
    fractions = sorted(raw, key=lambda item: item[1] - int(item[1]), reverse=True)
    for name, _ in fractions[:remainder]:
        counts[name] += 1
    pool = [name for name, _ in shares for _ in range(counts[name])]
    rng.shuffle(pool)
    return pool


def make_transactions(accounts: list[dict[str, Any]], order_count: int, rng: random.Random) -> list[dict[str, Any]]:
    transaction_count = order_count * 3 // 2
    no_transaction_count = max(1, len(accounts) // 10)
    no_transaction_ids = set(rng.sample([a["id"] for a in accounts], no_transaction_count))
    eligible_ids = [a["id"] for a in accounts if a["id"] not in no_transaction_ids]

    # Give every eligible account at least one operation, then distribute the
    # rest randomly. This preserves exactly 10% fully empty accounts.
    account_ids = list(eligible_ids)
    account_ids.extend(rng.choices(eligible_ids, k=transaction_count - len(eligible_ids)))
    rng.shuffle(account_ids)

    status_pool = weighted_status_pool(
        transaction_count, (("posted", 0.80), ("pending", 0.10), ("cancelled", 0.10)), rng
    )
    account_by_id = {a["id"]: a for a in accounts}
    posted_sums: dict[int, int] = defaultdict(int)
    rows: list[dict[str, Any]] = []
    posted_index = 0
    same_day_transaction_ids = set(rng.sample(range(1, transaction_count + 1), max(1, transaction_count // 19)))

    for transaction_id, (account_id, status) in enumerate(zip(account_ids, status_pool), start=1):
        opened_at = account_by_id[account_id]["opened_at"]
        boundary = datetime.combine(opened_at, time(0, 0), tzinfo=UTC)

        # Guaranteed same-day examples; other timestamps vary by day, hour and second.
        if transaction_id in same_day_transaction_ids:
            occurred_at = boundary
        else:
            max_days_after_open = max(0, (DATA_SNAPSHOT_DATE - opened_at).days)
            days_after_open = rng.randint(0, min(730, max_days_after_open))
            seconds_in_day = rng.randint(0, 86_399)
            occurred_at = boundary + timedelta(days=days_after_open, seconds=seconds_in_day)

        if status == "posted":
            # Force positive, negative and zero posted examples, then randomize the mix.
            if posted_index == 0:
                amount_cents = random_money_cents(rng, "transaction")
            elif posted_index == 1:
                amount_cents = -random_money_cents(rng, "transaction")
            elif posted_index == 2:
                amount_cents = 0
            else:
                sign = rng.choices((1, -1, 0), weights=(48, 47, 5), k=1)[0]
                amount_cents = sign * random_money_cents(rng, "transaction") if sign else 0
            posted_sums[account_id] += amount_cents
            posted_index += 1
        else:
            amount_cents = rng.randint(0, 100_000) * rng.choice((1, -1)) if rng.random() < 0.3 else rng.randint(0, 100_000)

        rows.append({
            "id": transaction_id,
            "account_id": account_id,
            "occurred_at": occurred_at,
            "amount_cents": amount_cents,
            "status": status,
        })

    for account in accounts:
        account["balance_cents"] = account["initial_balance_cents"] + posted_sums[account["id"]]
    return rows


def make_orders_and_payments(
    customers: list[dict[str, Any]], order_count: int, rng: random.Random
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    orders: list[dict[str, Any]] = []
    payments: list[dict[str, Any]] = []
    customer_count = len(customers)
    statuses = weighted_status_pool(
        order_count,
        (("open", 0.40), ("closed", 0.20), ("paid_closed", 0.30), ("cancelled", 0.10)),
        rng,
    )
    # Payment-count distribution is 20% one, 60% two, 20% three. Its mean is
    # exactly two payments per order, as in the approximate size requirement.
    payment_counts = [1] * (order_count // 5) + [2] * (3 * order_count // 5) + [3] * (order_count // 5)
    rng.shuffle(payment_counts)

    all_order_ids = list(range(1, order_count + 1))
    boundary_indices = set(rng.sample(range(order_count), max(1, order_count // 25)))
    zero_total_ids = set(rng.sample(all_order_ids, max(1, order_count // 100)))
    remaining_order_ids = [value for value in all_order_ids if value not in zero_total_ids]
    minimum_total_ids = set(rng.sample(remaining_order_ids, max(1, order_count // 100)))

    for index, (status, payment_count) in enumerate(zip(statuses, payment_counts)):
        order_id = index + 1
        if index in boundary_indices:
            opened_at = rng.choice(ORDER_BOUNDARY_DATES)
        else:
            opened_at = random_date(rng, date(2022, 1, 1), DATA_SNAPSHOT_DATE)

        if status in ("closed", "paid_closed"):
            max_closing_days = max(0, (DATA_SNAPSHOT_DATE - opened_at).days)
            closed_at = opened_at + timedelta(days=rng.randint(0, min(120, max_closing_days)))
        else:
            closed_at = None

        if order_id in zero_total_ids:
            total_cents = 0
        elif order_id in minimum_total_ids:
            total_cents = 1
        else:
            total_cents = random_money_cents(rng, "order")

        customer_id = rng.randint(1, customer_count)
        orders.append({
            "id": order_id,
            "customer_id": customer_id,
            "opened_at": opened_at,
            "closed_at": closed_at,
            "status": status,
            "total_cents": total_cents,
        })

        amounts = split_total(total_cents, payment_count, rng)
        if status == "paid_closed":
            payment_statuses = ["posted"] * payment_count
        elif status == "cancelled":
            # Cancelled orders cannot leave a posted payment in this simplified model.
            payment_statuses = rng.choices(("pending", "cancelled"), weights=(20, 80), k=payment_count)
        else:
            payment_statuses = rng.choices(
                ("posted", "pending", "cancelled"), weights=(30, 50, 20), k=payment_count
            )
        for amount, payment_status in zip(amounts, payment_statuses):
            payments.append({
                "id": len(payments) + 1,
                "order_id": order_id,
                "amount_cents": amount,
                "status": payment_status,
            })

    return orders, payments


def validate_in_memory(
    customers: list[dict[str, Any]], accounts: list[dict[str, Any]], orders: list[dict[str, Any]],
    payments: list[dict[str, Any]], transactions: list[dict[str, Any]],
) -> dict[str, dict[str, int]]:
    """Validate all required business rules and baseline data-diversity conditions."""
    payment_sums: dict[int, int] = defaultdict(int)
    payment_counts: Counter[int] = Counter()
    for payment in payments:
        payment_counts[payment["order_id"]] += 1
        if payment["status"] == "posted":
            payment_sums[payment["order_id"]] += payment["amount_cents"]

    transaction_sums: dict[int, int] = defaultdict(int)
    accounts_by_id = {a["id"]: a for a in accounts}
    i4_violations = []
    for transaction in transactions:
        account = accounts_by_id[transaction["account_id"]]
        boundary = datetime.combine(account["opened_at"], time(0, 0), tzinfo=UTC)
        if transaction["status"] == "posted" and transaction["occurred_at"] < boundary:
            i4_violations.append(transaction["id"])
        if transaction["status"] == "posted":
            transaction_sums[transaction["account_id"]] += transaction["amount_cents"]

    completed = [o for o in orders if o["status"] in ("closed", "paid_closed")]
    i1_violations = [o for o in completed if o["closed_at"] is not None and o["closed_at"] < o["opened_at"]]
    i2_violations = [o for o in orders if o["status"] == "paid_closed" and payment_sums[o["id"]] != o["total_cents"]]
    i3_violations = [o for o in completed if o["closed_at"] is None]
    i5_violations = [c for c in customers if c["age_years"] != age_on(c["birth_date"])]
    i6_violations = [
        a for a in accounts
        if a["balance_cents"] != a["initial_balance_cents"] + transaction_sums[a["id"]]
    ]
    posted_transactions = [t for t in transactions if t["status"] == "posted"]
    balance_changes = [a["balance_cents"] - a["initial_balance_cents"] for a in accounts]

    metrics = {
        "I1": {"applicable": sum(1 for o in completed if o["closed_at"] is not None), "violations": len(i1_violations)},
        "I2": {"applicable": sum(1 for o in orders if o["status"] == "paid_closed"), "violations": len(i2_violations)},
        "I3": {"applicable": len(completed), "violations": len(i3_violations)},
        "I4": {"applicable": len(posted_transactions), "violations": len(i4_violations)},
        "I5": {"applicable": len(customers), "violations": len(i5_violations)},
        "I6": {"applicable": len(accounts), "violations": len(i6_violations)},
    }
    for invariant_id, result in metrics.items():
        if result["applicable"] <= 0:
            raise AssertionError(f"{invariant_id}: no applicable records")
        if result["violations"]:
            raise AssertionError(f"{invariant_id}: {result['violations']} generated violations")

    # Structural and domain checks before export.
    customer_ids = {c["id"] for c in customers}
    account_ids = {a["id"] for a in accounts}
    order_ids = {o["id"] for o in orders}
    if len(customer_ids) != len(customers) or len(account_ids) != len(accounts) or len(order_ids) != len(orders):
        raise AssertionError("Duplicate primary key generated")
    if any(a["customer_id"] not in customer_ids for a in accounts):
        raise AssertionError("Orphan account.customer_id generated")
    if any(o["customer_id"] not in customer_ids for o in orders):
        raise AssertionError("Orphan order.customer_id generated")
    if any(p["order_id"] not in order_ids for p in payments):
        raise AssertionError("Orphan payment.order_id generated")
    if any(t["account_id"] not in account_ids for t in transactions):
        raise AssertionError("Orphan transaction.account_id generated")

    emails = [c["email"] for c in customers]
    if len(set(emails)) != len(emails):
        raise AssertionError("Duplicate customer email generated")
    email_re = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
    if any(not email_re.match(email) for email in emails):
        raise AssertionError("Malformed synthetic email generated")
    if any(not 7 <= len(re.sub(r"\D", "", c["phone"])) <= 15 for c in customers):
        raise AssertionError("Generated phone must contain 7-15 digits")
    if any(not re.fullmatch(r"[+0-9 ().-]+", c["phone"]) for c in customers):
        raise AssertionError("Generated phone contains an unsupported display character")
    if any(len(c["full_name"]) > 200 for c in customers):
        raise AssertionError("full_name exceeds VARCHAR(200)")

    if len({c["_email_pattern"] for c in customers}) < 8:
        raise AssertionError("Not enough email template diversity")
    if len({c["_email_domain"] for c in customers}) < 5:
        raise AssertionError("Not enough email domain diversity")
    if len({c["_phone_format"] for c in customers}) < 5:
        raise AssertionError("Not enough phone format diversity")
    if len({c["full_name"] for c in customers}) < int(len(customers) * 0.75):
        raise AssertionError("Full-name diversity is unexpectedly low")

    transaction_accounts = {t["account_id"] for t in transactions}
    posted_amounts = [t["amount_cents"] for t in posted_transactions]
    order_totals = {o["total_cents"] for o in orders}
    birth_dates = {c["birth_date"] for c in customers}
    completed_statuses = {o["status"] for o in orders}
    payment_status_values = {p["status"] for p in payments}
    transaction_status_values = {t["status"] for t in transactions}
    if len(transaction_accounts) >= len(accounts):
        raise AssertionError("DATA-06: expected accounts without transaction rows")
    if not (any(x > 0 for x in posted_amounts) and any(x < 0 for x in posted_amounts) and any(x == 0 for x in posted_amounts)):
        raise AssertionError("DATA-05: posted transactions must include positive, negative and zero values")
    if not (any(x > 0 for x in balance_changes) and any(x < 0 for x in balance_changes) and any(x == 0 for x in balance_changes)):
        raise AssertionError("DATA-05: account balance changes must include increases, decreases and no change")
    if not {"open", "closed", "paid_closed", "cancelled"}.issubset(completed_statuses):
        raise AssertionError("DATA-03: all required order statuses must occur")
    if not {"posted", "pending", "cancelled"}.issubset(payment_status_values):
        raise AssertionError("Payment statuses must include posted, pending and cancelled")
    if not {"posted", "pending", "cancelled"}.issubset(transaction_status_values):
        raise AssertionError("Transaction statuses must include posted, pending and cancelled")
    if not (0 in order_totals and 1 in order_totals):
        raise AssertionError("DATA-04: zero and minimum 0.01 order totals must occur")
    if not any(d.month == 2 and d.day == 29 for d in birth_dates):
        raise AssertionError("DATA-09: no February 29 birthday generated")
    if not (any(n == 1 for n in payment_counts.values()) and any(n > 1 for n in payment_counts.values())):
        raise AssertionError("DATA-01/02: one-payment and multiple-payment orders must occur")
    account_owner_counts = Counter(a["customer_id"] for a in accounts)
    if not (any(n > 1 for n in account_owner_counts.values()) and len(account_owner_counts) < len(customers)):
        raise AssertionError("The sample must demonstrate the 1:N customer-account relationship")

    return metrics


def write_csv(path: Path, columns: list[str], rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file, lineterminator="\n")
        writer.writerow(columns)
        for row in rows:
            values = []
            for column in columns:
                value = row[column]
                if isinstance(value, (date, datetime)):
                    value = value.isoformat()
                values.append(value)
            writer.writerow(values)


def write_load_sql(out_dir: Path, project_dir: Path) -> None:
    try:
        relative_dir = out_dir.resolve().relative_to(project_dir.resolve()).as_posix()
    except ValueError:
        relative_dir = out_dir.resolve().as_posix()
    relative_dir = relative_dir.replace("'", "''")
    tables = [
        ("customers", CUSTOMER_COLUMNS), ("accounts", ACCOUNT_COLUMNS),
        ("orders", ORDER_COLUMNS), ("payments", PAYMENT_COLUMNS),
        ("transactions", TRANSACTION_COLUMNS),
    ]
    lines = [
        "\\set ON_ERROR_STOP on",
        "-- Run with psql from the project root directory.",
        "BEGIN;",
        "TRUNCATE TABLE public.transactions, public.payments, public.orders, public.accounts, public.customers RESTART IDENTITY;",
    ]
    for table, columns in tables:
        col_list = ", ".join(columns)
        csv_path = f"{relative_dir}/{table}.csv"
        lines.append(f"\\copy public.{table} ({col_list}) FROM '{csv_path}' WITH (FORMAT csv, HEADER true, ENCODING 'UTF8')")
    for table in ("customers", "accounts", "orders", "payments", "transactions"):
        lines.append(
            f"SELECT setval(pg_get_serial_sequence('public.{table}', 'id'), "
            f"COALESCE((SELECT MAX(id) FROM public.{table}), 1), "
            f"EXISTS (SELECT 1 FROM public.{table}));"
        )
    lines.extend(["COMMIT;", "\\echo 'CSV data loaded successfully.'"])
    (out_dir / "load_data.sql").write_text("\n".join(lines) + "\n", encoding="utf-8")


def distribution(values: list[str]) -> dict[str, int]:
    return dict(sorted(Counter(values).items()))


def generate(order_count: int, seed: int, out_dir: Path, project_dir: Path) -> dict[str, Any]:
    rng = random.Random(seed)
    customer_count = max(500, order_count // 2)
    customers = make_customers(customer_count, rng)
    accounts = make_accounts(customers, customer_count, rng)
    transactions = make_transactions(accounts, order_count, rng)
    orders, payments = make_orders_and_payments(customers, order_count, rng)
    invariant_metrics = validate_in_memory(customers, accounts, orders, payments, transactions)

    out_dir.mkdir(parents=True, exist_ok=True)
    write_csv(out_dir / "customers.csv", CUSTOMER_COLUMNS, customers)
    account_export = [{
        "id": a["id"], "customer_id": a["customer_id"], "opened_at": a["opened_at"],
        "initial_balance": money(a["initial_balance_cents"]), "balance": money(a["balance_cents"]),
    } for a in accounts]
    order_export = [{
        "id": o["id"], "customer_id": o["customer_id"], "opened_at": o["opened_at"],
        "closed_at": o["closed_at"], "status": o["status"], "total": money(o["total_cents"]),
    } for o in orders]
    payment_export = [{
        "id": p["id"], "order_id": p["order_id"], "amount": money(p["amount_cents"]), "status": p["status"],
    } for p in payments]
    transaction_export = [{
        "id": t["id"], "account_id": t["account_id"], "occurred_at": t["occurred_at"],
        "amount": money(t["amount_cents"]), "status": t["status"],
    } for t in transactions]
    write_csv(out_dir / "accounts.csv", ACCOUNT_COLUMNS, account_export)
    write_csv(out_dir / "orders.csv", ORDER_COLUMNS, order_export)
    write_csv(out_dir / "payments.csv", PAYMENT_COLUMNS, payment_export)
    write_csv(out_dir / "transactions.csv", TRANSACTION_COLUMNS, transaction_export)
    write_load_sql(out_dir, project_dir)

    order_status_counts = Counter(o["status"] for o in orders)
    payment_status_counts = Counter(p["status"] for p in payments)
    transaction_status_counts = Counter(t["status"] for t in transactions)
    transaction_accounts = {t["account_id"] for t in transactions}
    posted_transaction_accounts = {
        t["account_id"] for t in transactions if t["status"] == "posted"
    }
    posted_amounts = [t["amount_cents"] for t in transactions if t["status"] == "posted"]
    balance_changes = [a["balance_cents"] - a["initial_balance_cents"] for a in accounts]
    payment_counts = Counter(p["order_id"] for p in payments)
    account_counts_by_customer = Counter(a["customer_id"] for a in accounts)
    account_open_dates = {a["id"]: a["opened_at"] for a in accounts}
    same_day_transactions = sum(t["occurred_at"].date() == account_open_dates[t["account_id"]] for t in transactions)
    boundary_set = set(ORDER_BOUNDARY_DATES) | set(ACCOUNT_BOUNDARY_DATES)
    dates_used = [o["opened_at"] for o in orders] + [a["opened_at"] for a in accounts]
    leap_birthdays = sum(c["birth_date"].month == 2 and c["birth_date"].day == 29 for c in customers)
    email_pattern_counts = Counter(c["_email_pattern"] for c in customers)
    email_domain_counts = Counter(c["_email_domain"] for c in customers)
    phone_format_counts = Counter(c["_phone_format"] for c in customers)

    manifest = {
        "generator_version": GENERATOR_VERSION,
        "seed": seed,
        "orders_requested": order_count,
        "age_as_of_date": AGE_AS_OF_DATE.isoformat(),
        "data_snapshot_date": DATA_SNAPSHOT_DATE.isoformat(),
        "timezone_for_transactions": "UTC",
        "python_version": sys.version.split()[0],
        "row_counts": {
            "customers": len(customers), "accounts": len(accounts), "orders": len(orders),
            "payments": len(payments), "transactions": len(transactions),
        },
        "order_status_counts": dict(sorted(order_status_counts.items())),
        "payment_status_counts": dict(sorted(payment_status_counts.items())),
        "transaction_status_counts": dict(sorted(transaction_status_counts.items())),
        "data_diversity": {
            "unique_full_names": len({c["full_name"] for c in customers}),
            "unique_emails": len({c["email"] for c in customers}),
            "unique_phones": len({c["phone"] for c in customers}),
            "email_templates": dict(sorted(email_pattern_counts.items())),
            "email_domains": dict(sorted(email_domain_counts.items())),
            "phone_formats": dict(sorted(phone_format_counts.items())),
            "customers_without_accounts": len(customers) - len(account_counts_by_customer),
            "customers_with_multiple_accounts": sum(1 for n in account_counts_by_customer.values() if n > 1),
            "accounts_without_transactions": len(accounts) - len(transaction_accounts),
            "accounts_without_posted_transactions": len(accounts) - len(posted_transaction_accounts),
            "orders_with_one_payment": sum(n == 1 for n in payment_counts.values()),
            "orders_with_two_payments": sum(n == 2 for n in payment_counts.values()),
            "orders_with_three_payments": sum(n == 3 for n in payment_counts.values()),
            "orders_with_zero_total": sum(o["total_cents"] == 0 for o in orders),
            "orders_with_minimum_total_0_01": sum(o["total_cents"] == 1 for o in orders),
            "posted_transactions_positive": sum(x > 0 for x in posted_amounts),
            "posted_transactions_negative": sum(x < 0 for x in posted_amounts),
            "posted_transactions_zero": sum(x == 0 for x in posted_amounts),
            "accounts_balance_increased": sum(x > 0 for x in balance_changes),
            "accounts_balance_decreased": sum(x < 0 for x in balance_changes),
            "accounts_balance_unchanged": sum(x == 0 for x in balance_changes),
            "customers_with_february_29_birthdays": leap_birthdays,
            "transactions_on_account_opening_date": same_day_transactions,
            "account_or_order_boundary_dates_present": sum(d in boundary_set for d in dates_used),
        },
        "invariants_before_export": invariant_metrics,
        "notes": [
            "All records are synthetic. Email local parts are generated; familiar public provider domains are used only for realism. Never send messages to these records because an address could coincidentally exist.",
            "Phone numbers are artificial random test strings; they are not verified or intended for calling.",
            "DATA-06 includes accounts with no transaction rows and accounts with only pending/cancelled rows, i.e. no posted operation.",
            "I1 applies to completed orders with non-NULL closed_at; I3 checks missing closed_at separately.",
            "I2 applies to paid_closed orders and sums only posted payments.",
            "I4 and I6 count only posted transactions.",
            "I5 is calculated as of 2026-01-01; Feb-29 birthdays are treated as March 1 in non-leap years.",
            "The synthetic operational dataset is a snapshot as of 2026-10-31; generated orders/transactions do not occur after this date.",
            "All money is generated as integer kopecks and exported with two decimals for PostgreSQL NUMERIC.",
            "The same seed, generator version and Python random implementation reproduce the same output.",
        ],
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate the reproducible synthetic PostgreSQL dataset.")
    parser.add_argument("--orders", type=int, choices=(1000, 10000, 100000), default=1000,
                        help="Number of orders; 100000 is an optional extended scale.")
    parser.add_argument("--seed", type=int, default=42, help="Random seed; keep fixed for comparable experiments.")
    parser.add_argument("--out", type=str, default=None, help="Output folder; default: data/<orders>.")
    args = parser.parse_args()

    project_dir = Path(__file__).resolve().parent
    out_dir = Path(args.out) if args.out else Path("data") / str(args.orders)
    if not out_dir.is_absolute():
        out_dir = project_dir / out_dir

    manifest = generate(args.orders, args.seed, out_dir, project_dir)
    print("Dataset generated and validated before export.")
    print(f"Output directory: {out_dir}")
    print(f"Seed: {args.seed}")
    print("Rows:")
    for table, count in manifest["row_counts"].items():
        print(f"  {table}: {count:,}")
    print("Invariant violations before export:")
    for invariant_id, result in manifest["invariants_before_export"].items():
        print(f"  {invariant_id}: {result['violations']} / {result['applicable']}")
    diversity = manifest["data_diversity"]
    print("Variety summary:")
    print(f"  unique emails: {diversity['unique_emails']:,}")
    print(f"  unique phones: {diversity['unique_phones']:,}")
    print(f"  unique full names: {diversity['unique_full_names']:,}")
    print(f"  email templates: {len(diversity['email_templates'])}")
    print(f"  phone formats: {len(diversity['phone_formats'])}")
    print("Next: load the CSV files into PostgreSQL using the generated load_data.sql.")


if __name__ == "__main__":
    main()
