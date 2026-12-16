# Развёртывание TaskBot

Требуется Linux-сервер с Docker Engine и Compose v2, домен с A-записью на сервер и открытые порты 80/443. PostgreSQL, Redis и панель публикуются только на localhost. Для первого скачивания модели faster-whisper нужен интернет и свободная память под модель small. Подбирайте размер сервера по реальному потреблению.

## Первый запуск через webhook

```sh
git clone https://github.com/LysTTT/task_tg_bot.git
cd task_tg_bot
cp .env.example .env
```

Заполните `.env`. Обязательны надёжный `POSTGRES_PASSWORD`, `BOT_TOKEN`, `ADMIN_PASSWORD` от 12 символов, `DOMAIN`, `TLS_EMAIL`, `WEBHOOK_URL=https://ваш-домен/telegram/webhook` и `WEBHOOK_SECRET` от 32 символов. Секрет webhook можно создать командой `openssl rand -hex 32`. Укажите `GEMINI_API_KEY` для разбора задач и поиска. Храните `.env` только на сервере, ограничьте доступ к нему `chmod 600 .env`.

В командах ниже используются все три файла Compose. Удобно задать функцию в текущем shell

```sh
dc() { docker compose -f compose.yaml -f compose.bot.yaml -f deploy/compose.prod.yaml "$@"; }
dc --profile web --profile backup up --build -d
```

Планировщик и миграции запустятся автоматически. Caddy выпустит и обновит сертификат HTTPS. Остановите ранее запущенный polling на компьютере или сервере. Убедитесь, что `https://ваш-домен/health` возвращает успешный ответ, и зарегистрируйте webhook

```sh
dc run --rm --no-deps web python -m app.webhook set
dc run --rm --no-deps web python -m app.webhook status
```

Панель находится по адресу `https://ваш-домен/admin`. Войдите с `ADMIN_USERNAME` и `ADMIN_PASSWORD`. Опубликуйте соглашение и политику с собственными ссылками в настройках панели. После публикации новой версии потребуется повторное согласие пользователей. Основное меню и выбор задач используют reply-кнопки, inline-режим для них не нужен.

Веб-сервис запускается одним процессом. Защита от повторных Telegram update и состояние диалогов хранятся в Redis. Планировщик защищён отдельной блокировкой PostgreSQL.

## Локальный запуск панели вместе с polling

```sh
docker compose -f compose.yaml -f compose.bot.yaml up --build -d bot scheduler web
```

При пустом `WEBHOOK_SECRET` веб-сервис обслуживает панель, приём webhook отключён. Открывайте http://127.0.0.1:8080/admin. Для возвращения с webhook к polling сначала выполните `python -m app.webhook delete` с нужным `.env`, затем остановите веб-приём и запустите polling.

## Резервные копии

Сервис `backup` делает PostgreSQL dump при запуске и далее раз в сутки. Файлы и SHA256 находятся в `backups/`, каталог исключён из Git. Срок хранения задаёт `BACKUP_RETENTION_DAYS`, по умолчанию 30 дней. Приватные данные содержатся и в копиях. Переносите их в защищённое хранилище вне сервера, иначе потеря диска уничтожит и базу, и копии. Автоматическая отправка во внешнее хранилище требует ваших реквизитов и здесь не настроена.

Разовая копия

```sh
dc run --rm --entrypoint sh backup /scripts/backup.sh
```

Проверяйте логи `dc logs backup`. Сбой резервного копирования печатается в лог, следующая плановая попытка будет через сутки.

## Восстановление

Восстановление заменяет содержимое выбранной базы. Сначала сохраните текущую копию и остановите обработчики. Подставьте настоящее имя файла из `backups/`

```sh
dc run --rm --entrypoint sh backup /scripts/backup.sh
dc stop web scheduler backup bot
dc run --rm -e RESTORE_CONFIRM=ERASE_DATABASE --entrypoint sh backup /scripts/restore.sh taskbot-YYYYMMDDTHHMMSSZ-XXXXXX.dump
dc run --rm migrate
dc --profile web --profile backup up -d
```

Скрипт проверяет контрольную сумму и выполняет восстановление одной транзакцией. Для проверки копии без изменения рабочей базы используйте отдельную базу и переопределите `PGDATABASE`. Восстановление PostgreSQL не восстанавливает Redis. Потерянные черновики можно ввести заново, сохранённые задачи и очередь уведомлений находятся в PostgreSQL.

## Обновление

Сначала выполните резервное копирование. Затем

```sh
git pull --ff-only
dc stop web scheduler bot
dc build
dc run --rm migrate
dc --profile web --profile backup up -d
dc logs --tail 50 web scheduler
```

Проверяйте `/health` и отправку тестовой задачи. Логи доступны также в `logs/web.log`, `logs/scheduler.log`, `logs/taskbot.log` и автоматически очищаются ежемесячно. Не выполняйте `docker compose down -v` для рабочей установки, эта команда удаляет тома с данными.
