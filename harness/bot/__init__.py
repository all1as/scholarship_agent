"""Telegram-бот поверх тетради (демо к защите): анкета профиля, ответы с инструментами, избранное, исправления,
задачи на проверку (передача человеку), напоминания о дедлайнах."""
import os

from dotenv import load_dotenv

from ..tools import ROOT

# .env читается при импорте пакета — до модулей, которые берут настройки при загрузке (BOT_TZ, лимиты, BOT_MODEL,
# BOT_REASONING, BOT_TRACE_LOG). Заданные в окружении переменные (systemd, оболочка) важнее: load_dotenv их не меняет.
load_dotenv(os.getenv("BOT_ENV_FILE") or ROOT / ".env")
