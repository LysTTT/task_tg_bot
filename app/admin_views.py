from html import escape
from datetime import UTC
from urllib.parse import urlencode

from core.models import TaskStatus
from core.services.teams import LABELS

TITLES = {
    "users": "Пользователи",
    "tasks": "Задачи",
    "teams": "Команды",
    "members": "Участники команды",
    "requests": "Запросы ИИ",
    "assignments": "Поручения",
    "audit": "Действия администратора",
    "settings": "Настройки и документы",
    "logs": "Журналы",
}
STATUS_LABELS = {
    "new": "Новая",
    "in_progress": "В работе",
    "completed": "Выполнена",
    "overdue": "Просрочена",
    "postponed": "Отложена",
    "cancelled": "Отменена",
}


def h(value):
    return escape(str(value) if value is not None else "—", quote=True)


def form(token, action, target, fields, label):
    return f'<form method="post" action="/admin/action"><input type="hidden" name="return_to" value=""><input type="hidden" name="csrf" value="{h(token)}"><input type="hidden" name="action" value="{h(action)}"><input type="hidden" name="target" value="{h(target)}">{fields}<button>{h(label)}</button></form>'


def table(headers, rows):
    head = "".join(f"<th>{h(value)}</th>" for value in headers)
    body = "".join(
        "<tr>" + "".join(f"<td>{value}</td>" for value in row) + "</tr>" for row in rows
    )
    if not body:
        body = f'<tr><td colspan="{len(headers)}">Записей пока нет.</td></tr>'
    return f'<div class="table"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def render(
    view,
    records,
    counts,
    token,
    *,
    page=1,
    query="",
    has_next=False,
    values=None,
    logs="",
    notice="",
    field="name",
    team_id=0,
):
    nav = "".join(
        f'<a class="{"active" if key==view else ""}" href="/admin?view={key}">{title}</a>'
        for key, title in TITLES.items()
        if key != "members"
    )
    cards = "".join(
        f'<div class="metric"><span>{h(label)}</span><strong>{number}</strong></div>'
        for label, number in counts.items()
    )
    rows = []
    if view == "users":
        for user in records:
            toggle = form(
                token,
                "block_user",
                user.telegram_id,
                f'<input type="hidden" name="value" value="{str(not user.is_blocked).lower()}">',
                "Разблокировать" if user.is_blocked else "Заблокировать",
            )
            remove = form(
                token,
                "delete_user",
                user.telegram_id,
                '<label><input type="checkbox" name="confirm" value="yes" required> Удалить все данные</label>',
                "Удалить",
            )
            rows.append(
                (
                    h(user.telegram_id),
                    h(user.first_name),
                    h(user.username),
                    h(user.timezone),
                    h(user.terms_version),
                    toggle + remove,
                )
            )
        content = table(
            ("Telegram ID", "Имя", "Username", "Часовой пояс", "Согласие", "Действия"),
            rows,
        )
    elif view == "tasks":
        for task in records:
            options = "".join(
                f'<option value="{status.value}" {"selected" if status==task.status else ""}>{STATUS_LABELS[status.value]}</option>'
                for status in TaskStatus
            )
            control = form(
                token,
                "task_status",
                task.id,
                f'<select aria-label="Статус задачи" name="value">{options}</select>',
                "Сохранить",
            )
            due = (
                task.due_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M")
                if task.due_at
                else ""
            )
            fields = f'<label>Название<input name="title" value="{h(task.title)}" maxlength="500" required></label><label>Срок UTC<input type="datetime-local" name="due_at" value="{due}"></label>'
            edit = (
                "<details><summary>Изменить задачу</summary>"
                + form(token, "task_edit", task.id, fields, "Сохранить")
                + "</details>"
            )
            remove = form(
                token,
                "delete_task",
                task.id,
                '<label><input type="checkbox" name="confirm" value="yes" required> Удалить задачу</label>',
                "Удалить",
            )
            rows.append(
                (
                    h(task.id),
                    h(task.user_id),
                    h(task.title) + edit,
                    h(task.due_at),
                    control + remove,
                )
            )
        content = table(("Номер", "Владелец", "Название", "Срок UTC", "Статус"), rows)
    elif view == "teams":
        for team in records:
            control = f'<a href="/admin?view=members&amp;team_id={team.id}">Открыть участников</a>'
            rows.append((h(team.id), h(team.name), h(team.owner_id), control))
        content = table(("Номер", "Название", "Владелец", "Участники"), rows)
    elif view == "members":
        for member, user in records:
            name = (
                " ".join(filter(None, (member.first_name, member.last_name)))
                or "Имя не заполнено"
            )
            fields = f'<input type="hidden" name="team_id" value="{team_id}"><label>Должность<input name="position" maxlength="100" value="{h(member.position or "")}"></label>'
            rows.append(
                (
                    h(name),
                    h(member.position),
                    h(member.role),
                    form(
                        token, "member_position", user.telegram_id, fields, "Сохранить"
                    ),
                )
            )
        content = '<p><a href="/admin?view=teams">К командам</a></p>' + table(
            ("Имя и фамилия", "Должность", "Роль", "Изменить должность"), rows
        )
    elif view == "assignments":
        for item in records:
            control = (
                form(token, "cancel_assignment", item.id, "", "Отменить")
                if item.status.value not in ("completed", "cancelled", "declined")
                else ""
            )
            rows.append(
                (
                    h(item.id),
                    h(item.team_id),
                    h(item.title),
                    h(item.issuer_id),
                    h(item.assignee_id),
                    h(LABELS[item.status]),
                    control,
                )
            )
        content = table(
            (
                "Номер",
                "Команда",
                "Поручение",
                "Заказчик",
                "Исполнитель",
                "Этап",
                "Действия",
            ),
            rows,
        )
    elif view == "requests":
        rows = [
            tuple(
                h(value)
                for value in (
                    item.created_at,
                    item.user_id,
                    item.model,
                    item.input_kind,
                    item.status,
                    item.duration_ms,
                    item.error_type,
                    item.request_text,
                    item.result_text,
                )
            )
            for item in records
        ]
        content = table(
            (
                "Время UTC",
                "Пользователь",
                "Модель",
                "Ввод",
                "Результат",
                "Мс",
                "Ошибка",
                "Текст запроса",
                "Ответ ИИ",
            ),
            rows,
        )
    elif view == "audit":
        rows = [
            tuple(
                h(value)
                for value in (
                    item.created_at,
                    item.actor,
                    item.action,
                    item.target,
                    item.details,
                )
            )
            for item in records
        ]
        content = table(("Время UTC", "Кто", "Действие", "Объект", "Подробности"), rows)
    elif view == "logs":
        content = (
            '<p><a href="?view=logs&q=taskbot.log">Бот</a> · <a href="?view=logs&q=scheduler.log">Планировщик</a> · <a href="?view=logs&q=web.log">Веб-сервер</a></p><pre>'
            + h(logs)
            + "</pre>"
        )
    else:
        content = "<section><h2>Публикация документов</h2><p>Новая версия запросит повторное согласие пользователей.</p>"
        fields = '<label>Версия<input name="version" maxlength="64" required></label><label>Ссылка на соглашение<input type="url" name="url_terms" required></label><label>Политика данных<input type="url" name="url_privacy" required></label>'
        content += (
            form(token, "terms", "", fields, "Опубликовать")
            + "</section><section><h2>Напоминания и отчёты</h2>"
        )
        labels = {
            "reminder_offsets": "Интервалы до срока в минутах через запятую",
            "delivery_grace_minutes": "Окно доставки после простоя, минут",
            "report_template_morning": "Утренний шаблон",
            "report_template_evening": "Вечерний шаблон",
        }
        for key, value in values.items():
            raw = ", ".join(map(str, value)) if isinstance(value, list) else str(value)
            fields = f'<label>{h(labels[key])}<textarea name="value" rows="3" required>{h(raw)}</textarea></label><input type="hidden" name="key" value="{key}">'
            content += form(token, "setting", key, fields, "Сохранить")
        content += (
            "<p>Поля шаблонов — {date}, {tasks}, {completed}, {overdue}.</p></section>"
        )
    filters = ""
    categories = {
        "users": {"name": "Имя", "id": "Telegram ID", "username": "Ник Telegram"},
        "tasks": {
            "title": "Название",
            "id": "ID задачи",
            "user_id": "ID владельца",
            "status": "Статус",
        },
        "teams": {"name": "Название", "id": "ID команды", "owner_id": "ID владельца"},
        "assignments": {
            "title": "Название",
            "id": "ID поручения",
            "issuer_id": "ID заказчика",
            "assignee_id": "ID исполнителя",
        },
    }
    if view in categories:
        options = "".join(
            f'<option value="{key}" {"selected" if key == field else ""}>{label}</option>'
            for key, label in categories[view].items()
        )
        filters = f'<form method="get" id="search-form"><input type="hidden" name="view" value="{view}"><label>Искать по<select name="field">{options}</select></label><label>Поиск<input name="q" value="{h(query)}" autocomplete="off"></label><button>Найти</button></form>'
    pages = ""
    if page > 1:
        pages += f'<a href="/admin?{h(urlencode({"view":view,"q":query,"field":field,"team_id":team_id,"page":page-1}))}">← Назад</a> '
    if has_next:
        pages += f'<a href="/admin?{h(urlencode({"view":view,"q":query,"field":field,"team_id":team_id,"page":page+1}))}">Дальше →</a>'
    page_html = f"""<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>TaskBot · {TITLES[view]}</title>
<style>body{{margin:0;background:#f1f4f8;color:#182235;font:15px Inter,Arial,sans-serif}}*{{box-sizing:border-box}}aside{{background:#15273e;color:white;width:235px;position:fixed;inset:0 auto 0 0;padding:32px 20px}}aside strong{{display:block;font-size:25px;margin-bottom:32px}}a{{color:#2459a1}}aside a{{display:block;color:#dce7f7;padding:12px;text-decoration:none;border-radius:7px}}aside a.active{{background:#2b4668;color:white}}main{{margin-left:235px;padding:35px;max-width:1600px}}h1{{font-size:30px;margin-top:0}}h2{{font-size:20px}}.metrics{{display:flex;gap:14px;flex-wrap:wrap;margin-bottom:28px}}.metric{{background:white;border:1px solid #d8e0ea;border-radius:10px;padding:18px 24px;min-width:160px}}.metric span{{display:block;color:#53647a}}.metric strong{{display:block;font-size:30px;margin-top:8px}}.table{{overflow:auto;background:white;border:1px solid #d8e0ea;border-radius:10px}}table{{width:100%;border-collapse:collapse}}td,th{{padding:14px;text-align:left;vertical-align:top;border-bottom:1px solid #e4e9ef;max-width:380px;overflow-wrap:anywhere}}th{{background:#eaf0f7}}form{{display:flex;gap:8px;flex-wrap:wrap;align-items:end;margin:8px 0 14px}}label{{display:flex;flex-direction:column;gap:5px}}label:has(input[type=checkbox]){{flex-direction:row;align-items:center}}input,select,textarea{{font:inherit;border:1px solid #aebdd0;border-radius:5px;padding:8px;background:white;max-width:100%}}textarea{{width:520px}}button{{font:inherit;border:0;border-radius:5px;padding:10px 13px;background:#2459a1;color:white;cursor:pointer}}button:hover{{background:#163e75}}section{{background:white;border:1px solid #d8e0ea;border-radius:10px;padding:22px;margin-bottom:20px}}pre{{background:#15273e;color:#dce7f7;padding:20px;white-space:pre-wrap;overflow-wrap:anywhere;border-radius:10px}}.notice{{padding:14px;background:#e1f0e5;margin-bottom:20px}}.pages{{padding:20px 0}}@media(max-width:850px){{aside{{position:static;width:auto;padding:18px}}aside strong{{margin-bottom:12px}}aside a{{display:inline-block}}main{{margin-left:0;padding:20px}}}}</style></head>
<body><aside><strong>TaskBot</strong><nav>{nav}</nav></aside><main><h1>{TITLES[view]}</h1><div class="metrics">{cards}</div>{'<p class="notice">'+h(notice)+'</p>' if notice else ''}{filters}<div id="results">{content}<nav>{pages}</nav></div></main><script src="/admin.js" defer></script></body></html>"""
    current_url = "/admin?" + urlencode(
        {"view": view, "q": query, "field": field, "team_id": team_id, "page": page}
    )
    return page_html.replace(
        'name="return_to" value=""', 'name="return_to" value="' + h(current_url) + '"'
    )
