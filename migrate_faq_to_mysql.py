# migrate_faq_to_mysql.py
dv_file_version = '261207.01'
"""Разовый перенос FAQ-примеров из Redis (``repdix:faq``) в MySQL (``db_repdix.faq_examples``).

Запуск из корня проекта с настроенными ``REDIS_*`` и ``DB_REPDIX_*``
(``pipenv`` загружает ``.env`` автоматически):

    pipenv run python migrate_faq_to_mysql.py

Что делает скрипт:

1. читает ключ Redis ``repdix:faq`` (JSON-список записей
   «вопрос → проверенный SQL» старой Redis-версии хранилища);
2. добавляет в ``faq_examples`` записи, нормализованного вопроса которых
   ещё нет в таблице (дедупликация — ``normalize_question``, та же
   семантика, что у ``/faq approve``); существующие записи не трогаются;
3. после успешной записи в БД удаляет ключ Redis (данные переехали в
   MySQL; Redis остаётся только для кэшей сессий с TTL).

Идемпотентен: повторный запуск безопасен — дубликаты пропускаются, ключ
удаляется только после успешной записи. Если ключа нет — no-op (код 0).
При любой ошибке БД ключ Redis НЕ удаляется (код 1) — данные остаются
в исходном хранилище, перенос можно повторить.
"""

import asyncio
import json
import logging
import os
import sys
from datetime import datetime

import redis.asyncio as aioredis
from dotenv import load_dotenv

from app.core.faq_report import normalize_question
from app.core.faq_store import load_faq_entries, save_faq_entries
from app.core.telemetry import TelemetryStore

logger = logging.getLogger(__name__)

# Ключ списка FAQ-примеров в Redis (старая Redis-версия faq_store).
FAQ_KEY = "repdix:faq"


def _created_at(value: object) -> str:
    """created_at записи Redis: сохранить исходную метку или откатиться на now.

    Битая метка не должна ронять миграцию (колонка created_at NOT NULL) —
    для такой записи используется текущее время.

    Args:
        value: значение ``created_at`` из записи Redis (ISO-строка или None).

    Returns:
        Корректная ISO-строка даты.
    """
    try:
        datetime.fromisoformat(str(value))
        return str(value)
    except (TypeError, ValueError):
        return datetime.now().isoformat()


async def main() -> int:
    """Выполняет перенос; возвращает код возврата процесса."""
    load_dotenv(override=False)
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s",
    )

    store = TelemetryStore()
    await store.start()
    if not store.enabled or store.pool is None:
        logger.error(
            "DB_REPDIX_* не настроены или нет связи с db_repdix — "
            "миграция невозможна",
        )
        return 1

    client = aioredis.Redis(
        host=os.environ.get("REDIS_HOST", "localhost"),
        port=int(os.environ.get("REDIS_PORT") or "6379"),
        password=os.environ.get("REDIS_PASSWORD") or None,
        decode_responses=True,
        socket_timeout=10,
    )
    try:
        raw = await client.get(FAQ_KEY)
        if raw is None:
            logger.info("ключ %s отсутствует — мигрировать нечего", FAQ_KEY)
            return 0
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            logger.error("битый JSON в %s — ключ не удалён", FAQ_KEY)
            return 1
        if not isinstance(data, list):
            logger.error("%s — не список, ключ не удалён", FAQ_KEY)
            return 1

        valid = [
            entry for entry in data
            if isinstance(entry, dict) and entry.get("question") and entry.get("sql")
        ]
        invalid_count = len(data) - len(valid)

        existing = await load_faq_entries(store.pool)
        existing_norms = {
            normalize_question(str(entry.get("question") or ""))
            for entry in existing
        }
        new_entries: list[dict] = []
        duplicated = 0
        for entry in valid:
            norm = normalize_question(str(entry.get("question")))
            if not norm or norm in existing_norms:
                duplicated += 1
                continue
            existing_norms.add(norm)
            new_entries.append({
                "question": str(entry.get("question")),
                "sql": str(entry.get("sql")),
                "created_at": _created_at(entry.get("created_at")),
                "approved_by": str(entry.get("approved_by") or ""),
                "source_ts": str(entry.get("source_ts") or ""),
            })

        if new_entries:
            saved = await save_faq_entries(store.pool, existing + new_entries)
            if not saved:
                logger.error(
                    "не удалось записать faq_examples — ключ %s не удалён",
                    FAQ_KEY,
                )
                return 1

        await client.delete(FAQ_KEY)
        logger.info(
            "миграция завершена: в ключе %s — %d записей; перенесено %d, "
            "пропущено дубликатов %d, невалидных %d; ключ удалён",
            FAQ_KEY, len(data), len(new_entries), duplicated, invalid_count,
        )
        return 0
    finally:
        await client.aclose()
        await store.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
