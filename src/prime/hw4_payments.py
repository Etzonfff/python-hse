"""Дневные показатели, сверка и измерения в отдельном процессе."""

import argparse
import json
import logging
import os
import statistics
import sys
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from time import perf_counter

POSTGRES_SQL = """
SELECT CAST(paid_at AT TIME ZONE 'UTC' AS date) AS day,
       COUNT(*) AS attempts,
       COUNT(*) FILTER (WHERE status = 'success') AS successful,
       COALESCE(SUM(amount) FILTER (WHERE status = 'success'), 0) * 100
           AS revenue_kopecks
FROM prime.payments
WHERE paid_at >= :start_at AND paid_at < :stop_at
GROUP BY 1
ORDER BY 1
"""

CLICKHOUSE_SQL = """
SELECT toDate(paid_at, 'UTC') AS day,
       count() AS attempts,
       countIf(status = 'success') AS successful,
       sumIf(amount, status = 'success') * 100 AS revenue_kopecks
FROM prime.payments
WHERE paid_at >= toDateTime({start_at:String}, 'UTC')
  AND paid_at < toDateTime({stop_at:String}, 'UTC')
GROUP BY day
ORDER BY day
"""


@contextmanager
def payment_query(store, first_day, stop_day):
    """Открыть соединение и вернуть функцию, которая получает все строки."""

    if store == "postgres":
        from sqlalchemy import text

        from prime.config import get_engine

        engine = get_engine()
        statement = text(POSTGRES_SQL)
        params = {
            "start_at": datetime.combine(first_day, time.min, tzinfo=UTC),
            "stop_at": datetime.combine(stop_day, time.min, tzinfo=UTC),
        }
        try:
            with engine.connect() as conn:
                yield lambda: conn.execute(statement, params).all()
        finally:
            engine.dispose()
    elif store == "clickhouse":
        import clickhouse_connect
        from dotenv import find_dotenv, load_dotenv

        load_dotenv(find_dotenv(usecwd=True))
        params = {
            "start_at": f"{first_day} 00:00:00",
            "stop_at": f"{stop_day} 00:00:00",
        }
        with clickhouse_connect.get_client(
            host=os.environ["CH_HOST"],
            port=int(os.environ["CH_PORT"]),
            username=os.environ["CH_USER"],
            password=os.environ["CH_PASSWORD"],
            database=os.getenv("CH_DATABASE", "prime"),
            secure=True,
        ) as client:
            yield lambda: client.query(CLICKHOUSE_SQL, parameters=params).result_rows
    else:
        raise ValueError(f"Неизвестное хранилище {store!r}")


def daily_payments(rows, first_day, stop_day):
    by_day = {
        day: (int(attempts), int(successful), int(kopecks))
        for day, attempts, successful, kopecks in rows
    }
    days = (first_day + timedelta(days=index) for index in range((stop_day - first_day).days))
    return {day: by_day.get(day, (0, 0, 0)) for day in days}


def peak_mib():
    if sys.platform == "win32":
        import psutil

        return psutil.Process().memory_info().peak_wset / 2**20

    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (2**20 if sys.platform == "darwin" else 2**10)


def measure(store, first_day, stop_day):
    elapsed = []
    with payment_query(store, first_day, stop_day) as query:
        query()
        for _ in range(3):
            started = perf_counter()
            rows = query()
            elapsed.append((perf_counter() - started) * 1000)
        peak = peak_mib()
    payments = daily_payments(rows, first_day, stop_day)
    return {
        "rows": {day.isoformat(): values for day, values in payments.items()},
        "times_ms": elapsed,
        "median_ms": statistics.median(elapsed),
        "peak_mib": peak,
    }


def log_database_error(store, error):
    # Сообщения драйверов могут содержать параметры подключения.
    logging.error("База %s: %s", store, type(error).__name__)


def main():
    parser = argparse.ArgumentParser(description="Процесс замера одной базы")
    parser.add_argument("store", choices=["postgres", "clickhouse"])
    parser.add_argument("first_day", type=date.fromisoformat)
    parser.add_argument("stop_day", type=date.fromisoformat)
    args = parser.parse_args()
    if args.stop_day <= args.first_day:
        parser.error("Период должен быть непустым")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        result = measure(args.store, args.first_day, args.stop_day)
    except Exception as error:
        log_database_error(args.store, error)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
