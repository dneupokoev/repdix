# app/core/uid_gen.py
dv_file_version = '261207.01'
"""Переносимый генератор 18-значных uid (unix-время 1/100 секунды + инкремент).

Результат — целое число ровно из 18 цифр (для текущего эпохального времени):
- 12 цифр — текущее unix-время в сотых долях секунды, с заворотом
  по модулю 10**12 (≈ раз в 317 лет);
- 6 цифр — сквозной инкремент в оперативной памяти (000000-999999): начинается
  с нуля при каждом запуске процесса, при переполнении обнуляется, после чего
  вызывающая сторона делает паузу 1/100 секунды, чтобы timestamp гарантированно
  сдвинулся до начала нового цикла инкремента.

Модуль самодостаточен: только стандартная библиотека (time, asyncio, threading),
импортов других модулей приложения нет — один файл переносится копированием в
любой проект. Аналог `libdixpy/uuid_bigint_incr.py` с исправленными дефектами:

- единый `threading.Lock` на синхронный и асинхронный пути: смешанные вызовы
  из потоков и корутин не дают гонку по инкременту (в оригинале были два
  независимых лока, не исключавших друг друга);
- пауза при переполнении в асинхронном режиме — `await asyncio.sleep()`,
  без блокировки event loop (в оригинале `time.sleep()` внутри корутины);
- нет `asyncio.Lock`, привязанного к первому event loop (второй луп в
  оригинале падал с RuntimeError);
- защита от отката часов: при шаге `time.time()` назад (NTP, ручная смена)
  timestamp искусственно сдвигается вперёд на 1 сотую секунды; большой скачок
  назад (> допуска ≈ 27.8 часов) трактуется как заворот 10**12 и принимается.

Использование:

    from app.core.uid_gen import uid_gen

    uid = uid_gen.generate(_sync=True)   # синхронный вызов → int
    uid = await uid_gen.generate()       # внутри работающего event loop → Task

Экземпляр класса ``UidGenerator`` владеет независимым счётчиком; ``uid_gen`` —
инстанция по умолчанию для всего процесса.
"""

import asyncio
import threading
import time

_TIMESTAMP_DIGITS = 12               # разрядов под timestamp-часть
_INCREMENT_DIGITS = 6                # разрядов под инкремент-часть
_TIMESTAMP_MOD = 10 ** _TIMESTAMP_DIGITS      # модуль заворота времени
_TS_SHIFT = 10 ** _INCREMENT_DIGITS           # сдвиг timestamp-части (10**6)
_INCREMENT_MAX = _TS_SHIFT - 1                # максимальный инкремент (999999)
_RESET_PAUSE_SEC = 0.01              # пауза при сбросе инкремента (1/100 с)
# Если timestamp «откатился» назад меньше чем на это значение (в сотых долях
# секунды, ≈ 27.8 часов) — считаем его откатом часов (NTP/ручной шаг) и
# искусственно сдвигаем вперёд; больше — это заворот 10**12, принимаем как есть.
_REGRESSION_TOLERANCE_CS = 10 ** 7


class UidGenerator:
    """Генератор 18-значных uid со сквозным инкрементом.

    Формула: ``uid = timestamp * 10**6 + increment``, где timestamp — unix-время
    в 1/100 секунды (12 цифр), increment — счётчик 0…999999 (младшие 6 цифр,
    ведущие нули сохраняются арифметически). Потокобезопасен: единственная
    критическая секция — резервирование пары (timestamp, increment) под
    ``threading.Lock``; пауза при переполнении выполняется вне лока.
    """

    def __init__(self) -> None:
        """Создаёт генератор с независимым счётчиком (инкремент начинается с 0)."""
        self._increment = 0
        self._last_ts = -1  # сентинел: на первом вызове защита не срабатывает
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    # Публичный API
    # ------------------------------------------------------------------
    def generate(self, *, _sync: bool = False) -> int | asyncio.Future[int]:
        """Формирует следующий uid.

        Контекст определяется автоматически: внутри работающего event loop
        возвращается Task (его нужно дождаться), иначе — int сразу.

        Args:
            _sync: True — принудительно синхронный вызов (int сразу, даже
                внутри event loop); False (по умолчанию) — автоопределение
                контекста.

        Returns:
            int | asyncio.Future[int]: 18-значный uid (или Task с ним).
        """
        if _sync or not self._is_async_context():
            uid, needs_pause = self._reserve()
            if needs_pause:
                time.sleep(_RESET_PAUSE_SEC)
            return uid
        return asyncio.ensure_future(self._async_generate())

    # ------------------------------------------------------------------
    # Внутренняя реализация
    # ------------------------------------------------------------------
    async def _async_generate(self) -> int:
        """Асинхронная генерация: пауза переполнения не блокирует event loop."""
        uid, needs_pause = self._reserve()
        if needs_pause:
            await asyncio.sleep(_RESET_PAUSE_SEC)
        return uid

    def _reserve(self) -> tuple[int, bool]:
        """Атомарно резервирует следующую пару (timestamp, increment).

        Returns:
            tuple[int, bool]: (uid, флаг сброса инкремента — вызывающая
            сторона обязана выдержать паузу 1/100 секунды).
        """
        with self._lock:
            ts = self._now_cs()
            if ts < self._last_ts:
                if self._last_ts - ts >= _REGRESSION_TOLERANCE_CS:
                    pass  # заворот 10**12 timestamp — принимаем новое значение
                else:
                    # Часы шагнули назад (NTP/ручная смена): искусственно
                    # сдвигаем вперёд, чтобы не выдать дубли уже выданных uid.
                    ts = (self._last_ts + 1) % _TIMESTAMP_MOD
            self._last_ts = ts

            increment = self._increment
            if increment >= _INCREMENT_MAX:
                # Переполнение: этот вызов использует 999999, счётчик
                # обнуляется, вызывающая сторона должна выдержать паузу 1/100 с.
                self._increment = 0
                needs_pause = True
            else:
                self._increment = increment + 1
                needs_pause = False

            return ts * _TS_SHIFT + increment, needs_pause

    def _now_cs(self) -> int:
        """Текущее unix-время в 1/100 секунды (12 цифр).

        Returns:
            int: ``int(time.time() * 100) % 10**12``.
        """
        return int(time.time() * 100) % _TIMESTAMP_MOD

    @staticmethod
    def _is_async_context() -> bool:
        """Проверяет наличие работающего event loop в текущем потоке.

        Returns:
            bool: True внутри корутины, False иначе.
        """
        try:
            asyncio.get_running_loop()
            return True
        except RuntimeError:
            return False


# Инстанция по умолчанию: счётчик общий на весь процесс (аналог синглтона
# uuid_gen в libdixpy).
uid_gen = UidGenerator()

__all__ = ["UidGenerator", "uid_gen"]
