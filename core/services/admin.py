import json
from string import Formatter
from urllib.parse import urlsplit

from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert

from core.models import AppSetting, TermsVersion

DEFAULTS = {
    "reminder_offsets": [1440, 60, 30, 0],
    "delivery_grace_minutes": 30,
    "report_template_morning": "Утренний отчёт · {date}\nНа сегодня\n{tasks}\nПросрочено: {overdue}",
    "report_template_evening": "Вечерний отчёт · {date}\nВыполнено сегодня: {completed}\n{tasks}\nПросрочено: {overdue}",
}


async def settings_values(session):
    stored = (await session.scalars(select(AppSetting))).all()
    values = dict(DEFAULTS)
    for row in stored:
        if row.key in values:
            values[row.key] = json.loads(row.value)
    return values


async def save_setting(session, key: str, raw: str):
    if key not in DEFAULTS:
        raise ValueError("Неизвестная настройка.")
    if key == "reminder_offsets":
        value = sorted(set(int(item.strip()) for item in raw.split(",")), reverse=True)
        if not 1 <= len(value) <= 8 or any(
            not 0 <= offset <= 43200 for offset in value
        ):
            raise ValueError("Укажи до восьми интервалов в минутах, от 0 до 43200.")
    elif key == "delivery_grace_minutes":
        value = int(raw)
        if not 1 <= value <= 1440:
            raise ValueError("Окно доставки — от 1 до 1440 минут.")
    else:
        value = raw.strip()
        if not 1 <= len(value) <= 1500:
            raise ValueError("Шаблон — от 1 до 1500 символов.")
        for _, field, spec, conversion in Formatter().parse(value):
            if field is not None and (
                field not in {"date", "tasks", "completed", "overdue"}
                or spec
                or conversion
            ):
                raise ValueError(
                    "Доступны поля {date}, {tasks}, {completed}, {overdue} без форматирования."
                )
    await session.execute(
        insert(AppSetting)
        .values(key=key, value=json.dumps(value, ensure_ascii=False))
        .on_conflict_do_update(
            index_elements=[AppSetting.key],
            set_={"value": json.dumps(value, ensure_ascii=False)},
        )
    )


async def publish_terms(session, *, version: str, url_terms: str, url_privacy: str):
    if not 1 <= len(version.strip()) <= 64:
        raise ValueError("Версия — от 1 до 64 символов.")
    for url in (url_terms, url_privacy):
        parsed = urlsplit(url)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or len(url) > 2000
        ):
            raise ValueError("Нужны корректные ссылки на документы.")
    await session.execute(text("SELECT pg_advisory_xact_lock(812724913)"))
    if await session.scalar(
        select(TermsVersion.id).where(TermsVersion.version == version.strip())
    ):
        raise ValueError("Эта версия уже опубликована. Используй новый номер версии.")
    await session.execute(
        update(TermsVersion)
        .where(TermsVersion.is_current.is_(True))
        .values(is_current=False)
    )
    session.add(
        TermsVersion(
            version=version.strip(),
            url_terms=url_terms,
            url_privacy=url_privacy,
            is_current=True,
        )
    )
