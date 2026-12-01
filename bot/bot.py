#!/usr/bin/env python3
"""Telegram-бот на python-telegram-bot 22.x."""

import asyncio
import io
import logging
import os
import re
import shlex
import secrets
from collections import deque
from pathlib import Path

import paramiko
import psycopg
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
    ConversationHandler,
)


def load_env():
    """Загрузить простые KEY=VALUE настройки из .env без python-dotenv."""
    try:
        with Path(__file__).with_name(".env").open(encoding="utf-8") as file:
            for line in file:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = (part.strip() for part in line.split("=", 1))
                if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                os.environ.setdefault(key, value)
    except FileNotFoundError:
        pass


load_env()
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[
        logging.FileHandler(os.getenv("BOT_LOG_FILE", "logfile.txt"), encoding="utf-8"),
        logging.StreamHandler(),
    ],
    force=True,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)
TOKEN = os.getenv("TOKEN", "").strip()
ALLOWED_USERS = {
    int(x)
    for x in os.getenv("TELEGRAM_ALLOWED_USER_IDS", "").split(",")
    if x.strip()
}

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE_RE = re.compile(
    r"(?<![\w+])(?:8|\+7)(?:\d{10}|[ \t-]*(?:\(\d{3}\)|\d{3})"
    r"[ \t-]*\d{3}[ \t-]*\d{2}[ \t-]*\d{2})(?!\w)"
)
PASSWORD_RE = re.compile(r"^(?=.*[A-Z])(?=.*[a-z])(?=.*\d)(?=.*[!@#$%^&*()]).{8,}$")
SEARCH, PASSWORD, PACKAGE = range(3)
MAX_TEXT = 3800

COMMANDS = {
    "get_release": ("Релиз ОС", "cat /etc/os-release"),
    "get_uname": (
        "Архитектура, имя хоста и версия ядра",
        "printf 'Архитектура: '; uname -m; "
        "printf 'Имя хоста: '; uname -n; "
        "printf 'Версия ядра: '; uname -r",
    ),
    "get_uptime": ("Время работы", "uptime -p"),
    "get_df": ("Файловые системы", "df -hT"),
    "get_free": ("Оперативная память", "free -h"),
    "get_mpstat": ("Статистика CPU", "mpstat 1 1"),
    "get_w": ("Пользователи", "w"),
    "get_auths": ("Последние 10 входов", "last -F -n 10"),
    "get_critical": (
        "Последние 5 критических событий",
        "journalctl -p 0..2 -n 5 --no-pager",
    ),
    "get_ps": (
        "Все процессы",
        "printf 'Всего процессов: '; ps -e -o pid= | wc -l; "
        "ps -eo pid,ppid,user,%cpu,%mem,stat,comm --sort=-%cpu",
    ),
    "get_ss": ("Сетевые порты", "ss -tulpen"),
    "get_services": (
        "Запущенные сервисы",
        "systemctl list-units --type=service --state=running --no-pager",
    ),
}

TABLE_QUERIES = {
    "users": "SELECT id, name, email FROM users ORDER BY id",
    "info": "SELECT id, phone, home FROM info ORDER BY id",
}


def database_config(replica=False):
    if replica:
        host_key = "DB_REPL_HOST"
        port_key = "DB_REPL_PORT"
        user_key = "DB_REPL_USER"
        password_key = "DB_REPL_PASSWORD"
    else:
        host_key = "DB_HOST"
        port_key = "DB_PORT"
        user_key = "DB_USER"
        password_key = "DB_PASSWORD"

    host = os.getenv(host_key, "").strip()
    database = os.getenv("DB_DATABASE", "").strip()
    user = os.getenv(user_key, "").strip()
    password = os.getenv(password_key, "")

    if not host or not database or not user or not password:
        raise RuntimeError(
            f"Проверьте настройки {host_key}, {user_key}, "
            f"{password_key} и DB_DATABASE в .env."
        )

    try:
        port = int(os.getenv(port_key, "5432"))
    except ValueError as error:
        raise RuntimeError(f"{port_key} должен быть числом.") from error

    if not 1 <= port <= 65535:
        raise RuntimeError(f"{port_key} должен быть от 1 до 65535.")

    return {
        "host": host,
        "port": port,
        "dbname": database,
        "user": user,
        "password": password,
        "connect_timeout": 5,
    }


def fetch_table(table):
    query = TABLE_QUERIES.get(table)
    if query is None:
        raise ValueError("Неизвестная таблица.")

    with psycopg.connect(**database_config(replica=True)) as connection:
        with connection.cursor() as cursor:
            cursor.execute(query)
            return cursor.fetchall()


def save_found_to_db(kind, values):
    values = list(dict.fromkeys(values))
    inserted = 0

    with psycopg.connect(**database_config(replica=False)) as connection:
        with connection.cursor() as cursor:
            for value in values:
                if kind == "email":
                    cursor.execute(
                        "INSERT INTO users (name, email) VALUES (%s, %s) "
                        "ON CONFLICT (email) DO NOTHING "
                        "RETURNING id",
                        ("Не указано", value),
                    )
                elif kind == "phone":
                    cursor.execute(
                        "INSERT INTO info (phone, home) VALUES (%s, %s) "
                        "ON CONFLICT (phone) DO NOTHING "
                        "RETURNING id",
                        (value, "Не указано"),
                    )
                else:
                    raise ValueError("Неизвестный тип данных.")

                if cursor.fetchone() is not None:
                    inserted += 1

    return inserted, len(values) - inserted


async def find_start(update, context):
    command = update.message.text.split()[0].split("@", 1)[0].lstrip("/")
    logger.info("user_id=%s command=/%s started", update.effective_user.id, command)

    context.user_data.pop("pending_found", None)
    context.user_data["search"] = "email" if command == "find_email" else "phone"

    prompt = (
        "Введите текст для поиска email-адресов:"
        if command == "find_email"
        else "Введите текст для поиска номеров телефонов:"
    )
    await update.message.reply_text(prompt)
    return SEARCH


async def find_text(update, context):
    text = update.message.text
    mode = context.user_data.pop("search", None)

    if mode == "email":
        found = list(dict.fromkeys(EMAIL_RE.findall(text)))
        title = "Найденные email-адреса:"
    else:
        phones = {}
        for match in PHONE_RE.finditer(text):
            phone = match.group().strip()
            digits = re.sub(r"\D", "", phone)
            key = "7" + digits[1:] if digits.startswith("8") else digits
            phones.setdefault(key, phone)

        found = list(phones.values())
        title = "Найденные номера телефонов:"

    logger.info(
        "user_id=%s search=%s matches=%d",
        update.effective_user.id,
        mode,
        len(found),
    )

    if not found:
        await update.message.reply_text("Ничего не найдено.")
        return ConversationHandler.END

    context.user_data["pending_found"] = {
        "kind": mode,
        "values": found,
        "request_id": secrets.token_hex(8),
        "chat_id": update.effective_chat.id,
    }

    result = "\n".join(f"{i}. {value}" for i, value in enumerate(found, 1))
    await send_result(update.message, title, result, f"found_{mode}.txt")

    request_id = context.user_data["pending_found"]["request_id"]
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("Сохранить", callback_data=f"save_yes:{request_id}"),
        InlineKeyboardButton("Не сохранять", callback_data=f"save_no:{request_id}"),
    ]])
    await update.message.reply_text(
        "Записать найденные данные в базу?",
        reply_markup=keyboard,
    )
    return ConversationHandler.END


async def save_found(update, context):
    query = update.callback_query
    if not await allowed(update):
        await query.answer()
        return
    pending = context.user_data.get("pending_found")
    action, _, request_id = query.data.partition(":")

    if (not pending or pending["request_id"] != request_id
            or pending["chat_id"] != update.effective_chat.id):
        await query.answer("Этот запрос уже завершён.", show_alert=True)
        return

    await query.answer()
    context.user_data.pop("pending_found", None)

    if action == "save_no":
        logger.info(
            "user_id=%s database_save declined kind=%s",
            update.effective_user.id,
            pending["kind"],
        )
        await query.edit_message_text(
            "Запись отменена. База данных не изменена."
        )
        return

    logger.info(
        "user_id=%s database_save started kind=%s count=%d",
        update.effective_user.id,
        pending["kind"],
        len(pending["values"]),
    )

    try:
        inserted, duplicates = await asyncio.to_thread(
            save_found_to_db,
            pending["kind"],
            pending["values"],
        )
    except Exception as error:
        logger.error(
            "database_save_failed kind=%s error=%s",
            pending["kind"],
            error,
        )
        await query.edit_message_text(
            f"Не удалось записать данные в БД: {str(error)[:700]}"
        )
        return

    logger.info(
        "user_id=%s database_save completed kind=%s inserted=%d duplicates=%d",
        update.effective_user.id,
        pending["kind"],
        inserted,
        duplicates,
    )
    await query.edit_message_text(
        f"Запись завершена.\n"
        f"Добавлено: {inserted}\n"
        f"Уже было в таблице: {duplicates}"
    )


async def password_start(update, context):
    logger.info("user_id=%s command=/verify_password started", update.effective_user.id)
    if update.effective_chat.type != "private":
        await update.message.reply_text("Проверка доступна только в личном чате.")
        return ConversationHandler.END

    await update.message.reply_text(
        "Введите тестовый пароль. Не используйте настоящий пароль."
    )
    return PASSWORD


async def password_check(update, context):
    strong = bool(PASSWORD_RE.fullmatch(update.message.text))
    logger.info("user_id=%s password_check completed", update.effective_user.id)

    try:
        await update.message.delete()
    except TelegramError:
        pass

    await context.bot.send_message(
        update.effective_chat.id,
        "Пароль сложный" if strong else "Пароль простой",
    )
    return ConversationHandler.END


async def allowed(update):
    user_id = update.effective_user.id

    if update.effective_chat.type != "private":
        logger.warning("user_id=%s monitor denied: non-private chat", user_id)
        await update.effective_message.reply_text(
            "Команды мониторинга доступны только в личном чате."
        )
        return False

    if not ALLOWED_USERS:
        logger.warning("user_id=%s monitor denied: allowlist is empty", user_id)
        await update.effective_message.reply_text(
            "Добавьте свой Telegram ID в TELEGRAM_ALLOWED_USER_IDS в .env."
        )
        return False

    if user_id not in ALLOWED_USERS:
        logger.warning("user_id=%s monitor denied: not in allowlist", user_id)
        await update.effective_message.reply_text("У вас нет доступа к мониторингу и БД.")
        return False

    return True


def ssh(command, timeout=30):
    host = os.getenv("RM_HOST", "").strip()
    user = os.getenv("RM_USER", "").strip()
    password = os.getenv("RM_PASSWORD", "")

    if not host or not user or not password:
        raise RuntimeError("Заполните RM_HOST, RM_USER и RM_PASSWORD в .env.")

    try:
        port = int(os.getenv("RM_PORT", "22"))
    except ValueError as error:
        raise RuntimeError("RM_PORT должен быть числом.") from error

    if not 1 <= port <= 65535:
        raise RuntimeError("RM_PORT должен быть от 1 до 65535.")

    client = paramiko.SSHClient()
    client.load_system_host_keys()
    public_host_key = os.getenv("RM_HOST_KEY", "").strip()
    if public_host_key:
        host_name = host if port == 22 else f"[{host}]:{port}"
        entry = paramiko.hostkeys.HostKeyEntry.from_line(f"{host_name} {public_host_key}")
        if entry is None or entry.key is None:
            raise RuntimeError("RM_HOST_KEY должен содержать тип и открытый ключ SSH-сервера.")
        client.get_host_keys().add(host_name, entry.key.get_name(), entry.key)
    client.set_missing_host_key_policy(paramiko.RejectPolicy())

    try:
        client.connect(
            hostname=host,
            port=port,
            username=user,
            password=password,
            timeout=10,
            auth_timeout=10,
            banner_timeout=10,
            look_for_keys=False,
            allow_agent=False,
        )
        stdin, stdout, stderr = client.exec_command(command, timeout=timeout)
        stdin.close()
        output = stdout.read().decode("utf-8", errors="replace").strip()
        error = stderr.read().decode("utf-8", errors="replace").strip()
        status = stdout.channel.recv_exit_status()
    finally:
        client.close()

    if status:
        raise RuntimeError((error or output or f"Код ошибки {status}")[:1000])

    return output or error or "Команда выполнена, вывод пуст."


async def send_result(message, title, text, filename="report.txt", as_file=False):
    text = f"{title}\n\n{text}"

    if not as_file and len(text) <= MAX_TEXT:
        await message.reply_text(text)
    else:
        document = InputFile(
            io.BytesIO(text.encode("utf-8")),
            filename=filename,
        )
        await message.reply_document(
            document=document,
            caption=title[:900],
            connect_timeout=20,
            read_timeout=60,
            write_timeout=60,
            pool_timeout=20,
        )


async def list_table(update, context, table):
    if not await allowed(update):
        return

    command = "get_emails" if table == "users" else "get_phone_numbers"
    logger.info(
        "user_id=%s command=/%s requested",
        update.effective_user.id,
        command,
    )

    try:
        rows = await asyncio.to_thread(fetch_table, table)
    except Exception as error:
        logger.error(
            "database_read_failed table=%s error=%s",
            table,
            error,
        )
        await update.message.reply_text(
            f"Не удалось прочитать данные из PostgreSQL: {str(error)[:700]}"
        )
        return

    logger.info(
        "user_id=%s command=/%s completed rows=%d",
        update.effective_user.id,
        command,
        len(rows),
    )

    if table == "users":
        title = "Email-адреса из таблицы users"
        text = "\n".join(
            f"{row_id}. {email} — имя: {name}"
            for row_id, name, email in rows
        )
    else:
        title = "Номера телефонов из таблицы info"
        text = "\n".join(
            f"{row_id}. {phone} — адрес: {home}"
            for row_id, phone, home in rows
        )

    await send_result(
        update.message,
        title,
        text or "Таблица пока пуста.",
        f"{table}.txt",
    )


def table_handler(table):
    async def handler(update, context):
        await list_table(update, context, table)
    return handler


def replication_report():
    """Состояние физических primary/standby и реальные журналы их контейнеров."""
    sections = []
    queries = [
        (False, "Основная БД", "SELECT application_name, client_addr::text, state, sync_state, "
         "sent_lsn::text, replay_lsn::text FROM pg_stat_replication"),
        (True, "Реплика", "SELECT status, sender_host, sender_port, slot_name, "
         "latest_end_lsn::text FROM pg_stat_wal_receiver"),
    ]
    for replica, title, sql in queries:
        with psycopg.connect(**database_config(replica)) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_is_in_recovery()")
                recovery = cursor.fetchone()[0]
                cursor.execute(sql)
                headings = [column.name for column in cursor.description]
                rows = cursor.fetchall()
        sections.append(f"{title}: pg_is_in_recovery()={recovery}\n"
                        + " | ".join(headings) + "\n"
                        + ("\n".join(" | ".join(map(str, row)) for row in rows)
                           or "Активного соединения репликации нет."))
    for env_key, title in [("PG_PRIMARY_LOG_DIR", "Журнал основной БД"),
                           ("PG_REPLICA_LOG_DIR", "Журнал реплики")]:
        directory = os.getenv(env_key)
        lines = deque(maxlen=40)
        if directory:
            files = sorted(Path(directory).glob("*.log"), key=lambda p: p.stat().st_mtime)[-2:]
            for path in files:
                # Bound file reads even when PostgreSQL has produced a large journal.
                with path.open("rb") as stream:
                    size = stream.seek(0, 2)
                    stream.seek(max(0, size - 262144))
                    if size > 262144:
                        stream.readline()
                    for line in stream.read().decode("utf-8", errors="replace").splitlines():
                        if re.search(r"replicat|streaming|walreceiver|walsender|standby|recovery", line, re.I):
                            lines.append(line)
        sections.append(title + ":\n" + ("\n".join(lines) or "Подходящих строк журнала пока нет."))
    return "\n\n".join(sections)


async def get_repl_logs(update, context):
    if not await allowed(update):
        return
    try:
        report = await asyncio.to_thread(replication_report)
    except Exception:
        logger.exception("replication_report_failed")
        await update.effective_message.reply_text("Не удалось получить состояние репликации. Проверьте журналы контейнеров БД.")
        return
    await send_result(update.effective_message, "Репликация PostgreSQL", report, "replication.txt")


async def monitor(update, context, name):
    if not await allowed(update):
        return

    logger.info("user_id=%s command=/%s requested", update.effective_user.id, name)
    title, command = COMMANDS[name]

    try:
        result = await asyncio.to_thread(ssh, command)
    except Exception as error:
        logger.exception("Ошибка SSH-команды %s", name)
        await update.message.reply_text(
            f"SSH-команда не выполнена:\n{str(error)[:1000]}"
        )
        return

    logger.info("user_id=%s command=/%s SSH completed", update.effective_user.id, name)

    try:
        await send_result(update.message, title, result, f"{name}.txt")
    except Exception:
        logger.exception("Не удалось отправить результат в Telegram")
        await update.message.reply_text(
            "Данные получены, но Telegram не подтвердил отправку. "
            "Проверьте результат выше; если его нет, повторите команду."
        )


def monitor_handler(name):
    async def handler(update, context):
        await monitor(update, context, name)
    return handler


async def apt_query(update, context, name):
    if not await allowed(update):
        return ConversationHandler.END

    logger.info("user_id=%s command=/get_apt_list requested", update.effective_user.id)
    name = name.strip()

    if name.lower() in {"все", "all", "*"}:
        title = "Все установленные пакеты"
        command = "dpkg-query -W -f='${binary:Package}\\t${Version}\\n'"
        filename = "apt_packages.txt"
        as_file = True
    else:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+:-]{0,127}", name):
            await update.message.reply_text(
                "Введите имя пакета или слово «все»."
            )
            return PACKAGE

        title = f"Пакет: {name}"
        command = f"apt-cache policy {shlex.quote(name)}"
        filename = "apt_package.txt"
        as_file = False

    try:
        result = await asyncio.to_thread(ssh, command, 45)
    except Exception as error:
        logger.exception("Ошибка SSH при запросе пакетов")
        await update.message.reply_text(
            f"SSH-команда не выполнена:\n{str(error)[:1000]}"
        )
        return ConversationHandler.END

    logger.info("user_id=%s command=/get_apt_list SSH completed", update.effective_user.id)

    try:
        await send_result(update.message, title, result, filename, as_file)
    except Exception:
        logger.exception("Не удалось отправить результат пакета в Telegram")
        await update.message.reply_text(
            "Данные получены, но Telegram не подтвердил отправку. "
            "Проверьте результат файла/сообщения выше; если его нет, повторите запрос."
        )

    return ConversationHandler.END


async def apt_input(update, context):
    return await apt_query(update, context, update.message.text)


async def apt_start(update, context):
    if context.args:
        return await apt_query(update, context, " ".join(context.args))

    if not await allowed(update):
        return ConversationHandler.END

    logger.info("user_id=%s command=/get_apt_list started", update.effective_user.id)
    await update.message.reply_text(
        "Напишите «все» или отправьте имя пакета для поиска."
    )
    return PACKAGE


async def start(update, context):
    logger.info("user_id=%s command=/start", update.effective_user.id)
    await update.message.reply_text("Привет! Список команд: /help")


async def help_command(update, context):
    await update.message.reply_text(
        "Поиск: /find_email, /find_phone_number\n"
        "Пароль: /verify_password\n"
        "Мониторинг Linux-системы\n"
        "Информация об ОС: /get_release\n"
        "Архитектура процессора, имя хоста системы и версия ядра: /get_uname\n"
        "О времени работы: /get_uptime\n"
        "Состояние файловой системы: /get_df\n"
        "Состояние ОЗУ: /get_free\n"
        "Информация о производительности системы: /get_mpstat\n"
        "Информация о работающих пользователях: /get_w\n"
        "Последние 10 входов: /get_auths\n"
        "Последние 5 критических событий: /get_critical\n"
        "Запущенные процессы: /get_ps\n"
        "Список используемых портов: /get_ss\n"
        "Список установленных пакетов: /get_apt_list\n"
        "Список запущенных сервисов: /get_services\n"
        "Логи репликации: /get_repl_logs\n"
        "Email-адреса из БД: /get_emails\n"
        "Номера телефонов из БД: /get_phone_numbers\n"
        "/myid — Telegram ID; /cancel — отмена"
    )


async def my_id(update, context):
    logger.info("user_id=%s command=/myid", update.effective_user.id)
    await update.message.reply_text(
        f"Ваш Telegram ID: {update.effective_user.id}"
    )


async def cancel(update, context):
    logger.info("user_id=%s command=/cancel", update.effective_user.id)
    context.user_data.pop("search", None)
    context.user_data.pop("pending_found", None)
    await update.message.reply_text("Ожидание отменено.")
    return ConversationHandler.END


def build_application():
    if not TOKEN:
        raise RuntimeError("Укажите TOKEN в файле .env.")

    app = Application.builder().token(TOKEN).build()

    app.add_handler(ConversationHandler(
        entry_points=[
            CommandHandler(["find_email", "find_phone_number"], find_start),
            CommandHandler("verify_password", password_start),
            CommandHandler("get_apt_list", apt_start),
        ],
        states={
            SEARCH: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, find_text)
            ],
            PASSWORD: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, password_check)
            ],
            PACKAGE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, apt_input)
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        allow_reentry=True,
    ))

    app.add_handler(
        CallbackQueryHandler(
            save_found,
            pattern=r"^(save_yes|save_no):[0-9a-f]{16}$",
        )
    )
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("myid", my_id))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CommandHandler("get_emails", table_handler("users")))
    app.add_handler(CommandHandler("get_phone_numbers", table_handler("info")))
    app.add_handler(CommandHandler("get_repl_logs", get_repl_logs))

    for name in COMMANDS:
        app.add_handler(CommandHandler(name, monitor_handler(name)))

    return app


if __name__ == "__main__":
    logger.info("bot_starting")
    build_application().run_polling()
