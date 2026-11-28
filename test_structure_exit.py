"""
Тесты выхода по слому структуры (dynamic_stop_manager.py, STRATEGY.md
п.20) — объективный признак разворота вместо трейлинга/give-back:
после того как позиция набрала минимальную прибыль, выходим, если
последний закрытый H1-бар пробивает диапазон предыдущих N баров против
направления позиции.

Не делает реальных запросов к API — client.market_data.get_candles
подменяется фейком.
"""
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from dynamic_stop_manager import check_structure_break, load_config  # noqa: E402


@dataclass
class FakeQuotation:
    units: int
    nano: int = 0


@dataclass
class FakeCandle:
    low: FakeQuotation
    high: FakeQuotation
    close: FakeQuotation
    is_complete: bool = True


class FakeCandlesResp:
    def __init__(self, candles):
        self.candles = candles


class FakeMarketData:
    def __init__(self, candles):
        self._candles = candles

    def get_candles(self, **kwargs):
        return FakeCandlesResp(self._candles)


class FakeClient:
    def __init__(self, candles):
        self.market_data = FakeMarketData(candles)


def _bar(low, high, close, complete=True):
    return FakeCandle(FakeQuotation(int(low), int(round((low - int(low)) * 1e9))),
                       FakeQuotation(int(high), int(round((high - int(high)) * 1e9))),
                       FakeQuotation(int(close), int(round((close - int(close)) * 1e9))),
                       is_complete=complete)


def test_long_breakout_triggers():
    """10 баров диапазона 98-102, последний закрытый бар закрылся на 97 —
    пробой минимума против лонга, должно сработать."""
    bars = [_bar(98, 102, 100) for _ in range(10)] + [_bar(96, 99, 97)]
    client = FakeClient(bars)
    result = check_structure_break(client, "uid1", "long", lookback_bars=10)
    assert result is not None
    close, ref_low, ref_high = result
    assert abs(close - 97.0) < 1e-6
    assert abs(ref_low - 98.0) < 1e-6


def test_short_breakout_triggers():
    """Диапазон 98-102, последний закрытый бар закрылся на 103 — пробой
    максимума против шорта, должно сработать."""
    bars = [_bar(98, 102, 100) for _ in range(10)] + [_bar(101, 104, 103)]
    client = FakeClient(bars)
    result = check_structure_break(client, "uid2", "short", lookback_bars=10)
    assert result is not None


def test_no_breakout_inside_range():
    """Последний бар закрылся внутри диапазона — ничего не триггерим."""
    bars = [_bar(98, 102, 100) for _ in range(10)] + [_bar(99, 101, 100.5)]
    client = FakeClient(bars)
    assert check_structure_break(client, "uid3", "long", lookback_bars=10) is None
    assert check_structure_break(client, "uid3", "short", lookback_bars=10) is None


def test_incomplete_last_bar_ignored():
    """Текущий (ещё формирующийся) бар не считается закрытым — должен
    быть отфильтрован, а не ошибочно использован как 'последний закрытый'."""
    bars = [_bar(98, 102, 100) for _ in range(10)] + [_bar(96, 99, 97, complete=False)]
    client = FakeClient(bars)
    # без неполного бара остаётся ровно 10 полных — на границе, последний
    # ЗАКРЫТЫЙ бар (10-й из диапазона) используется и как референс, и как
    # "текущий" одновременно быть не может — ждём None (данных не хватает)
    result = check_structure_break(client, "uid4", "long", lookback_bars=10)
    assert result is None


def test_not_enough_bars_returns_none():
    bars = [_bar(98, 102, 100) for _ in range(5)]
    client = FakeClient(bars)
    assert check_structure_break(client, "uid5", "long", lookback_bars=10) is None


def test_config_defaults_disabled():
    """По умолчанию (без переменных окружения) структурный выход выключен,
    как и остальной динамик — осознанное включение, не случайное."""
    import os
    for key in ("STRUCTURE_EXIT_ENABLED", "STRUCTURE_EXIT_ACTIVATE_R", "STRUCTURE_EXIT_LOOKBACK_BARS"):
        os.environ.pop(key, None)
    cfg = load_config()
    assert cfg["structure_exit_enabled"] is False
    assert cfg["structure_exit_activate_r"] == 0.3
    assert cfg["structure_exit_lookback_bars"] == 10


if __name__ == "__main__":
    tests = [v for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"OK   {t.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"FAIL {t.__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} тестов прошли")
    sys.exit(1 if failed else 0)
