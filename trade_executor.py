#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
trade_executor.py

Скрипт для входа в позицию (лонг/шорт) через Tinkoff Invest
и заполнения pending_stops.csv для последующей постановки SL/TP.

Интерфейс:
  --ticker
  --class_code
  --side        (buy/long, sell/short)
  --entry
  --stop
  --target
  [--qty]       (необязательно, если не указан — считается от риска)
  [--dry-run]   (только расчёты и запись в логи, без реального ордера)

Возможности:
  * Расчёт направления сделки и объёма позиции.
  * Нормализация уровней: для лонга всегда SL < entry < TP,
    для шорта всегда TP < entry < SL (даже если входные числа перепутаны).
  * Запись уровней в pending_stops.csv в формате:
        ticker,class_code,stop_price,target_price
  * Подробное логирование в logs/trade_executor.log.
"""

import argparse
import csv
import json
import logging
import math
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from uuid import uuid4

from dotenv import load_dotenv
from tinkoff.invest import (
    Client,
    InstrumentIdType,
    InvestError,
    MoneyValue,
    OrderDirection,
    OrderType,
    Quotation,
)
from tinkoff.invest.services import InstrumentsService, OrdersService

# -------------------------
# Настройки путей и логов
# -------------------------

BASE_DIR = Path(__file__).resolve().parent
LOGS_DIR = BASE_DIR / "logs"
LOGS_DIR.mkdir(exist_ok=True)

LOG_FILE = LOGS_DIR / "trade_executor.log"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger(__name__)

PENDING_STOPS_FILE = BASE_DIR / "pending_stops.csv"
REJECTED_DIR = BASE_DIR / "orders" / "rejected"

# -------------------------
# Загрузка .env
# -------------------------

ENV_PATH = BASE_DIR / ".env"
if ENV_PATH.exists():
    load_dotenv(ENV_PATH)
else:
    load_dotenv()

TINKOFF_TOKEN = os.getenv("TINKOFF_TOKEN")
TINKOFF_ACCOUNT_ID = os.getenv("TINKOFF_ACCOUNT_ID")
CAPITAL_STR = os.getenv("CAPITAL", "0")
RISK_PER_TRADE_STR = os.getenv("RISK_PER_TRADE", "0.01")

# CAPITAL из .env теперь используется ТОЛЬКО как fallback, если не удалось
# получить реальную стоимость портфеля живым запросом (см. get_live_capital) —
# раньше это было единственным источником и не отражало реальный баланс счёта.
try:
    CAPITAL = float(CAPITAL_STR)
except ValueError:
    CAPITAL = 0.0
    logger.warning("CAPITAL в .env не число: %s", CAPITAL_STR)

try:
    RISK_PER_TRADE = float(RISK_PER_TRADE_STR)
except ValueError:
    RISK_PER_TRADE = 0.01
    logger.warning("RISK_PER_TRADE в .env не число: %s", RISK_PER_TRADE_STR)

MAX_MARGIN_UTILIZATION = float(os.getenv("MAX_MARGIN_UTILIZATION", "0.8"))

# STRATEGY.md п.16 (найдено 2026-10-15, внедрено 2026-11-27): минимальный
# расчётный объём в лотах, ниже которого вход отменяется, а не округляется
# вверх до 1 лота. Раньше `max(1, int(qty_float))` молча брал 1 лот даже
# при qty_float~0.03-0.10 — реальный риск получался в 10-30 раз больше
# задуманного (AKZ6 ×3.23, ANZ6 ×10.5, BRZ6 ×27 — и худшая, и лучшая
# сделка ноября 2026 оказались именно такими "вынужденными" 1-лотовыми
# ставками, а не честным результатом стратегии). Порог 0.5 — максимум,
# который мы готовы терпеть, это даёт не более чем 2x переоценку риска
# (qty_float в [0.5, 1.0) всё ещё округляется вверх до 1 лота), а не
# неограниченную.
MIN_QTY_FLOAT_TO_ENTER = float(os.getenv("MIN_QTY_FLOAT_TO_ENTER", "0.5"))

# STRATEGY.md п.2: авто-выбор market/limit по отклонению цены от сигнала.
# Полный порог — тот же, что уже используется postprocess_candidates.py для
# отсева протухших сигналов; порог для "бить рынком" — вдвое строже по умолчанию.
ENTRY_DEVIATION_MAX_PCT = float(os.getenv("ENTRY_DEVIATION_MAX_PCT", "0.5"))
AUTO_MARKET_MAX_DEV_PCT = float(
    os.getenv("AUTO_MARKET_MAX_DEV_PCT", str(ENTRY_DEVIATION_MAX_PCT / 2))
)


# -------------------------
# Утилиты для котировок
# -------------------------


def quotation_to_float(q: Quotation) -> float:
    """Перевод Quotation -> float."""
    return q.units + q.nano / 1_000_000_000


def float_to_quotation(value: float) -> Quotation:
    """Перевод float -> Quotation с адекватной нормализацией nano."""
    units = int(math.floor(value))
    nano = int(round((value - units) * 1_000_000_000))
    if nano >= 1_000_000_000:
        units += 1
        nano -= 1_000_000_000
    return Quotation(units=units, nano=nano)


# -------------------------
# Поиск инструмента
# -------------------------


def find_instrument(
    instruments: InstrumentsService,
    ticker: str,
    class_code: str,
) -> Optional[object]:
    """
    Унифицированный поиск инструмента по ticker+class_code.

    Возвращает объект инструмента (share/future), либо None.
    Мы не завязываемся на конкретный тип, дальше используем:
      .uid, .figi, .lot, .name
    если они есть.
    """
    ticker = ticker.strip().upper()
    class_code = class_code.strip().upper()

    # Простая эвристика: фьючерсы — на SPBFUT, остальное считаем акциями.
    is_future = class_code.startswith("SPB") or class_code.endswith("FUT") or class_code.endswith("Z5") or class_code.endswith("H6")

    try:
        if is_future:
            # Получаем список фьючерсов один раз и ищем по тикеру
            futures = instruments.futures().instruments
            for f in futures:
                if f.ticker.upper() == ticker:
                    return f
        else:
            shares = instruments.shares().instruments
            for s in shares:
                if s.ticker.upper() == ticker and s.class_code.upper() == class_code:
                    return s
    except InvestError as e:
        logger.error("Ошибка instruments при поиске %s (%s): %s", ticker, class_code, e)
        return None
    except Exception as e:
        logger.exception("Неожиданная ошибка при поиске инструмента %s (%s): %s", ticker, class_code, e)
        return None

    logger.warning("Инструмент не найден: %s (%s)", ticker, class_code)
    return None


# -------------------------
# Реальный капитал (вместо статичного CAPITAL из .env)
# -------------------------


def get_live_capital(client: Client, account_id: str, fallback: float) -> float:
    """
    Берёт total_amount_portfolio (реальная стоимость счёта: позиции + кэш)
    живым запросом. Раньше CAPITAL был статичным числом в .env, которое
    никто не обновлял — расчёт риска на сделку тихо расходился с реальным
    балансом при росте/просадке счёта. При сбое запроса — fallback на
    старое статичное значение из .env, с явным предупреждением в лог.
    """
    try:
        pf = client.operations.get_portfolio(account_id=account_id)
        value = quotation_to_float(pf.total_amount_portfolio)
        if value <= 0:
            raise ValueError(f"total_amount_portfolio <= 0: {value}")
        return value
    except Exception as e:
        logger.warning(
            "Не удалось получить реальную стоимость портфеля (%s) — "
            "использую CAPITAL из .env как fallback: %.2f",
            e,
            fallback,
        )
        return fallback


def get_margin_headroom(client: Client, account_id: str, max_margin_utilization: float) -> float:
    """
    Свободный запас маржи в рублях: liquid_portfolio*max_margin_utilization -
    starting_margin. Независимый вызов client.users.get_margin_attributes()
    — trade_executor.py отдельный подпроцесс без общего состояния с
    auto_executor.py (см. DESIGN_margin_aware_sizing.md), поэтому считает
    сам, не полагаясь на то, что auto_executor.py уже проверил маржу
    несколько секунд назад — состояние счёта могло измениться.

    Исключение НЕ ловится здесь намеренно — вызывающий код должен явно
    решить fail-safe поведение (отказ во входе), а не тихо продолжить с
    несвежими/отсутствующими данными.
    """
    from tinkoff.invest.utils import money_to_decimal

    m = client.users.get_margin_attributes(account_id=account_id)
    liquid = float(money_to_decimal(m.liquid_portfolio))
    starting = float(money_to_decimal(m.starting_margin))
    return liquid * max_margin_utilization - starting


# -------------------------
# Проверка уже открытой позиции
# -------------------------


def has_open_position(client: Client, account_id: str, instrument_uid: str) -> bool:
    """
    Проверка через client.operations.get_positions (тот же вызов, что
    positions_guard.py/stop_manager.py используют для построения карты позиций).
    Возвращает True, если по instrument_uid уже есть ненулевой баланс.

    КРИТИЧНО (найдено 2026-10-19, реальный случай WUSH): раньше проверялся
    ТОЛЬКО баланс по уже ИСПОЛНЕННЫМ позициям. Лимитная заявка на вход,
    которая ещё не исполнилась (висит в стакане), сюда не попадала —
    следующий скан-цикл (через 15-17 мин) находил тот же сигнал и спокойно
    отправлял ВТОРОЙ вход на тот же инструмент, пока первый ещё жив. Реальный
    инцидент: лимитка на 103 лота WUSH не исполнилась сразу, следующий цикл
    почти повторил вход (отбило только случайным протуханием цены), третий
    цикл всё же вошёл рыночным ордером на 102 лота — в моменте, не исполнись
    первая заявка позже, позиция могла внезапно удвоиться без нового расчёта
    риска. Теперь дополнительно проверяем client.orders.get_orders() —
    она по умолчанию возвращает только АКТИВНЫЕ (неисполненные/частично
    исполненные) обычные заявки, то есть ровно то, чего не хватало.
    """
    try:
        resp = client.operations.get_positions(account_id=account_id)
    except Exception as e:
        logger.exception("Не удалось получить позиции для проверки открытых: %s", e)
        # Не блокируем вход из-за временной ошибки API — но громко предупреждаем.
        return False

    for sec in resp.securities:
        if sec.instrument_uid == instrument_uid and int(sec.balance) != 0:
            return True
    for fut in resp.futures:
        if fut.instrument_uid == instrument_uid and int(fut.balance) != 0:
            return True

    try:
        orders_resp = client.orders.get_orders(account_id=account_id)
    except Exception as e:
        logger.exception("Не удалось получить активные заявки для проверки открытых: %s", e)
        return False

    for o in orders_resp.orders:
        if getattr(o, "instrument_uid", None) == instrument_uid:
            logger.info(
                "Уже есть активная (неисполненная) заявка на instrument_uid=%s "
                "(order_id=%s) — считаем позицию уже открытой, повторный вход не нужен",
                instrument_uid, o.order_id,
            )
            return True

    return False


def has_open_position_on_underlying(
    client: Client, account_id: str, candidate_ticker: str, candidate_class_code: str,
    candidate_basic_asset: Optional[str],
) -> bool:
    """
    2026-10-13: защита от двойной экспозиции на ОДИН базовый актив через
    РАЗНЫЕ инструменты (например, уже открыта акция ROSN, а сигнал пришёл
    на фьючерс RNZ6 — тот же риск два раза). has_open_position() выше
    ловит только ТОЧНО тот же instrument_uid, эта функция — более широкий
    случай.

    Ключ базового актива кандидата:
    - акция (class_code TQBR): ключ = её собственный тикер.
    - фьючерс: ключ = candidate_basic_asset. Для фьючерсов НА АКЦИЮ это
      ровно тикер акции (проверено: RNZ6 -> basic_asset='ROSN'), поэтому
      акция и фьючерс на неё дают одинаковый ключ и ловятся. Для
      индексных/товарных фьючерсов (RTS, нефть, золото) basic_asset — не
      тикер акции ни одной бумаги, фильтр их не трогает (так и задумано
      — это не тот же риск).

    Fail-open (не блокируем), если не удалось определить ключ кандидата
    или не удалось получить позиции/резолвнуть один из открытых
    фьючерсов — это ДОПОЛНИТЕЛЬНЫЙ слой защиты поверх has_open_position(),
    не единственный барьер.
    """
    candidate_key = (
        candidate_ticker if (candidate_class_code or "").upper() == "TQBR" else candidate_basic_asset
    )
    if not candidate_key:
        return False

    try:
        resp = client.operations.get_positions(account_id=account_id)
    except Exception as e:
        logger.warning("Не удалось получить позиции для проверки дублирующей экспозиции: %s", e)
        return False

    for sec in resp.securities:
        if int(sec.balance) != 0 and sec.ticker == candidate_key:
            return True

    for fut in resp.futures:
        if int(fut.balance) == 0:
            continue
        try:
            info = client.instruments.future_by(
                id_type=InstrumentIdType.INSTRUMENT_ID_TYPE_UID, id=fut.instrument_uid
            )
            if info.instrument.basic_asset == candidate_key:
                return True
        except Exception:
            continue

    return False


def write_rejected_order(
    ticker: str,
    class_code: str,
    side: str,
    entry: float,
    stop_price: float,
    target_price: float,
    risk_pct: float,
    reason: str,
) -> None:
    """
    Записывает отказ в orders/rejected/ в формате, уже используемом в репо
    (см. orders/rejected/*.json): ts, ticker, class, direction, entry, stop,
    target, risk_pct — плюс поле reason для диагностики.
    """
    REJECTED_DIR.mkdir(parents=True, exist_ok=True)
    fname = REJECTED_DIR / f"{ticker}_{int(time.time())}.json"
    data = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "ticker": ticker,
        "class": "future" if class_code.strip().upper() == "SPBFUT" else "stock",
        "direction": "long" if side.lower() in ("long", "buy") else "short",
        "entry": entry,
        "stop": stop_price,
        "target": target_price,
        "risk_pct": risk_pct,
        "reason": reason,
    }
    try:
        fname.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        logger.info("Записан отказ во входе: %s (%s)", fname, reason)
    except Exception as e:
        logger.exception("Не удалось записать файл отказа %s: %s", fname, e)


# -------------------------
# Немедленная постановка стопа после входа
# -------------------------


def place_immediate_stops(
    client: Client,
    account_id: str,
    instrument_uid: str,
    ticker: str,
    class_code: str,
    side: str,
    quantity_lots: int,
    stop_price: float,
    target_price: float,
) -> None:
    """
    STRATEGY.md п.3: ставим SL/TP сразу после исполнения входа, не дожидаясь
    отдельного периодического stop_manager.py. stop_manager.py дедуплицирует
    по активным стоп-заявкам (get_active_stop_uids), поэтому задвоения не
    будет: если эта немедленная постановка не удалась, запись в
    pending_stops.csv остаётся резервным механизмом.

    ВАЖНО (найдено 2026-10-12, реальный инцидент — 5 из 6 позиций без
    стопа несколько часов): раньше вызывался place_stop_order() с
    параметрами ticker/class_code/quantity_lots/stop_order_type — ни
    одного из которых у функции в trade_utils/price_helper.py не
    существует — вызов ВСЕГДА падал с TypeError, немедленная постановка
    не работала никогда. Резервный путь (pending_stops.csv ->
    stop_manager.py) тоже был сломан отдельным багом (stop_manager.py:112,
    o.stop_order_type -> o.order_type) — оба фикса в одном коммите.

    Вызывает client.stop_orders.post_stop_order() НАПРЯМУЮ (не через
    place_stop_order() из price_helper.py) — зеркалит точный, уже
    подтверждённый на реальных ордерах паттерн stop_manager.py::place_stop()
    (включая exchange_order_type=MARKET и price_type по типу инструмента:
    TQBR -> CURRENCY, иначе -> POINT), а не менее проверенный хелпер,
    который и сам никогда не был живым путём исполнения до этого фикса.
    """
    from uuid import uuid4
    from tinkoff.invest import (
        StopOrderDirection, StopOrderType, StopOrderExpirationType,
        ExchangeOrderType, PriceType,
    )
    from tinkoff.invest.utils import decimal_to_quotation
    from decimal import Decimal

    direction = (
        StopOrderDirection.STOP_ORDER_DIRECTION_SELL if side.lower() in ("long", "buy")
        else StopOrderDirection.STOP_ORDER_DIRECTION_BUY
    )
    price_type = (
        PriceType.PRICE_TYPE_CURRENCY if (class_code or "").upper() == "TQBR"
        else PriceType.PRICE_TYPE_POINT
    )

    for kind, label, price in (
        (StopOrderType.STOP_ORDER_TYPE_STOP_LOSS, "STOP_LOSS", stop_price),
        (StopOrderType.STOP_ORDER_TYPE_TAKE_PROFIT, "TAKE_PROFIT", target_price),
    ):
        try:
            price_q = decimal_to_quotation(Decimal(str(price)))
            client.stop_orders.post_stop_order(
                account_id=account_id,
                instrument_id=instrument_uid,
                quantity=quantity_lots,
                direction=direction,
                stop_order_type=kind,
                expiration_type=StopOrderExpirationType.STOP_ORDER_EXPIRATION_TYPE_GOOD_TILL_CANCEL,
                exchange_order_type=ExchangeOrderType.EXCHANGE_ORDER_TYPE_MARKET,
                price_type=price_type,
                stop_price=price_q,
                price=price_q,
                order_id=str(uuid4()),
            )
            logger.info("Немедленный %s выставлен для %s (%s)", label, ticker, class_code)
        except Exception as e:
            logger.warning(
                "Не удалось немедленно выставить %s для %s (%s): %s "
                "(резерв — stop_manager.py по pending_stops.csv)",
                label,
                ticker,
                class_code,
                e,
            )


# -------------------------
# Авто-выбор типа ордера (market/limit)
# -------------------------


def decide_order_type(
    market_data,
    instrument,
    entry: float,
    requested_type: str,
) -> tuple[Optional[str], Optional[float]]:
    """
    Возвращает (order_type, limit_price).
    order_type: "market" | "limit" | None (None => сигнал протух, не входить).
    """
    if requested_type in ("market", "limit"):
        return requested_type, entry if requested_type == "limit" else None

    # requested_type == "auto"
    try:
        resp = market_data.get_last_prices(figi=[instrument.figi])
        last_price = quotation_to_float(resp.last_prices[0].price)
    except Exception as e:
        logger.error(
            "Не удалось получить текущую цену для авто-выбора типа ордера, "
            "бью рынком по умолчанию: %s",
            e,
        )
        return "market", None

    dev_pct = abs(last_price / entry - 1.0) * 100.0 if entry else 0.0
    logger.info(
        "Авто-выбор типа ордера: last=%.4f entry=%.4f dev=%.3f%% "
        "(market<=%.3f%%, limit<=%.3f%%)",
        last_price,
        entry,
        dev_pct,
        AUTO_MARKET_MAX_DEV_PCT,
        ENTRY_DEVIATION_MAX_PCT,
    )

    if dev_pct <= AUTO_MARKET_MAX_DEV_PCT:
        return "market", None
    if dev_pct <= ENTRY_DEVIATION_MAX_PCT:
        return "limit", entry

    logger.warning(
        "Сигнал протух: отклонение %.3f%% больше допустимого %.3f%% — вход отменён",
        dev_pct,
        ENTRY_DEVIATION_MAX_PCT,
    )
    return None, None


# -------------------------
# Нормализация стопа и тейка
# -------------------------


def normalize_stops_for_side(
    side: str,
    entry: float,
    stop_raw: float,
    target_raw: float,
) -> tuple[float, float]:
    """
    Нормализует стоп и тейк под сторону сделки.

    ЛОНГ:
        SL < entry < TP
    ШОРТ:
        TP < entry < SL

    Если входные значения перепутаны (например, stop выше entry),
    функция расставит их в правильном порядке относительно entry.
    """
    side_l = side.lower()

    prices = sorted([entry, stop_raw, target_raw])

    if side_l in ("long", "buy"):
        # ЛОНГ: SL = самая нижняя, TP = самая верхняя
        stop_price = prices[0]
        target_price = prices[-1]
    elif side_l in ("short", "sell"):
        # ШОРТ: SL = самая верхняя, TP = самая нижняя
        stop_price = prices[-1]
        target_price = prices[0]
    else:
        # Fallback — ничего не нормализуем, но логируем
        logger.warning(
            "Неожиданная side=%s, использую сырые уровни stop=%s, target=%s",
            side,
            stop_raw,
            target_raw,
        )
        stop_price = stop_raw
        target_price = target_raw

    logger.info(
        "Нормализация стопов: side=%s entry=%.4f stop_raw=%.4f target_raw=%.4f => SL=%.4f TP=%.4f",
        side,
        entry,
        stop_raw,
        target_raw,
        stop_price,
        target_price,
    )
    return stop_price, target_price


# -------------------------
# Работа с pending_stops.csv
# -------------------------


def write_pending_stop_row(
    ticker: str,
    class_code: str,
    stop_price: float,
    target_price: float,
) -> None:
    """
    Запись (обновление) строки в pending_stops.csv.

    Формат файла:
        ticker,class_code,stop_price,target_price

    На каждый тикер + class_code — одна строка:
    старые записи по тому же инструменту перезаписываются.
    """
    rows: list[dict] = []

    if PENDING_STOPS_FILE.exists():
        try:
            with PENDING_STOPS_FILE.open("r", newline="", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    if (
                        row.get("ticker", "").strip().upper() == ticker.strip().upper()
                        and row.get("class_code", "").strip().upper() == class_code.strip().upper()
                    ):
                        # Пропускаем старую запись по этому инструменту
                        continue
                    rows.append(row)
        except Exception as e:
            logger.error("Ошибка чтения %s: %s", PENDING_STOPS_FILE, e)

    # Добавляем актуальную строку
    rows.append(
        {
            "ticker": ticker.strip().upper(),
            "class_code": class_code.strip().upper(),
            "stop_price": f"{stop_price:.6f}",
            "target_price": f"{target_price:.6f}",
        }
    )

    # Перезаписываем файл
    try:
        with PENDING_STOPS_FILE.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(
                f,
                fieldnames=["ticker", "class_code", "stop_price", "target_price"],
            )
            writer.writeheader()
            writer.writerows(rows)
        logger.info(
            "pending_stops.csv обновлён: %s (%s) SL=%.4f TP=%.4f",
            ticker,
            class_code,
            stop_price,
            target_price,
        )
    except Exception as e:
        logger.exception("Не удалось записать %s: %s", PENDING_STOPS_FILE, e)


# -------------------------
# Размещение ордера
# -------------------------


def place_order(
    orders: OrdersService,
    account_id: str,
    instrument,
    side: str,
    quantity: int,
    entry_price: float,
    order_type: str = "market",
    limit_price: Optional[float] = None,
    dry_run: bool = False,
) -> tuple[Optional[str], int]:
    """
    Размещение ордера (market или limit).
    Возвращает (order_id, lots_executed). При dry-run — (order_id, quantity).
    При ошибке — (None, 0).
    """
    side_l = side.lower()
    if side_l in ("long", "buy"):
        direction = OrderDirection.ORDER_DIRECTION_BUY
    elif side_l in ("short", "sell"):
        direction = OrderDirection.ORDER_DIRECTION_SELL
    else:
        raise ValueError(f"Неизвестная сторона сделки: {side}")

    tinkoff_order_type = (
        OrderType.ORDER_TYPE_LIMIT if order_type == "limit" else OrderType.ORDER_TYPE_MARKET
    )

    order_id = str(uuid4())

    logger.info(
        "Размещение ордера: %s %s x %s type=%s price=%s (dry_run=%s)",
        "BUY" if direction == OrderDirection.ORDER_DIRECTION_BUY else "SELL",
        quantity,
        getattr(instrument, "ticker", "UNKNOWN"),
        order_type,
        limit_price if limit_price is not None else entry_price,
        dry_run,
    )

    if dry_run:
        logger.info("dry-run режим: ордер не отправляется в Tinkoff.")
        return order_id, quantity

    try:
        call_kwargs = dict(
            instrument_id=getattr(instrument, "uid", instrument.figi),
            quantity=quantity,
            direction=direction,
            order_type=tinkoff_order_type,
            account_id=account_id,
            order_id=order_id,
        )
        if tinkoff_order_type == OrderType.ORDER_TYPE_LIMIT:
            call_kwargs["price"] = float_to_quotation(
                limit_price if limit_price is not None else entry_price
            )

        resp = orders.post_order(**call_kwargs)
        logger.info(
            "Ордер отправлен: order_id=%s, executed_order_price=%s, lots_executed=%s",
            resp.order_id,
            resp.executed_order_price,
            resp.lots_executed,
        )
        return resp.order_id, resp.lots_executed
    except InvestError as e:
        logger.error("InvestError при размещении ордера: %s", e)
        return None, 0
    except Exception as e:
        logger.exception("Неожиданная ошибка при размещении ордера: %s", e)
        return None, 0


# -------------------------
# Расчёт количества лотов
# -------------------------


def rub_per_point_for_instrument(instrument, class_code: str) -> float:
    """
    Курс "рубль за 1.0 пункт цены инструмента, на 1 лот" — то, что реально
    нужно для перевода риска в рублях в количество лотов (см.
    calc_quantity_from_risk). Для акций (TQBR) цена и так в рублях за
    штуку — курс = instrument.lot (штук в лоте). Для фьючерсов цена в
    абстрактных пунктах — реальный курс рубль/пункт берётся из
    min_price_increment_amount (рублей за 1 минимальный шаг цены) делённого
    на min_price_increment (размер этого шага в пунктах), а НЕ из lot
    (контрактов в лоте, почти всегда 1, к стоимости пункта отношения не
    имеет). См. docstring calc_quantity_from_risk — реальный инцидент
    2026-10-19 (GAZPF/CCG7).
    """
    is_futures = class_code.strip().upper() != "TQBR"
    if not is_futures:
        return float(getattr(instrument, "lot", 1) or 1)

    mpi = quotation_to_float(instrument.min_price_increment)
    mpia = quotation_to_float(instrument.min_price_increment_amount)
    if mpi <= 0:
        logger.warning(
            "min_price_increment некорректен (%.6f) для фьючерса — fallback на lot=%s",
            mpi, getattr(instrument, "lot", 1),
        )
        return float(getattr(instrument, "lot", 1) or 1)
    return mpia / mpi


def calc_quantity_from_risk(
    entry: float,
    stop_price: float,
    rub_per_point: float,
    capital: float,
    risk_per_trade: float,
    go_per_lot: Optional[float] = None,
    available_margin_headroom: Optional[float] = None,
) -> int:
    """
    Расчёт количества лотов от риска:
        риск_в_руб = capital * risk_per_trade
        R = |entry - stop_price|   (в единицах котировки инструмента)
        rub_per_lot = R * rub_per_point
        qty_lots = риск_в_руб / rub_per_lot

    КРИТИЧНО (найдено 2026-10-19, реальный инцидент — GAZPF/CCG7):
    параметр раньше назывался lot_size и в него передавался instrument.lot
    (штук/лотов инструмента) — это ВЕРНО для акций (TQBR), где цена и так
    в рублях за штуку, но НЕВЕРНО для фьючерсов, где цена в абстрактных
    "пунктах" и реальный курс рубль/пункт берётся из СОВСЕМ ДРУГИХ полей
    инструмента (min_price_increment_amount / min_price_increment), а
    instrument.lot для фьючерса почти всегда просто "1" (контрактов в
    лоте) и к стоимости пункта отношения не имеет. На практике курс
    рубль/пункт у разных фьючерсов совпадал с lot_size СЛУЧАЙНО (SOZ6,
    AKZ6, VBH7 — курс и правда 1.0) и НЕ совпадал у других (CCG7 — курс
    10.0 вместо подставлявшегося 1, GAZPF — курс 100.0 вместо 1) — это
    занижало расчётный риск в 10-100 раз и реально привело к потерям
    -899₽ (CCG7) и -2056₽ (GAZPF) за один день 2026-10-15, почти весь
    тогдашний убыток дня. Вызывающий код (main()) теперь обязан сам
    посчитать правильный rub_per_point (lot_size для акций,
    min_price_increment_amount/min_price_increment для фьючерсов) —
    см. _rub_per_point_for_instrument().

    go_per_lot/available_margin_headroom — НОВОЕ (DESIGN_margin_aware_sizing.md,
    2026-08-13): для фьючерсов ограничивает риск-based объём реальной
    доступной маржой. None у обоих аргументов — акции или margin-aware
    проверка не запрашивалась (старое поведение, не тронуто). Вызывающий
    код (main()) отвечает за fail-safe: если для фьючерса не удалось
    получить ГО/маржу, сюда НЕ передавать None молча — это должно быть
    отдельное явное решение отказать во входе, см. design-документ.

    Возврат 0 (не прежний fallback "1 лот") означает "нельзя войти" —
    ГО не позволяет открыть даже минимальный объём. Вызывающий код обязан
    проверять quantity == 0 и отменять вход, а не пытаться разместить
    0-лотовый ордер.
    """
    entry = float(entry)
    stop_price = float(stop_price)
    R = abs(entry - stop_price)

    if R <= 0 or rub_per_point <= 0:
        logger.warning(
            "Невозможно посчитать объём от риска (R=%.6f, rub_per_point=%s), возвращаю 1 лот",
            R,
            rub_per_point,
        )
        return 1

    risk_rub = capital * risk_per_trade
    if risk_rub <= 0:
        logger.warning(
            "CAPITAL или RISK_PER_TRADE некорректны (capital=%.2f, risk=%.4f), возвращаю 1 лот",
            capital,
            risk_per_trade,
        )
        return 1

    # Сколько рублей теряем на 1 лот до стопа
    rub_per_lot = R * rub_per_point
    qty_float = risk_rub / rub_per_lot

    if qty_float < MIN_QTY_FLOAT_TO_ENTER:
        overshoot = (1.0 / qty_float) if qty_float > 0 else float("inf")
        logger.error(
            "Расчётный объём слишком мал (qty≈%.3f лота, порог %.2f) — 1 лот дал бы "
            "реальный риск %.2f₽ вместо задуманных %.2f₽ (переоценка ×%.1f) — вход отменён",
            qty_float,
            MIN_QTY_FLOAT_TO_ENTER,
            rub_per_lot,
            risk_rub,
            overshoot,
        )
        return 0

    qty = max(1, int(qty_float))

    logger.info(
        "Расчёт объёма: capital=%.2f risk=%.4f R=%.4f rub_per_point=%s => qty≈%.2f -> %s лотов",
        capital,
        risk_per_trade,
        R,
        rub_per_point,
        qty_float,
        qty,
    )

    if go_per_lot is not None and available_margin_headroom is not None:
        if go_per_lot <= 0:
            logger.error(
                "go_per_lot некорректен (%.2f₽) — не можем проверить ГО, fail-safe: возвращаю 0",
                go_per_lot,
            )
            return 0
        max_affordable_qty = int(available_margin_headroom // go_per_lot)
        if max_affordable_qty < 1:
            logger.error(
                "ГО не позволяет открыть даже 1 лот: доступно %.2f₽, нужно %.2f₽/лот — вход отменён",
                available_margin_headroom,
                go_per_lot,
            )
            return 0
        if max_affordable_qty < qty:
            logger.warning(
                "Риск-based объём (%d лотов) урезан лимитом ГО до %d лотов "
                "(доступно %.2f₽, ГО/лот %.2f₽)",
                qty, max_affordable_qty, available_margin_headroom, go_per_lot,
            )
            qty = max_affordable_qty

    return qty


# -------------------------
# CLI и main()
# -------------------------


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Executor сделки через Tinkoff Invest")

    parser.add_argument("--ticker", required=True, help="Тикер инструмента (например, SBER)")
    parser.add_argument("--class_code", required=True, help="Класс (TQBR, SPBFUT и т.п.)")
    parser.add_argument(
        "--side",
        required=True,
        help="Сторона: long/buy или short/sell",
    )
    parser.add_argument("--entry", required=True, type=float, help="Цена входа")
    parser.add_argument("--stop", required=True, type=float, help="Исходный уровень стоп-лосса")
    parser.add_argument("--target", required=True, type=float, help="Исходный уровень тейк-профита")
    parser.add_argument(
        "--qty",
        type=int,
        default=None,
        help="Количество лотов (если не задано — считается от риска)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Тестовый запуск без отправки ордеров в Tinkoff",
    )
    parser.add_argument(
        "--order-type",
        choices=["market", "limit", "auto"],
        default="auto",
        help="Тип ордера: market, limit (по --entry) или auto (по отклонению цены)",
    )

    return parser.parse_args()


def main() -> None:
    if not TINKOFF_TOKEN or not TINKOFF_ACCOUNT_ID:
        logger.error("Не заданы TINKOFF_TOKEN или TINKOFF_ACCOUNT_ID в .env")
        sys.exit(1)

    args = parse_args()

    ticker = args.ticker.strip().upper()
    class_code = args.class_code.strip().upper()
    side = args.side.strip()
    entry = float(args.entry)
    stop_raw = float(args.stop)
    target_raw = float(args.target)
    dry_run = bool(args.dry_run)

    # Нормализуем стоп и тейк под сторону (SL/TP)
    stop_price, target_price = normalize_stops_for_side(
        side=side,
        entry=entry,
        stop_raw=stop_raw,
        target_raw=target_raw,
    )

    with Client(TINKOFF_TOKEN) as client:
        instruments = client.instruments
        orders = client.orders
        market_data = client.market_data

        instrument = find_instrument(instruments, ticker, class_code)
        if instrument is None:
            logger.error("Инструмент не найден, сделка прервана.")
            sys.exit(1)

        instrument_uid = getattr(instrument, "uid", None)
        if instrument_uid and has_open_position(client, TINKOFF_ACCOUNT_ID, instrument_uid):
            logger.error(
                "Уже есть открытая позиция по %s (%s) — вход отменён.", ticker, class_code
            )
            write_rejected_order(
                ticker=ticker,
                class_code=class_code,
                side=side,
                entry=entry,
                stop_price=stop_price,
                target_price=target_price,
                risk_pct=RISK_PER_TRADE * 100,
                reason="already_open_position",
            )
            sys.exit(1)

        candidate_basic_asset = getattr(instrument, "basic_asset", None)
        if has_open_position_on_underlying(client, TINKOFF_ACCOUNT_ID, ticker, class_code, candidate_basic_asset):
            logger.error(
                "Уже есть открытая позиция по тому же базовому активу (%s, через другой инструмент) "
                "— вход отменён, чтобы не удваивать экспозицию.", ticker,
            )
            write_rejected_order(
                ticker=ticker,
                class_code=class_code,
                side=side,
                entry=entry,
                stop_price=stop_price,
                target_price=target_price,
                risk_pct=RISK_PER_TRADE * 100,
                reason="already_open_on_underlying",
            )
            sys.exit(1)

        rub_per_point = rub_per_point_for_instrument(instrument, class_code)
        is_futures = class_code.strip().upper() != "TQBR"

        if args.qty is not None and args.qty > 0:
            quantity = int(args.qty)
            logger.info("Использую qty из аргумента: %s лотов", quantity)
        else:
            live_capital = get_live_capital(client, TINKOFF_ACCOUNT_ID, fallback=CAPITAL)
            logger.info("Капитал для расчёта риска: %.2f (живой портфель)", live_capital)

            go_per_lot: Optional[float] = None
            available_margin_headroom: Optional[float] = None

            if is_futures:
                # margin-aware sizing (DESIGN_margin_aware_sizing.md, 2026-08-13):
                # fail-safe — любая ошибка получения ГО/маржи здесь отменяет
                # вход явно, НЕ откатывается молча на риск-only формулу
                # (это и был баг BRU6, 2026-08-04).
                try:
                    available_margin_headroom = get_margin_headroom(
                        client, TINKOFF_ACCOUNT_ID, MAX_MARGIN_UTILIZATION
                    )
                    side_l = side.lower()
                    go_field = (
                        instrument.initial_margin_on_buy
                        if side_l in ("long", "buy")
                        else instrument.initial_margin_on_sell
                    )
                    go_value = quotation_to_float(go_field)
                    if go_value <= 0:
                        raise ValueError(f"ГО инструмента недоступно/некорректно: {go_value}")
                    go_per_lot = go_value
                    logger.info(
                        "ГО/маржа для %s: ГО/лот=%.2f₽, свободный запас маржи=%.2f₽",
                        ticker, go_per_lot, available_margin_headroom,
                    )
                except Exception as e:
                    logger.error(
                        "Fail-safe: не удалось получить ГО/маржу для %s (%s) — вход отменён: %s",
                        ticker, class_code, e,
                    )
                    write_rejected_order(
                        ticker=ticker,
                        class_code=class_code,
                        side=side,
                        entry=entry,
                        stop_price=stop_price,
                        target_price=target_price,
                        risk_pct=RISK_PER_TRADE * 100,
                        reason="go_margin_check_failed_failsafe",
                    )
                    sys.exit(1)

            quantity = calc_quantity_from_risk(
                entry=entry,
                stop_price=stop_price,
                rub_per_point=rub_per_point,
                capital=live_capital,
                risk_per_trade=RISK_PER_TRADE,
                go_per_lot=go_per_lot,
                available_margin_headroom=available_margin_headroom,
            )
            if quantity == 0:
                # Точная причина (недостаточно ГО, или qty_float ниже
                # MIN_QTY_FLOAT_TO_ENTER) уже залогирована внутри
                # calc_quantity_from_risk — здесь просто общая остановка.
                logger.error(
                    "%s: объём от риска равен 0 (см. причину в логе выше) — вход отменён", ticker
                )
                write_rejected_order(
                    ticker=ticker,
                    class_code=class_code,
                    side=side,
                    entry=entry,
                    stop_price=stop_price,
                    target_price=target_price,
                    risk_pct=RISK_PER_TRADE * 100,
                    reason="qty_zero",
                )
                sys.exit(1)

        order_choice, limit_price = decide_order_type(
            market_data=market_data,
            instrument=instrument,
            entry=entry,
            requested_type=args.order_type,
        )
        if order_choice is None:
            logger.error("Вход отменён: сигнал протух (превышено допустимое отклонение цены).")
            sys.exit(2)

        order_id, lots_executed = place_order(
            orders=orders,
            account_id=TINKOFF_ACCOUNT_ID,
            instrument=instrument,
            side=side,
            quantity=quantity,
            entry_price=entry,
            order_type=order_choice,
            limit_price=limit_price,
            dry_run=dry_run,
        )

        if order_id is None and not dry_run:
            logger.error("Ордер не был размещён, pending_stops записывать не буду.")
            sys.exit(1)

        # КРИТИЧНО (найдено 2026-11-05, реальный случай SSZ6/SMLT): раньше тут
        # было `lots_executed or quantity` — если лимитный вход ЕЩЁ НЕ
        # исполнился (lots_executed=0, частый случай — лимитки не исполняются
        # мгновенно), `0 or quantity` давало quantity, и мы ставили SL/TP на
        # ПОЛНЫЙ запрошенный объём для позиции, которой ещё не существует.
        # Хуже: обычный вход-ордер по умолчанию живёт только до конца сессии
        # (биржа), а SL/TP ставятся GOOD_TILL_CANCEL (брокер даёт ~1.5 месяца)
        # — если лимитка так и не исполнится и её снимет биржа, SL/TP остаются
        # висеть сиротами на полтора месяца без позиции за ними (реальный
        # случай, обнаружено пользователем на SSZ6: вход "До 21:50", SL/TP
        # "До 19.12"). Теперь ставим немедленные SL/TP ТОЛЬКО если вход уже
        # реально исполнился (lots_executed>0 — для рыночного всегда так, для
        # лимитного часто нет). Если не исполнился — полагаемся на
        # write_pending_stop_row() ниже + резервный stop_manager.py (каждые
        # 5 мин, уже проверено на реальных инцидентах): он видит актуальную
        # позицию и реальное количество лотов ровно в момент фактического
        # исполнения лимитки, без риска "сироты".
        if order_id is not None and not dry_run and lots_executed:
            place_immediate_stops(
                client,
                account_id=TINKOFF_ACCOUNT_ID,
                instrument_uid=instrument_uid,
                ticker=ticker,
                class_code=class_code,
                side=side,
                quantity_lots=lots_executed,
                stop_price=stop_price,
                target_price=target_price,
            )
        elif order_id is not None and not dry_run:
            logger.info(
                "%s: вход не исполнился мгновенно (лимитный ордер, lots_executed=0) — "
                "немедленные SL/TP не ставим, передаём stop_manager.py (резерв, каждые 5 мин)",
                ticker,
            )

    # Записываем/обновляем pending_stops.csv уже после успешного (или dry-run) размещения
    write_pending_stop_row(
        ticker=ticker,
        class_code=class_code,
        stop_price=stop_price,
        target_price=target_price,
    )

    logger.info(
        "trade_executor завершён: %s (%s) side=%s entry=%.4f SL=%.4f TP=%.4f qty=%s dry_run=%s",
        ticker,
        class_code,
        side,
        entry,
        stop_price,
        target_price,
        quantity,
        dry_run,
    )


if __name__ == "__main__":
    main()

