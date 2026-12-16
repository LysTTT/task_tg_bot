import asyncio
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit, urlencode
from contextlib import asynccontextmanager, suppress
from hashlib import sha256
import hmac
import re
import secrets
from time import time

from aiogram import Bot
from aiogram.types import Update
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, FileResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import ValidationError
from redis.asyncio import Redis
from sqlalchemy import delete, func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.admin_views import TITLES, render
from core.config import WebSettings
from core.database import create_db_engine
from core.logging_config import LOG_PATH, clear_logs_monthly, setup_logging
from core.models import (
    AdminAudit,
    Assignment,
    LlmRequest,
    Task,
    TaskEvent,
    TaskStatus,
    Team,
    TeamMember,
    User,
)
from core.services.admin import publish_terms, save_setting, settings_values
from core.services.tasks import change_status
from core.services.users import delete_user
from core.services.teams import transition_assignment


def csrf_token(settings):
    raw = f"{int(time())}.{secrets.token_hex(16)}"
    signature = hmac.new(
        settings.admin_password.get_secret_value().encode(), raw.encode(), sha256
    ).hexdigest()
    return raw + "." + signature


def check_csrf(settings, token):
    try:
        stamp, nonce, signature = token.split(".")
        age = time() - int(stamp)
        raw = stamp + "." + nonce
        expected = hmac.new(
            settings.admin_password.get_secret_value().encode(), raw.encode(), sha256
        ).hexdigest()
        return -30 <= age <= 3600 and hmac.compare_digest(signature, expected)
    except (ValueError, TypeError, OverflowError):
        return False


def create_app(settings=None, sessions=None):
    @asynccontextmanager
    async def lifespan(app):
        config = settings or WebSettings()
        log_file = setup_logging(LOG_PATH.with_name("web.log"))
        engine = create_db_engine(config) if sessions is None else None
        app.state.settings = config
        app.state.sessions = sessions or async_sessionmaker(
            engine, expire_on_commit=False
        )
        app.state.redis = Redis(host=config.redis_host, port=config.redis_port)
        cleanup = asyncio.create_task(clear_logs_monthly(log_file))
        try:
            yield
        finally:
            cleanup.cancel()
            with suppress(asyncio.CancelledError):
                await cleanup
            if app.state.notification_worker is not None:
                app.state.notification_worker.cancel()
                with suppress(asyncio.CancelledError):
                    await app.state.notification_worker
            from core.services.speech import close_speech

            await close_speech()
            if app.state.dispatcher is not None:
                await app.state.dispatcher.fsm.close()
                await app.state.bot.session.close()
                for router in app.state.dispatcher.sub_routers:
                    router._parent_router = None
                app.state.dispatcher.sub_routers.clear()
                app.state.dispatcher = None
                app.state.bot = None
                app.state.notification_worker = None
            await app.state.redis.aclose()
            if engine is not None:
                await engine.dispose()

    app = FastAPI(
        title="TaskBot",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings = settings
    app.state.sessions = sessions
    app.state.dispatcher = None
    app.state.bot = None
    app.state.notification_worker = None
    app.state.dispatcher_lock = asyncio.Lock()
    security = HTTPBasic(auto_error=False)

    async def admin(
        request: Request, credentials: HTTPBasicCredentials | None = Depends(security)
    ):
        config = request.app.state.settings
        if not config.admin_password.get_secret_value():
            raise HTTPException(503, "Задай ADMIN_PASSWORD в окружении веб-сервера.")
        valid = (
            credentials is not None
            and secrets.compare_digest(
                credentials.username.encode(), config.admin_username.encode()
            )
            and secrets.compare_digest(
                credentials.password.encode(),
                config.admin_password.get_secret_value().encode(),
            )
        )
        if not valid:
            raise HTTPException(
                401, "Нужен вход администратора.", headers={"WWW-Authenticate": "Basic"}
            )
        return config.admin_username

    @app.middleware("http")
    async def headers(request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; form-action 'self'"
        )
        return response

    @app.get("/health")
    async def health(request: Request):
        database = False
        cache = False
        try:
            async with request.app.state.sessions() as session:
                database = await session.scalar(text("SELECT 1")) == 1
            cache = bool(await request.app.state.redis.ping())
        except Exception:
            pass
        return JSONResponse(
            {
                "status": "ok" if database and cache else "degraded",
                "database": database,
                "redis": cache,
            },
            status_code=200 if database and cache else 503,
        )

    @app.get("/admin.js")
    async def admin_script():
        return FileResponse(
            Path(__file__).with_name("admin.js"), media_type="text/javascript"
        )

    @app.get("/")
    async def root():
        return RedirectResponse("/admin")

    @app.get("/admin", response_class=HTMLResponse)
    async def dashboard(
        request: Request,
        view: str = "users",
        page: int = Query(1, ge=1, le=1000000),
        q: str = Query("", max_length=200),
        field: str = Query("name", max_length=30),
        team_id: int = Query(0, ge=0, lt=2**31),
        notice: str = Query("", max_length=100),
        actor=Depends(admin),
    ):
        if view not in TITLES:
            raise HTTPException(404, "Раздел не найден.")
        config = request.app.state.settings
        if view == "requests":
            from core.services.llm_requests import purge_old_requests

            async with request.app.state.sessions.begin() as session:
                await purge_old_requests(session)
        async with request.app.state.sessions() as session:
            counts = {
                label: await session.scalar(select(func.count()).select_from(model))
                for label, model in (
                    ("Пользователи", User),
                    ("Задачи", Task),
                    ("Команды", Team),
                    ("Поручения", Assignment),
                )
            }
            values = await settings_values(session) if view == "settings" else None
            mapping = {
                "users": User,
                "tasks": Task,
                "teams": Team,
                "requests": LlmRequest,
                "assignments": Assignment,
                "audit": AdminAudit,
            }
            records = []
            if view == "members":
                records = list(
                    (
                        await session.execute(
                            select(TeamMember, User)
                            .join(User, User.telegram_id == TeamMember.user_id)
                            .where(TeamMember.team_id == team_id)
                            .order_by(TeamMember.user_id)
                            .offset((page - 1) * 25)
                            .limit(26)
                        )
                    ).all()
                )
            if view in mapping:
                model = mapping[view]
                query = select(model)
                fields = {
                    "users": {
                        "id": User.telegram_id,
                        "name": User.first_name,
                        "username": User.username,
                    },
                    "tasks": {
                        "id": Task.id,
                        "title": Task.title,
                        "user_id": Task.user_id,
                        "status": Task.status,
                    },
                    "teams": {
                        "id": Team.id,
                        "name": Team.name,
                        "owner_id": Team.owner_id,
                    },
                    "assignments": {
                        "id": Assignment.id,
                        "title": Assignment.title,
                        "issuer_id": Assignment.issuer_id,
                        "assignee_id": Assignment.assignee_id,
                    },
                }
                choices = fields.get(view, {})
                if choices:
                    if field not in choices:
                        field = next(
                            key
                            for key in choices
                            if key
                            not in (
                                "id",
                                "user_id",
                                "owner_id",
                                "issuer_id",
                                "assignee_id",
                            )
                        )
                    if q:
                        column = choices[field]
                        from sqlalchemy import cast, Text

                        query = query.where(
                            cast(column, Text).startswith(q, autoescape=True)
                            if field.endswith("id")
                            else cast(column, Text).icontains(q, autoescape=True)
                        )
                order = User.telegram_id if view == "users" else model.id
                records = list(
                    await session.scalars(
                        query.order_by(order.desc()).offset((page - 1) * 25).limit(26)
                    )
                )
        logs = ""
        if view == "logs":
            filename = q or "taskbot.log"
            if filename not in {"taskbot.log", "scheduler.log", "web.log"}:
                raise HTTPException(400, "Неверный журнал.")
            path = LOG_PATH.with_name(filename)
            if path.exists():
                with path.open("rb") as file:
                    file.seek(0, 2)
                    file.seek(max(0, file.tell() - 100000))
                    logs = file.read().decode("utf-8", errors="replace")
                logs = "\n".join(logs.splitlines()[-200:])
                logs = re.sub(
                    r"[0-9]{6,}:[A-Za-z0-9_-]{25,}|AIza[A-Za-z0-9_-]{25,}",
                    "[СКРЫТО]",
                    logs,
                )
                for value in (
                    config.bot_token,
                    config.gemini_api_key,
                    config.admin_password,
                    config.webhook_secret,
                ):
                    if value.get_secret_value():
                        logs = logs.replace(value.get_secret_value(), "[СКРЫТО]")
            else:
                logs = "Журнал пока пуст."
        return render(
            view,
            records[:25],
            counts,
            csrf_token(config),
            page=page,
            query=q,
            has_next=len(records) > 25,
            values=values,
            logs=logs,
            notice=notice,
            field=field,
            team_id=team_id,
        )

    @app.post("/admin/action")
    async def action(request: Request, actor=Depends(admin)):
        data = await request.form(max_fields=30, max_files=0)
        if not check_csrf(request.app.state.settings, str(data.get("csrf", ""))):
            raise HTTPException(403, "Обнови страницу перед действием.")
        operation = str(data.get("action", ""))
        target = str(data.get("target", ""))
        details = ""
        try:
            async with request.app.state.sessions.begin() as session:
                if operation in ("block_user", "delete_user"):
                    number = int(target)
                    if not 0 < number < 2**63:
                        raise ValueError("Неверный пользователь.")
                    user = await session.get(User, number, with_for_update=True)
                    if user is None:
                        raise ValueError("Пользователь не найден.")
                    if operation == "delete_user":
                        if data.get("confirm") != "yes":
                            raise ValueError("Подтверди удаление данных.")
                        await delete_user(session, number)
                    else:
                        user.is_blocked = data.get("value") == "true"
                        details = f"blocked={user.is_blocked}"
                elif operation == "task_status":
                    number = int(target)
                    if not 0 < number < 2**63:
                        raise ValueError("Неверная задача.")
                    task = await session.get(Task, number)
                    if task is None:
                        raise ValueError("Задача не найдена.")
                    status = TaskStatus(str(data.get("value")))
                    await change_status(
                        session, user_id=task.user_id, task_id=task.id, status=status
                    )
                    details = status.value
                elif operation in ("task_edit", "delete_task"):
                    number = int(target)
                    if not 0 < number < 2**63:
                        raise ValueError("Неверная задача.")
                    task = await session.get(Task, number, with_for_update=True)
                    if task is None:
                        raise ValueError("Задача не найдена.")
                    if operation == "delete_task":
                        if data.get("confirm") != "yes":
                            raise ValueError("Подтверди удаление задачи.")
                        await session.execute(
                            delete(TaskEvent).where(TaskEvent.task_id == number)
                        )
                        await session.delete(task)
                    else:
                        title = str(data.get("title", "")).strip()
                        if not 1 <= len(title) <= 500:
                            raise ValueError("Название — от 1 до 500 символов.")
                        raw_due = str(data.get("due_at", ""))
                        due = datetime.fromisoformat(raw_due) if raw_due else None
                        if due is not None:
                            due = (
                                due.replace(tzinfo=UTC)
                                if due.tzinfo is None
                                else due.astimezone(UTC)
                            )
                        if due is None:
                            task.recurrence = None
                            task.recurrence_day = None
                            task.recurrence_time = None
                        task.title = title
                        task.due_at = due
                        if task.status == TaskStatus.OVERDUE and (
                            due is None or due > datetime.now(UTC)
                        ):
                            await change_status(
                                session,
                                user_id=task.user_id,
                                task_id=task.id,
                                status=TaskStatus.NEW,
                            )
                elif operation == "member_position":
                    member = await session.get(
                        TeamMember,
                        (int(data.get("team_id", "0")), int(target)),
                        with_for_update=True,
                    )
                    if member is None:
                        raise ValueError("Участник не найден.")
                    position = str(data.get("position", "")).strip()
                    if len(position) > 100:
                        raise ValueError("Должность — до 100 символов.")
                    member.position = position or None
                elif operation == "delete_team":
                    number = int(target)
                    if not 0 < number < 2**31 or data.get("confirm") != "yes":
                        raise ValueError("Подтверди удаление команды.")
                    team = await session.get(Team, number, with_for_update=True)
                    if team is None:
                        raise ValueError("Команда не найдена.")
                    await session.delete(team)
                elif operation == "cancel_assignment":
                    number = int(target)
                    if not 0 < number < 2**63:
                        raise ValueError("Неверное поручение.")
                    item = await session.get(Assignment, number)
                    if item is None:
                        raise ValueError("Поручение не найдено.")
                    await transition_assignment(
                        session,
                        user_id=item.issuer_id,
                        assignment_id=number,
                        action="cancelled",
                    )
                elif operation == "terms":
                    await publish_terms(
                        session,
                        version=str(data.get("version", "")),
                        url_terms=str(data.get("url_terms", "")),
                        url_privacy=str(data.get("url_privacy", "")),
                    )
                    target = str(data.get("version", ""))
                elif operation == "setting":
                    target = str(data.get("key", ""))
                    await save_setting(session, target, str(data.get("value", "")))
                else:
                    raise ValueError("Неизвестное действие.")
                session.add(
                    AdminAudit(
                        actor=actor, action=operation, target=target, details=details
                    )
                )
        except (ValueError, IntegrityError) as error:
            raise HTTPException(
                400,
                (
                    str(error)
                    if isinstance(error, ValueError)
                    else "Изменение конфликтует с текущими данными."
                ),
            ) from None
        if request.headers.get("X-Requested-With") == "fetch":
            return JSONResponse({"notice": "Изменения сохранены"})
        previous = urlsplit(
            str(data.get("return_to") or request.headers.get("referer", "/admin"))
        )
        target_url = "/admin"
        if previous.path == "/admin" and previous.netloc in ("", request.url.netloc):
            target_url += "?" + previous.query + "&notice=" + "Изменения+сохранены"
        return RedirectResponse(target_url, status_code=303)

    @app.post("/telegram/webhook")
    async def telegram(request: Request):
        config = request.app.state.settings
        secret = config.webhook_secret.get_secret_value()
        if not secret:
            raise HTTPException(404)
        if not secrets.compare_digest(
            request.headers.get("X-Telegram-Bot-Api-Secret-Token", "").encode(),
            secret.encode(),
        ):
            raise HTTPException(403)
        body = await request.body()
        if len(body) > 1000000:
            raise HTTPException(413)
        try:
            update = Update.model_validate_json(body)
        except ValidationError:
            raise HTTPException(400, "Неверный Telegram update.") from None
        async with request.app.state.dispatcher_lock:
            if request.app.state.dispatcher is None:
                from bot.runtime import create_dispatcher

                request.app.state.dispatcher = create_dispatcher(
                    config, request.app.state.sessions
                )
                request.app.state.bot = Bot(token=config.bot_token.get_secret_value())
                from bot.reply_navigation import ReplyRequestMiddleware

                request.app.state.bot.session.middleware(
                    ReplyRequestMiddleware(request.app.state.dispatcher["redis"])
                )
                from bot.notifications import notification_worker

                request.app.state.notification_worker = asyncio.create_task(
                    notification_worker(
                        request.app.state.bot, request.app.state.sessions
                    )
                )
        await request.app.state.dispatcher.feed_webhook_update(
            request.app.state.bot, update
        )
        return {"ok": True}

    return app


app = create_app()

if __name__ == "__main__":
    import uvicorn

    settings = WebSettings()
    setup_logging(LOG_PATH.with_name("web.log"))
    uvicorn.run(app, host=settings.web_host, port=settings.web_port, log_config=None)
