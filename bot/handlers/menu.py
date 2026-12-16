from aiogram import F, Router
from aiogram.filters import CommandObject, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from bot.handlers import start, tasks
from bot.handlers.search import search_tasks
from core.config import BotSettings
from bot.menu import ACTIONS, CANCEL, HELP, HOME, SECTIONS, keyboard

router = Router()
router.message.filter(F.chat.type == "private", F.from_user)

WAITING_FOR_VALUE = "menu:waiting"
TASK_COMMANDS = {
    **dict.fromkeys(tasks.LISTS, tasks.list_tasks),
    "task": tasks.show_task,
    "deadline": tasks.set_deadline,
    "timezone": start.set_timezone,
    "morning": start.set_report_time,
    "evening": start.set_report_time,
}
PROFILE_COMMANDS = {
    "settings": start.show_settings,
    "terms": start.show_terms,
    "consent": start.show_consent,
    "export_consent": start.export_consent,
}


@router.message(F.text.in_({HOME, HELP, CANCEL, *SECTIONS, *ACTIONS}))
async def open_menu(
    message: Message, state: FSMContext, session_factory, settings: BotSettings
) -> None:
    data = await state.get_data()
    section = data.get("menu_section", HOME)
    await state.set_state(None)
    await state.update_data(menu_command=None, ai_input=None)
    label = message.text

    if label == HELP:
        await start.show_help(message)
    elif label == CANCEL:
        await message.answer("Ввод отменён.", reply_markup=keyboard(section))
    elif label == HOME or label in SECTIONS:
        await state.update_data(menu_section=label)
        await message.answer(
            SECTIONS[label][1] if label in SECTIONS else "Выбери действие в меню.",
            reply_markup=keyboard(label),
        )
    else:
        command, _, prompt = ACTIONS[label]
        if command in ("task", "deadline"):
            from bot.handlers.task_picker import open_task_picker

            await open_task_picker(
                message,
                session_factory,
                message.from_user.id,
                "card" if command == "task" else "deadline",
                settings=settings,
            )
        elif prompt:
            await state.update_data(menu_command=command)
            await state.set_state(WAITING_FOR_VALUE)
            await message.answer(prompt)
        elif command == "delete_me":
            await start.confirm_delete(message)
        elif command in PROFILE_COMMANDS:
            await PROFILE_COMMANDS[command](message, session_factory)
        else:
            await TASK_COMMANDS[command](
                message,
                CommandObject(command=command),
                session_factory,
                **({"settings": settings} if command in tasks.LISTS else {})
            )


@router.message(StateFilter(WAITING_FOR_VALUE), F.text, ~F.text.startswith("/"))
async def receive_value(
    message: Message, state: FSMContext, session_factory, settings: BotSettings
) -> None:
    data = await state.get_data()
    command = data["menu_command"]
    await state.set_state(None)
    await state.update_data(menu_command=None, ai_input=None)
    parsed = CommandObject(command=command, args=message.text.strip())
    if command == "search":
        await search_tasks(message, parsed, settings, state, session_factory)
    else:
        await TASK_COMMANDS[command](message, parsed, session_factory)
