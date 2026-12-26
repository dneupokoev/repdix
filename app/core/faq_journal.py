# app/core/faq_journal.py
dv_file_version = '261225.01'
"""Журнал действий по /faq и разметка матчинга (MySQL, ``db_repdix.faq_actions``).

Метки «какие пары людей/админа считают похожими вопросами» — единственный
сигнал, который нельзя восстановить задним числом: они рождаются только в
момент действия админа. Журнал хранит их как append-only записи (типы —
константы ``ACTION_*``):

- ``approve`` — одобрение группы вопросов из отчёта ``/faq`` (вызывается
  из ``engine._faq_approve``);
- ``merge`` / ``split`` — ручное объединение/разъединение групп;
- ``match_miss`` — промах лексического матчинга: overlap ниже порога, но
  вопрос признан тем же;
- ``match_false_positive`` — ложное срабатывание: overlap выше порога, но
  вопрос другой.

Контекст записи позволяет восстановить, о каких вопросах/группах шла речь
и при каких условиях: текст вопроса и его нормализованный ключ
(``question_norm_key``), номер группы в отчёте, ход телеметрии
(``turn_uid``); для событий матчинга — вопрос и uid кандидата,
сработавший ``overlap`` и значение ``threshold``; произвольный ``details``
(JSON).

Запись — ``log_faq_action``: fail-open для аналитики (любая ошибка БД —
WARNING, основной сценарий не роняется). Пул — ``TelemetryStore.pool``;
таблица ``faq_actions`` создаётся ``TelemetryStore.start()`` (DDL —
app/core/telemetry.py::_SCHEMA_FAQ_ACTIONS).

Точки вызова (состояние на 2026-12-07):
- ``approve`` — встроено в обработчик ``/faq approve`` (app/core/engine.py);
- ``merge``/``split`` — точек вызова нет: команд ручного объединения/
  разъединения групп в текущем UX не существует (не выдумывались);
- ``match_miss``/``match_false_positive`` — точек вызова нет: подтверждений
  лексического матчинга в текущем UX нет (``find_similar_faq``
  используется только для инъекции примеров в промпт, без разметки).
  Контекст матча для будущих точек готов:
  ``faq_store.describe_faq_matches`` отдаёт те же пары, что и подбор для
  инжекта (порог не меняется), с ``overlap``, ``threshold`` и
  нормализованными ключами входящего вопроса и кандидата
  (``question_norm_key`` — без дублирования нормализации);
  ``question_norm`` входящего вопроса этот журнал вычисляет сам из
  текста. Нюанс промаха: пары ниже порога в подбор для инжекта не
  попадают — точке ``match_miss`` понадобится уметь оценивать
  произвольную пару.
Хелпер принимает все пять типов: при появлении команд/кнопок вызывать его
из соответствующих обработчиков (логику группировки и overlap при этом
не менять).
"""

import json
import logging
from datetime import datetime

import aiomysql

from app.core.faq_report import question_norm_key
from app.core.settings import APP_VERSION
from app.core.uid_gen import uid_gen

logger = logging.getLogger(__name__)

# Типы действий журнала (значения колонки faq_actions.action).
ACTION_APPROVE = "approve"
ACTION_MERGE = "merge"
ACTION_SPLIT = "split"
ACTION_MATCH_MISS = "match_miss"
ACTION_MATCH_FALSE_POSITIVE = "match_false_positive"

_ACTIONS = frozenset({
    ACTION_APPROVE,
    ACTION_MERGE,
    ACTION_SPLIT,
    ACTION_MATCH_MISS,
    ACTION_MATCH_FALSE_POSITIVE,
})

# Кап текстов контекста (вопрос/кандидат): записи журнала должны оставаться
# компактными для аналитических выборок; полный текст вопроса — в turns.
_CONTEXT_TEXT_LIMIT = 2000

# Порядок колонок совпадает с порядком полей в log_faq_action().
_INSERT_FAQ_ACTION = """
INSERT INTO faq_actions (
    uid, ts, action, actor_id, turn_uid, group_index,
    question, question_norm, candidate_question, candidate_uid,
    overlap, threshold, details, app_version
) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
"""


def _to_bigint(value: object) -> int | None:
    """Конвертирует ID (actor/turn/candidate uid) в int для BIGINT-колонки.

    Args:
        value: исходное значение (строка ядра, число или None).

    Returns:
        Целое число или None, если значение отсутствует/нечисловое
        (журнал best-effort: запись при этом не блокируется).
    """
    if value is None:
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _to_int(value: object) -> int | None:
    """Конвертирует номер группы в int для SMALLINT UNSIGNED-колонки.

    Args:
        value: исходное значение (число, строка или None).

    Returns:
        Целое число или None (NULL в колонке), если значение не число.
    """
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _to_float(value: object) -> float | None:
    """Конвертирует overlap/threshold в float для DOUBLE-колонки.

    Args:
        value: исходное значение (число, строка или None).

    Returns:
        Дробное число или None (NULL в колонке), если значение не число.
    """
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_text(value: object, limit: int) -> str | None:
    """Приводит текстовое поле контекста к строке и обрезает до капа.

    Журнал best-effort: лучше потерять хвост длинного вопроса, чем всю
    запись (строгий режим MySQL отклонил бы строку целиком).

    Args:
        value: исходное значение (строка или None).
        limit: кап текста в символах.

    Returns:
        Строка не длиннее ``limit`` или None.
    """
    if value is None:
        return None
    text = str(value)
    return text[:limit] if len(text) > limit else text


async def log_faq_action(
    pool: aiomysql.Pool | None,
    action: str,
    *,
    actor_id: object = None,
    turn_uid: object = None,
    group_index: object = None,
    question: object = None,
    candidate_question: object = None,
    candidate_uid: object = None,
    overlap: object = None,
    threshold: object = None,
    details: dict | None = None,
    app_version: object = APP_VERSION,
) -> bool:
    """Записывает действие журнала в ``faq_actions`` (fail-open).

    Ошибка журналирования НЕ роняет основной сценарий: любая проблема БД
    логируется как WARNING, функция возвращает False. Вызов для аналитики —
    best-effort; таблицу ``faq_actions`` создаёт ``TelemetryStore.start()``.

    Args:
        pool: пул aiomysql из ``TelemetryStore.pool`` (None — журнал
            выключен, запись пропускается).
        action: тип действия (константы ``ACTION_*`` модуля). Неизвестный
            тип — пропуск записи с WARNING.
        actor_id: user_id админа, выполнившего действие.
        turn_uid: uid хода телеметрии, породившего действие.
        group_index: номер группы в отчёте /faq (1-based).
        question: текст вопроса (контекст); нормализованный ключ
            ``question_norm`` вычисляется здесь же через
            ``question_norm_key`` (без дублирования нормализации у
            вызывающей стороны; пустой вопрос → NULL).
        candidate_question: текст вопроса кандидата FAQ-примера.
        candidate_uid: uid строки faq_examples кандидата.
        overlap: overlap coefficient кандидата (события матчинга).
        threshold: порог, относительно которого интерпретируется overlap.
        details: произвольный контекст (сериализуется в JSON).
        app_version: версия приложения на момент действия (по умолчанию
            единая ``APP_VERSION`` из app/core/settings.py).

    Returns:
        True — запись выполнена; False — пул не задан, неизвестный тип
        действия или ошибка БД (WARNING).
    """
    if pool is None:
        logger.debug(
            "faq journal: пул не задан — действие %s не записано", action,
        )
        return False
    if action not in _ACTIONS:
        logger.warning(
            "faq journal: неизвестный тип действия %r — запись пропущена",
            action,
        )
        return False
    try:
        params = (
            uid_gen.generate(_sync=True),
            datetime.now(),
            action,
            _to_bigint(actor_id),
            _to_bigint(turn_uid),
            _to_int(group_index),
            _to_text(question, _CONTEXT_TEXT_LIMIT),
            question_norm_key(str(question)) if question is not None else None,
            _to_text(candidate_question, _CONTEXT_TEXT_LIMIT),
            _to_bigint(candidate_uid),
            _to_float(overlap),
            _to_float(threshold),
            json.dumps(details, ensure_ascii=False, sort_keys=True)
            if details else None,
            _to_text(app_version, 32),
        )
        async with pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(_INSERT_FAQ_ACTION, params)
    except Exception as e:
        logger.warning(
            "faq journal: не удалось записать действие %s: %s", action, e,
        )
        return False
    return True
