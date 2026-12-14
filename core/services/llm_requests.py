import logging

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core.config import BotSettings
from core.models import LlmRequest

logger = logging.getLogger(__name__)


async def record_parse_result(
    sessions: async_sessionmaker[AsyncSession], settings: BotSettings, *,
    user_id: int, from_voice: bool, duration_ms: int, error_type: str | None = None,
) -> None:
    try:
        async with sessions.begin() as session:
            session.add(LlmRequest(
                user_id=user_id, model=settings.gemini_model,
                input_kind="voice" if from_voice else "text",
                status="error" if error_type else "success",
                duration_ms=max(0, duration_ms), error_type=error_type,
            ))
    except SQLAlchemyError as error:
        logger.warning("Не удалось записать результат разбора ИИ: %s", type(error).__name__)
