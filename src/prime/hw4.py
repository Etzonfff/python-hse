"""Недельный отчёт ПРАЙМ и сравнение учебных хранилищ."""

import argparse
import json
import logging
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from prime.hw4_payments import daily_payments, log_database_error, payment_query

CURRENCIES = ("USD", "CNY", "JPY")
BASE_DAY = date(2025, 4, 7)
WEEK_DAYS = 7
DEFAULT_CACHE = Path("data/hw4/rates.sqlite3")
STORES = {"postgres": "PostgreSQL", "clickhouse": "ClickHouse"}


def variant_week(variant):
    index = variant - 1
    first_day = BASE_DAY + timedelta(days=index)
    currency = CURRENCIES[index % len(CURRENCIES)]
    return first_day, first_day + timedelta(days=WEEK_DAYS), currency


def report_table(payments, currency, conn, session):
    from prime.hw4_rates import RateUnavailable, resolve_rate

    lines = [
        "| День UTC | Попытки | Успехи | Выручка, коп. | Выручка, ₽ | Валюта | Дата курса | ₽ за единицу | Выручка в валюте | Ошибка курса |",
        "|---|---:|---:|---:|---:|---|---|---:|---:|---|",
    ]
    for day, (attempts, successful, kopecks) in payments.items():
        rubles = Decimal(kopecks) / 100
        rate_day = unit_rate = foreign_revenue = reason = ""
        try:
            rate = resolve_rate(conn, session, day, currency)
        except RateUnavailable as error:
            reason = str(error)
            logging.warning("ЦБ %s %s: %s", day, currency, reason)
        else:
            rate_day = rate.day
            unit_rate = format(rate.rub_per_unit, "f")
            foreign_revenue = (rubles / rate.rub_per_unit).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP,
            )

        cells = (day, attempts, successful, kopecks, f"{rubles:.2f}",
                 currency, rate_day, unit_rate, foreign_revenue, reason)
        lines.append("| " + " | ".join(map(str, cells)) + " |")
    return "\n".join(lines)


def report(first_day, stop_day, currency, cache_path):
    import requests

    from prime.hw4_rates import open_cache

    try:
        with payment_query("postgres", first_day, stop_day) as query:
            payments = daily_payments(query(), first_day, stop_day)
    except Exception as error:
        log_database_error("postgres", error)
        return 1
    with closing(open_cache(cache_path)) as conn, requests.Session() as session:
        print(report_table(payments, currency, conn, session))
    return 0


def benchmark(first_day, stop_day):
    results = {}
    for store in STORES:
        command = [
            sys.executable, "-m", "prime.hw4_payments", store,
            first_day.isoformat(), stop_day.isoformat(),
        ]
        try:
            process = subprocess.run(command, check=True, stdout=subprocess.PIPE, text=True)
        except subprocess.CalledProcessError:
            return 1
        results[store] = json.loads(process.stdout)

    postgres = results["postgres"]["rows"]
    clickhouse = results["clickhouse"]["rows"]
    for day, pg_values in postgres.items():
        ch_values = clickhouse[day]
        if pg_values != ch_values:
            logging.error(
                "Расхождение на %s (попытки, успехи, копейки): PostgreSQL %s, ClickHouse %s",
                day, pg_values, ch_values,
            )
            return 1

    last_day = stop_day - timedelta(days=1)
    print(f"Период UTC: {first_day} — {last_day}. Показатели совпали для всех дат.")
    print()
    print("| Хранилище | Повторы, мс | Медиана, мс | Пик памяти клиента, МиБ |")
    print("|---|---|---:|---:|")
    for store, label in STORES.items():
        result = results[store]
        times = "; ".join(f"{run:.3f}" for run in result["times_ms"])
        print(f"| {label} | {times} | {result['median_ms']:.3f} | {result['peak_mib']:.2f} |")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, description in (
        ("report", "отчёт за неделю варианта"),
        ("benchmark", "сверка и замеры двух баз"),
    ):
        command = commands.add_parser(name, help=description)
        command.add_argument("--variant", type=int, required=True, help="номер варианта")
    args = parser.parse_args()

    if args.variant < 1:
        parser.error("Номер варианта должен быть положительным")
    try:
        first_day, stop_day, currency = variant_week(args.variant)
    except OverflowError:
        parser.error("Период выходит за диапазон дат Python")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.command == "benchmark":
        return benchmark(first_day, stop_day)

    try:
        return report(first_day, stop_day, currency, DEFAULT_CACHE)
    except (OSError, sqlite3.Error) as error:
        logging.error("Локальный файл или SQLite: %s", type(error).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
