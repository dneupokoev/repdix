# backfill_question_norm.py
dv_file_version = '261207.01'
"""Ручной батчевый бэкфилл ``turns.question_norm``/``turns.question_norm_ver``.

Запуск из корня проекта с настроенными ``DB_REPDIX_*`` (``pipenv`` загружает
``.env`` автоматически):

    pipenv run python backfill_question_norm.py [--batch-size 500] [--dry-run]

Что делает скрипт:

1. выбирает батчами строки ``turns``, у которых версия нормализации не
   текущая (``question_norm_ver IS NULL`` — история до введения колонок,
   либо отличается от ``NORMALIZATION_VERSION`` — правила нормализации
   изменились);
2. для каждой строки вычисляет sha256-хеш нормализованного вопроса через
   ``app.core.faq_report.question_norm_key`` — ту же функцию, которой
   движок ключует новые ходы при записи (нормализация не дублируется);
3. обновляет ``question_norm``/``question_norm_ver`` по ``uid``.

Идемпотентен: после успешного прогона все строки имеют текущую версию —
повторный запуск ничего не находит и завершается no-op. После повышения
``NORMALIZATION_VERSION`` скрипт можно запускать повторно: строки со
старой версией пересчитаются по новым правилам. Ходы с пустым вопросом
(нормализованный ключ None) ключа не получают, но получают текущую версию
— повторный бэкфилл их пропускает (сходимость гарантирована).

``--dry-run``: только подсчёт/логирование, запись в БД не выполняется.
Автоматического бэкфилла при старте приложения нет — скрипт запускается
вручную, батчами (``--batch-size``, по умолчанию 500 строк за итерацию).
"""

import argparse
import asyncio
import logging
import sys

from dotenv import load_dotenv

from app.core.faq_report import NORMALIZATION_VERSION, question_norm_key
from app.core.telemetry import TelemetryStore

logger = logging.getLogger(__name__)

# Батч строк «не текущей версии» за одну итерацию (ORDER BY uid — детерминированный порядок).
_SELECT_BATCH = """
SELECT uid, question FROM turns
 WHERE question_norm_ver IS NULL OR question_norm_ver <> %s
 ORDER BY uid LIMIT %s
"""

# Точечное обновление ключа и версии по uid (идемпотентно: повтор той же
# строки с той же версией в выборку не попадёт).
_UPDATE_ONE = """
UPDATE turns SET question_norm = %s, question_norm_ver = %s WHERE uid = %s
"""


async def main() -> int:
    """Выполняет бэкфилл; возвращает код возврата процесса."""
    parser = argparse.ArgumentParser(
        description="Бэкфилл turns.question_norm/question_norm_ver "
                    "(ручной, батчами, идемпотентный).",
    )
    parser.add_argument(
        "--batch-size", type=int, default=500,
        help="размер батча строк за итерацию (по умолчанию 500)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="только посчитать строки без записи в БД",
    )
    args = parser.parse_args()
    if args.batch_size < 1:
        parser.error("--batch-size должен быть >= 1")

    load_dotenv(override=False)
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s",
    )

    store = TelemetryStore()
    await store.start()
    if not store.enabled or store.pool is None:
        logger.error(
            "DB_REPDIX_* не настроены или нет связи с db_repdix — "
            "бэкфилл невозможен",
        )
        return 1

    try:
        if args.dry_run:
            async with store.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "SELECT COUNT(*) FROM turns"
                        " WHERE question_norm_ver IS NULL"
                        " OR question_norm_ver <> %s",
                        (NORMALIZATION_VERSION,),
                    )
                    (count,) = await cur.fetchone()
            logger.info(
                "dry-run: строк без текущей версии нормализации v%s — %d "
                "(запись не выполнялась)", NORMALIZATION_VERSION, count,
            )
            return 0

        total = 0
        while True:
            async with store.pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        _SELECT_BATCH, (NORMALIZATION_VERSION, args.batch_size),
                    )
                    rows = await cur.fetchall()
                    if not rows:
                        break
                    for uid, question in rows:
                        key = question_norm_key(str(question or ""))
                        await cur.execute(
                            _UPDATE_ONE, (key, NORMALIZATION_VERSION, uid),
                        )
            total += len(rows)
            logger.info(
                "бэкфилл: обработано %d строк (всего %d, версия v%s)",
                len(rows), total, NORMALIZATION_VERSION,
            )
            if len(rows) < args.batch_size:
                break
        logger.info(
            "бэкфилл завершён: обновлено %d строк (версия v%s)",
            total, NORMALIZATION_VERSION,
        )
        return 0
    finally:
        await store.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
