"""Загрузка и локальное хранение официальных курсов Банка России."""

import logging
import sqlite3
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, DecimalException

import requests

CBR_URL = "https://www.cbr.ru/scripts/XML_daily.asp"
HTTP_TIMEOUT = 5
MAX_ATTEMPTS = 3
RETRY_PAUSE_SECONDS = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS rates (
    request_day TEXT NOT NULL,
    currency TEXT NOT NULL,
    rate_day TEXT NOT NULL,
    rub_per_unit TEXT NOT NULL,
    PRIMARY KEY (request_day, currency)
)
"""


@dataclass(frozen=True)
class Rate:
    day: date
    rub_per_unit: Decimal


class RateUnavailable(Exception):
    """Безопасное для журнала описание причины пропуска."""


def parse_rate(xml, currency):
    try:
        root = ET.fromstring(xml)
        rate_day = datetime.strptime(root.attrib["Date"], "%d.%m.%Y").date()
        for item in root.findall("Valute"):
            if item.findtext("CharCode") == currency:
                unit = item.findtext("VunitRate")
                if unit:
                    rubles = Decimal(unit.replace(",", "."))
                else:
                    value = Decimal(item.findtext("Value", "").replace(",", "."))
                    rubles = value / Decimal(item.findtext("Nominal", ""))
                if not rubles.is_finite() or rubles <= 0:
                    raise RateUnavailable("курс должен быть положительным")
                return Rate(rate_day, rubles)
    except (ET.ParseError, KeyError, ValueError, DecimalException):
        raise RateUnavailable("некорректный XML ЦБ") from None
    raise RateUnavailable(f"в XML ЦБ нет валюты {currency}")


def fetch_rate(session, request_day, currency):
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            with session.get(
                CBR_URL, params={"date_req": request_day.strftime("%d/%m/%Y")},
                timeout=HTTP_TIMEOUT,
            ) as response:
                status = response.status_code
                if status == 200:
                    return parse_rate(response.content, currency)
                reason = f"HTTP {status}"
                retry = status == 429 or 500 <= status < 600
        except (
            requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError,
        ) as error:
            reason = type(error).__name__
            retry = True
        except requests.RequestException as error:
            raise RateUnavailable(type(error).__name__) from None

        if not retry or attempt == MAX_ATTEMPTS:
            raise RateUnavailable(f"{reason}, попыток: {attempt}")
        logging.warning("ЦБ %s %s: %s, попытка %d/%d",
                        request_day, currency, reason, attempt, MAX_ATTEMPTS)
        time.sleep(RETRY_PAUSE_SECONDS)


def open_cache(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute(SCHEMA)
    return conn


def read_rate(conn, request_day, currency):
    row = conn.execute(
        "SELECT rate_day, rub_per_unit FROM rates WHERE request_day = ? AND currency = ?",
        (request_day.isoformat(), currency),
    ).fetchone()
    if row is None:
        return None
    rate_day, rub_per_unit = row
    return Rate(date.fromisoformat(rate_day), Decimal(rub_per_unit))


def save_rate(conn, request_day, currency, rate):
    with conn:
        conn.execute(
            """
            INSERT INTO rates (request_day, currency, rate_day, rub_per_unit)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (request_day, currency) DO NOTHING
            """,
            (request_day.isoformat(), currency, rate.day.isoformat(), str(rate.rub_per_unit)),
        )


def resolve_rate(conn, session, request_day, currency):
    rate = read_rate(conn, request_day, currency)
    if rate is not None:
        return rate
    rate = fetch_rate(session, request_day, currency)
    save_rate(conn, request_day, currency, rate)
    return read_rate(conn, request_day, currency)
