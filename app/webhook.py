import argparse
import asyncio
from urllib.parse import urlsplit

from aiogram import Bot
from core.config import WebSettings


async def run(action):
    settings = WebSettings()
    async with Bot(token=settings.bot_token.get_secret_value()) as bot:
        if action == "set":
            url = urlsplit(settings.webhook_url)
            if (
                url.scheme != "https"
                or not url.hostname
                or url.username
                or url.query
                or url.fragment
                or not url.path.endswith("/telegram/webhook")
                or not settings.webhook_secret.get_secret_value()
            ):
                raise ValueError(
                    "Задай WEBHOOK_URL=https://домен/telegram/webhook и WEBHOOK_SECRET в окружении."
                )
            await bot.set_webhook(
                settings.webhook_url,
                secret_token=settings.webhook_secret.get_secret_value(),
                allowed_updates=["message", "callback_query", "inline_query"],
                drop_pending_updates=False,
            )
            print("Webhook зарегистрирован.")
        elif action == "delete":
            await bot.delete_webhook(drop_pending_updates=False)
            print("Webhook отключён. Можно запускать polling.")
        else:
            info = await bot.get_webhook_info()
            print(
                "Webhook включён:",
                bool(info.url),
                "Ожидают обработки:",
                info.pending_update_count,
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["set", "delete", "status"])
    asyncio.run(run(parser.parse_args().action))
