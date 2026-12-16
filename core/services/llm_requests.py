import logging
from datetime import UTC, datetime, timedelta
from sqlalchemy import delete

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core.config import BotSettings
from core.models import LlmRequest

logger = logging.getLogger(__name__)


async def record_parse_result(
    sessions: async_sessionmaker[AsyncSession],
    settings: BotSettings,
    *,
    user_id: int,
    from_voice: bool,
    duration_ms: int,
    error_type: str | None = None,
    request_text: str | None = None,
    result_text: str | None = None,
) -> None:
    try:
        async with sessions.begin() as session:
            await purge_old_requests(session)
            session.add(
                LlmRequest(
                    user_id=user_id,
                    model=settings.gemini_model,
                    input_kind="voice" if from_voice else "text",
                    status="error" if error_type else "success",
                    duration_ms=max(0, duration_ms),
                    error_type=error_type,
                    request_text=request_text,
                    result_text=result_text,
                )
            )
    except SQLAlchemyError as error:
        logger.warning(
            "Не удалось записать результат разбора ИИ: %s", type(error).__name__
        )


async def purge_old_requests(session) -> None:
    await session.execute(
        delete(LlmRequest).where(
            LlmRequest.created_at < datetime.now(UTC) - timedelta(days=7)
        )
    )
