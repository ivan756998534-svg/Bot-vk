import os
import sqlite3
import re
import time
import asyncio
import html
import logging
import logging.handlers
import sys
import zipfile
import json
from datetime import datetime, timedelta, timezone
from vkbottle import DocMessagesUploader, Callback, GroupEventType, Keyboard
from vkbottle.bot import Bot, Message, MessageEvent

MSK = timezone(timedelta(hours=3))

def moscow_now():
    """Текущее время Москвы (UTC+3), независимо от часового пояса хостинга."""
    return datetime.now(MSK)

def moscow_logging_time(timestamp):
    return datetime.fromtimestamp(timestamp, MSK).timetuple()

# --- Настройки VK ---
# Используется прежний токен сообщества из исходного файла.
TOKEN = os.environ.get("VK_BOT_TOKEN", "vk1.a.wRLD9d0-BY9Oqv4RDMCwnxYHuUInwhyuU1xrgBaNFS_N4cUr0AYRPN9bMFg9Sp8Ft77yW4rrJ8edIjFWFLc7bHWLBnaznu2yaZnRegXulkesm9ylnZEF7XKZic-CCHUwWZ6HerFlnx8-ipesHpqQc0a4GVuOrS3NHBfz-5wzfWEpMnPzFvc2YL2gXV4RasXEFiVO0U5GZJw-RTAKIe_aEA").strip()
if not TOKEN:
    token_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "token.txt")
    if os.path.isfile(token_file):
        with open(token_file, "r", encoding="utf-8") as token_stream:
            TOKEN = token_stream.read().strip()
if not TOKEN:
    raise RuntimeError("Не найден VK-токен: задайте VK_BOT_TOKEN или положите token.txt рядом с main.py.")
OWNER_ID = int(os.environ.get("VK_OWNER_ID", "807140123"))

# Надёжное логирование по Москве. Не присваиваем обычную функцию
# в logging.Formatter.converter без staticmethod: иначе Python может
# передать self как первый аргумент и сломать сам вывод ошибки.
logging.Formatter.converter = staticmethod(moscow_logging_time)

class MoscowFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        dt = datetime.fromtimestamp(record.created, MSK)
        if datefmt:
            return dt.strftime(datefmt)
        return dt.strftime("%Y-%m-%d %H:%M:%S") + f",{int(record.msecs):03d}"

_log_format = "%(asctime)s %(levelname)s %(name)s: %(message)s"
_log_formatter = MoscowFormatter(_log_format)
_root_logger = logging.getLogger()
_root_logger.setLevel(logging.INFO)

# Перенастраиваем корневой логгер так, чтобы BotHost показывал сообщение
# в «Логах работы», а полный traceback сохранялся в bot_errors.log.
for _old_handler in list(_root_logger.handlers):
    _root_logger.removeHandler(_old_handler)
    try:
        _old_handler.close()
    except Exception:
        pass

_log_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot_errors.log")
_file_handler = logging.handlers.RotatingFileHandler(
    _log_file, maxBytes=2_000_000, backupCount=3, encoding="utf-8"
)
_file_handler.setLevel(logging.INFO)
_file_handler.setFormatter(_log_formatter)

_console_handler = logging.StreamHandler(sys.stdout)
_console_handler.setLevel(logging.INFO)
_console_handler.setFormatter(_log_formatter)

_root_logger.addHandler(_file_handler)
_root_logger.addHandler(_console_handler)
logging.info("Логирование запущено. Время: Москва (UTC+3).")

# VKBottle уже повторяет Long Poll при asyncio.TimeoutError / проблемах соединения.
# Если сообщения об ошибке повторяются постоянно, проверьте исходящее соединение
# хостинга с api.vk.com: код не может обойти сетевую блокировку провайдера.
bot = Bot(token=TOKEN)
doc_uploader = DocMessagesUploader(bot.api)
# База должна оставаться совместимой с исходным main (4).py:
# первоначально она создавалась по относительному пути
# sqlite3.connect("rp_manager_network.db"), то есть в рабочей папке BotHost.
# В нескольких обновлениях путь менялся, поэтому сначала ищем уже существующую
# базу в обеих возможных папках и выбираем ту, где сохранено больше данных.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_db_setting = os.environ.get("BOT_DB_PATH", "").strip()

def _database_score(path: str):
    """Оценка существующей SQLite-базы: сначала подключённые чаты, затем данные."""
    if not os.path.isfile(path) or os.path.getsize(path) == 0:
        return (-1, -1)
    probe = None
    try:
        probe = sqlite3.connect(path, timeout=5)
        tables = {
            row[0] for row in probe.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        chat_count = 0
        total_rows = 0
        for table in (
            "known_chats", "users", "global_staff", "chat_settings",
            "chat_requests", "local_bans", "global_bans", "user_notes",
            "bot_config", "bot_blacklist"
        ):
            if table in tables:
                count = int(probe.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
                total_rows += count
                if table == "known_chats":
                    chat_count = count
        return (chat_count, total_rows)
    except Exception:
        logging.exception("Cannot inspect database candidate: %s", path)
        return (-1, -1)
    finally:
        if probe is not None:
            probe.close()

if _db_setting:
    DB_PATH = _db_setting if os.path.isabs(_db_setting) else os.path.join(BASE_DIR, _db_setting)
    DB_PATH = os.path.abspath(DB_PATH)
else:
    _cwd_db_path = os.path.abspath("rp_manager_network.db")
    _script_db_path = os.path.join(BASE_DIR, "rp_manager_network.db")
    _db_candidates = []
    for _candidate in dict.fromkeys((_cwd_db_path, _script_db_path)):
        _score = _database_score(_candidate)
        if _score != (-1, -1):
            # При равном количестве данных предпочтение рабочей папке:
            # именно там лежала база исходной версии бота.
            _cwd_preference = 1 if os.path.realpath(_candidate) == os.path.realpath(_cwd_db_path) else 0
            _db_candidates.append((_score[0], _score[1], _cwd_preference, _candidate))
    if _db_candidates:
        _db_candidates.sort(reverse=True)
        DB_PATH = _db_candidates[0][3]
        if len(_db_candidates) > 1:
            logging.warning(
                "Found multiple database files. Selected %s; candidates=%s",
                DB_PATH,
                [(x[3], x[0], x[1]) for x in _db_candidates]
            )
    else:
        # Совпадает с путём, который использовала самая первая версия.
        DB_PATH = _cwd_db_path

os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)

BACKUP_DIR = os.path.join(os.path.dirname(DB_PATH), "backups")
conn = sqlite3.connect(DB_PATH, timeout=30)
conn.execute("PRAGMA busy_timeout = 30000")
cursor = conn.cursor()
logging.info("Database opened: %s", DB_PATH)
START_TIME = time.time()
def first(items):
    return next(iter(items), "")

def nth(items, idx, default=""):
    it = iter(items)
    for _ in range(idx):
        next(it, None)
    return next(it, default)

FORUM_HOST = "https://whg115065.sampproject.ru"
FORUM_SECTIONS = [
    ("Жалобы на администрацию", f"{FORUM_HOST}/index.php?forums/20/index.rss"),
    ("Обжалование наказаний", f"{FORUM_HOST}/index.php?forums/23/index.rss")
]
DC_CREATOR_TAG = "{http://purl.org/dc/elements/1.1/}creator"

FORUM_COOKIE_HEADER = os.environ.get("FORUM_COOKIE", "").strip()
forum_watcher_started = False

# --- Состояние бэкоффа мониторинга форума (антиддос/недоступность) ---
# Если форум недоступен (например, антиддос хостинга ещё не пропустил IP),
# не долбим его каждые 45 секунд бесконечно — увеличиваем паузу между
# попытками, пока запрос не станет успешным.
FORUM_BACKOFF_STEPS = [45, 90, 180, 360, 600, 900]  # секунды
forum_fail_count = 0
forum_next_attempt_ts = 0
forum_next_poll_ts = 0
forum_last_ok_ts = 0
forum_last_error = ""
cursor.execute("CREATE TABLE IF NOT EXISTS known_chats (chat_id INTEGER PRIMARY KEY, title TEXT DEFAULT 'Беседа проекта')")
cursor.execute("CREATE TABLE IF NOT EXISTS pending_chats (chat_id INTEGER PRIMARY KEY, title TEXT DEFAULT 'Беседа ожидает активации', added_at INTEGER DEFAULT 0)")
cursor.execute("CREATE TABLE IF NOT EXISTS chat_requests (chat_id INTEGER PRIMARY KEY, requester_id INTEGER, title TEXT, created_at INTEGER)")
cursor.execute("CREATE TABLE IF NOT EXISTS global_staff (user_id INTEGER PRIMARY KEY, role_name TEXT DEFAULT 'Участник', access INTEGER DEFAULT 0)")
cursor.execute("""
    CREATE TABLE IF NOT EXISTS users (
        chat_id INTEGER, user_id INTEGER, nickname TEXT DEFAULT 'Не установлен',
        role_name TEXT DEFAULT 'Участник', access INTEGER DEFAULT 0,
        warns INTEGER DEFAULT 0, preds INTEGER DEFAULT 0, mute_until INTEGER DEFAULT 0,
        mute_by INTEGER DEFAULT 0, mute_reason TEXT DEFAULT '',
        msgs INTEGER DEFAULT 0, rep INTEGER DEFAULT 0,
        term_until INTEGER DEFAULT 0,
        PRIMARY KEY (chat_id, user_id)
    )
""")
cursor.execute("""
    CREATE TABLE IF NOT EXISTS chat_settings (
        chat_id INTEGER PRIMARY KEY, silence INTEGER DEFAULT 0,
        welcome_text TEXT DEFAULT 'Добро пожаловать в беседу!',
        welcome_enabled INTEGER DEFAULT 1,
        rules_text TEXT DEFAULT 'Правила не установлены.',
        links_text TEXT DEFAULT 'Ссылки проекта ещё не установлены.',
        anticaps INTEGER DEFAULT 0, antiflood INTEGER DEFAULT 0,
        antilink INTEGER DEFAULT 0, autoclean_sys INTEGER DEFAULT 1
    )
""")
cursor.execute("CREATE TABLE IF NOT EXISTS local_bans (chat_id INTEGER, user_id INTEGER, reason TEXT, ban_until INTEGER DEFAULT 0, PRIMARY KEY (chat_id, user_id))")
cursor.execute("CREATE TABLE IF NOT EXISTS global_bans (user_id INTEGER PRIMARY KEY, reason TEXT, ban_until INTEGER DEFAULT 0)")
cursor.execute("CREATE TABLE IF NOT EXISTS user_notes (chat_id INTEGER, user_id INTEGER, author_id INTEGER, note_text TEXT, created_at INTEGER)")
cursor.execute("CREATE TABLE IF NOT EXISTS bot_blacklist (user_id INTEGER PRIMARY KEY, reason TEXT)")
cursor.execute("CREATE TABLE IF NOT EXISTS bot_config (key TEXT PRIMARY KEY, value TEXT)")
cursor.execute("""
    CREATE TABLE IF NOT EXISTS global_terms (
        user_id INTEGER PRIMARY KEY,
        role_name TEXT NOT NULL,
        access INTEGER NOT NULL,
        term_until INTEGER NOT NULL,
        assigned_by INTEGER DEFAULT 0,
        reason TEXT DEFAULT '',
        created_at INTEGER DEFAULT 0
    )
""")
cursor.execute("""
    CREATE TABLE IF NOT EXISTS admin_audit_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id INTEGER DEFAULT 0,
        actor_id INTEGER DEFAULT 0,
        action TEXT NOT NULL,
        target_id INTEGER DEFAULT 0,
        details TEXT DEFAULT '',
        created_at INTEGER DEFAULT 0
    )
""")
cursor.execute("CREATE INDEX IF NOT EXISTS idx_users_term_until ON users(term_until)")
cursor.execute("CREATE INDEX IF NOT EXISTS idx_global_terms_until ON global_terms(term_until)")
cursor.execute("CREATE INDEX IF NOT EXISTS idx_admin_audit_chat_id ON admin_audit_log(chat_id, id)")
cursor.execute("""
    CREATE TABLE IF NOT EXISTS chat_reminders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id INTEGER NOT NULL,
        creator_id INTEGER NOT NULL,
        remind_at INTEGER NOT NULL,
        reminder_text TEXT NOT NULL,
        created_at INTEGER NOT NULL,
        attempts INTEGER DEFAULT 0,
        next_attempt_at INTEGER DEFAULT 0
    )
""")
cursor.execute("CREATE INDEX IF NOT EXISTS idx_chat_reminders_due ON chat_reminders(remind_at, next_attempt_at)")
migrations = [
    "ALTER TABLE known_chats ADD COLUMN title TEXT DEFAULT 'Беседа проекта'",
    "ALTER TABLE users ADD COLUMN msgs INTEGER DEFAULT 0",
    "ALTER TABLE users ADD COLUMN rep INTEGER DEFAULT 0",
    "ALTER TABLE users ADD COLUMN term_until INTEGER DEFAULT 0",
    "ALTER TABLE users ADD COLUMN mute_by INTEGER DEFAULT 0",
    "ALTER TABLE users ADD COLUMN mute_reason TEXT DEFAULT ''",
    "ALTER TABLE local_bans ADD COLUMN ban_until INTEGER DEFAULT 0",
    "ALTER TABLE global_bans ADD COLUMN ban_until INTEGER DEFAULT 0",
    "ALTER TABLE chat_settings ADD COLUMN welcome_enabled INTEGER DEFAULT 1",
    "ALTER TABLE chat_settings ADD COLUMN rules_text TEXT DEFAULT 'Правила не установлены.'",
    "ALTER TABLE chat_settings ADD COLUMN links_text TEXT DEFAULT 'Ссылки проекта ещё не установлены.'",
    "ALTER TABLE chat_settings ADD COLUMN anticaps INTEGER DEFAULT 0",
    "ALTER TABLE chat_settings ADD COLUMN antiflood INTEGER DEFAULT 0",
    "ALTER TABLE chat_settings ADD COLUMN antilink INTEGER DEFAULT 0",
    "ALTER TABLE chat_settings ADD COLUMN autoclean_sys INTEGER DEFAULT 1"
]
for q in migrations:
    try:
        cursor.execute(q)
    except Exception:
        pass
cursor.execute("DROP TABLE IF EXISTS premium_chats")
conn.commit()
cursor.execute("SELECT chat_id FROM known_chats")
ACTIVE_CHAT_IDS = {int(row[0]) for row in cursor.fetchall()}
logging.info(
    "Restored %s previously connected chats after restart from database %s: %s",
    len(ACTIVE_CHAT_IDS), DB_PATH, sorted(ACTIVE_CHAT_IDS)
)
last_msg_time = {}
admin_actions_log = {}
mute_delete_warning_at = {}  # peer_id -> unix timestamp; suppress repeated permission warnings

LINK_PATTERN = re.compile(
    r"(https?://|www\.|t\.me/|telegram\.me/|vk\.com/|vk\.me/|vk\.cc/|clck\.ru/|youtu\.be/|youtube\.com/|discord\.gg/|discord\.com/|"
    r"@(?:club|public|event)\d+|\[(?:club|public|event)\d+\||"
    r"\b[a-zA-Z0-9а-яё-]{2,}\.(?:ru|com|net|org|me|gg|io|xyz|info|biz|su|рф|online|site|store|top|club|pro|link|tk|ml|ga|cf|kz|by|ua)\b)",
    re.IGNORECASE
)

HELP_DICT = {
    "старт": "🚀 +старт (или /start)\nАктивирует бота в беседе (для создателя чата или 4–5 ранга).",
    "стата": "💎 +стата [@игрок]\nПрофиль игрока: ник, должность, срок, актив и наказания.",
    "ссылки": "🌐 +ссылки (или +форум)\nПоказывает важные ссылки проекта. Изменить: +устссылки [текст]",
    "ник": "🏷️ +ник [@игрок] [Ник]\nУстанавливает игровой ник участнику в текущей беседе.",
    "гник": "💠 +гник [@игрок] [Ник]\nУстанавливает ник сразу во всех беседах. Снять: -гник @игрок",
    "срок": "⏳ +срок [@игрок] [30д|4ч|25м|45с] / -срок [@игрок]\nЛокальный срок должности. По окончании должность снимается, игрок исключается из этой беседы. Список: +сроки.",
    "гсрок": "🌐 +гсрок [@игрок] [30д|4ч|25м|45с] / -гсрок [@игрок] / +гсроки\nПо окончании глобальная должность снимается, игрок исключается из всех подключённых бесед. Итог отправляется в управляющую беседу.",
    "аудит": "📚 +аудит\nПоследние административные события: сроки и изменения должностей.",
    "напомнить": "⏰ +напомнить [срок] [текст]\nПример: +напомнить 30м Проверить заявки. Поддерживаются секунды, минуты, часы и дни.",
    "напоминания": "🗓️ +напоминания\nПоказывает ваши напоминания в этой беседе. Администраторы видят все.",
    "напоминания": "🗓️ +напоминания\nПоказывает ваши напоминания в этой беседе. Администраторы видят все.",
    "приветствие": "✨ +приветствие [текст]\nЗадаёт приветствие. Вкл: +приветствие_вкл [№] | Выкл: +приветствие_выкл [№] | Переключить: +приветствие_режим [№] | Удалить текст: -приветствие [№]",
    "закреп": "📌 +закреп (ответом на сообщение) / -закреп\nЗакрепляет или открепляет сообщение в беседе."
}
HELP_DICT.update({
    "чранг": "🎯 +чмодер / +чадмин / +чга / +чзга / +чспец / +чснять [@игрок] [№ чатов]\nВыдаёт или снимает должность в конкретных беседах из списка «+чаты».",
    "форумчат": "⚖️ +форумчат / -форумчат\nПодключает или отключает отправку новых жалоб и обжалований с форума.",
    "тестфорум": "🔍 +тестфорум\nПроверяет подключение бота к RSS-лентам форума.",
    "форумстатус": "📶 +форумстатус\nПоказывает, доступен ли сейчас форум, сколько неудачных попыток подряд и когда следующая попытка (бэкофф).",
    "сеть": "🌐 +сеть\nОбщая сводка по всей сети: число бесед, игроков в базе, глобал-банов, состава и состояние мониторинга форума (4+ ур.).",
    "мут": "🔇 +мут [@игрок] [срок] [причина]\nПримеры: +мут @durov 30м Флуд | +мут @durov 30 минут Флуд | +мут @durov 2ч Спам. Число без суффикса — минуты.",
    "чрассылка": "📣 +чрассылка 1 2 3 [текст] — объявление только в выбранные беседы. Пример: +чрассылка 1 3 Важная информация.",
    "чстарт": "🚀 +чстарт P1 — удалённо активирует новую беседу, ожидающую запуска. Ответ будет только в текущей подключённой беседе.",
    "чаты": "🌐 +чаты — список подключённых бесед, проверка присутствия бота и выданной ему модерации.",
    "пред": "⚠️ +пред [@игрок] [причина]\nВыдаёт устное предупреждение (2 преда = 1 выговор).",
    "выг": "📛 +выг [@игрок] [причина]\nВыдаёт строгий выговор (3 выговора = автокик).",
    "бан": "⛔ +бан [@игрок] [срок] [причина]\nНа время: +бан @durov 7д Слив | Навсегда: +бан @durov Реклама",
    "гбан": "🔥 +гбан [@игрок] [срок] [причина]\nГлобальный бан во всех чатах сети.",
    "бэкап": "💾 +бэкап\nОтправляет резервную копию базы данных владельцу в ЛС."
})
def ui_box(title: str, lines: list, footer: str = "") -> str:
    """Чистое вертикальное оформление без тяжёлых рамок; одинаково читается на телефоне и ПК."""
    clean_lines = []
    for line in lines:
        if line is None:
            continue
        value = str(line).strip()
        if value:
            clean_lines.append(value)
    body = "\n".join(clean_lines) if clean_lines else "—"
    result = f"{title}\n\n{body}"
    if footer:
        result += f"\n\n💡 {footer}"
    result += f"\n\n🕒 {moscow_now().strftime('%d.%m.%Y %H:%M:%S')} МСК"
    return result



def global_ui_box(title: str, lines: list, footer: str = "") -> str:
    """Явно помечает ответ по команде, действующей на всю сеть бесед."""
    return ui_box(f"🌐 ГЛОБАЛЬНАЯ КОМАНДА · {title}", ["Область действия: вся сеть подключённых бесед", *lines], footer)


def selected_chats_ui_box(title: str, lines: list, footer: str = "") -> str:
    """Отмечает команду, выполненную сразу в выбранных беседах сети."""
    return ui_box(f"🌐 МЕЖЧАТОВАЯ КОМАНДА · {title}", ["Область действия: выбранные беседы из списка +чаты", *lines], footer)


def parse_duration(token: str):
    """Разбирает срок мута/бана. Число без суффикса трактуется как минуты."""
    value = (token or "").strip().lower().replace("ё", "е")
    match = re.fullmatch(r"(\d+)\s*([a-zа-я]*)", value)
    if not match:
        return None
    amount = int(match.group(1))
    unit = match.group(2)
    if amount <= 0:
        return None

    units = {
        "": (60, "мин."), "м": (60, "мин."), "мин": (60, "мин."),
        "минута": (60, "мин."), "минуты": (60, "мин."), "минут": (60, "мин."), "мину": (60, "мин."),
        "m": (60, "мин."), "min": (60, "мин."), "mins": (60, "мин."), "minute": (60, "мин."), "minutes": (60, "мин."),
        "с": (1, "сек."), "сек": (1, "сек."), "секунда": (1, "сек."), "секунды": (1, "сек."), "секунд": (1, "сек."), "секунду": (1, "сек."),
        "s": (1, "сек."), "sec": (1, "сек."), "secs": (1, "сек."), "second": (1, "сек."), "seconds": (1, "сек."),
        "ч": (3600, "ч."), "час": (3600, "ч."), "часа": (3600, "ч."), "часов": (3600, "ч."),
        "h": (3600, "ч."), "hr": (3600, "ч."), "hrs": (3600, "ч."), "hour": (3600, "ч."), "hours": (3600, "ч."),
        "д": (86400, "дн."), "дн": (86400, "дн."), "день": (86400, "дн."),
        "дня": (86400, "дн."), "дней": (86400, "дн."), "d": (86400, "дн."), "day": (86400, "дн."), "days": (86400, "дн."),
        "н": (604800, "нед."), "нед": (604800, "нед."), "неделя": (604800, "нед."),
        "недели": (604800, "нед."), "недель": (604800, "нед."), "w": (604800, "нед."), "week": (604800, "нед."), "weeks": (604800, "нед."),
    }
    if unit not in units:
        return None
    multiplier, label = units[unit]
    seconds = amount * multiplier
    if seconds > 365 * 86400:
        return None
    return seconds, f"{amount} {label}"


DURATION_UNIT_WORDS = {
    "с", "сек", "секунда", "секунды", "секунд", "s", "sec", "secs", "second", "seconds",
    "м", "мин", "минута", "минуты", "минут", "m", "min", "mins", "minute", "minutes",
    "ч", "час", "часа", "часов", "h", "hr", "hrs", "hour", "hours",
    "д", "дн", "день", "дня", "дней", "d", "day", "days",
    "н", "нед", "неделя", "недели", "недель", "w", "week", "weeks",
}


def parse_duration_from_args(args: list[str], index: int, default_unit: str = ""):
    """Разбирает длительность из аргументов; возвращает секунды, подпись, следующий индекс."""
    if index >= len(args):
        return None
    token = str(args[index]).strip().lower().replace("ё", "е")
    next_index = index + 1
    if re.fullmatch(r"\d+", token):
        if next_index < len(args) and str(args[next_index]).strip().lower().replace("ё", "е") in DURATION_UNIT_WORDS:
            token += str(args[next_index]).strip().lower()
            next_index += 1
        elif default_unit:
            token += default_unit
    parsed = parse_duration(token)
    if not parsed:
        return None
    seconds, original_label = parsed
    remaining = seconds
    parts = []
    for unit_seconds, unit_label in ((86400, "д"), (3600, "ч"), (60, "м"), (1, "с")):
        count, remaining = divmod(remaining, unit_seconds)
        if count:
            parts.append(f"{count}{unit_label}")
    readable = " ".join(parts) or original_label
    return seconds, readable, next_index


def format_duration_seconds(seconds: int) -> str:
    remaining = max(0, int(seconds))
    parts = []
    for unit_seconds, unit_label in ((86400, "д"), (3600, "ч"), (60, "м"), (1, "с")):
        count, remaining = divmod(remaining, unit_seconds)
        if count:
            parts.append(f"{count}{unit_label}")
    return " ".join(parts) or "0с"


def format_until_msk(unix_ts: int) -> str:
    if not unix_ts:
        return "Без срока"
    return datetime.fromtimestamp(unix_ts, MSK).strftime("%d.%m.%Y в %H:%M:%S МСК")


def format_left(until_ts: int, now_ts: int):
    if until_ts == 0:
        return "Навсегда"
    rem = max(1, until_ts - now_ts)
    return format_duration_seconds(rem)


def is_chat_active(cid: int) -> bool:
    # IDs loaded from known_chats are restored automatically at process start.
    if cid in ACTIVE_CHAT_IDS:
        return True
    cursor.execute("SELECT 1 FROM known_chats WHERE chat_id = ?", (cid,))
    exists = cursor.fetchone() is not None
    if exists:
        ACTIVE_CHAT_IDS.add(cid)
    return exists

def register_chat(cid: int, title: str = "Беседа проекта"):
    cursor.execute("""
        INSERT INTO known_chats (chat_id, title) VALUES (?, ?)
        ON CONFLICT(chat_id) DO UPDATE SET title = ?
    """, (cid, title, title))
    cursor.execute("DELETE FROM pending_chats WHERE chat_id = ?", (cid,))
    conn.commit()
    ACTIVE_CHAT_IDS.add(cid)

async def fetch_chat_title(cid: int) -> str:
    try:
        res = await bot.api.messages.get_conversations_by_id(peer_ids=[cid])
        for item in res.items:
            if item.chat_settings:
                return item.chat_settings.title
    except Exception:
        pass
    return "Беседа проекта"

def _field(obj, name, default=None):
    """Читает поле как из VKBottle-модели, так и из dict-подобного ответа."""
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


async def inspect_vk_chat_access(cid: int):
    """Проверяет, видит ли сообщество беседу VK и выдано ли ему can_moderate.

    Возвращает (connected, title, can_moderate, error):
    connected=True/False/None; can_moderate=True/False/None.
    """
    try:
        res = await bot.api.messages.get_conversations_by_id(peer_ids=[cid])
        items = list(_field(res, "items", []) or [])
        for item in items:
            peer = _field(item, "peer")
            peer_id = _field(peer, "id")
            # Для одиночного запрошенного peer допускаем отсутствие peer.id
            # в старой версии модели, но не подменяем явно другой ID.
            if peer_id is None and len(items) == 1:
                peer_id = cid
            if peer_id != cid:
                continue
            settings = _field(item, "chat_settings")
            acl = _field(settings, "acl") if settings else None
            can_moderate = _field(acl, "can_moderate") if acl else None
            title = _field(settings, "title", "") if settings else ""
            return True, (title or "Беседа без названия"), (bool(can_moderate) if can_moderate is not None else None), ""
        return False, "", None, "VK не вернул эту беседу. Возможно, сообщество удалено из неё."
    except Exception as exc:
        logging.warning("Could not inspect VK chat %s: %s", cid, exc)
        return None, "", None, f"{type(exc).__name__}: {str(exc)[:180]}"


async def get_chat_moderation_permission(cid: int):
    """Возвращает can_moderate из VK ACL: True/False или None, если проверить не удалось."""
    connected, _title, can_moderate, _error = await inspect_vk_chat_access(cid)
    return can_moderate if connected is True else None


async def discover_pending_chats_from_vk():
    """Находит через messages.getConversations беседы, где сообщество уже состоит,
    но которые ещё не активированы в сети. Нужна страховка, если событие приглашения
    пришло во время перезапуска или не было обработано.
    """
    discovered = []
    offset = 0
    try:
        for _page in range(5):  # максимум 1000 диалогов за один вызов +чаты
            response = await bot.api.messages.get_conversations(
                count=200, offset=offset, filter="all", extended=0
            )
            items = list(_field(response, "items", []) or [])
            if not items:
                break
            for item in items:
                conversation = _field(item, "conversation", item)
                peer = _field(conversation, "peer")
                peer_id = _field(peer, "id")
                peer_type = str(_field(peer, "type", "")).lower()
                if not isinstance(peer_id, int):
                    continue
                # В VK peer_id бесед начинается с 2000000000; type=chat — доп. проверка.
                is_chat_peer = peer_type == "chat" or peer_id >= 2_000_000_000
                if not is_chat_peer or is_chat_active(peer_id):
                    continue
                cursor.execute("SELECT 1 FROM pending_chats WHERE chat_id = ?", (peer_id,))
                if cursor.fetchone():
                    continue
                settings = _field(conversation, "chat_settings")
                title = _field(settings, "title", "") if settings else ""
                title = title or f"Беседа {peer_id}"
                cursor.execute(
                    "INSERT OR IGNORE INTO pending_chats (chat_id, title, added_at) VALUES (?, ?, ?)",
                    (peer_id, title, int(time.time()))
                )
                discovered.append((peer_id, title))
            offset += len(items)
            total_count = _field(response, "count", None)
            if len(items) < 200 or (isinstance(total_count, int) and offset >= total_count):
                break
        if discovered:
            conn.commit()
            logging.info("Discovered %s pending chats from VK dialogs: %s", len(discovered), discovered)
    except Exception as exc:
        # Список сохранённых чатов всё равно можно показать; событие приглашения
        # продолжает служить запасным способом обнаружить новую беседу.
        logging.warning("Could not discover pending chats from VK dialogs: %s", exc)
    return discovered
async def is_vk_chat_owner(cid: int, uid: int) -> bool:
    try:
        mem = await bot.api.messages.get_conversation_members(peer_id=cid)
        for item in mem.items:
            if item.member_id == uid and getattr(item, "is_owner", False):
                return True
    except Exception:
        pass
    return False

def set_second_owner(cid: int, uid: int):
    cursor.execute("""
        INSERT INTO users (chat_id, user_id, role_name, access)
        VALUES (?, ?, 'Второй владелец', 5)
        ON CONFLICT(chat_id, user_id) DO UPDATE SET role_name = 'Второй владелец', access = 5
    """, (cid, uid))
    conn.commit()

async def auto_assign_owner(cid: int):
    try:
        mem = await bot.api.messages.get_conversation_members(peer_id=cid)
        member_ids = [i.member_id for i in mem.items]
        if OWNER_ID in member_ids:
            set_second_owner(cid, OWNER_ID)
            return True
    except Exception:
        pass
    return False
def get_chat_settings(cid: int):
    cursor.execute("""
        SELECT silence, welcome_text, welcome_enabled, rules_text, links_text, anticaps, antiflood, antilink, autoclean_sys
        FROM chat_settings WHERE chat_id = ?
    """, (cid,))
    r = cursor.fetchone()
    if not r:
        cursor.execute("INSERT INTO chat_settings (chat_id) VALUES (?)", (cid,))
        conn.commit()
        return (0, "Добро пожаловать в беседу!", 1, "Правила не установлены.", "Ссылки проекта ещё не установлены.", 0, 0, 0, 1)
    return r

CHAT_SETTING_FIELDS = {
    "silence": "Тишина",
    "anticaps": "Антикапс",
    "antiflood": "Антифлуд",
    "antilink": "Антиссылки",
    "autoclean_sys": "Автоочистка системных сообщений",
    "welcome_enabled": "Приветствие",
}


def settings_panel_text(target_cid: int, values=None, target_title=None) -> str:
    # При открытии панели настройки и заголовок читаются один раз и
    # повторно используются при построении текста и клавиатуры.
    if values is None:
        values = get_chat_settings(target_cid)
    if target_title is None:
        title_row = cursor.execute("SELECT title FROM known_chats WHERE chat_id = ?", (target_cid,)).fetchone()
        target_title = first(title_row) if title_row else f"Беседа {target_cid}"
    silence, welcome_text, welcome_enabled, rules_text, links_text, anticaps, antiflood, antilink, autoclean = values
    states = {
        "silence": silence,
        "anticaps": anticaps,
        "antiflood": antiflood,
        "antilink": antilink,
        "autoclean_sys": autoclean,
        "welcome_enabled": welcome_enabled,
    }
    rows = [f"Беседа: {target_title}", f"ID: {target_cid}", ""]
    for key, label in CHAT_SETTING_FIELDS.items():
        rows.append(f"{'🟢 ВКЛ' if states[key] else '⚪ ВЫКЛ'} · {label}")
    rows.extend([
        "",
        "Нажмите кнопку, чтобы переключить режим.",
        "Тексты: +приветствие [текст], +устправила [текст], +устссылки [текст].",
        "Разделы ниже: наказания игроков, бан-листы и правила беседы.",
    ])
    return ui_box("⚙️ НАСТРОЙКИ ЧАТА", rows)


def settings_panel_keyboard(target_cid: int, values=None):
    if values is None:
        values = get_chat_settings(target_cid)
    silence, welcome_text, welcome_enabled, rules_text, links_text, anticaps, antiflood, antilink, autoclean = values
    states = {
        "silence": silence,
        "anticaps": anticaps,
        "antiflood": antiflood,
        "antilink": antilink,
        "autoclean_sys": autoclean,
        "welcome_enabled": welcome_enabled,
    }
    keyboard = Keyboard(one_time=False, inline=True)
    for index, (key, label) in enumerate(CHAT_SETTING_FIELDS.items()):
        if index and index % 2 == 0:
            keyboard.row()
        state = "✅" if states[key] else "❌"
        keyboard.add(Callback(
            f"{state} {label}",
            payload={"cmd": "chat_settings", "action": "toggle", "key": key, "target": target_cid}
        ))
    keyboard.row().add(Callback(
        "📝 Тексты и подсказки",
        payload={"cmd": "chat_settings", "action": "texts", "target": target_cid}
    ))
    keyboard.row().add(Callback(
        "📚 Дополнительные разделы",
        payload={"cmd": "chat_settings", "action": "more", "target": target_cid}
    ))
    keyboard.row().add(Callback(
        "🔄 Обновить",
        payload={"cmd": "chat_settings", "action": "refresh", "target": target_cid}
    )).add(Callback(
        "✖ Закрыть",
        payload={"cmd": "chat_settings", "action": "close", "target": target_cid}
    ))
    return keyboard.get_json()


def settings_texts_page(target_cid: int) -> str:
    title_row = cursor.execute("SELECT title FROM known_chats WHERE chat_id = ?", (target_cid,)).fetchone()
    target_title = first(title_row) if title_row else f"Беседа {target_cid}"
    return ui_box("📝 ТЕКСТОВЫЕ НАСТРОЙКИ", [
        f"Беседа: {target_title}",
        "Приветствие: +приветствие Добро пожаловать!",
        "Правила: +устправила [текст]",
        "Показать правила участникам: +правила",
        "Ссылки: +устссылки [текст]",
        "Включить/выключить приветствие: +приветствие_вкл / +приветствие_выкл",
        "Удалить текст приветствия: -приветствие",
    ])


def settings_subpage_text(target_cid: int, action: str) -> str:
    """Формирует страницы наказаний, бан-листов и правил для панели текущего чата."""
    title_row = cursor.execute("SELECT title FROM known_chats WHERE chat_id = ?", (target_cid,)).fetchone()
    target_title = first(title_row) if title_row else f"Беседа {target_cid}"

    if action == "penalties":
        return ui_box("⚖️ НАКАЗАНИЯ ИГРОКОВ", [
            f"Беседа: {target_title}",
            "Мут (1+ ур.): +мут @игрок 30м Причина; снять: -мут @игрок.",
            "Устное предупреждение (1+ ур.): +пред @игрок Причина; снять: -пред @игрок.",
            "2 устных предупреждения автоматически превращаются в 1 выговор.",
            "Выговор (2+ ур.): +выг @игрок Причина; снять: -выг @игрок. 3 выговора = автокик из этой беседы.",
            "Бан только в этой беседе (2+ ур.): +бан @игрок 7д Причина; навсегда — без срока; снять: -бан @игрок.",
            "Проверить игрока: +чекбан @игрок.",
            "Списки: +мутлист, +преды, +выги, +баны.",
            "Глобальный бан во всех подключённых беседах (3+ ур.): +гбан @игрок 7д Причина; снять: -гбан @игрок.",
            "Список глобальных банов (3+ ур.): +гбаны.",
            "Все сроки указываются как 30м, 2ч, 7д или 45с. Без срока бан действует навсегда.",
        ])

    if action == "rules":
        values = get_chat_settings(target_cid)
        rules_text = values[3] or "Правила не установлены."
        return ui_box("📖 ПРАВИЛА БЕСЕДЫ", [
            f"Беседа: {target_title}",
            "Текущий текст правил:",
            rules_text,
            "Чтобы задать или заменить правила, отправьте: +устправила Здесь текст правил.",
            "Участники читают сохранённый текст командой +правила.",
            "Важно: «уст» здесь означает «установить». Это текст правил беседы, а не команда выдачи устного предупреждения.",
        ])

    if action == "local_bans":
        now_ts = int(time.time())
        cursor.execute(
            "DELETE FROM local_bans WHERE chat_id = ? AND ban_until > 0 AND ban_until <= ?",
            (target_cid, now_ts),
        )
        conn.commit()
        cursor.execute(
            "SELECT b.user_id, COALESCE(NULLIF(u.nickname, ''), 'Не установлен'), b.reason, b.ban_until "
            "FROM local_bans b LEFT JOIN users u ON u.chat_id = b.chat_id AND u.user_id = b.user_id "
            "WHERE b.chat_id = ? ORDER BY CASE WHEN b.ban_until = 0 THEN 1 ELSE 0 END, b.ban_until ASC LIMIT 25",
            (target_cid,),
        )
        rows = cursor.fetchall()
        if not rows:
            body = [f"Беседа: {target_title}", "В этой беседе нет активных банов."]
        else:
            body = [f"Беседа: {target_title}"]
            body.extend(
                f"[id{uid}|{nickname}] · Осталось: {format_left(ban_until, now_ts)} · Причина: {reason or 'Не указана'}"
                for uid, nickname, reason, ban_until in rows
            )
            if len(rows) == 25:
                body.append("Показаны первые 25 записей.")
        return ui_box("⛔ БАНЫ ТЕКУЩЕЙ БЕСЕДЫ", body)

    if action == "global_bans":
        now_ts = int(time.time())
        cursor.execute("DELETE FROM global_bans WHERE ban_until > 0 AND ban_until <= ?", (now_ts,))
        conn.commit()
        cursor.execute(
            "SELECT b.user_id, COALESCE(NULLIF(u.nickname, ''), 'Не установлен'), b.reason, b.ban_until "
            "FROM global_bans b LEFT JOIN users u ON u.user_id = b.user_id AND u.chat_id = ? "
            "ORDER BY CASE WHEN b.ban_until = 0 THEN 1 ELSE 0 END, b.ban_until ASC LIMIT 25",
            (target_cid,),
        )
        rows = cursor.fetchall()
        if not rows:
            body = ["Глобальный бан-лист пуст."]
        else:
            body = [
                f"[id{uid}|{nickname}] · Осталось: {format_left(ban_until, now_ts)} · Причина: {reason or 'Не указана'}"
                for uid, nickname, reason, ban_until in rows
            ]
            if len(rows) == 25:
                body.append("Показаны первые 25 записей.")
        return ui_box("🌐 ГЛОБАЛЬНЫЕ БАНЫ СЕТИ", body)

    return settings_panel_text(target_cid)


def settings_subpage_keyboard(target_cid: int, action: str):
    keyboard = Keyboard(one_time=False, inline=True)
    keyboard.row().add(Callback(
        "🔄 Обновить",
        payload={"cmd": "chat_settings", "action": action, "target": target_cid},
    )).add(Callback(
        "⬅ Назад",
        payload={"cmd": "chat_settings", "action": "refresh", "target": target_cid},
    ))
    keyboard.row().add(Callback(
        "✖ Закрыть",
        payload={"cmd": "chat_settings", "action": "close", "target": target_cid},
    ))
    return keyboard.get_json()


def settings_more_keyboard(target_cid: int):
    """Компактное второе меню, чтобы не перегружать основную клавиатуру VK."""
    keyboard = Keyboard(one_time=False, inline=True)
    keyboard.row().add(Callback(
        "⚖️ Наказания",
        payload={"cmd": "chat_settings", "action": "penalties", "target": target_cid},
    )).add(Callback(
        "⛔ Баны чата",
        payload={"cmd": "chat_settings", "action": "local_bans", "target": target_cid},
    ))
    keyboard.row().add(Callback(
        "🌐 ГБАНЫ сети",
        payload={"cmd": "chat_settings", "action": "global_bans", "target": target_cid},
    )).add(Callback(
        "📖 Правила беседы",
        payload={"cmd": "chat_settings", "action": "rules", "target": target_cid},
    ))
    keyboard.row().add(Callback(
        "⬅ Назад",
        payload={"cmd": "chat_settings", "action": "refresh", "target": target_cid},
    )).add(Callback(
        "✖ Закрыть",
        payload={"cmd": "chat_settings", "action": "close", "target": target_cid},
    ))
    return keyboard.get_json()


async def open_settings_panel(m: Message, control_cid: int, target_cid: int, caller_access=None):
    panel_started = time.perf_counter()
    if target_cid != control_cid:
        if get_network_access(m.from_id) < 4:
            return await m.answer("❌ Управлять настройками другой беседы можно с сетевого ранга 4+.")
        cursor.execute("SELECT title FROM known_chats WHERE chat_id = ?", (target_cid,))
        title_row = cursor.fetchone()
        if title_row is None:
            return await m.answer("⚠️ Такой беседы нет в списке +чаты.")
        target_title = first(title_row) or f"Беседа {target_cid}"
    else:
        effective_access = caller_access if caller_access is not None else get_target_access(control_cid, m.from_id)
        if effective_access < 2:
            return await m.answer("❌ Панель настроек доступна с 2+ уровня.")
        title_row = cursor.execute(
            "SELECT title FROM known_chats WHERE chat_id = ?", (target_cid,)
        ).fetchone()
        target_title = first(title_row) if title_row else f"Беседа {target_cid}"

    # Один запрос к SQLite для значений; передаём их обоим рендерам.
    values = get_chat_settings(target_cid)
    panel_message = settings_panel_text(target_cid, values, target_title)
    panel_keyboard = settings_panel_keyboard(target_cid, values)
    panel_key = f"settings_panel:{control_cid}"
    old_row = cursor.execute(
        "SELECT value FROM bot_config WHERE key = ?", (panel_key,)
    ).fetchone()

    # Повторное открытие: редактируем существующую панель одним запросом VK,
    # вместо последовательных delete + send. При первом открытии отправляем её.
    if old_row and first(old_row):
        try:
            old_message_id = int(first(old_row))
            await bot.api.messages.edit(
                peer_id=control_cid,
                message_id=old_message_id,
                message=panel_message,
                keyboard=panel_keyboard,
            )
            logging.info(
                "Settings panel updated in %.3fs: peer=%s target=%s",
                time.perf_counter() - panel_started, control_cid, target_cid
            )
            return old_message_id
        except Exception as exc:
            logging.info(
                "Could not edit old settings panel in peer %s; sending a new one: %s",
                control_cid, exc
            )

    sent = await bot.api.messages.send(
        peer_id=control_cid,
        message=panel_message,
        keyboard=panel_keyboard,
        random_id=0,
    )
    message_id = _field(sent, "message_id", sent)
    if isinstance(message_id, (list, tuple)) and message_id:
        message_id = message_id[0]
    try:
        cursor.execute(
            "INSERT OR REPLACE INTO bot_config (key, value) VALUES (?, ?)",
            (panel_key, str(int(message_id)))
        )
        conn.commit()
    except (TypeError, ValueError):
        logging.warning("Could not persist settings panel message id in peer %s", control_cid)
    logging.info(
        "Settings panel sent in %.3fs: peer=%s target=%s",
        time.perf_counter() - panel_started, control_cid, target_cid
    )
    return sent


def get_global(uid: int):
    if uid == OWNER_ID:
        return ("Второй владелец", 5)
    cursor.execute("SELECT role_name, access FROM global_staff WHERE user_id = ?", (uid,))
    r = cursor.fetchone()
    return r if r else ("Участник", 0)
def get_user(cid: int, uid: int):
    cursor.execute("""
        SELECT nickname, role_name, access, warns, preds, mute_until, msgs, rep, term_until
        FROM users WHERE chat_id = ? AND user_id = ?
    """, (cid, uid))
    r = cursor.fetchone()
    if not r:
        def_role = "Второй владелец" if uid == OWNER_ID else "Участник"
        def_acc = 5 if uid == OWNER_ID else 0
        cursor.execute(
            "INSERT INTO users (chat_id, user_id, role_name, access) VALUES (?, ?, ?, ?)",
            (cid, uid, def_role, def_acc)
        )
        conn.commit()
        nick, lr, la, w, p, m, ms, rep, term = ("Не установлен", def_role, def_acc, 0, 0, 0, 0, 0, 0)
    else:
        nick, lr, la, w, p, m, ms, rep, term = r
    if uid == OWNER_ID:
        return (nick, "Второй владелец", 5, w, p, m, ms, rep, term)
    gr, ga = get_global(uid)
    if ga >= la and ga > 0:
        return (nick, f"{gr} [Глобал]", ga, w, p, m, ms, rep, term)
    return (nick, lr, la, w, p, m, ms, rep, term)
async def send_log(text: str):
    cursor.execute("SELECT value FROM bot_config WHERE key = 'log_chat'")
    r = cursor.fetchone()
    val = first(r) if r else ""
    if val:
        try:
            await bot.api.messages.send(
                peer_id=int(val),
                message=f"📜 ЖУРНАЛ ДЕЙСТВИЙ\n\n{text}",
                random_id=0
            )
        except Exception:
            pass


def record_admin_audit(chat_id: int, actor_id: int, action: str, target_id: int = 0, details: str = ""):
    """Сохраняет важное административное действие для команды +аудит."""
    cursor.execute(
        "INSERT INTO admin_audit_log (chat_id, actor_id, action, target_id, details, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (int(chat_id or 0), int(actor_id or 0), str(action)[:100], int(target_id or 0),
         str(details)[:1000], int(time.time()))
    )
    conn.commit()


async def send_global_command_notice(message_text: str):
    """Отправляет уведомление о глобальном событии владельцу в личные сообщения."""
    try:
        await bot.api.messages.send(peer_id=OWNER_ID, message=message_text, random_id=0)
        return True
    except Exception as exc:
        logging.exception("Could not send global notice to owner")
        await send_log(f"⚠️ Не удалось отправить уведомление владельцу: {type(exc).__name__}: {exc}")
        return False


def peer_to_vk_chat_id(peer_id: int):
    """Преобразует VK peer_id беседы в chat_id для messages.remove_chat_user."""
    if isinstance(peer_id, int) and peer_id >= 2_000_000_000:
        return peer_id - 2_000_000_000
    return None

async def check_anti_sliv(cid: int, chat_id: int, actor_id: int) -> bool:
    if actor_id == OWNER_ID:
        return False
    now = time.time()
    acts = admin_actions_log.get((cid, actor_id), [])
    acts = [t for t in acts if now - t < 60]
    acts.append(now)
    admin_actions_log[(cid, actor_id)] = acts
    if len(acts) >= 4:
        cursor.execute("UPDATE users SET access = 0, role_name = 'Участник' WHERE chat_id = ? AND user_id = ?", (cid, actor_id))
        cursor.execute("DELETE FROM global_staff WHERE user_id = ?", (actor_id,))
        cursor.execute("INSERT OR REPLACE INTO local_bans VALUES (?, ?, ?, ?)", (cid, actor_id, "Автозащита: подозрение на слив админки", 0))
        conn.commit()
        try:
            await bot.api.messages.remove_chat_user(chat_id=chat_id, member_id=actor_id)
        except Exception:
            pass
        alert = f"🚨 АНТИСЛИВ СРАБОТАЛ!\nАдминистратор [id{actor_id}|нарушитель] совершил 4+ наказания за минуту, снят с поста и заблокирован."
        await send_log(alert)
        try:
            await bot.api.messages.send(peer_id=OWNER_ID, message=alert, random_id=0)
        except Exception:
            pass
        return True
    return False
def check_ban(cid: int, uid: int):
    now_ts = int(time.time())
    cursor.execute("SELECT reason, ban_until FROM global_bans WHERE user_id = ?", (uid,))
    gb = cursor.fetchone()
    if gb:
        gb_reason, gb_until = gb
        if gb_until > 0 and gb_until <= now_ts:
            cursor.execute("DELETE FROM global_bans WHERE user_id = ?", (uid,))
            conn.commit()
        else:
            return ("Глобальный бан", gb_reason, format_left(gb_until, now_ts))
    cursor.execute("SELECT reason, ban_until FROM local_bans WHERE chat_id = ? AND user_id = ?", (cid, uid))
    lb = cursor.fetchone()
    if lb:
        lb_reason, lb_until = lb
        if lb_until > 0 and lb_until <= now_ts:
            cursor.execute("DELETE FROM local_bans WHERE chat_id = ? AND user_id = ?", (cid, uid))
            conn.commit()
        else:
            return ("Бан чата", lb_reason, format_left(lb_until, now_ts))
    return None
def extract_vk_user_id(token: str):
    """Извлекает ID пользователя из числового ID или стандартной VK-ссылки/упоминания."""
    if not token:
        return None
    patterns = (
        r"\[id(\d+)\|",                 # [id123|имя]
        r"^@?id(\d+)$",                    # @id123 / id123
        r"^https?://(?:www\.)?vk\.com/id(\d+)(?:[/?#].*)?$",
        r"^https?://(?:www\.)?vk\.com/\[id(\d+)\]$",
        r"^(\d+)$",
    )
    value = token.strip().rstrip(",.;:)")
    for pattern in patterns:
        match = re.search(pattern, value, re.IGNORECASE)
        if match:
            uid = int(match.group(1))
            return uid if uid > 0 else None
    return None


def get_target(m: Message, args: list):
    if getattr(m, "reply_message", None):
        replied_id = getattr(m.reply_message, "from_id", None)
        if isinstance(replied_id, int) and replied_id > 0:
            return replied_id
    for token in args[1:4]:
        target_id = extract_vk_user_id(token)
        if target_id:
            return target_id
    return None


def normalize_command_args(text: str):
    """Поддерживает обычные фразы для управления приветствием и команды с + / -."""
    raw = (text or "").strip()
    if not raw:
        return []
    aliases = [
        (r"^(?:отключить|выключить|отключи|выключи)\s+приветствие(?:\s+(.*))?$", "+приветствие_выкл"),
        (r"^(?:включить|включи)\s+приветствие(?:\s+(.*))?$", "+приветствие_вкл"),
        (r"^(?:переключить|переключи)\s+приветствие(?:\s+(.*))?$", "+приветствие_режим"),
        (r"^(?:удалить|удали)\s+приветствие(?:\s+(.*))?$", "-приветствие"),
    ]
    for pattern, command in aliases:
        match = re.match(pattern, raw, re.IGNORECASE)
        if match:
            tail = (match.group(1) or "").strip()
            # Удобные формы: «отключить приветствие в чате 2» и «... беседе №2».
            tail = re.sub(r"^(?:в\s+)?(?:чате?|беседе?)\s*(?:№\s*)?", "", tail, flags=re.IGNORECASE)
            tail = re.sub(r"^№\s*", "", tail)
            return [command] + (tail.split() if tail else [])
    return raw.split()


# Every command has Russian, English, slash and exclamation aliases.
# All aliases resolve to the same existing Russian handler, so permissions and
# behaviour are identical regardless of the language or prefix.
ENGLISH_COMMANDS = {
    "+автоочистка": ("autoclean", "autodelete"),
    "+админ": ("admin",),
    "+админы": ("admins", "adminlist"),
    "+активировать": ("activate",),
    "+антикапс": ("anticaps",),
    "+антиссылка": ("antilink",),
    "+антифлуд": ("antiflood",),
    "+бан": ("ban",),
    "+банчек": ("bancheck",),
    "+баны": ("bans", "banlist"),
    "+бэкап": ("backup",),
    "+выг": ("strike", "warn"),
    "+выги": ("strikes", "warningslist"),
    "+га": ("ga",),
    "+гадмин": ("gadmin",),
    "+гбан": ("gban",),
    "+гсрок": ("gterm", "globalterm"),
    "+гсроки": ("gterms", "globalterms"),
    "+аудит": ("audit", "auditlog"),
    "+гбаны": ("gbans", "globalbans"),
    "+гга": ("gga",),
    "+гзга": ("gzga",),
    "+гкик": ("gkick", "globalkick"),
    "+гмодер": ("gmoder", "globalmoder"),
    "+гник": ("gnick",),
    "+гснять": ("gremove", "globalremove"),
    "+гснятьник": ("gclearnick",),
    "+гсостав": ("groster", "gstaff"),
    "+гспец": ("gspec",),
    "+закреп": ("pin",),
    "+заметка": ("note",),
    "+заметки": ("notes",),
    "+заявка": ("request",),
    "+заявки": ("applications", "requests"),
    "+зга": ("zga",),
    "+инфочат": ("chatinfo",),
    "+кик": ("kick",),
    "+кикмолчунов": ("kickinactive", "kickquiet"),
    "+команды": ("commands",),
    "+логчат": ("logchat",),
    "+модер": ("moder",),
    "+модеры": ("moderators", "modlist"),
    "+мут": ("mute",),
    "+напомнить": ("remind", "reminder"),
    "+напоминания": ("reminders", "reminderlist"),
    "+мутлист": ("mutelist", "mutes"),
    "+найтиник": ("findnick",),
    "+настройки": ("settings", "chatsettings"),
    "+нг": ("ng", "newyear"),
    "+ник": ("nick", "setnick", "snick"),
    "+ники": ("nicks", "nicklist"),
    "+новыйгод": ("newyearcountdown",),
    "+одобрить": ("approve",),
    "+онлайн": ("online",),
    "+очистить": ("clear", "clearchat"),
    "+пинг": ("ping",),
    "+подключить": ("connect",),
    "+помощь": ("help",),
    "+правила": ("rules",),
    "+правилапроекта": ("projectrules",),
    "+пред": ("verbalwarn", "verbalwarning"),
    "+преды": ("warnings", "verbalwarnings"),
    "+приветствие": ("welcome", "setwelcome"),
    "+приветствие_вкл": ("welcomeon", "enablewelcome"),
    "+приветствие_выкл": ("welcomeoff", "disablewelcome"),
    "+приветствие_режим": ("welcometoggle", "togglewelcome"),
    "+профиль": ("profile",),
    "+рассылка": ("broadcast",),
    "+реп": ("rep", "reputation"),
    "+сбросстатистики": ("resetstats",),
    "+сеть": ("network", "networkinfo"),
    "+снять": ("remove", "demote"),
    "+снятьвсе": ("clearpunishments", "clearallpunishments"),
    "+снятьник": ("clearnick",),
    "+созыв": ("call", "summon"),
    "+состав": ("members", "roster"),
    "+спец": ("spec",),
    "+списокчатов": ("chatlist", "chatslist"),
    "+срок": ("term",),
    "+сроки": ("terms", "termlist"),
    "+ссылки": ("links",),
    "+старт": ("start",),
    "+стата": ("stats",),
    "+тестфорум": ("testforum", "forumtest"),
    "+тишина": ("silence",),
    "+топ": ("top",),
    "+устправила": ("setrules",),
    "+устссылки": ("setlinks",),
    "+форум": ("forum",),
    "+форумстатус": ("forumstatus",),
    "+форумчат": ("forumchat", "forumwatch"),
    "+чадмин": ("chadmin",),
    "+чат": ("chat",),
    "+чаты": ("chats",),
    "+чга": ("chga",),
    "+чекбан": ("checkban",),
    "+чзга": ("chzga",),
    "+чмодер": ("chmoder",),
    "+чрассылка": ("chatbroadcast", "broadcastchats"),
    "+чсбота": ("botblacklist", "botban"),
    "+чснять": ("chremove",),
    "+чспец": ("chspec",),
    "+чстарт": ("chatstart",),
}

# Operations that remove or disable an existing state.
ENGLISH_REMOVE_COMMANDS = {
    "-бан": ("unban",),
    "-выг": ("unwarn", "unstrike", "clearstrike"),
    "-гбан": ("ungban", "unglobalban"),
    "-гсрок": ("ungterm", "unglobalterm", "removeglobalterm"),
    "-гник": ("ungnick", "removegnick"),
    "-закреп": ("unpin",),
    "-логчат": ("unlogchat", "stoplogchat"),
    "-мут": ("unmute",),
    "-напоминание": ("unremind", "cancelreminder"),
    "-одобрить": ("reject", "decline"),
    "-пред": ("unverbalwarn", "clearverbalwarn"),
    "-приветствие": ("clearwelcome", "deletewelcome"),
    "-реп": ("unrep", "removerep"),
    "-срок": ("unsetterm", "removeterm"),
    "-форумчат": ("unforumchat", "stopforumwatch"),
    "-чат": ("disconnectchat", "removechat"),
    "-чсбота": ("unbotblacklist", "unbotban"),
}

COMMAND_ALIASES: dict[str, str] = {}
for russian_command, english_names in ENGLISH_COMMANDS.items():
    COMMAND_ALIASES[russian_command] = russian_command
    for english_name in english_names:
        for prefix in ("+", "/", "!"):
            COMMAND_ALIASES[prefix + english_name] = russian_command

for russian_command, english_names in ENGLISH_REMOVE_COMMANDS.items():
    COMMAND_ALIASES[russian_command] = russian_command
    for english_name in english_names:
        for alias in ("+" + english_name, "/" + english_name, "!" + english_name,
                      "-" + english_name):
            COMMAND_ALIASES[alias] = russian_command

# A minus prefix also means "remove" for the English name of the same command:
# -mute -> -мут, -ban -> -бан, -pin -> -закреп and so on.
for russian_remove_command in ENGLISH_REMOVE_COMMANDS:
    positive_command = "+" + russian_remove_command[1:]
    for english_name in ENGLISH_COMMANDS.get(positive_command, ()):
        COMMAND_ALIASES["-" + english_name] = russian_remove_command

# Slash/exclamation versions for every Russian command, including removals.
for russian_command in ENGLISH_COMMANDS:
    bare = russian_command[1:]
    COMMAND_ALIASES["/" + bare] = russian_command
    COMMAND_ALIASES["!" + bare] = russian_command
for russian_command in ENGLISH_REMOVE_COMMANDS:
    bare = russian_command[1:]
    COMMAND_ALIASES["/-" + bare] = russian_command
    COMMAND_ALIASES["!-" + bare] = russian_command

# Common synonyms retained for backward compatibility with earlier builds.
COMMAND_ALIASES.update({
    "+newyear": "+нг", "/newyear": "+нг", "+profile": "+профиль",
    "+admins": "+админы", "+moderators": "+модеры", "+members": "+состав",
    "+roster": "+состав", "+applications": "+заявки", "+request": "+заявка",
    "+connect": "+подключить", "+forumchat": "+форумчат", "+chatbroadcast": "+чрассылка",
    "+chatstart": "+чстарт", "+chatinfo": "+инфочат", "+chatsettings": "+настройки",
    "+setrules": "+устправила", "+setlinks": "+устссылки", "+backup": "+бэкап",
    "+checkban": "+чекбан", "+warnings": "+преды", "+strikes": "+выги",
    "+clearnick": "+снятьник", "+nicklist": "+ники", "+banlist": "+баны",
    "+globalbans": "+гбаны", "+adminlist": "+админы",
    "-remind": "-напоминание", "/-remind": "-напоминание", "!-remind": "-напоминание",
    "-gterm": "-гсрок", "/-gterm": "-гсрок", "!-gterm": "-гсрок",
})

KNOWN_RU_COMMANDS = set()
for russian_command in (*ENGLISH_COMMANDS.keys(), *ENGLISH_REMOVE_COMMANDS.keys()):
    KNOWN_RU_COMMANDS.add(russian_command[1:])


def canonicalize_command_args(args: list[str]) -> list[str]:
    """Normalize +, / and ! commands in Russian/English to one handler token."""
    if not args:
        return args
    result = list(args)
    raw_cmd = str(result[0]).strip().lower().replace("ё", "е")
    canonical = COMMAND_ALIASES.get(raw_cmd)
    if canonical is None and raw_cmd.startswith(("/", "!")):
        bare = raw_cmd[1:]
        if bare in KNOWN_RU_COMMANDS:
            if bare in {x[1:] for x in ENGLISH_REMOVE_COMMANDS}:
                canonical = "-" + bare
            else:
                canonical = "+" + bare
        else:
            canonical = COMMAND_ALIASES.get("+" + bare)
    if canonical:
        result[0] = canonical
    return result


def is_command_token(token: str) -> bool:
    return bool(re.fullmatch(r"(?:\+|-|/|!)[a-zа-яё][a-zа-яё0-9_]*", token or "", re.IGNORECASE))


# Canonical commands accepted by the dispatcher. Aliases are normalized before
# this check, so only handler names belong in this set.
SUPPORTED_COMMANDS = set(ENGLISH_COMMANDS) | set(ENGLISH_REMOVE_COMMANDS)


# Полный набор русских команд синхронизирован с реальными обработчиками выше.
KNOWN_RU_COMMANDS.update(
    command[1:]
    for command in SUPPORTED_COMMANDS
    if command.startswith("+") and re.fullmatch(r"[а-яё_]+", command[1:], re.IGNORECASE)
)


def resolve_chat_target(current_cid: int, args: list, start_index: int = 1):
    """Возвращает (peer_id, label, оставшиеся_аргументы, удалённая_беседа)."""
    tail = list(args[start_index:])
    if tail and tail[0].lower() in ("в", "во"):
        tail.pop(0)
    if tail and tail[0].lower() in ("чат", "чате", "беседа", "беседе"):
        tail.pop(0)
    if tail and tail[0].lower() in ("номер", "№"):
        tail.pop(0)
    if tail:
        m_num = re.match(r"^(?:№|#)?(\d+)$", tail[0])
        if m_num:
            number = int(m_num.group(1))
            cursor.execute("SELECT chat_id, title FROM known_chats ORDER BY ROWID ASC")
            chats = cursor.fetchall()
            if number < 1 or number > len(chats):
                raise ValueError(f"Неверный номер беседы. В списке сейчас {len(chats)} бесед.")
            target_cid, target_title = chats[number - 1]
            return target_cid, f"беседе «{target_title}» (№{number})", tail[1:], True
    return current_cid, "текущей беседе", tail, False


def get_target_access(current_cid: int, user_id: int):
    """Наивысший ранг пользователя в текущей беседе с учётом глобального ранга."""
    _, global_access = get_global(user_id)
    _, _, local_access, *_ = get_user(current_cid, user_id)
    return max(global_access, local_access)


def get_network_access(user_id: int):
    """Наивысший локальный или глобальный ранг пользователя во всей сети."""
    _, global_access = get_global(user_id)
    cursor.execute("SELECT COALESCE(MAX(access), 0) FROM users WHERE user_id = ?", (user_id,))
    local_access = cursor.fetchone()[0] or 0
    return max(global_access, local_access)

def get_tail(m: Message, args: list, start: int = 2):
    return " ".join(args[1:]) if getattr(m, "reply_message", None) else " ".join(args[start:])


def parse_chat_broadcast_args(args: list):
    """Разбирает +чрассылка 1 2 3 Текст или +чрассылка 1,2,3 Текст."""
    numbers = []
    index = 1
    while index < len(args):
        token = args[index].strip()
        if not re.fullmatch(r"(?:№|#)?\d+(?:[,;](?:№|#)?\d+)*[,;]?", token):
            break
        numbers.extend(int(x) for x in re.findall(r"\d+", token))
        index += 1
    message_text = " ".join(args[index:]).strip()
    message_text = re.sub(r"^[|:—–\-\s]+", "", message_text)
    # Убираем повторные номера, сохраняя исходный порядок.
    numbers = list(dict.fromkeys(numbers))
    return numbers, message_text


async def send_announcement(peer_id: int, title: str, message_text: str):
    """Отправляет вертикально оформленное объявление в одну беседу."""
    return await bot.api.messages.send(
        peer_id=peer_id,
        message=ui_box(title, [message_text]),
        random_id=0
    )


async def send_temporary_message(peer_id: int, message_text: str, ttl: int = 8):
    """Отправляет служебное сообщение и удаляет его через заданное число секунд."""
    response = await bot.api.messages.send(
        peer_id=peer_id, message=message_text, random_id=0
    )
    message_id = _field(response, "message_id", response)
    if isinstance(message_id, (list, tuple)) and message_id:
        message_id = message_id[0]
    try:
        message_id = int(message_id)
    except (TypeError, ValueError):
        logging.warning("VK did not return a message_id for temporary message in peer %s", peer_id)
        return response

    async def _delete_later():
        await asyncio.sleep(max(1, int(ttl)))
        try:
            await bot.api.messages.delete(
                message_ids=[message_id], delete_for_all=True
            )
        except Exception:
            logging.exception("Could not auto-delete temporary message %s in peer %s", message_id, peer_id)

    asyncio.create_task(_delete_later())
    return response


def create_database_backup_archive() -> str:
    """Создаёт согласованный ZIP-бэкап активной SQLite-базы + инструкцию."""
    os.makedirs(BACKUP_DIR, exist_ok=True)
    stamp = moscow_now().strftime("%Y-%m-%d_%H-%M-%S")
    base_name = f"backup_{stamp}_{os.getpid()}"
    snapshot_path = os.path.join(BACKUP_DIR, base_name + ".db")
    archive_path = os.path.join(BACKUP_DIR, base_name + ".zip")

    conn.commit()
    snapshot_conn = sqlite3.connect(snapshot_path, timeout=30)
    try:
        conn.backup(snapshot_conn)
        integrity = snapshot_conn.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(f"SQLite integrity_check: {integrity}")
        snapshot_conn.commit()
    finally:
        snapshot_conn.close()

    instructions = (
        "РЕЗЕРВНАЯ КОПИЯ БОТА СГБ\n\n"
        "В архиве находится файл rp_manager_network.db — база данных бота.\n"
        "Для восстановления: остановите бота, извлеките этот файл и поместите его "
        "в ту же папку, где лежит main.py (или в путь BOT_DB_PATH), заменив старую базу.\n"
        "Не редактируйте базу, пока бот запущен. Перед заменой сохраните копию старого файла.\n"
        "Файл можно открыть SQLite-просмотрщиком; обычная читалка документов его не открывает.\n"
    )
    try:
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
            archive.write(snapshot_path, arcname="rp_manager_network.db")
            archive.writestr("КАК_ВОССТАНОВИТЬ.txt", instructions)
    finally:
        try:
            os.remove(snapshot_path)
        except OSError:
            pass
    return archive_path
from curl_cffi import requests as cffi_requests

def fetch_forum_topics_sync(rss_url: str):
    page_url = rss_url.replace("/index.rss", "/")
    headers = {
        "Cookie": FORUM_COOKIE_HEADER,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    resp = cffi_requests.get(page_url, headers=headers, impersonate="chrome120", timeout=10)
    resp.raise_for_status()
    html_content = resp.text

    if "antiddos" in html_content.lower() and "structItem-title" not in html_content:
        raise ValueError("Антиддос хостинга блокирует IP. Попросите ГА добавить IP 82.147.67.225 в белый список.")

    topics = []
    blocks = re.findall(r'<div class="structItem-title"[^>]*>(.*?)</div>', html_content, re.S)
    for b in blocks:
        link_m = re.search(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', b, re.S)
        if link_m:
            href = link_m.group(1).strip()
            raw_title = re.sub(r"<[^>]+>", "", link_m.group(2)).strip()
            t_title = html.unescape(raw_title)
            t_link = href if href.startswith("http") else f"{FORUM_HOST}{href}"
            if t_title and "/threads/" in t_link:
                topics.append((t_link, t_title, t_link, "Игрок"))

    if not topics:
        raise ValueError("Темы не найдены")
    return topics

async def background_tasks_loop():
    global forum_fail_count, forum_next_attempt_ts, forum_next_poll_ts, forum_last_ok_ts, forum_last_error
    while True:
        await asyncio.sleep(1)
        now_ts = int(time.time())
        try:
            cursor.execute("SELECT chat_id, user_id FROM local_bans WHERE ban_until > 0 AND ban_until <= ?", (now_ts,))
            exp_local = cursor.fetchall()
            if exp_local:
                cursor.execute("DELETE FROM local_bans WHERE ban_until > 0 AND ban_until <= ?", (now_ts,))
                conn.commit()
                for cid, uid in exp_local:
                    await send_log(f"🔓 Авторазбан чата: срок бана [id{uid}|игрока] в беседе {cid} истёк.")

            cursor.execute("SELECT user_id FROM global_bans WHERE ban_until > 0 AND ban_until <= ?", (now_ts,))
            exp_glob = cursor.fetchall()
            if exp_glob:
                cursor.execute("DELETE FROM global_bans WHERE ban_until > 0 AND ban_until <= ?", (now_ts,))
                conn.commit()
                for (uid,) in exp_glob:
                    await send_log(f"🔓 Авто-глобал-разбан: срок бана [id{uid}|игрока] истёк.")

            cursor.execute("SELECT chat_id, user_id FROM users WHERE mute_until > 0 AND mute_until <= ?", (now_ts,))
            exp_mutes = cursor.fetchall()
            if exp_mutes:
                cursor.execute("UPDATE users SET mute_until = 0, mute_by = 0, mute_reason = '' WHERE mute_until > 0 AND mute_until <= ?", (now_ts,))
                conn.commit()
                for expired_chat_id, expired_uid in exp_mutes:
                    await send_log(f"🔊 Авторазмут: срок мута [id{expired_uid}|игрока] в беседе {expired_chat_id} истёк.")

            cursor.execute(
                "SELECT chat_id, user_id, nickname, role_name, access, term_until "
                "FROM users WHERE term_until > 0 AND term_until <= ? ORDER BY term_until ASC",
                (now_ts,)
            )
            exp_terms = cursor.fetchall()
            for expired_peer, expired_uid, expired_nick, old_role, old_access, old_until in exp_terms:
                # Атомарно закрываем срок и снимаем именно локальную должность.
                cursor.execute(
                    "UPDATE users SET term_until = 0, access = 0, role_name = 'Участник', "
                    "nickname = 'Не установлен' WHERE chat_id = ? AND user_id = ? AND term_until = ?",
                    (expired_peer, expired_uid, old_until)
                )
                if cursor.rowcount == 0:
                    continue
                conn.commit()

                kick_done = False
                kick_note = "Исключение из беседы не удалось подтвердить."
                vk_chat_id = peer_to_vk_chat_id(int(expired_peer))
                if vk_chat_id is not None and expired_uid != OWNER_ID and int(old_access or 0) > 0:
                    try:
                        await bot.api.messages.remove_chat_user(chat_id=vk_chat_id, member_id=int(expired_uid))
                        kick_done = True
                        kick_note = "Игрок автоматически исключён из беседы ✅"
                    except Exception as exc:
                        kick_note = "❌ VK отклонил исключение. Проверьте права сообщества и наличие игрока в беседе."
                        logging.error("Term-expiry kick failed for user=%s peer=%s: %s", expired_uid, expired_peer, exc)

                notice = ui_box(
                    "🏁 СРОК ДОЛЖНОСТИ ИСТЁК",
                    [
                        f"Игрок: [id{expired_uid}|{expired_nick or 'Участник'}]",
                        f"Прежняя должность: {old_role} ({old_access} ур.)",
                        "✅ Должность снята автоматически.",
                        "✅ Локальные права администратора сброшены.",
                        kick_note,
                    ],
                    "По окончании срока действие выполнено автоматически."
                )
                try:
                    await bot.api.messages.send(peer_id=int(expired_peer), message=notice, random_id=0)
                except Exception:
                    logging.exception("Could not announce local term expiry in peer %s", expired_peer)
                record_admin_audit(int(expired_peer), 0, "Истечение локального срока", int(expired_uid),
                                   f"Роль: {old_role}; уровень: {old_access}; кик: {kick_done}")
                await send_log(
                    f"🏁 Истёк локальный срок [id{expired_uid}|{expired_nick or 'игрока'}] в беседе {expired_peer}. "
                    f"Снята должность {old_role} ({old_access} ур.); исключение из беседы: {'да' if kick_done else 'нет'}."
                )

            # Глобальный срок снимает глобальную роль и исключает участника из всех подключённых бесед.
            cursor.execute(
                "SELECT user_id, role_name, access, term_until, reason FROM global_terms WHERE term_until > 0 AND term_until <= ?",
                (now_ts,)
            )
            expired_global_terms = cursor.fetchall()
            for expired_uid, global_role, global_access, global_until, global_reason in expired_global_terms:
                # Роль могла быть повышена/переименована после выдачи срока.
                # При истечении снимаем глобальную должность пользователя по ID,
                # чтобы изменение названия/уровня не оставило активную запись.
                cursor.execute("DELETE FROM global_staff WHERE user_id = ?", (expired_uid,))
                cursor.execute("DELETE FROM global_terms WHERE user_id = ? AND term_until = ?", (expired_uid, global_until))
                conn.commit()

                cursor.execute("SELECT chat_id, title FROM known_chats ORDER BY ROWID ASC")
                network_chats = cursor.fetchall()
                kick_success = []
                kick_failures = []
                if int(expired_uid) != OWNER_ID:
                    for network_peer, network_title in network_chats:
                        vk_chat_id = peer_to_vk_chat_id(int(network_peer))
                        if vk_chat_id is None:
                            continue
                        try:
                            await bot.api.messages.remove_chat_user(
                                chat_id=vk_chat_id,
                                member_id=int(expired_uid)
                            )
                            kick_success.append(str(network_title or network_peer))
                        except Exception as exc:
                            kick_failures.append((str(network_title or network_peer), str(exc)[:160]))
                            logging.error(
                                "Global term kick failed: user=%s peer=%s title=%s error=%s",
                                expired_uid, network_peer, network_title, exc
                            )
                        await asyncio.sleep(0.15)

                if kick_success and not kick_failures:
                    kick_summary = f"✅ Игрок исключён из всех подключённых бесед ({len(kick_success)})."
                elif kick_success:
                    kick_summary = f"⚠️ Игрок исключён из {len(kick_success)} бесед; в {len(kick_failures)} беседах VK отклонил исключение."
                else:
                    kick_summary = "❌ VK не подтвердил исключение игрока ни из одной беседы. Проверьте права сообщества."

                details = [
                    f"Игрок: [id{expired_uid}|участник]",
                    f"Прежняя должность: {global_role} ({global_access} ур.)",
                    "✅ Глобальная должность снята автоматически.",
                    kick_summary,
                    f"Причина назначения срока: {global_reason or 'Не указана'}",
                ]
                if kick_failures:
                    details.append("Не удалось исключить:")
                    details.extend([f"• {title}: {error}" for title, error in kick_failures[:10]])
                global_notice = global_ui_box(
                    "СРОК ГЛОБАЛЬНОЙ ДОЛЖНОСТИ ИСТЁК",
                    details,
                    "Глобальная роль удалена из базы. Результат исключения отражён выше."
                )
                await send_global_command_notice(global_notice)
                record_admin_audit(
                    0, 0, "Истечение глобального срока", int(expired_uid),
                    f"Роль: {global_role}; уровень: {global_access}; исключено бесед: {len(kick_success)}; ошибок: {len(kick_failures)}; причина: {global_reason}"
                )
                await send_log(
                    f"🌐 Истёк глобальный срок [id{expired_uid}|игрока]. Снята должность {global_role} ({global_access} ур.). "
                    f"Исключено из бесед: {len(kick_success)}; ошибок исключения: {len(kick_failures)}."
                )

            # Persistent one-shot reminders for each connected conversation.
            cursor.execute(
                "SELECT id, chat_id, creator_id, reminder_text, attempts FROM chat_reminders "
                "WHERE remind_at <= ? AND (next_attempt_at = 0 OR next_attempt_at <= ?) ORDER BY remind_at ASC LIMIT 25",
                (now_ts, now_ts)
            )
            due_reminders = cursor.fetchall()
            for reminder_id, reminder_peer, creator_id, reminder_text, attempts in due_reminders:
                try:
                    reminder_message = ui_box(
                        "⏰ НАПОМИНАНИЕ",
                        [f"{reminder_text}", f"Создал: [id{creator_id}|пользователь]"]
                    )
                    await bot.api.messages.send(peer_id=int(reminder_peer), message=reminder_message, random_id=0)
                    cursor.execute("DELETE FROM chat_reminders WHERE id = ?", (reminder_id,))
                    conn.commit()
                    record_admin_audit(int(reminder_peer), 0, "Отправлено напоминание", int(creator_id), reminder_text[:900])
                except Exception as exc:
                    next_attempt = now_ts + 60
                    new_attempts = int(attempts or 0) + 1
                    if new_attempts >= 5:
                        cursor.execute("DELETE FROM chat_reminders WHERE id = ?", (reminder_id,))
                        conn.commit()
                        await send_log(f"⚠️ Напоминание №{reminder_id} в беседе {reminder_peer} удалено после 5 ошибок отправки: {str(exc)[:180]}")
                    else:
                        cursor.execute(
                            "UPDATE chat_reminders SET attempts = ?, next_attempt_at = ? WHERE id = ?",
                            (new_attempts, next_attempt, reminder_id)
                        )
                        conn.commit()
                        logging.warning("Reminder %s delivery failed (%s/5): %s", reminder_id, new_attempts, exc)

        except Exception:
            logging.exception("Background expiration/maintenance task failed")
        try:
            cursor.execute("SELECT value FROM bot_config WHERE key = 'forum_chat'")
            fc_row = cursor.fetchone()
            forum_cid = first(fc_row) if fc_row else ""
            if forum_cid and now_ts >= max(forum_next_attempt_ts, forum_next_poll_ts):
                cursor.execute("SELECT value FROM bot_config WHERE key = 'forum_seen'")
                seen_row = cursor.fetchone()
                seen_raw = first(seen_row) if seen_row else ""
                seen_list = [x for x in seen_raw.split("||") if x]
                is_first_init = len(seen_list) == 0
                seen_set = set(seen_list)
                updated_seen = False
                had_error = False

                for sec_name, rss_url in FORUM_SECTIONS:
                    try:
                        topics = await asyncio.to_thread(fetch_forum_topics_sync, rss_url)
                    except Exception as e:
                        had_error = True
                        forum_last_error = f"{sec_name}: {e}"
                        continue
                    if not topics:
                        continue
                    if is_first_init:
                        for t in topics[:25]:
                            t_id = first(t)
                            if t_id and t_id not in seen_set:
                                seen_list.append(t_id)
                                seen_set.add(t_id)
                                updated_seen = True
                    else:
                        new_items = [t for t in reversed(topics) if first(t) not in seen_set]
                        for t_guid, t_title, t_link, t_author in new_items:
                            seen_list.append(t_guid)
                            seen_set.add(t_guid)
                            updated_seen = True
                            msg_txt = ui_box(
                                "⚖️ НОВАЯ ТЕМА НА ФОРУМЕ",
                                [
                                    f"Раздел: {sec_name}",
                                    f"Тема: {t_title}",
                                    f"Автор: {t_author}",
                                    f"Ссылка: {t_link}"
                                ],
                                "Проверьте обращение в установленный срок"
                            )
                            await bot.api.messages.send(peer_id=int(forum_cid), message=msg_txt, random_id=0)

                if updated_seen:
                    cursor.execute("INSERT OR REPLACE INTO bot_config VALUES ('forum_seen', ?)", ("||".join(seen_list[-120:]),))
                    conn.commit()

                # --- Бэкофф и логирование доступности форума ---
                if had_error:
                    old_step = min(forum_fail_count - 1, len(FORUM_BACKOFF_STEPS) - 1) if forum_fail_count else -1
                    forum_fail_count += 1
                    step = min(forum_fail_count - 1, len(FORUM_BACKOFF_STEPS) - 1)
                    delay = FORUM_BACKOFF_STEPS[step]
                    forum_next_attempt_ts = now_ts + delay
                    forum_next_poll_ts = forum_next_attempt_ts
                    if step != old_step:
                        await send_log(
                            f"⚠️ Форум недоступен (попытка {forum_fail_count}): {forum_last_error}\n"
                            f"Следующая попытка через {delay} сек."
                        )
                else:
                    if forum_fail_count > 0:
                        await send_log(f"✅ Мониторинг форума восстановлен (было {forum_fail_count} неудачных попыток подряд).")
                    forum_fail_count = 0
                    forum_next_attempt_ts = 0
                    forum_next_poll_ts = now_ts + 45
                    forum_last_ok_ts = now_ts
                    forum_last_error = ""
        except Exception:
            pass
def is_user_muted_in_chat(chat_id: int, user_id: int, now_ts: int | None = None) -> bool:
    """True only while this user's local mute is active in this exact chat."""
    if user_id <= 0 or user_id == OWNER_ID:
        return False
    check_ts = int(time.time()) if now_ts is None else int(now_ts)
    cursor.execute(
        "SELECT mute_until FROM users WHERE chat_id = ? AND user_id = ?",
        (chat_id, user_id)
    )
    row = cursor.fetchone()
    return bool(row and int(row[0] or 0) > check_ts)


async def process_message(m: Message):
    global forum_watcher_started
    if not forum_watcher_started:
        forum_watcher_started = True
        asyncio.create_task(background_tasks_loop())

    cid = m.peer_id
    text_raw = (m.text or "").strip()
    if text_raw in {"+", "-", "/", "!"}:
        return
    args_pre = canonicalize_command_args(normalize_command_args(text_raw))
    cmd_pre = first(args_pre).lower()
    if cmd_pre.startswith(("+", "-", "/", "!")) and (
        not is_command_token(cmd_pre) or cmd_pre not in SUPPORTED_COMMANDS
    ):
        return
    # Предварительный ранг нужен только веткам активации/одобрения беседы.
    # Не делаем этот дополнительный запрос к SQLite на каждой обычной команде.
    activation_commands = {"+одобрить", "+чат", "+активировать", "+старт", "старт", "/start", "начать", "-одобрить"}
    if m.from_id > 0 and cmd_pre in activation_commands:
        _, _, acc_pre, _, _, _, _, _, _ = get_user(cid, m.from_id)
    else:
        acc_pre = 0
    if cmd_pre in ["+заявка", "+подключить"]:
        if is_chat_active(cid):
            return await m.answer("✅ Эта беседа уже привязана к объединению проекта.")
        chat_title = " ".join(args_pre[1:]).strip() or await fetch_chat_title(cid)
        cursor.execute(
            "INSERT OR REPLACE INTO chat_requests (chat_id, requester_id, title, created_at) VALUES (?, ?, ?, ?)",
            (cid, m.from_id, chat_title, int(time.time()))
        )
        conn.commit()
        return await m.answer(ui_box(
            "📩 ЗАЯВКА НА ОБЪЕДИНЕНИЕ",
            [
                f"Беседа: {chat_title}",
                f"Подал: [id{m.from_id}|участник]",
                "Статус: Ожидает подтверждения в этом чате"
            ],
            "Создатель чата или 4–5 ранг должны написать здесь: +одобрить"
        ))
    if cmd_pre in ["+одобрить", "+чат", "+активировать", "+старт", "старт", "/start", "начать"]:
        is_vk_owner = await is_vk_chat_owner(cid, m.from_id)
        if is_chat_active(cid) and cmd_pre in ["+старт", "старт", "/start", "начать"]:
            if is_vk_owner and m.from_id != OWNER_ID:
                cursor.execute("""
                    INSERT INTO users (chat_id, user_id, role_name, access)
                    VALUES (?, ?, 'Владелец беседы', 5)
                    ON CONFLICT(chat_id, user_id) DO UPDATE SET role_name = 'Владелец беседы', access = 5
                """, (cid, m.from_id))
            set_second_owner(cid, OWNER_ID)
            conn.commit()
            return await m.answer(ui_box(
                "🚀 БОТ УЖЕ ЗАПУЩЕН",
                ["Беседа активна и готова к работе."],
                "Напиши «+помощь» для просмотра всех команд."
            ))

        if acc_pre < 4 and not is_vk_owner:
            return await m.answer("❌ Одобрить и запустить бота может только создатель беседы ВК или 4–5 ранг.")

        if is_chat_active(cid) and cmd_pre == "+одобрить":
            return await m.answer("✅ Эта беседа уже состоит в объединении.")
        cursor.execute("SELECT title FROM chat_requests WHERE chat_id = ?", (cid,))
        req_row = cursor.fetchone()
        req_title = first(req_row) if req_row else ""
        custom_title = " ".join(args_pre[1:]).strip()
        chat_title = custom_title or req_title or await fetch_chat_title(cid)
        register_chat(cid, chat_title)
        cursor.execute("DELETE FROM chat_requests WHERE chat_id = ?", (cid,))
        owner_line = ""
        if is_vk_owner and m.from_id != OWNER_ID:
            cursor.execute("""
                INSERT INTO users (chat_id, user_id, role_name, access)
                VALUES (?, ?, 'Владелец беседы', 5)
                ON CONFLICT(chat_id, user_id) DO UPDATE SET role_name = 'Владелец беседы', access = 5
            """, (cid, m.from_id))
            owner_line = "Создателю беседы выдан 5 ранг!"
        elif not is_vk_owner:
            try:
                mem = await bot.api.messages.get_conversation_members(peer_id=cid)
                for item in mem.items:
                    if getattr(item, "is_owner", False) and item.member_id > 0 and item.member_id != OWNER_ID:
                        cursor.execute("""
                            INSERT INTO users (chat_id, user_id, role_name, access)
                            VALUES (?, ?, 'Владелец беседы', 5)
                            ON CONFLICT(chat_id, user_id) DO UPDATE SET role_name = 'Владелец беседы', access = 5
                        """, (cid, item.member_id))
                        owner_line = f"Создателю [id{item.member_id}|беседы] выдан 5 ранг!"
                        break
            except Exception:
                pass
        set_second_owner(cid, OWNER_ID)
        conn.commit()
        await send_log(f"[id{m.from_id}|Руководитель] активировал беседу «{chat_title}».")
        return await m.answer(ui_box(
            "✅ БОТ ЗАПУЩЕН И ОБЪЕДИНЁН",
            [
                f"Название: {chat_title}",
                f"Активировал: [id{m.from_id}|руководитель]",
                owner_line,
                "Все модули защиты и управления включены."
            ],
            "Напиши «+помощь» для изучения команд."
        ))
    if cmd_pre == "-одобрить" and (acc_pre >= 4 or await is_vk_chat_owner(cid, m.from_id)):
        cursor.execute("DELETE FROM chat_requests WHERE chat_id = ?", (cid,))
        conn.commit()
        return await m.answer("❌ Заявка на объединение этой беседы отклонена.")


    if not is_chat_active(cid):
        # НОВАЯ/НЕАКТИВИРОВАННАЯ БЕСЕДА.
        # Раньше она попадала в pending_chats только при событии chat_invite_user.
        # Если VK не прислал это событие или бот был обновлён уже после приглашения,
        # чат оставался невидимым для +чаты. Теперь используем также первое
        # обычное сообщение участника как сигнал для проверки присутствия сообщества.
        #
        # Ничего не отвечаем в неактивированной беседе: только проверяем через VK,
        # действительно ли сообщество является её участником, и сохраняем её
        # для удалённого запуска командой +чстарт P1 из управляющего чата.
        is_invite_event = bool(
            m.action
            and getattr(getattr(m.action, "type", None), "value", None) == "chat_invite_user"
            and getattr(m.action, "member_id", None)
            and m.action.member_id < 0
        )
        is_chat_peer = isinstance(cid, int) and cid >= 2_000_000_000
        is_human_message = getattr(m, "from_id", 0) > 0
        if is_chat_peer and (is_invite_event or is_human_message):
            cursor.execute("SELECT 1 FROM pending_chats WHERE chat_id = ?", (cid,))
            already_pending = cursor.fetchone() is not None
            if not already_pending:
                connected_now, live_title, _mod_now, check_error = await inspect_vk_chat_access(cid)
                if connected_now is True:
                    pending_title = live_title or await fetch_chat_title(cid)
                    cursor.execute(
                        "INSERT INTO pending_chats (chat_id, title, added_at) VALUES (?, ?, ?) "
                        "ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title",
                        (cid, pending_title, int(time.time()))
                    )
                    conn.commit()
                    logging.info(
                        "Discovered inactive chat and stored as pending activation: peer=%s title=%s source=%s moderation=%s",
                        cid, pending_title, "invite_event" if is_invite_event else "first_message", _mod_now
                    )
                elif connected_now is None:
                    logging.warning(
                        "Could not verify unactivated chat peer=%s; pending record not created: %s",
                        cid, check_error
                    )
                else:
                    logging.info(
                        "Received event/message in peer=%s but VK says community is not a member; not adding to pending list.",
                        cid
                    )
        return
    sil, w_text, w_enabled, rules_text, links_text, acaps, aflood, alink, aclean_sys = get_chat_settings(cid)

    if m.action:
        act_type = m.action.type.value
        if aclean_sys == 1 and act_type in ["chat_kick_user", "chat_pin_message", "chat_unpin_message", "chat_title_update"]:
            try:
                await bot.api.messages.delete(peer_id=cid, cmids=[m.conversation_message_id], delete_for_all=True)
            except Exception:
                pass

        if act_type == "chat_kick_user":
            # Участник уже покинул беседу. Не пытаемся кикать его повторно и
            # не засоряем чат отдельным сообщением «Автокик вышедшего».
            uid = m.action.member_id
            if uid and uid > 0 and uid == m.from_id and uid != OWNER_ID:
                logging.info("User %s left peer %s; no extra bot message will be sent", uid, cid)
            return
        if act_type == "chat_invite_user":
            uid = m.action.member_id
            if uid and uid > 0:
                if uid == OWNER_ID:
                    set_second_owner(cid, OWNER_ID)
                    return
                ban = check_ban(cid, uid)
                if ban:
                    b_type, b_reason, b_left = ban
                    await m.answer(ui_box(
                        "⛔ ДОСТУП ЗАКРЫТ",
                        [
                            f"Игрок: [id{uid}|участник]",
                            f"Статус: {b_type} ({b_left})",
                            f"Причина: {b_reason}"
                        ]
                    ))
                    try:
                        await bot.api.messages.remove_chat_user(chat_id=m.chat_id, member_id=uid)
                    except Exception:
                        pass
                    return
                get_user(cid, uid)
                if w_enabled == 1 and w_text:
                    await m.answer(ui_box(
                        "✨ ДОБРО ПОЖАЛОВАТЬ",
                        [
                            f"Приветствуем, [id{uid}|игрок]!",
                            w_text
                        ],
                        "Напиши «+помощь» или «+ссылки»"
                    ))
            return
    if m.from_id < 0:
        return

    if m.from_id != OWNER_ID and check_ban(cid, m.from_id):
        try:
            await bot.api.messages.remove_chat_user(chat_id=m.chat_id, member_id=m.from_id)
        except Exception:
            pass
        return

    nick, role, acc, warns, preds, mute, msgs, rep, term = get_user(cid, m.from_id)
    now = int(time.time())

    # Мут проверяем независимо от ранга: младшего модератора тоже можно замутить.
    # Тишина чата, в отличие от мута, по-прежнему ограничивает только участников 0 ранга.
    user_is_muted = is_user_muted_in_chat(cid, m.from_id, now)
    chat_silence_applies = sil == 1 and acc < 1

    # МУТ: полностью молча игнорируем любые сообщения автора, в том числе
    # несуществующие команды вроде /gkick или /конч. Пытаемся удалить сообщение,
    # но никогда не отправляем автору ответ «команда не найдена».
    if user_is_muted:
        try:
            cmid = getattr(m, "conversation_message_id", None)
            if cmid:
                await bot.api.messages.delete(peer_id=cid, cmids=[cmid], delete_for_all=True)
        except Exception as exc:
            logging.error("Could not delete message from muted user %s in peer %s: %s", m.from_id, cid, exc)
            last_warning = mute_delete_warning_at.get(cid, 0)
            if time.time() - last_warning >= 3600:
                mute_delete_warning_at[cid] = time.time()
                cursor.execute("SELECT mute_by FROM users WHERE chat_id = ? AND user_id = ?", (cid, m.from_id))
                mute_row = cursor.fetchone()
                notify_uid = (mute_row[0] if mute_row and mute_row[0] else OWNER_ID)
                try:
                    await bot.api.messages.send(
                        peer_id=notify_uid,
                        message=(f"⚠️ Не удалось применить мут к [id{m.from_id}|игроку] в беседе {cid}. "
                                 f"VK не разрешил удалить его сообщение. Проверьте у сообщества право модерации "
                                 f"и удаления сообщений других участников. Ошибка: {str(exc)[:250]}"),
                        random_id=0
                    )
                except Exception:
                    logging.exception("Could not notify moderator about mute enforcement failure")
        return

    # Режим тишины — отдельная настройка; не смешиваем её с мутом.
    if chat_silence_applies:
        try:
            cmid = getattr(m, "conversation_message_id", None)
            if cmid:
                await bot.api.messages.delete(peer_id=cid, cmids=[cmid], delete_for_all=True)
        except Exception as exc:
            logging.error("Could not delete message from silenced user %s in peer %s: %s", m.from_id, cid, exc)
        return

    if not m.text:
        return

    raw_text_normalized = " ".join((m.text or "").lower().replace("ё", "е").split())
    is_settings_request = raw_text_normalized in {
        "настройки чата", "настройки", "!настройки", "settings", "chat settings", "!settings"
    }
    args = canonicalize_command_args(normalize_command_args(m.text or ""))
    cmd = first(args).lower()
    if not cmd:
        return
    if acc < 1:
        if alink == 1 and LINK_PATTERN.search(m.text):
            try:
                await bot.api.messages.delete(peer_id=cid, cmids=[m.conversation_message_id], delete_for_all=True)
            except Exception:
                pass
            return
        if not cmd.startswith(("+", "/", "!", "-")):
            if aflood == 1:
                prev = last_msg_time.get((cid, m.from_id), 0)
                last_msg_time[(cid, m.from_id)] = time.time()
                if time.time() - prev < 1.5:
                    try:
                        await bot.api.messages.delete(peer_id=cid, cmids=[m.conversation_message_id], delete_for_all=True)
                    except Exception:
                        pass
                    return
            if acaps == 1 and len(m.text) >= 8:
                let = [c for c in m.text if c.isalpha()]
                if let and sum(1 for c in let if c.isupper()) / len(let) > 0.75:
                    try:
                        await bot.api.messages.delete(peer_id=cid, cmids=[m.conversation_message_id], delete_for_all=True)
                    except Exception:
                        pass
                    return

    cursor.execute("UPDATE users SET msgs = msgs + 1 WHERE chat_id = ? AND user_id = ?", (cid, m.from_id))
    conn.commit()

    if is_settings_request or cmd == "+настройки":
        target_cid = cid
        target_arg = nth(args, 1).strip().lstrip("№#") if cmd == "+настройки" else ""
        if target_arg:
            if get_network_access(m.from_id) < 4:
                return await m.answer("❌ Удалённые настройки других бесед доступны с сетевого ранга 4+.")
            if not target_arg.isdigit():
                return await m.answer("⚠️ Укажите номер беседы из +чаты. Пример: +настройки 3")
            number = int(target_arg)
            cursor.execute("SELECT chat_id FROM known_chats ORDER BY ROWID ASC")
            rows = cursor.fetchall()
            if number < 1 or number > len(rows):
                return await m.answer(f"⚠️ Неверный номер. В списке +чаты сейчас {len(rows)} бесед.")
            target_cid = rows[number - 1][0]
        return await open_settings_panel(m, cid, target_cid, caller_access=acc)

    if not cmd.startswith(("+", "/", "!", "-")):
        return

    if m.from_id != OWNER_ID:
        cursor.execute("SELECT 1 FROM bot_blacklist WHERE user_id = ?", (m.from_id,))
        if cursor.fetchone():
            return
    if cmd in ["/help", "!помощь", "/помощь", "+помощь", "+команды"]:
        sub = nth(args, 1).lower().lstrip("+/-!")
        if sub:
            # /help mute and +help mute resolve to the Russian help topic too.
            help_command = canonicalize_command_args(["+" + sub])[0]
            if help_command.startswith(("+", "-")):
                sub = help_command[1:]
        if sub in HELP_DICT:
            english_names = ENGLISH_COMMANDS.get("+" + sub, ())
            if not english_names:
                english_names = next((names for command, names in ENGLISH_REMOVE_COMMANDS.items() if command[1:] == sub), ())
            english_line = ("English: " + ", ".join("+" + name for name in english_names)) if english_names else "English alias: use /help [command]"
            return await m.answer(ui_box("📖 СПРАВКА ПО КОМАНДЕ", [HELP_DICT[sub], english_line]))
        if sub == "игрок":
            return await m.answer(ui_box(
                "👤 КОМАНДЫ ИГРОКОВ [0+ УР.]",
                [
                    "💎 +стата [@игрок] — профиль, срок и статистика",
                    "🌐 +ссылки (+форум) — важные ссылки проекта",
                    "🎄 +новыйгод (+нг) — отсчёт до Нового года",
                    "🏆 +топ — топ активных участников чата",
                    "⭐ +реп / -реп [@игрок] — изменить репутацию",
                    "📝 +ники / +состав / +гсостав — списки",
                    "📡 +онлайн / +правила / +пинг — инфо"
                ],
                "RU: +команда · EN: +command · также работают /command и !command"
            ))
        if sub == "модер":
            if acc < 1:
                return await m.answer("❌ Раздел «Модерация» доступен только с должности Модератор (1+ ур.).")
            return await m.answer(ui_box(
                "🛡️ МОДЕРАЦИЯ [1+ УР.]",
                [
                    "🏷️ +ник / +снятьник [@игрок] [Ник] — управление ником",
                    "🔍 +найтиник [часть] — поиск по никам чата",
                    "⚖️ +чекбан [@игрок] — проверка банов и мутов",
                    "🔇 +мут / -мут [@игрок] [срок] [причина] (30 = 30 минут)",
                    "⚠️ +пред / -пред [@игрок] — устный пред (2=выг)",
                    "📋 +мутлист / +преды / +выги — списки нарушителей",
                    "🗂️ +заметка / +заметки [@игрок] — досье игрока"
                ]
            ))
        if sub == "админ":
            if acc < 2:
                return await m.answer("❌ Раздел «Администрирование» доступен только с должности Администратор (2+ ур.).")
            return await m.answer(ui_box(
                "⚖️ АДМИНИСТРИРОВАНИЕ [2+ УР.]",
                [
                    "📛 +выг / -выг [@игрок] [причина] — выговор (3=кик)",
                    "👢 +кик [@игрок] [причина] — кик + снятие роли и ника",
                    "⛔ +бан / -бан [@игрок] [срок] [причина] / +баны",
                    "⏳ +срок / -срок / +сроки — срок 30д, 4ч, 25м или 45с; по окончании должность снимается и участник исключается",
                    "📚 +аудит — журнал административных действий",
                    "⏰ +напомнить 30м [текст] / +напоминания / -напоминание [№] — напоминания, сохраняются после перезапуска",
                    "📌 +закреп (ответом) / -закреп — закрепить сообщение",
                    "⚙️ +тишина / +антикапс / +антифлуд — режимы",
                    "🔗 +антиссылка / +автоочистка — фильтрация",
                    "📢 +созыв [текст] / +очистить / +инфочат"
                ]
            ))
        if sub in ["га", "зга", "руководство", "старшие"]:
            if acc < 3:
                return await m.answer("❌ Раздел «ГА / ЗГА» доступен только с должности ГА/ЗГА (3+ ур.).")
            return await m.answer(ui_box(
                "👑 РУКОВОДСТВО ГА / ЗГА [3+ УР.]",
                [
                    "💠 +гник / -гник [@игрок] [Ник] — ник во всех чатах",
                    "🔥 +гбан / -гбан / +гкик / +гбаны — глобал наказания",
                    "✨ +снятьвсе [@игрок] — очистить все наказания",
                    "🧹 +кикмолчунов — кик тех, у кого 0 сообщений",
                    "👋 +приветствие [текст] — задать приветствие",
                    "🔄 +приветствие_вкл [№] / +приветствие_выкл [№] / +приветствие_режим [№] / -приветствие [№]",
                    "📖 +устправила / +устссылки [текст]",
                    "📊 +сбросстатистики — обнулить счётчик сообщений",
                    "🎖️ Ранги чата: +модер, +админ, +га, +зга, +снять",
                    "🌐 Глобал ранги: +гмодер, +гадмин, +гга, +гзга, +гснять"
                ]
            ))
        if sub == "спец":
            if acc < 4:
                return await m.answer("❌ Раздел «Спец. администрация» доступен только с должности Спец. админ (4+ ур.).")
            return await m.answer(ui_box(
                "⚜️ СПЕЦ. АДМИНИСТРАЦИЯ [4–5 УР.]",
                [
                    "🎯 По № чатов: +чмодер, +чадмин, +чга, +чзга, +чспец, +чснять [@игрок] [№...]",
                    "🎖️ Назначение: +спец / +гспец [@игрок]",
                    "🌐 Сеть бесед: +старт, +одобрить, +чаты, +чстарт P1, -чат [№/P№], +заявки",
                    "📋 +чаты показывает: бот подключён и выдана ли ему модерация VK.",
                    "⚖️ Форум: +форумчат / -форумчат / +тестфорум / +форумстатус",
                    "🌐 Сеть: +сеть / +гсостав / +списокчатов",
                    "⏳ Глобальный срок: +гсрок [@игрок] [30д|4ч|25м|45с] / -гсрок / +гсроки — кик из всех подключённых бесед по окончании",
                    "📜 Логи и ЧС: +логчат, -логчат, +чсбота, -чсбота",
                    "📣 +чрассылка 1 2 3 [текст] — выбранные чаты | +рассылка [текст] — все чаты сети",
                    "💾 Владелец: +бэкап — скачать базу данных в ЛС"
                ]
            ))
        menu_lines = ["👤 +помощь игрок — профиль, ссылки, списки"]
        if acc >= 1:
            menu_lines.append("🛡️ +помощь модер — ники, муты, преды, досье")
        if acc >= 2:
            menu_lines.append("⚖️ +помощь админ — выги, баны, сроки, закреп")
        if acc >= 3:
            menu_lines.append("👑 +помощь га — глобал меры, ранги, приветствия")
        if acc >= 4:
            menu_lines.append("⚜️ +помощь спец — ранги по чатам, форум, рассылка")
        return await m.answer(ui_box(
            f"📋 СПРАВОЧНИК КОМАНД ({role})",
            menu_lines,
            "Доступные разделы зависят от вашей должности!"
        ))
    elif cmd in ["+ссылки", "+форум", "+правилапроекта", "/links"]:
        await m.answer(ui_box("🌐 РЕСУРСЫ И ССЫЛКИ ПРОЕКТА", [links_text]))

    elif cmd in ["+новыйгод", "+нг", "/newyear"]:
        now_dt = moscow_now()
        next_year = now_dt.year + 1
        ny_dt = datetime(next_year, 1, 1, 0, 0, 0, tzinfo=MSK)
        total_seconds = max(0, int((ny_dt - now_dt).total_seconds()))
        days, remainder = divmod(total_seconds, 86400)
        hours, remainder = divmod(remainder, 3600)
        minutes, seconds = divmod(remainder, 60)
        await m.answer(ui_box(
            f"🎄 ДО НОВОГО {next_year} ГОДА",
            [
                f"Дней: {days}",
                f"Часов: {hours:02d}",
                f"Минут: {minutes:02d}",
                f"Секунд: {seconds:02d}",
                "Отсчёт по московскому времени (UTC+3)."
            ]
        ))

    elif cmd in ["+пинг", "/ping"]:
        ms = round((time.time() - m.date) * 1000)
        up = int(time.time() - START_TIME) // 60
        await m.answer(ui_box(
            "📡 СТАТУС СИСТЕМЫ",
            [
                f"Отклик сервера: {abs(ms)} мс",
                f"Время работы: {up} мин."
            ]
        ))

    elif cmd in ["+правила", "/rules"]:
        await m.answer(ui_box("📖 ПРАВИЛА БЕСЕДЫ", [rules_text]))

    elif cmd in ["+стата", "+профиль", "/stats", "!стата"]:
        tid = get_target(m, args) or m.from_id
        tn, tr, ta, tw, tp, tm, tmsgs, trep, tterm = get_user(cid, tid)
        ms_status = f"Активен ({format_left(tm, now)})" if tm > now else "Нет"
        term_status = format_left(tterm, now) if tterm > now else "Не задан"
        cursor.execute("SELECT COUNT(*) FROM user_notes WHERE chat_id = ? AND user_id = ?", (cid, tid))
        (ncnt,) = cursor.fetchone()
        await m.answer(ui_box(
            "💎 ПРОФИЛЬ ИГРОКА",
            [
                f"Игрок: [id{tid}|{tn}]",
                f"Должность: {tr} ({ta} ур.)",
                f"Срок поста: {term_status}",
                f"Репутация: {trep} | Сообщений: {tmsgs + (1 if tid == m.from_id else 0)}",
                f"Выговоры: {tw}/3 | Преды: {tp}/2",
                f"Досье: {ncnt} | Мут: {ms_status}"
            ]
        ))
    elif cmd in ["+онлайн", "/online"]:
        try:
            mem = await bot.api.messages.get_conversation_members(peer_id=cid, fields=["online"])
            online_list = []
            for p in mem.profiles:
                if getattr(p, "online", 0) == 1:
                    dev = "📱" if getattr(p, "online_mobile", 0) == 1 else "💻"
                    online_list.append(f"{dev} [id{p.id}|{p.first_name} {p.last_name}]")
            if not online_list:
                return await m.answer("😴 Сейчас никого нет в сети.")
            await m.answer(ui_box(f"🟢 В СЕТИ ({len(online_list)})", online_list[:25]))
        except Exception:
            await m.answer("⚠️ Не удалось получить список онлайн (выдайте боту права администратора).")

    elif cmd in ["+реп", "-реп"]:
        tid = get_target(m, args)
        if not tid or tid == m.from_id:
            return await m.answer("⚠️ Укажите другого игрока.")
        get_user(cid, tid)
        d = 1 if cmd == "+реп" else -1
        cursor.execute("UPDATE users SET rep = rep + ? WHERE chat_id = ? AND user_id = ?", (d, cid, tid))
        conn.commit()
        _, _, _, _, _, _, _, new_rep, _ = get_user(cid, tid)
        await m.answer(f"⭐ Репутация [id{tid}|игрока] изменена! Текущая: {new_rep}")

    elif cmd in ["+топ", "/top", "!топ"]:
        cursor.execute("SELECT user_id, nickname, msgs, rep FROM users WHERE chat_id = ? AND msgs > 0 ORDER BY msgs DESC LIMIT 10", (cid,))
        rows = cursor.fetchall()
        if not rows:
            return await m.answer("📭 Статистика сообщений пока пуста.")
        lines = [f"{i}. [id{u}|{n if n != 'Не установлен' else 'Игрок'}] — {c} сообщ. (⭐{r})" for i, (u, n, c, r) in enumerate(rows, 1)]
        await m.answer(ui_box("🏆 ТОП АКТИВНЫХ ИГРОКОВ", lines))

    elif cmd in ["+напомнить", "+напоминания", "-напоминание"]:
        if cmd == "+напомнить":
            parsed_reminder = parse_duration_from_args(args, 1, default_unit="")
            if not parsed_reminder:
                return await m.answer("⚠️ Укажите время и текст. Пример: +напомнить 30м Проверить заявки или +remind 45s Поднять отчёт.")
            delay_seconds, delay_text, text_index = parsed_reminder
            reminder_text = " ".join(args[text_index:]).strip()
            if not reminder_text:
                return await m.answer("⚠️ После срока напишите текст напоминания.")
            if len(reminder_text) > 700:
                return await m.answer("⚠️ Текст напоминания слишком длинный. Максимум 700 символов.")
            cursor.execute(
                "SELECT COUNT(*) FROM chat_reminders WHERE chat_id = ? AND creator_id = ?",
                (cid, m.from_id)
            )
            own_reminders = int(cursor.fetchone()[0] or 0)
            if own_reminders >= 10:
                return await m.answer("⚠️ У вас уже 10 активных напоминаний в этой беседе. Сначала отмените одно из них.")
            remind_at = now + delay_seconds
            cursor.execute(
                "INSERT INTO chat_reminders (chat_id, creator_id, remind_at, reminder_text, created_at) VALUES (?, ?, ?, ?, ?)",
                (cid, m.from_id, remind_at, reminder_text, now)
            )
            reminder_id = int(cursor.lastrowid)
            conn.commit()
            record_admin_audit(cid, m.from_id, "Создано напоминание", reminder_id, reminder_text)
            return await m.answer(ui_box("⏰ НАПОМИНАНИЕ СОЗДАНО", [
                f"Номер: #{reminder_id}",
                f"Через: {delay_text}",
                f"Когда: {format_until_msk(remind_at)}",
                f"Текст: {reminder_text}",
                "Напоминание сохранено в базе и переживёт перезапуск бота."
            ]))

        if cmd == "+напоминания":
            if acc >= 1:
                cursor.execute(
                    "SELECT id, creator_id, remind_at, reminder_text FROM chat_reminders WHERE chat_id = ? ORDER BY remind_at ASC LIMIT 30",
                    (cid,)
                )
            else:
                cursor.execute(
                    "SELECT id, creator_id, remind_at, reminder_text FROM chat_reminders WHERE chat_id = ? AND creator_id = ? ORDER BY remind_at ASC LIMIT 30",
                    (cid, m.from_id)
                )
            reminder_rows = cursor.fetchall()
            if not reminder_rows:
                return await m.answer("📭 Активных напоминаний нет.")
            reminder_lines = [
                f"#{rid} · [id{creator}|автор] · через {format_left(remind_at, now)}\n{body}"
                for rid, creator, remind_at, body in reminder_rows
            ]
            return await m.answer(ui_box("🗓️ НАПОМИНАНИЯ БЕСЕДЫ", reminder_lines, "Отмена: -напоминание номер"))

        reminder_id_token = nth(args, 1)
        if not reminder_id_token.isdigit():
            return await m.answer("⚠️ Укажите номер напоминания. Пример: -напоминание 12")
        reminder_id = int(reminder_id_token)
        cursor.execute("SELECT creator_id FROM chat_reminders WHERE id = ? AND chat_id = ?", (reminder_id, cid))
        reminder_owner = cursor.fetchone()
        if not reminder_owner:
            return await m.answer("ℹ️ Напоминание не найдено в этой беседе.")
        if int(reminder_owner[0]) != m.from_id and acc < 1 and m.from_id != OWNER_ID:
            return await m.answer("❌ Отменить чужое напоминание может только модератор.")
        cursor.execute("DELETE FROM chat_reminders WHERE id = ? AND chat_id = ?", (reminder_id, cid))
        conn.commit()
        record_admin_audit(cid, m.from_id, "Отменено напоминание", reminder_id)
        return await m.answer(f"✅ Напоминание #{reminder_id} отменено.")

    elif cmd == "+аудит":
        if acc < 2:
            return await m.answer("❌ Просмотр журнала доступен с 2+ уровня.")
        if get_network_access(m.from_id) >= 4:
            cursor.execute(
                "SELECT actor_id, action, target_id, details, created_at FROM admin_audit_log "
                "WHERE chat_id = ? OR chat_id = 0 ORDER BY id DESC LIMIT 15", (cid,)
            )
        else:
            cursor.execute(
                "SELECT actor_id, action, target_id, details, created_at FROM admin_audit_log "
                "WHERE chat_id = ? ORDER BY id DESC LIMIT 15", (cid,)
            )
        audit_rows = cursor.fetchall()
        if not audit_rows:
            return await m.answer("📭 В журнале пока нет записей. Новые события будут сохраняться автоматически.")
        audit_lines = []
        for actor_id, action, target_id, details, created_at in audit_rows:
            stamp = datetime.fromtimestamp(int(created_at), MSK).strftime("%d.%m %H:%M:%S")
            actor = f"[id{actor_id}|администратор]" if actor_id else "Система"
            target = f" → [id{target_id}|игрок]" if target_id else ""
            audit_lines.append(f"{stamp} · {actor}: {action}{target}" + (f" — {details}" if details else ""))
        return await m.answer(ui_box("📚 ЖУРНАЛ ДЕЙСТВИЙ БЕСЕДЫ", audit_lines, "Последние 15 событий."))

    elif cmd in ["+срок", "-срок", "+сроки"]:
        if acc < 2:
            return await m.answer("❌ Нужен 2+ ур.")
        if cmd == "+сроки":
            cursor.execute("SELECT user_id, nickname, role_name, term_until FROM users WHERE chat_id = ? AND term_until > ? ORDER BY term_until ASC", (cid, now))
            rows = cursor.fetchall()
            if not rows:
                return await m.answer("📭 Активных сроков поста в этом чате нет.")
            lines = [f"[id{u}|{n if n != 'Не установлен' else 'Игрок'}] ({r}) — осталось {format_left(tu, now)}" for u, n, r, tu in rows]
            return await m.answer(ui_box("⏳ КОНТРОЛЬ СРОКОВ ПОСТА", lines))
        tid = get_target(m, args)
        if not tid:
            return await m.answer("⚠️ Укажите игрока.")
        if tid == OWNER_ID:
            return await m.answer("❌ Нельзя назначить срок владельцу бота.")
        get_user(cid, tid)
        if cmd == "-срок":
            cursor.execute("UPDATE users SET term_until = 0 WHERE chat_id = ? AND user_id = ?", (cid, tid))
            conn.commit()
            record_admin_audit(cid, m.from_id, "Снят локальный срок", tid, "Отсчёт снят вручную")
            return await m.answer(f"✅ Отсчёт срока поста снят с [id{tid}|игрока].")
        cursor.execute("SELECT nickname, role_name, access FROM users WHERE chat_id = ? AND user_id = ?", (cid, tid))
        local_staff_row = cursor.fetchone()
        if not local_staff_row or int(local_staff_row[2] or 0) <= 0:
            return await m.answer("⚠️ В этой беседе у игрока нет локальной должности. Для глобальной должности используйте +гсрок.")
        duration_index = 1 if getattr(m, "reply_message", None) else 2
        parsed_duration = parse_duration_from_args(args, duration_index, default_unit="д")
        if not parsed_duration:
            return await m.answer("⚠️ Укажите срок: 30д, 4ч, 25м или 45с. Пример: +срок @игрок 45с")
        duration_seconds, duration_text, reason_index = parsed_duration
        end_ts = now + duration_seconds
        cursor.execute("UPDATE users SET term_until = ? WHERE chat_id = ? AND user_id = ?", (end_ts, cid, tid))
        conn.commit()
        tn, tr, ta = local_staff_row
        reason = " ".join(args[reason_index:]).strip() or "Не указана"
        record_admin_audit(cid, m.from_id, "Назначен локальный срок", tid, f"{duration_text}; должность: {tr} ({ta} ур.); причина: {reason}")
        await m.answer(ui_box("⏳ НАЗНАЧЕН СРОК ПОСТА", [f"Игрок: [id{tid}|{tn}]", f"Должность в этой беседе: {tr} ({ta} ур.)", f"Длительность: {duration_text}", f"Окончание: {format_until_msk(end_ts)}", f"Причина: {reason}", "По окончании должность будет снята, игрок будет исключён из этой беседы."]))
        await send_log(f"[id{m.from_id}|Админ] установил срок {duration_text} для [id{tid}|игрока]. Причина: {reason}.")
    elif cmd in ["+гсрок", "-гсрок", "+гсроки"]:
        operator_access = get_network_access(m.from_id)
        if operator_access < 4 and m.from_id != OWNER_ID:
            return await m.answer("❌ Глобальные сроки доступны только руководству сети (4+ уровень).")
        if cmd == "+гсроки":
            cursor.execute("SELECT user_id, role_name, access, term_until, reason FROM global_terms WHERE term_until > ? ORDER BY term_until ASC", (now,))
            rows = cursor.fetchall()
            if not rows:
                return await m.answer("📭 Активных глобальных сроков нет.")
            lines = [f"[id{uid}|Игрок] · {role} ({level} ур.) — осталось {format_left(until, now)}" + (f" · {reason}" if reason else "") for uid, role, level, until, reason in rows]
            return await m.answer(global_ui_box("КОНТРОЛЬ ГЛОБАЛЬНЫХ СРОКОВ", lines))
        tid = get_target(m, args)
        if not tid or tid == OWNER_ID:
            return await m.answer("⚠️ Укажите корректного игрока.")
        if cmd == "-гсрок":
            cursor.execute("DELETE FROM global_terms WHERE user_id = ?", (tid,))
            conn.commit()
            if cursor.rowcount == 0:
                return await m.answer("ℹ️ У игрока не было активного глобального срока.")
            record_admin_audit(0, m.from_id, "Снят глобальный срок", tid, "Отсчёт снят вручную")
            return await m.answer(global_ui_box("ГЛОБАЛЬНЫЙ СРОК СНЯТ", [f"Игрок: [id{tid}|участник]", "Глобальная должность сохранена; отменён только таймер."]))

        role_name, global_access = get_global(tid)
        if global_access <= 0:
            return await m.answer("⚠️ Сначала выдайте игроку глобальную должность командой +гмодер / +гадмин / +гга / +гзга / +гспец.")
        if global_access >= operator_access and m.from_id != OWNER_ID:
            return await m.answer("❌ Нельзя назначать срок глобальному сотруднику равного или более высокого уровня.")
        duration_index = 1 if getattr(m, "reply_message", None) else 2
        parsed_duration = parse_duration_from_args(args, duration_index, default_unit="д")
        if not parsed_duration:
            return await m.answer("⚠️ Укажите срок: 30д, 4ч, 25м или 45с. Пример: +гсрок @игрок 2ч")
        duration_seconds, duration_text, reason_index = parsed_duration
        reason = " ".join(args[reason_index:]).strip() or "Не указана"
        global_until = now + duration_seconds
        cursor.execute(
            "INSERT OR REPLACE INTO global_terms (user_id, role_name, access, term_until, assigned_by, reason, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (tid, role_name, global_access, global_until, m.from_id, reason, now)
        )
        conn.commit()
        record_admin_audit(0, m.from_id, "Назначен глобальный срок", tid, f"{role_name} ({global_access} ур.), {duration_text}; {reason}")
        await m.answer(global_ui_box("НАЗНАЧЕН ГЛОБАЛЬНЫЙ СРОК", [
            f"Игрок: [id{tid}|участник]", f"Глобальная должность: {role_name} ({global_access} ур.)",
            f"Длительность: {duration_text}", f"Окончание: {format_until_msk(global_until)}", f"Причина: {reason}",
            "По окончании срока глобальная должность будет снята, игрок будет исключён из всех подключённых бесед."
        ]))
        await send_log(f"[id{m.from_id}|Руководитель] установил глобальный срок {duration_text} для [id{tid}|игрока]. Причина: {reason}.")

    elif cmd in ["+заметка", "+заметки"]:
        if acc < 1:
            return await m.answer("❌ Нужен 1+ ур.")
        tid = get_target(m, args)
        if not tid:
            return await m.answer("⚠️ Укажите игрока.")
        if cmd == "+заметка":
            note = get_tail(m, args, 2)
            if not note:
                return await m.answer("⚠️ Введите текст заметки.")
            cursor.execute("INSERT INTO user_notes VALUES (?, ?, ?, ?, ?)", (cid, tid, m.from_id, note, now))
            conn.commit()
            return await m.answer(f"🗂️ Заметка добавлена в досье [id{tid}|игрока].")
        cursor.execute("SELECT author_id, note_text FROM user_notes WHERE chat_id = ? AND user_id = ? ORDER BY created_at DESC LIMIT 10", (cid, tid))
        rows = cursor.fetchall()
        if not rows:
            return await m.answer("📭 Досье этого игрока пусто.")
        body = [f"{t} (от [id{a}|адм])" for a, t in rows]
        await m.answer(ui_box(f"🗂️ ДОСЬЕ [id{tid}|ИГРОКА]", body))

    elif cmd in ["+ники", "/nicks", "!ники", "+найтиник"]:
        if cmd == "+найтиник":
            if acc < 1:
                return await m.answer("❌ Нужен 1+ ур.")
            q = " ".join(args[1:]).strip()
            if not q:
                return await m.answer("⚠️ Укажите часть ника для поиска.")
            cursor.execute("SELECT user_id, nickname FROM users WHERE chat_id = ? AND user_id != ? AND nickname LIKE ?", (cid, OWNER_ID, f"%{q}%"))
            rows = cursor.fetchall()
            if not rows:
                return await m.answer("🔍 Совпадений не найдено.")
            body = [f"[id{u}|{n}]" for u, n in rows]
            return await m.answer(ui_box(f"🔍 ПОИСК НИКА: {q}", body))
        cursor.execute("SELECT user_id, nickname FROM users WHERE chat_id = ? AND user_id != ? AND nickname != 'Не установлен'", (cid, OWNER_ID))
        rows = cursor.fetchall()
        if not rows:
            return await m.answer("📭 В чате ещё не установлены ники.")
        body_list = []
        for i, (u, n) in enumerate(rows, 1):
            _, u_role, _, _, _, _, _, _, _ = get_user(cid, u)
            body_list.append(f"{i}. [id{u}|{n}] — {u_role}")
        await m.answer(ui_box("📝 СПИСОК НИКОВ ЧАТА", body_list))

    elif cmd in ["+состав", "+админы", "+модеры", "+гсостав"]:
        if cmd == "+гсостав":
            cursor.execute("SELECT user_id, role_name, access FROM global_staff WHERE access >= 1 AND user_id != ? ORDER BY access DESC", (OWNER_ID,))
            rows = cursor.fetchall()
            if not rows:
                return await m.answer("📭 Глобальный состав пуст.")
            res = [f"[{a} ур. | {r}] — [id{u}|Админ]" for u, r, a in rows]
            return await m.answer(global_ui_box("ГЛОБАЛЬНЫЙ СОСТАВ", res))
        cursor.execute("SELECT user_id, nickname FROM users WHERE chat_id = ? AND user_id != ?", (cid, OWNER_ID))
        st = []
        for u, n in cursor.fetchall():
            _, u_role, u_acc, _, _, _, _, _, _ = get_user(cid, u)
            if u_acc >= 1:
                st.append((u_acc, f"[{u_acc} ур. | {u_role}] — [id{u}|{n if n != 'Не установлен' else 'Без ника'}]"))
        if not st:
            return await m.answer("📭 Администрация чата не назначена.")
        st.sort(key=lambda x: first(x), reverse=True)
        await m.answer(ui_box("🛡️ СОСТАВ ЧАТА", [line for _, line in st]))
    elif cmd == "+сеть":
        if acc < 4:
            return await m.answer("❌ Нужен 4+ ур.")
        cursor.execute("SELECT COUNT(*) FROM known_chats")
        (net_chats,) = cursor.fetchone()
        cursor.execute("SELECT COUNT(DISTINCT user_id) FROM users")
        (net_users,) = cursor.fetchone()
        cursor.execute("SELECT COUNT(*) FROM global_bans")
        (net_gbans,) = cursor.fetchone()
        cursor.execute("SELECT COUNT(*) FROM global_staff WHERE access >= 1")
        (net_staff,) = cursor.fetchone()
        cursor.execute("SELECT COUNT(*) FROM chat_requests")
        (net_pending,) = cursor.fetchone()
        up_min = int(time.time() - START_TIME) // 60
        up_label = f"{up_min // 1440} дн. {(up_min % 1440) // 60} ч." if up_min >= 1440 else f"{up_min // 60} ч. {up_min % 60} мин."
        cursor.execute("SELECT value FROM bot_config WHERE key = 'forum_chat'")
        fc_row_net = cursor.fetchone()
        forum_state = "Выключен ❌"
        if fc_row_net:
            forum_state = "Доступен ✅" if forum_fail_count == 0 else f"Недоступен ❌ ({forum_fail_count} сбоев)"
        await m.answer(ui_box(
            "🌐 СОСТОЯНИЕ СЕТИ ПРОЕКТА",
            [
                f"Бесед подключено: {net_chats} | Заявок в ожидании: {net_pending}",
                f"Игроков в базе: {net_users} | Глобал-банов: {net_gbans}",
                f"Глобальный состав: {net_staff} чел.",
                f"Мониторинг форума: {forum_state}",
                f"Аптайм бота: {up_label}"
            ],
            "+форумстатус — подробности по форуму | +гсостав — список состава"
        ))
    elif cmd in ["+чекбан", "+банчек", "/checkban"]:
        if acc < 1:
            return await m.answer("❌ Нужен 1+ ур.")
        tid = get_target(m, args)
        if not tid:
            return await m.answer("⚠️ Укажите игрока.")
        now_ts = int(time.time())
        status_lines = [f"Игрок: [id{tid}|участник]"]
        cursor.execute("SELECT reason, ban_until FROM global_bans WHERE user_id = ?", (tid,))
        gb = cursor.fetchone()
        if gb:
            gb_reason, gb_until = gb
            if gb_until > 0 and gb_until <= now_ts:
                cursor.execute("DELETE FROM global_bans WHERE user_id = ?", (tid,))
                conn.commit()
            else:
                status_lines.append(f"🔥 Глобал бан: {format_left(gb_until, now_ts)} ({gb_reason})")
        cursor.execute("SELECT reason, ban_until FROM local_bans WHERE chat_id = ? AND user_id = ?", (cid, tid))
        lb = cursor.fetchone()
        if lb:
            lb_reason, lb_until = lb
            if lb_until > 0 and lb_until <= now_ts:
                cursor.execute("DELETE FROM local_bans WHERE chat_id = ? AND user_id = ?", (cid, tid))
                conn.commit()
            else:
                status_lines.append(f"⛔ Бан чата: {format_left(lb_until, now_ts)} ({lb_reason})")
        cursor.execute("SELECT 1 FROM bot_blacklist WHERE user_id = ?", (tid,))
        if cursor.fetchone():
            status_lines.append("🚫 ЧС бота: Активен")
        _, _, _, _, _, t_mute, _, _, _ = get_user(cid, tid)
        if t_mute > now_ts:
            status_lines.append(f"🔇 Мут чата: {format_left(t_mute, now_ts)}")
        if len(status_lines) == 1:
            status_lines.append("✅ Активных банов и мутов нет")
        return await m.answer(ui_box("⚖️ ПРОВЕРКА ИГРОКА", status_lines))

    elif cmd in ["+чаты", "+списокчатов", "-чат", "+заявки"]:
        if get_network_access(m.from_id) < 4:
            return await m.answer("❌ Управление объединением доступно с сетевого ранга 4+.")
        if cmd in ["+чаты", "+списокчатов"]:
            await discover_pending_chats_from_vk()
            cursor.execute("SELECT chat_id, title FROM known_chats ORDER BY ROWID ASC")
            rows = cursor.fetchall()
            cursor.execute("SELECT chat_id, title FROM pending_chats ORDER BY added_at ASC, chat_id ASC")
            pending_rows_preview = cursor.fetchall()
            if not rows and not pending_rows_preview:
                return await m.answer("📭 Подключённых и ожидающих бесед пока нет.")
            lines = ["✅ АКТИВНЫЕ БЕСЕДЫ (номера для +чранг, +чрассылка и других команд):"] if rows else ["✅ Активных бесед пока нет."]
            for idx_c, (c_id, saved_title) in enumerate(rows, 1):
                connected, live_title, can_moderate, check_error = await inspect_vk_chat_access(c_id)
                shown_title = live_title if connected is True and live_title else saved_title
                current_mark = " (текущая)" if c_id == cid else ""
                if connected is True:
                    connection_status = "бот подключён ✅"
                    moderation_status = (
                        "модерация выдана ✅" if can_moderate is True else
                        "модерация НЕ выдана ❌" if can_moderate is False else
                        "модерация: не удалось проверить ⚠️"
                    )
                elif connected is False:
                    connection_status = "бот не найден в беседе ❌"
                    moderation_status = "проверьте, добавлено ли сообщество"
                else:
                    connection_status = "подключение не удалось проверить ⚠️"
                    moderation_status = "статус модерации неизвестен"
                lines.append(
                    f"{idx_c}. {shown_title}{current_mark}\n"
                    f"   ID: {c_id}\n"
                    f"   {connection_status}\n"
                    f"   {moderation_status}"
                )
            pending_rows = pending_rows_preview
            if pending_rows:
                lines.append("\n🕓 ОЖИДАЮТ АКТИВАЦИИ (новые беседы):")
                for pending_index, (pending_id, pending_title) in enumerate(pending_rows, 1):
                    connected, live_title, can_moderate, check_error = await inspect_vk_chat_access(pending_id)
                    shown_title = live_title if connected is True and live_title else pending_title
                    if connected is True:
                        mod_status = "модерация выдана ✅" if can_moderate is True else "модерация НЕ выдана ❌" if can_moderate is False else "модерация не проверена ⚠️"
                        conn_status = "бот подключён ✅"
                    elif connected is False:
                        conn_status = "бот не найден ❌"
                        mod_status = "проверьте приглашение сообщества"
                    else:
                        conn_status = "не удалось проверить подключение ⚠️"
                        mod_status = "права неизвестны"
                    lines.append(f"P{pending_index}. {shown_title}\n   ID: {pending_id}\n   {conn_status}\n   {mod_status}")
            else:
                lines.append(
                    "\n🕓 Новых бесед, ожидающих активации, нет.\n"
                    "Если сообщество уже добавлено в новую беседу, попросите любого участника "
                    "отправить там одно сообщение и снова выполните +чаты здесь."
                )
            return await m.answer(ui_box(
                "🌐 БЕСЕДЫ СЕТИ И ПРАВА БОТА", lines,
                "Активную беседу: -чат [номер]\nНовую беседу: +чстарт P1 (ответ появится только здесь)."
            ))
        if cmd == "-чат":
            num_str = nth(args, 1).strip()
            pending_match = re.fullmatch(r"[pP](\d+)", num_str)
            if pending_match:
                pending_number = int(pending_match.group(1))
                cursor.execute("SELECT chat_id, title FROM pending_chats ORDER BY added_at ASC, chat_id ASC")
                pending_rows = cursor.fetchall()
                if pending_number < 1 or pending_number > len(pending_rows):
                    return await m.answer(f"⚠️ Неверный номер ожидающей активации. Сейчас записей: {len(pending_rows)}.")
                pending_id, pending_title = pending_rows[pending_number - 1]
                cursor.execute("DELETE FROM pending_chats WHERE chat_id = ?", (pending_id,))
                conn.commit()
                return await m.answer(ui_box("🗑️ ОЖИДАЮЩАЯ БЕСЕДА УДАЛЕНА", [f"Беседа: {pending_title}", f"ID: {pending_id}"]))
            if not num_str.isdigit():
                return await m.answer("⚠️ Для активной беседы укажите номер, для ожидающей активации — P-номер. Примеры: -чат 2 или -чат P1.")
            num = int(num_str)
            cursor.execute("SELECT chat_id, title FROM known_chats ORDER BY ROWID ASC")
            rows = cursor.fetchall()
            if num < 1 or num > len(rows):
                return await m.answer(f"⚠️ Неверный номер. В списке сейчас бесед: {len(rows)}.")
            target_cid, target_title = nth(rows, num - 1)
            cursor.execute("DELETE FROM known_chats WHERE chat_id = ?", (target_cid,))
            conn.commit()
            ACTIVE_CHAT_IDS.discard(target_cid)
            await send_log(f"[id{m.from_id}|Админ] открепил беседу «{target_title}» (ID: {target_cid}).")
            return await m.answer(ui_box("🔌 БЕСЕДА ОТКРЕПЛЕНА", [f"Название: {target_title}", f"Номер: {num}"]))
        if cmd == "+заявки":
            cursor.execute("SELECT chat_id, requester_id, title FROM chat_requests")
            reqs = cursor.fetchall()
            if not reqs:
                return await m.answer("📭 Ожидающих заявок нет.")
            lines = [f"{r_title} (от [id{r_uid}|игрока])" for r_cid, r_uid, r_title in reqs]
            return await m.answer(ui_box("📩 ОЖИДАЮЩИЕ ЗАЯВКИ", lines, "Зайдите в нужный чат и напишите: +одобрить"))
    elif cmd in ["+мутлист", "+преды", "+выги", "+баны", "+гбаны"]:
        if cmd == "+мутлист":
            if acc < 1:
                return await m.answer("❌ Нужен 1+ ур.")
            cursor.execute("SELECT user_id, nickname, mute_until, mute_reason FROM users WHERE chat_id = ? AND mute_until > ? ORDER BY mute_until ASC", (cid, now))
            rows = cursor.fetchall()
            if not rows:
                return await m.answer("📭 Активных мутов нет.")
            body = [f"[id{u}|{n}]\nОсталось: {format_left(mu, now)}\nПричина: {reason or 'Не указана'}" for u, n, mu, reason in rows]
            return await m.answer(ui_box("🔇 АКТИВНЫЕ МУТЫ", body))
        if cmd in ["+преды", "+выги"]:
            if acc < 1:
                return await m.answer("❌ Нужен 1+ ур.")
            cursor.execute("SELECT user_id, nickname, warns, preds FROM users WHERE chat_id = ? AND (warns > 0 OR preds > 0)", (cid,))
            rows = cursor.fetchall()
            if not rows:
                return await m.answer("📭 Нарушителей нет.")
            body = [f"[id{u}|{n}] — Выги: {w}/3 | Преды: {p}/2" for u, n, w, p in rows]
            return await m.answer(ui_box("⚠️ НАРУШИТЕЛИ ЧАТА", body))
        if cmd == "+баны":
            if acc < 2:
                return await m.answer("❌ Нужен 2+ ур.")
            cursor.execute("DELETE FROM local_bans WHERE chat_id = ? AND ban_until > 0 AND ban_until <= ?", (cid, now))
            conn.commit()
            cursor.execute("SELECT user_id, reason, ban_until FROM local_bans WHERE chat_id = ?", (cid,))
            rows = cursor.fetchall()
            if not rows:
                return await m.answer("📭 Локальный бан-лист пуст.")
            body = [f"[id{u}|Игрок] [{format_left(bu, now)}] — {r}" for u, r, bu in rows]
            return await m.answer(ui_box("⛔ БАНЫ ЧАТА", body))
        if acc < 3:
            return await m.answer("❌ Нужен 3+ ур.")
        cursor.execute("DELETE FROM global_bans WHERE ban_until > 0 AND ban_until <= ?", (now,))
        conn.commit()
        cursor.execute("SELECT user_id, reason, ban_until FROM global_bans")
        rows = cursor.fetchall()
        if not rows:
            return await m.answer("📭 Глобальный бан-лист пуст.")
        body = [f"[id{u}|Игрок] [{format_left(bu, now)}] — {r}" for u, r, bu in rows]
        return await m.answer(global_ui_box("ГЛОБАЛЬНЫЕ БАНЫ", body))

    elif cmd in ["+чмодер", "+чадмин", "+чга", "+чзга", "+чспец", "+чснять"]:
        if acc < 4:
            return await m.answer("❌ Назначение должностей по номерам бесед доступно с 4+ ур.")
        tid = get_target(m, args)
        if not tid or tid == OWNER_ID or tid == m.from_id:
            return await m.answer("⚠️ Укажите корректного игрока.")
        raw_nums = " ".join(args[1:]) if m.reply_message else " ".join(args[2:])
        nums = [int(x) for x in re.findall(r"\d+", raw_nums)]
        if not nums:
            return await m.answer("⚠️ Укажите номера бесед из списка «+чаты». Пример: +чмодер @игрок 1 3")
        rmap = {"модер": (1, "Модератор"), "админ": (2, "Администратор"), "га": (3, "ГА/ЗГА"), "зга": (3, "ГА/ЗГА"), "спец": (4, "Спец. адм"), "снять": (0, "Участник")}
        lvl, title = rmap[cmd[2:]]
        if lvl >= acc and m.from_id != OWNER_ID:
            return await m.answer("❌ Можно выдавать ранг только ниже своего.")
        cursor.execute("SELECT chat_id, title FROM known_chats ORDER BY ROWID ASC")
        all_chats = cursor.fetchall()
        applied = []
        skipped = []
        for n in dict.fromkeys(nums):
            if n < 1 or n > len(all_chats):
                skipped.append(f"№{n} (не найден)")
                continue
            t_cid, t_title = nth(all_chats, n - 1)
            _, _, cur_l_acc, _, _, _, _, _, _ = get_user(t_cid, tid)
            if cur_l_acc >= acc and m.from_id != OWNER_ID:
                skipped.append(f"№{n} (ранг выше)")
                continue
            cursor.execute("UPDATE users SET access = ?, role_name = ? WHERE chat_id = ? AND user_id = ?", (lvl, title, t_cid, tid))
            applied.append(f"№{n} «{t_title}»")
        conn.commit()
        if not applied:
            return await m.answer("⚠️ Не удалось обновить должность ни в одной из указанных бесед.")
        res_lines = [f"Игрок: [id{tid}|участник]", f"Роль: {title} ({lvl} ур.)", f"Применено: {', '.join(applied)}"]
        if skipped:
            res_lines.append(f"Пропущено: {', '.join(skipped)}")
        await m.answer(ui_box("🎯 ДОЛЖНОСТЬ ПО ЧАТАМ", res_lines))
        await send_log(f"[id{m.from_id}|Админ] назначил {title} ({lvl} ур.) [id{tid}|игроку] в чатах: {', '.join(applied)}.")
    elif cmd in ["+модер", "+админ", "+га", "+зга", "+спец", "+снять", "+гмодер", "+гадмин", "+гга", "+гзга", "+гспец", "+гснять"]:
        if acc < 2:
            return await m.answer("❌ Нужен 2+ ур.")
        tid = get_target(m, args)
        if not tid or tid == OWNER_ID or tid == m.from_id:
            return await m.answer("⚠️ Укажите корректного игрока.")
        is_glob = cmd.startswith("+г") and cmd != "+га"
        _, g_acc = get_global(tid)
        _, _, l_acc, _, _, _, _, _, _ = get_user(cid, tid)
        t_acc = get_network_access(tid) if is_glob else max(g_acc, l_acc)
        if t_acc >= acc and m.from_id != OWNER_ID:
            return await m.answer("❌ Нельзя изменить ранг равного или старшего.")
        rmap = {"модер": (1, "Модератор"), "админ": (2, "Администратор"), "га": (3, "ГА/ЗГА"), "зга": (3, "ГА/ЗГА"), "спец": (4, "Спец. адм"), "снять": (0, "Участник")}
        key = cmd[2:] if is_glob else cmd[1:]
        lvl, title = rmap[key]
        if lvl >= acc and m.from_id != OWNER_ID:
            return await m.answer("❌ Можно выдавать ранг только ниже своего.")
        if is_glob:
            # Ручная смена глобального ранга отменяет старый таймер, чтобы
            # прежний срок не снял новую должность неожиданно.
            cursor.execute("DELETE FROM global_terms WHERE user_id = ?", (tid,))
            if lvl == 0:
                cursor.execute("DELETE FROM global_staff WHERE user_id = ?", (tid,))
            else:
                cursor.execute("INSERT OR REPLACE INTO global_staff (user_id, role_name, access) VALUES (?, ?, ?)", (tid, title, lvl))
        else:
            cursor.execute("UPDATE users SET access = ?, role_name = ? WHERE chat_id = ? AND user_id = ?", (lvl, title, cid, tid))
        conn.commit()
        record_admin_audit(0 if is_glob else cid, m.from_id, "Изменён глобальный ранг" if is_glob else "Изменён локальный ранг", tid, f"{title} ({lvl} ур.)")
        if is_glob:
            lines = [f"Игрок: [id{tid}|участник]", f"Глобальная роль: {title} ({lvl} ур.)"]
            if lvl == 0:
                lines.append("Локальные должности в отдельных беседах сохранены.")
            response = global_ui_box("НАЗНАЧЕНИЕ ГЛОБАЛЬНОГО РАНГА", lines)
            log_scope = "глобальный"
        else:
            response = ui_box("🎖️ НАЗНАЧЕНИЕ РАНГА В БЕСЕДЕ", [f"Игрок: [id{tid}|участник]", f"Роль: {title} ({lvl} ур.)"])
            log_scope = "локальный"
        await m.answer(response)
        await send_log(f"[id{m.from_id}|Админ] выдал {log_scope} ранг {title} ({lvl} ур.) игроку [id{tid}|участнику].")

    elif cmd in ["+бан", "-бан", "+гбан", "-гбан", "+гкик"]:
        is_global_action = cmd in ["+гбан", "-гбан", "+гкик"]
        req = 3 if is_global_action else 2
        if acc < req:
            return await m.answer(f"❌ Нужен {req}+ ур.")
        tid = get_target(m, args)
        if not tid:
            return await m.answer("⚠️ Укажите игрока: упоминанием, ID или ответом на его сообщение.")
        if tid == OWNER_ID:
            return await m.answer("❌ Нельзя применить меру к владельцу бота.")

        if cmd in ["-бан", "-гбан"]:
            unban_access = get_network_access(tid) if cmd == "-гбан" else get_target_access(cid, tid)
            if unban_access >= acc and m.from_id != OWNER_ID:
                return await m.answer("❌ Нельзя снимать наказание с администратора равного или более высокого ранга.")
            if cmd == "-бан":
                cursor.execute("DELETE FROM local_bans WHERE chat_id = ? AND user_id = ?", (cid, tid))
                conn.commit()
                if cursor.rowcount:
                    return await m.answer(f"✅ Локальный бан снят с [id{tid}|участника].")
                return await m.answer("ℹ️ У игрока не было локального бана в этой беседе.")
            cursor.execute("DELETE FROM global_bans WHERE user_id = ?", (tid,))
            conn.commit()
            if cursor.rowcount:
                await send_log(f"[id{m.from_id}|Админ] снял глобальный бан с [id{tid}|игрока].")
                return await m.answer(global_ui_box("ГЛОБАЛЬНЫЙ БАН СНЯТ", [f"Игрок: [id{tid}|участник]", "Глобальный запрет удалён из базы."]))
            return await m.answer(global_ui_box("ГЛОБАЛЬНЫЙ БАН", ["У игрока не было активной глобальной записи о бане."]))

        target_access = get_network_access(tid) if is_global_action else get_target_access(cid, tid)
        if target_access >= acc and m.from_id != OWNER_ID:
            return await m.answer("❌ Нельзя применить меру к администратору равного или более высокого ранга.")
        if await check_anti_sliv(cid, m.chat_id, m.from_id):
            return

        idx_start = 1 if getattr(m, "reply_message", None) else 2
        ban_until = 0
        dur_label = "Навсегда"
        dur_token = nth(args, idx_start)
        if cmd in ["+бан", "+гбан"] and dur_token:
            parsed = parse_duration(dur_token)
            if parsed:
                b_sec, b_txt = parsed
                ban_until = now + b_sec
                dur_label = b_txt
                idx_start += 1
        reason = " ".join(args[idx_start:]).strip() or "Не указана"

        if cmd == "+бан":
            cursor.execute("INSERT OR REPLACE INTO local_bans (chat_id, user_id, reason, ban_until) VALUES (?, ?, ?, ?)", (cid, tid, reason, ban_until))
            cursor.execute("UPDATE users SET access = 0, role_name = 'Участник', nickname = 'Не установлен' WHERE chat_id = ? AND user_id = ?", (cid, tid))
            conn.commit()
            removed = False
            remove_error = ""
            try:
                await bot.api.messages.remove_chat_user(chat_id=m.chat_id, member_id=tid)
                removed = True
            except Exception as exc:
                remove_error = str(exc)
            lines = [f"Игрок: [id{tid}|участник]", f"Срок: {dur_label}", f"Причина: {reason}", "Бан записан в базе беседы."]
            lines.append("Игрок исключён из беседы ✅" if removed else "Не удалось исключить игрока автоматически. Проверьте права бота.")
            if remove_error:
                logging.error("Local ban remove_chat_user failed: %s", remove_error)
            await m.answer(ui_box("⛔ БАН В БЕСЕДЕ", lines))
        else:
            if cmd == "+гбан":
                cursor.execute("INSERT OR REPLACE INTO global_bans (user_id, reason, ban_until) VALUES (?, ?, ?)", (tid, reason, ban_until))
            cursor.execute("DELETE FROM global_staff WHERE user_id = ?", (tid,))
            cursor.execute("UPDATE users SET access = 0, role_name = 'Участник', nickname = 'Не установлен' WHERE user_id = ?", (tid,))
            conn.commit()
            cursor.execute("SELECT chat_id FROM known_chats")
            chats = cursor.fetchall()
            removed = 0
            failed = 0
            for (peer_id,) in chats:
                chat_id = peer_id - 2000000000 if peer_id >= 2000000000 else peer_id
                try:
                    await bot.api.messages.remove_chat_user(chat_id=chat_id, member_id=tid)
                    removed += 1
                except Exception:
                    failed += 1
            action_title = "ГЛОБАЛЬНЫЙ БАН" if cmd == "+гбан" else "ГЛОБАЛЬНОЕ ИСКЛЮЧЕНИЕ"
            lines = [f"Игрок: [id{tid}|участник]", f"Успешно исключён: {removed} из {len(chats)} бесед", f"Не удалось: {failed}", f"Причина: {reason}"]
            if cmd == "+гбан":
                lines.insert(1, f"Срок: {dur_label}")
                lines.append("Глобальный запрет действует и при последующих попытках входа в подключённые беседы.")
            await m.answer(global_ui_box(action_title, lines))
        await send_log(f"[id{m.from_id}|Админ] применил ГЛОБАЛЬНУЮ меру {cmd} ({dur_label}) к [id{tid}|игроку]. Причина: {reason}")
    elif cmd in ["+ник", "/snick", "+снятьник", "+гник", "-гник", "+гснятьник", "+мут", "-мут"]:
        is_glob_nick = cmd in ["+гник", "-гник", "+гснятьник"]
        req = 3 if is_glob_nick else 1
        if acc < req:
            return await m.answer(f"❌ Нужен {req}+ ур.")
        tid = get_target(m, args)
        if not tid:
            return await m.answer("⚠️ Укажите игрока.")
        get_user(cid, tid)
        if cmd in ["-гник", "+гснятьник"]:
            cursor.execute("UPDATE users SET nickname = 'Не установлен' WHERE user_id = ?", (tid,))
            conn.commit()
            await send_log(f"[id{m.from_id}|Админ] сбросил глобальный ник [id{tid}|игроку] во всей сети.")
            return await m.answer(global_ui_box("ГЛОБАЛЬНЫЙ НИК СБРОШЕН", [f"Игрок: [id{tid}|участник]", "Ник очищен во всех подключённых беседах."]))
        if cmd == "+гник":
            nn = get_tail(m, args, 2)
            if not nn:
                return await m.answer("⚠️ Укажите ник. Пример: +гник @игрок Ivan_Petrov")
            cursor.execute("SELECT chat_id FROM known_chats")
            all_chats = cursor.fetchall()
            for (chat_item,) in all_chats:
                cursor.execute("INSERT INTO users (chat_id, user_id, nickname) VALUES (?, ?, ?) ON CONFLICT(chat_id, user_id) DO UPDATE SET nickname = ?", (chat_item, tid, nn, nn))
            conn.commit()
            await send_log(f"[id{m.from_id}|Админ] установил глобальный ник «{nn}» [id{tid}|игроку].")
            return await m.answer(global_ui_box("ГЛОБАЛЬНЫЙ НИК УСТАНОВЛЕН", [f"Игрок: [id{tid}|участник]", f"Новый ник: {nn}", f"Обновлено бесед: {len(all_chats)}"]))
        if cmd == "+снятьник":
            cursor.execute("UPDATE users SET nickname = 'Не установлен' WHERE chat_id = ? AND user_id = ?", (cid, tid))
            conn.commit()
            return await m.answer(f"✅ Ник сброшен для [id{tid}|игрока].")
        if cmd in ["+ник", "/snick"]:
            nn = get_tail(m, args, 2)
            if not nn:
                return await m.answer("⚠️ Укажите ник. Пример: +ник @игрок Ivan_Petrov")
            cursor.execute("UPDATE users SET nickname = ? WHERE chat_id = ? AND user_id = ?", (nn, cid, tid))
            conn.commit()
            return await m.answer(f"✅ Ник установлен: {nn}")
        if get_target_access(cid, tid) >= acc and m.from_id != OWNER_ID:
            return await m.answer("❌ Нельзя менять наказания администратора равного или более высокого ранга.")
        if cmd == "-мут":
            cursor.execute("SELECT mute_until FROM users WHERE chat_id = ? AND user_id = ?", (cid, tid))
            current_mute = cursor.fetchone()
            if not current_mute or current_mute[0] <= int(time.time()):
                return await m.answer("ℹ️ У игрока нет активного мута в этой беседе.")
            cursor.execute(
                "UPDATE users SET mute_until = 0, mute_by = 0, mute_reason = '' WHERE chat_id = ? AND user_id = ?",
                (cid, tid)
            )
            conn.commit()
            await send_log(f"[id{m.from_id}|Админ] снял мут с [id{tid}|игрока] в беседе {cid}.")
            return await m.answer(ui_box("🔊 МУТ СНЯТ", [f"Игрок: [id{tid}|участник]", "Ограничение на отправку сообщений снято."]))

        idx = 1 if getattr(m, "reply_message", None) else 2
        dur_token = nth(args, idx)
        if not dur_token:
            return await m.answer("⚠️ Пример: +мут @игрок 30м Флуд. Число без суффикса означает минуты.")
        # Поддержка формы «30 минут», «2 часа», «1 день» отдельными словами.
        unit_word = nth(args, idx + 1).lower()
        if re.fullmatch(r"\d+", dur_token) and unit_word in {
            "с", "сек", "секунда", "секунды", "секунд", "секунду",
            "м", "мин", "минута", "минуты", "минут",
            "ч", "час", "часа", "часов", "д", "дн", "день", "дня", "дней",
            "н", "нед", "неделя", "недели", "недель"
        }:
            dur_token = dur_token + unit_word
            idx += 1
        parsed = parse_duration(dur_token)
        if not parsed:
            return await m.answer("⚠️ Неверный срок. Примеры: 30, 30м, 30 минут, 45с, 2ч, 1д, 1нед.")
        reason = " ".join(args[idx + 1:]).strip() or "Не указана"
        dur_sec, dur_txt = parsed
        moderation_permission = await get_chat_moderation_permission(cid)
        mute_start = int(time.time())
        mute_until = mute_start + dur_sec
        cursor.execute(
            "UPDATE users SET mute_until = ?, mute_by = ?, mute_reason = ? WHERE chat_id = ? AND user_id = ?",
            (mute_until, m.from_id, reason, cid, tid)
        )
        conn.commit()
        await m.answer(ui_box(
            "🔇 МУТ ВЫДАН",
            [
                f"Игрок: [id{tid}|участник]",
                f"Срок: {dur_txt}",
                f"Действует до: {format_until_msk(mute_until)}",
                f"Причина: {reason}",
                ("Право модерации сообщений: подтверждено ✅" if moderation_permission is True else
                 "Право модерации сообщений: НЕ выдано ❌" if moderation_permission is False else
                 "Право модерации сообщений: не удалось проверить"),
                ("Статус: сообщения будут удаляться до окончания срока." if moderation_permission is True else
                 "Статус: мут записан, но VK пока не разрешает боту удалять сообщения." if moderation_permission is False else
                 "Статус: мут записан; если VK запретит удаление, бот предупредит выдавшего мут.")
            ],
            "В настройках беседы выдайте сообществу право удалять сообщения других участников."
        ))
        await send_log(f"[id{m.from_id}|Админ] выдал мут ({dur_txt}, до {format_until_msk(mute_until)}) [id{tid}|игроку] в чате {cid}. Причина: {reason}.")
    elif cmd in ["+пред", "-пред", "+выг", "-выг", "/warn", "/unwarn", "+снятьвсе"]:
        req = 1 if cmd in ["+пред", "-пред"] else (3 if cmd == "+снятьвсе" else 2)
        if acc < req:
            return await m.answer(f"❌ Нужен {req}+ ур.")
        tid = get_target(m, args)
        if not tid:
            return await m.answer("⚠️ Укажите игрока.")
        tn, _, _, tw, tp, _, _, _, _ = get_user(cid, tid)
        if get_target_access(cid, tid) >= acc and m.from_id != OWNER_ID:
            return await m.answer("❌ Нельзя менять наказания администратора равного или более высокого ранга.")
        if cmd == "+снятьвсе":
            cursor.execute("UPDATE users SET warns = 0, preds = 0, mute_until = 0, mute_by = 0, mute_reason = '' WHERE chat_id = ? AND user_id = ?", (cid, tid))
            cursor.execute("DELETE FROM local_bans WHERE chat_id = ? AND user_id = ?", (cid, tid))
            conn.commit()
            return await m.answer(ui_box("✨ НАКАЗАНИЯ СНЯТЫ", [f"Игрок: [id{tid}|участник]", "Сняты преды, выговоры, мут и локальный бан этой беседы.", "Глобальные наказания не затрагивались."]))
        if cmd in ["-пред", "-выг", "/unwarn"]:
            if cmd == "-пред":
                cursor.execute("UPDATE users SET preds = ? WHERE chat_id = ? AND user_id = ?", (max(0, tp - 1), cid, tid))
                conn.commit()
                return await m.answer(f"✅ Пред снят ({max(0, tp - 1)}/2).")
            cursor.execute("UPDATE users SET warns = ? WHERE chat_id = ? AND user_id = ?", (max(0, tw - 1), cid, tid))
            conn.commit()
            return await m.answer(f"✅ Выговор снят ({max(0, tw - 1)}/3).")
        reason = get_tail(m, args, 2) or "Не указана"
        if cmd == "+пред":
            tp += 1
            if tp >= 2:
                tp, tw = 0, tw + 1
        else:
            tw += 1
        if tw >= 3:
            cursor.execute("UPDATE users SET warns = 0, preds = 0, access = 0, role_name = 'Участник', nickname = 'Не установлен' WHERE chat_id = ? AND user_id = ?", (cid, tid))
            conn.commit()
            removed = False
            try:
                await bot.api.messages.remove_chat_user(chat_id=m.chat_id, member_id=tid)
                removed = True
            except Exception as exc:
                logging.error("Auto-kick after 3 warns failed: %s", exc)
            status = "Исключён из беседы ✅" if removed else "Роль и ник сброшены, но исключить из беседы не удалось — проверьте права бота."
            await send_temporary_message(
                cid,
                ui_box("🚫 АВТОКИК · 3/3 ВЫГОВОРОВ", [f"Игрок: [id{tid}|{tn}]", f"Причина: {reason}", status]),
                ttl=4,
            )
        else:
            cursor.execute("UPDATE users SET warns = ?, preds = ? WHERE chat_id = ? AND user_id = ?", (tw, tp, cid, tid))
            conn.commit()
            await m.answer(ui_box("⚠️ ВЫДАНО НАКАЗАНИЕ", [f"Игрок: [id{tid}|{tn}]", f"Статус: Выги {tw}/3 | Преды {tp}/2", f"Причина: {reason}"]))
        await send_log(f"[id{m.from_id}|Админ] выдал {cmd} [id{tid}|игроку] ({tw}/3, {tp}/2).")

    elif cmd in ["+кик", "/kick", "+кикмолчунов", "+закреп", "-закреп", "+тишина", "+антикапс", "+антифлуд", "+антиссылка", "+автоочистка", "+созыв", "+очистить", "+инфочат"]:
        req = 3 if cmd == "+кикмолчунов" else 2
        if acc < req:
            return await m.answer(f"❌ Нужен {req}+ ур.")
        if cmd == "+закреп":
            if not m.reply_message:
                return await m.answer("⚠️ Ответьте на сообщение, которое нужно закрепить.")
            try:
                await bot.api.messages.pin(peer_id=cid, conversation_message_id=m.reply_message.conversation_message_id)
                return await m.answer("📌 Сообщение закреплено.")
            except Exception:
                return await m.answer("⚠️ Не удалось закрепить сообщение (проверьте права администратора у бота).")
        elif cmd == "-закреп":
            try:
                await bot.api.messages.unpin(peer_id=cid)
                return await m.answer("📍 Сообщение откреплено.")
            except Exception:
                return await m.answer("⚠️ Не удалось открепить сообщение.")
        elif cmd in ["+кик", "/kick"]:
            tid = get_target(m, args)
            if not tid or tid == OWNER_ID:
                return await m.answer("⚠️ Укажите корректного игрока.")
            _, g_acc = get_global(tid)
            _, _, l_acc, _, _, _, _, _, _ = get_user(cid, tid)
            if max(g_acc, l_acc) >= acc and m.from_id != OWNER_ID:
                return await m.answer("❌ Нельзя исключить администратора равного или выше вашего ранга.")
            if await check_anti_sliv(cid, m.chat_id, m.from_id):
                return
            reason = get_tail(m, args, 2) or "Не указана"
            cursor.execute("UPDATE users SET access = 0, role_name = 'Участник', nickname = 'Не установлен', warns = 0, preds = 0 WHERE chat_id = ? AND user_id = ?", (cid, tid))
            conn.commit()
            removed = False
            remove_error = ""
            try:
                await bot.api.messages.remove_chat_user(chat_id=m.chat_id, member_id=tid)
                removed = True
            except Exception as exc:
                remove_error = str(exc)
                logging.error("Kick failed: %s", exc)
            status = "Игрок исключён ✅" if removed else "Роль и ник сброшены, но исключить игрока не удалось. Проверьте права бота."
            await m.answer(ui_box("👢 ИСКЛЮЧЕНИЕ ИЗ БЕСЕДЫ", [f"Игрок: [id{tid}|участник]", f"Причина: {reason}", status]))
            await send_log(f"[id{m.from_id}|Админ] выполнил кик [id{tid}|игрока]. Успех исключения: {removed}. Причина: {reason}. {remove_error}")
        elif cmd == "+кикмолчунов":
            mem = await bot.api.messages.get_conversation_members(peer_id=cid)
            k = 0
            for i in mem.items:
                if i.member_id > 0 and i.member_id != OWNER_ID:
                    _, _, u_acc, _, _, _, u_msgs, _, _ = get_user(cid, i.member_id)
                    if u_acc == 0 and u_msgs == 0:
                        try:
                            await bot.api.messages.remove_chat_user(chat_id=m.chat_id, member_id=i.member_id)
                            cursor.execute("UPDATE users SET nickname = 'Не установлен' WHERE chat_id = ? AND user_id = ?", (cid, i.member_id))
                            k += 1
                        except Exception:
                            pass
            conn.commit()
            await m.answer(f"🧹 Исключено молчунов: {k}.")
        elif cmd in ["+тишина", "+антикапс", "+антифлуд", "+антиссылка", "+автоочистка"]:
            col_map = {
                "+тишина": ("silence", sil),
                "+антикапс": ("anticaps", acaps),
                "+антифлуд": ("antiflood", aflood),
                "+антиссылка": ("antilink", alink),
                "+автоочистка": ("autoclean_sys", aclean_sys)
            }
            col, cur_val = col_map[cmd]
            nv = 0 if cur_val == 1 else 1
            cursor.execute(f"UPDATE chat_settings SET {col} = ? WHERE chat_id = ?", (nv, cid))
            conn.commit()
            await m.answer(f"⚙️ Режим «{cmd[1:]}»: {'Включён ✅' if nv == 1 else 'Выключен ❌'}")
        elif cmd == "+созыв":
            mem = await bot.api.messages.get_conversation_members(peer_id=cid)
            tags = [f"[id{i.member_id}|•]" for i in mem.items if i.member_id > 0]
            await m.answer(f"📢 Внимание! {' '.join(args[1:]) or 'Общий сбор!'}\n" + " ".join(tags))
        elif cmd == "+очистить":
            count_token = nth(args, 1)
            if count_token and not count_token.isdigit():
                return await m.answer("⚠️ Укажите количество сообщений от 1 до 100. Пример: +очистить 30")
            limit = max(1, min(100, int(count_token))) if count_token else 30
            try:
                history = await bot.api.messages.get_history(peer_id=cid, count=limit + 1)
                history_items = getattr(history, "items", []) or []
                cmids = []
                for item in history_items:
                    cmid = getattr(item, "conversation_message_id", None)
                    if cmid and cmid != m.conversation_message_id:
                        cmids.append(cmid)
                cmids = cmids[:limit]
                if not cmids:
                    return await m.answer("ℹ️ В истории нет сообщений для удаления.")
                await bot.api.messages.delete(peer_id=cid, cmids=cmids, delete_for_all=True)
                return await m.answer(ui_box("🧹 ОЧИСТКА БЕСЕДЫ", [f"Запрошено к удалению: {len(cmids)} последних сообщений.", "Сообщение с командой не удалялось."], "Количество ограничено 100 сообщениями за один запуск."))
            except Exception as exc:
                logging.exception("Chat cleanup failed")
                return await m.answer("⚠️ VK не разрешил удалить историю. Проверьте права бота и возможность удаления сообщений в беседе.")
        elif cmd == "+инфочат":
            cursor.execute("SELECT COUNT(*) FROM users WHERE chat_id = ?", (cid,))
            (u_c,) = cursor.fetchone()
            cursor.execute("SELECT COUNT(*) FROM local_bans WHERE chat_id = ?", (cid,))
            (b_c,) = cursor.fetchone()
            await m.answer(ui_box(
                "📡 ПАСПОРТ БЕСЕДЫ",
                [
                    f"ID чата: {cid}",
                    f"Участников в базе: {u_c} | Банов: {b_c}",
                    f"Приветствие: {'Вкл' if w_enabled else 'Выкл'} | Тишина: {'Вкл' if sil else 'Выкл'}",
                    f"Капс: {'Вкл' if acaps else 'Выкл'} | Флуд: {'Вкл' if aflood else 'Выкл'} | Ссылки: {'Вкл' if alink else 'Выкл'}",
                    f"Автоочистка: {'Вкл' if aclean_sys else 'Выкл'} | Антислив: Вкл"
                ]
            ))
    elif cmd in ["+приветствие", "+приветствие_режим", "+приветствие_вкл", "+приветствие_выкл", "-приветствие", "+устправила", "+устссылки", "+сбросстатистики", "+чсбота", "-чсбота", "+логчат", "-логчат", "+форумчат", "-форумчат", "+тестфорум", "+форумстатус", "+рассылка", "+чрассылка", "+чстарт", "+бэкап"]:
        if cmd == "+бэкап":
            if m.from_id != OWNER_ID:
                return await m.answer("❌ Команда доступна только владельцу бота.")
            archive_path = ""
            try:
                archive_path = create_database_backup_archive()
                archive_name = os.path.basename(archive_path)
                doc = await doc_uploader.upload(
                    file_source=archive_path,
                    peer_id=OWNER_ID,
                    title=archive_name
                )
                await bot.api.messages.send(
                    peer_id=OWNER_ID,
                    message=ui_box(
                        "💾 РЕЗЕРВНАЯ КОПИЯ СОЗДАНА",
                        [
                            "Формат: ZIP-архив (открывается на Android и ПК)",
                            "Внутри: база rp_manager_network.db и инструкция по восстановлению.",
                            f"Размер: {os.path.getsize(archive_path) // 1024 + 1} КБ",
                            f"База: {os.path.basename(DB_PATH)}"
                        ],
                        "Для восстановления сначала остановите бота и только потом замените файл базы."
                    ),
                    attachment=doc,
                    random_id=0
                )
                return await m.answer("✅ ZIP-резервная копия отправлена владельцу в личные сообщения.")
            except Exception as exc:
                logging.exception("Backup creation/upload failed")
                return await m.answer(
                    "⚠️ Не удалось отправить ZIP-бэкап. Напишите сообществу в ЛС и повторите команду. "
                    f"Подробности записаны в bot_errors.log ({type(exc).__name__})."
                )

        req = 4 if cmd in ["+чсбота", "-чсбота", "+логчат", "-логчат", "+форумчат", "-форумчат", "+тестфорум", "+форумстатус", "+рассылка", "+чрассылка"] else 3

        if cmd == "+чстарт":
            if get_network_access(m.from_id) < 4:
                return await m.answer("❌ Удалённая активация доступна с сетевого ранга 4+.")
        elif acc < req:
            return await m.answer(f"❌ Нужен {req}+ ур.")

        if cmd == "+чстарт":
            number_token = nth(args, 1).strip().lstrip("№#")
            pending_match = re.fullmatch(r"[pP](\d+)", number_token)
            if pending_match:
                pending_number = int(pending_match.group(1))
                cursor.execute("SELECT chat_id, title FROM pending_chats ORDER BY added_at ASC, chat_id ASC")
                pending_rows = cursor.fetchall()
                if pending_number < 1 or pending_number > len(pending_rows):
                    return await m.answer(f"⚠️ Неверный P-номер. Ожидающих активации бесед: {len(pending_rows)}.")
                target_cid, saved_title = pending_rows[pending_number - 1]
                number_label = f"P{pending_number}"
            else:
                if not number_token.isdigit():
                    return await m.answer(ui_box(
                        "🚀 УДАЛЁННАЯ АКТИВАЦИЯ БЕСЕДЫ",
                        ["Укажите номер активной беседы или P-номер новой беседы из +чаты."],
                        "Пример: +чстарт P1"
                    ))
                number = int(number_token)
                cursor.execute("SELECT chat_id, title FROM known_chats ORDER BY ROWID ASC")
                all_chats = cursor.fetchall()
                if number < 1 or number > len(all_chats):
                    return await m.answer(f"⚠️ Неверный номер. В активном списке +чаты сейчас {len(all_chats)} бесед.")
                target_cid, saved_title = all_chats[number - 1]
                number_label = str(number)
            if target_cid == cid:
                return await m.answer("⚠️ +чстарт предназначен для запуска другой беседы. Для текущей беседы используйте +старт.")

            # Ключевой момент: проверяем, что VK действительно видит сообщество
            # в целевой беседе. Никаких сообщений в target_cid не отправляем.
            connected, live_title, can_moderate, check_error = await inspect_vk_chat_access(target_cid)
            if connected is False:
                return await m.answer(ui_box(
                    "❌ БОТ НЕ НАЙДЕН В ЦЕЛЕВОЙ БЕСЕДЕ",
                    [f"Беседа {number_label}: {saved_title}", "Сообщество не получило доступ к этой беседе."],
                    "Добавьте сообщество в целевую беседу и выдайте нужные права, затем повторите +чстарт."
                ))
            if connected is None:
                return await m.answer(ui_box(
                    "⚠️ НЕ УДАЛОСЬ ПРОВЕРИТЬ ЦЕЛЕВУЮ БЕСЕДУ",
                    [f"Беседа {number_label}: {saved_title}", f"Причина: {check_error or 'ошибка VK API'}"],
                    "Активация не выполнялась. Повторите команду после восстановления связи с VK."
                ))

            target_title = live_title or saved_title
            if is_chat_active(target_cid):
                # Уже подключённая беседа не требует повторной активации.
                register_chat(target_cid, target_title)  # также удаляет устаревшую запись pending_chats
                get_chat_settings(target_cid)
                set_second_owner(target_cid, OWNER_ID)
                return await m.answer(ui_box(
                    "✅ БЕСЕДА УЖЕ АКТИВНА",
                    [f"Беседа {number_label}: {target_title}", "Повторная регистрация не требуется."],
                    "Это сообщение отправлено только в управляющую беседу."
                ))

            # Сохраняем активацию локально. В target_cid не вызываются m.answer,
            # messages.send или send_log — целевая беседа остаётся без уведомлений.
            register_chat(target_cid, target_title)
            get_chat_settings(target_cid)
            set_second_owner(target_cid, OWNER_ID)
            cursor.execute("DELETE FROM chat_requests WHERE chat_id = ?", (target_cid,))
            owner_note = ""
            try:
                members = await bot.api.messages.get_conversation_members(peer_id=target_cid)
                for member in getattr(members, "items", []) or []:
                    member_id = getattr(member, "member_id", 0)
                    if member_id > 0 and getattr(member, "is_owner", False):
                        cursor.execute(
                            "INSERT INTO users (chat_id, user_id, role_name, access) VALUES (?, ?, 'Владелец беседы', 5) "
                            "ON CONFLICT(chat_id, user_id) DO UPDATE SET role_name='Владелец беседы', access=5",
                            (target_cid, member_id)
                        )
                        owner_note = f"Владелец беседы добавлен в локальные права: [id{member_id}|создатель]."
                        break
            except Exception as exc:
                logging.warning("Remote start: could not read owner of target peer %s: %s", target_cid, exc)
            conn.commit()
            logging.info(
                "Remote chat activation: operator=%s, control_peer=%s, target_peer=%s, title=%s, can_moderate=%s",
                m.from_id, cid, target_cid, target_title, can_moderate
            )
            status_line = (
                "Модерация VK выдана ✅" if can_moderate is True else
                "Модерация VK НЕ выдана ❌. Муты/кики/удаление сообщений могут не работать." if can_moderate is False else
                "Права модерации VK проверить не удалось ⚠️"
            )
            answer_lines = [
                f"Целевая беседа: {number_label} — {target_title}",
                "Бот найден в беседе VK ✅",
                "Беседа зарегистрирована и активирована ✅",
                status_line,
                "Уведомления в целевую беседу не отправлялись."
            ]
            if owner_note:
                answer_lines.append(owner_note)
            return await m.answer(ui_box(
                "✅ УДАЛЁННАЯ АКТИВАЦИЯ ВЫПОЛНЕНА", answer_lines,
                "Ответ отправлен только в чат, из которого вызвана команда."
            ))

        if cmd in ["+приветствие_режим", "+приветствие_вкл", "+приветствие_выкл", "-приветствие"]:
            try:
                target_cid, target_label, remaining, remote_chat = resolve_chat_target(cid, args, 1)
            except ValueError as exc:
                return await m.answer(f"⚠️ {exc}")
            if remote_chat and acc < 4:
                return await m.answer("❌ Управлять приветствием в другой беседе можно с 4+ ур. Укажите номер из списка «+чаты».")
            get_chat_settings(target_cid)
            if cmd == "+приветствие_режим":
                current_enabled = get_chat_settings(target_cid)[2]
                new_enabled = 0 if current_enabled == 1 else 1
            elif cmd == "+приветствие_вкл":
                new_enabled = 1
            else:
                new_enabled = 0
            cursor.execute("UPDATE chat_settings SET welcome_enabled = ? WHERE chat_id = ?", (new_enabled, target_cid))
            if cmd == "-приветствие":
                cursor.execute("UPDATE chat_settings SET welcome_text = '' WHERE chat_id = ?", (target_cid,))
            conn.commit()
            status = "ВКЛЮЧЕНО ✅" if new_enabled else "ОТКЛЮЧЕНО ❌"
            extra = " Текст приветствия удалён." if cmd == "-приветствие" else " Текст сохранён и появится снова после включения." if not new_enabled else ""
            return await m.answer(ui_box("⚙️ НАСТРОЙКА ПРИВЕТСТВИЯ", [f"Беседа: {target_label}", f"Статус: {status}{extra}"], "Новые приглашённые больше не получат приветствие, пока режим выключен."))

        if cmd == "+приветствие":
            try:
                target_cid, target_label, remaining, remote_chat = resolve_chat_target(cid, args, 1)
            except ValueError as exc:
                return await m.answer(f"⚠️ {exc}")
            if remote_chat and acc < 4:
                return await m.answer("❌ Изменять текст приветствия в другой беседе можно с 4+ ур.")
            txt = " ".join(remaining).strip()
            if not txt:
                return await m.answer("⚠️ Введите текст. Пример: +приветствие Добро пожаловать! Или: +приветствие 2 Добро пожаловать!")
            get_chat_settings(target_cid)
            cursor.execute("UPDATE chat_settings SET welcome_text = ?, welcome_enabled = 1 WHERE chat_id = ?", (txt, target_cid))
            conn.commit()
            return await m.answer(ui_box("✅ ПРИВЕТСТВИЕ ОБНОВЛЕНО", [f"Беседа: {target_label}", "Новое приветствие сохранено.", "Режим приветствия включён."]))

        if cmd == "+сбросстатистики":
            cursor.execute("UPDATE users SET msgs = 0 WHERE chat_id = ?", (cid,))
            conn.commit()
            return await m.answer("🔄 Счётчики сообщений в чате обнулены.")

        if cmd in ["+логчат", "-логчат"]:
            if cmd == "-логчат":
                cursor.execute("DELETE FROM bot_config WHERE key = 'log_chat'")
            else:
                cursor.execute("INSERT OR REPLACE INTO bot_config VALUES ('log_chat', ?)", (str(cid),))
            conn.commit()
            return await m.answer("📜 Чат логов обновлён.")

        if cmd in ["+форумчат", "-форумчат"]:
            if cmd == "-форумчат":
                cursor.execute("DELETE FROM bot_config WHERE key = 'forum_chat'")
                cursor.execute("DELETE FROM bot_config WHERE key = 'forum_seen'")
                conn.commit()
                return await m.answer("⚖️ Мониторинг тем форума отключён.")
            cursor.execute("INSERT OR REPLACE INTO bot_config VALUES ('forum_chat', ?)", (str(cid),))
            cursor.execute("DELETE FROM bot_config WHERE key = 'forum_seen'")
            conn.commit()
            return await m.answer(ui_box("⚖️ МОНИТОРИНГ ФОРУМА ПОДКЛЮЧЁН", ["Раздел 1: Жалобы на администрацию", "Раздел 2: Обжалование наказаний", "Чат уведомлений: Текущая беседа"], "Новые темы будут приходить сюда автоматически каждые 45 сек."))

        if cmd == "+тестфорум":
            report = []
            for sec_name, rss_url in FORUM_SECTIONS:
                try:
                    t_list = await asyncio.to_thread(fetch_forum_topics_sync, rss_url)
                    last_topic = f" (последняя: {t_list[0][1]})" if t_list else ""
                    report.append(f"✅ {sec_name}: найдено тем — {len(t_list)}{last_topic}")
                except Exception as e:
                    report.append(f"❌ {sec_name}: {e}")
            return await m.answer(ui_box("🔍 ДИАГНОСТИКА ФОРУМА", report))

        if cmd == "+форумстатус":
            now_ts_fs = int(time.time())
            cursor.execute("SELECT value FROM bot_config WHERE key = 'forum_chat'")
            fc_row_fs = cursor.fetchone()
            forum_cid_fs = first(fc_row_fs) if fc_row_fs else ""
            lines_fs = [f"Мониторинг: {'Включен ✅' if forum_cid_fs else 'Выключен ❌'}"]
            if forum_cid_fs:
                lines_fs.append(f"Чат уведомлений: {forum_cid_fs}")
                if forum_fail_count == 0:
                    if forum_last_ok_ts:
                        lines_fs.append("Состояние: Доступен ✅")
                        lines_fs.append(f"Последняя успешная проверка: {max(0, now_ts_fs - forum_last_ok_ts)} сек. назад")
                    else:
                        lines_fs.append("Состояние: Ещё не проверялся")
                else:
                    wait_left = max(0, forum_next_attempt_ts - now_ts_fs)
                    lines_fs.append(f"Состояние: Недоступен ❌ (подряд неудач: {forum_fail_count})")
                    lines_fs.append(f"Последняя ошибка: {forum_last_error}")
                    lines_fs.append(f"Следующая попытка через: ~{wait_left} сек.")
            return await m.answer(ui_box("📶 СТАТУС МОНИТОРИНГА ФОРУМА", lines_fs))

        if cmd in ["+чсбота", "-чсбота"]:
            tid = get_target(m, args)
            if not tid or tid == OWNER_ID:
                return await m.answer("⚠️ Укажите игрока.")
            if cmd == "-чсбота":
                cursor.execute("DELETE FROM bot_blacklist WHERE user_id = ?", (tid,))
            else:
                cursor.execute("INSERT OR REPLACE INTO bot_blacklist VALUES (?, ?)", (tid, "ЧС бота"))
            conn.commit()
            return await m.answer(global_ui_box("ЧЁРНЫЙ СПИСОК БОТА ОБНОВЛЁН", [f"Игрок: [id{tid}|участник]", "Ограничение действует во всех беседах сети."]))

        if cmd == "+чрассылка":
            numbers, announcement_text = parse_chat_broadcast_args(args)
            if not numbers:
                return await m.answer(ui_box(
                    "📣 РАССЫЛКА ПО ВЫБРАННЫМ БЕСЕДАМ",
                    ["Укажите номера из списка +чаты и текст объявления."],
                    "Пример: +чрассылка 1 2 3 Важное объявление\nМожно также: +чрассылка 1,2,3 Текст"
                ))
            if not announcement_text:
                return await m.answer("⚠️ После номеров бесед добавьте текст объявления.")
            cursor.execute("SELECT chat_id, title FROM known_chats ORDER BY ROWID ASC")
            all_chat_rows = cursor.fetchall()
            selected_chats = []
            invalid_numbers = []
            for number in numbers:
                if number < 1 or number > len(all_chat_rows):
                    invalid_numbers.append(number)
                else:
                    target_peer, target_title = all_chat_rows[number - 1]
                    selected_chats.append((number, target_peer, target_title))
            if not selected_chats:
                return await m.answer(f"⚠️ Ни одного подходящего чата. В списке сейчас {len(all_chat_rows)} бесед; проверьте +чаты.")

            sent = []
            failed = []
            for number, target_peer, target_title in selected_chats:
                try:
                    await send_announcement(target_peer, "📣 ОБЪЯВЛЕНИЕ ПРОЕКТА", announcement_text)
                    sent.append((number, target_title))
                except Exception as exc:
                    logging.error("Selective broadcast failed for chat #%s (%s): %s", number, target_peer, exc)
                    failed.append((number, target_title, str(exc)[:120]))
                await asyncio.sleep(0.20)

            result_lines = [
                f"Выбрано бесед: {len(numbers)}",
                f"Успешно отправлено: {len(sent)}",
                f"Не доставлено: {len(failed) + len(invalid_numbers)}"
            ]
            if sent:
                result_lines.append("\n✅ ДОСТАВЛЕНО:")
                result_lines.extend([f"№{number} — {title}" for number, title in sent[:25]])
                if len(sent) > 25:
                    result_lines.append(f"И ещё {len(sent) - 25} бесед.")
            if failed:
                result_lines.append("\n⚠️ ОШИБКИ ДОСТАВКИ:")
                result_lines.extend([f"№{number} — {title}: {error}" for number, title, error in failed[:10]])
            if invalid_numbers:
                result_lines.append("Не найдены номера: " + ", ".join(f"№{n}" for n in invalid_numbers))
            await send_log(
                f"[id{m.from_id}|Админ] выполнил межчатовую рассылку. Отправлено {len(sent)}/{len(selected_chats)}. "
                f"Номера: {', '.join(map(str, numbers))}. Текст: {announcement_text[:500]}"
            )
            return await m.answer(selected_chats_ui_box("РАССЫЛКА ПО ВЫБРАННЫМ БЕСЕДАМ", result_lines))

        txt = " ".join(args[1:])
        if not txt:
            return await m.answer("⚠️ Введите текст.")
        if cmd == "+устправила":
            cursor.execute("UPDATE chat_settings SET rules_text = ? WHERE chat_id = ?", (txt, cid))
            conn.commit()
            await m.answer("✅ Правила обновлены.")
        elif cmd == "+устссылки":
            cursor.execute("UPDATE chat_settings SET links_text = ? WHERE chat_id = ?", (txt, cid))
            conn.commit()
            await m.answer("✅ Ссылки проекта обновлены.")
        elif cmd == "+рассылка":
            cursor.execute("SELECT chat_id, title FROM known_chats ORDER BY ROWID ASC")
            chats = cursor.fetchall()
            sent = []
            failed = []
            for index, (peer_id, chat_title) in enumerate(chats, 1):
                try:
                    await send_announcement(peer_id, "📣 ОБЪЯВЛЕНИЕ ПРОЕКТА", txt)
                    sent.append((index, chat_title))
                except Exception as exc:
                    logging.error("Global broadcast failed for peer %s: %s", peer_id, exc)
                    failed.append((index, chat_title, str(exc)[:120]))
                await asyncio.sleep(0.20)
            lines = [f"Всего подключено: {len(chats)}", f"Успешно отправлено: {len(sent)}", f"Не доставлено: {len(failed)}"]
            if failed:
                lines.append("\n⚠️ Не доставлено:")
                lines.extend([f"№{number} — {title}: {error}" for number, title, error in failed[:15]])
            await send_log(f"[id{m.from_id}|Админ] выполнил общую рассылку во все чаты сети: {len(sent)}/{len(chats)}. Текст: {txt[:500]}")
            await m.answer(global_ui_box("РАССЫЛКА ВО ВСЕ БЕСЕДЫ СЕТИ", lines))
    else:
        if cmd in SUPPORTED_COMMANDS:
            return await m.answer(f"❓ Команда «{cmd}» пока не поддерживается. Напишите +помощь для списка команд.")


@bot.on.raw_event(GroupEventType.MESSAGE_EVENT, dataclass=MessageEvent)
async def settings_panel_callback(event: MessageEvent):
    """Inline-кнопки панели: меняют настройки и редактируют то же сообщение."""
    payload = getattr(event, "payload", None) or {}
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            return await event.send_empty_answer()
    if not isinstance(payload, dict) or payload.get("cmd") != "chat_settings":
        return await event.send_empty_answer()

    try:
        control_peer = int(event.peer_id)
        target_cid = int(payload.get("target", control_peer))
        user_id = int(event.user_id)
    except (TypeError, ValueError, AttributeError):
        return await event.send_empty_answer()

    if target_cid != control_peer:
        if get_network_access(user_id) < 4:
            return await event.show_snackbar("Нужен сетевой ранг 4+ для другой беседы")
        cursor.execute("SELECT 1 FROM known_chats WHERE chat_id = ?", (target_cid,))
        if cursor.fetchone() is None:
            return await event.show_snackbar("Беседа больше не подключена")
    elif get_target_access(control_peer, user_id) < 2:
        return await event.show_snackbar("Недостаточно прав: нужен 2+ уровень")

    action = str(payload.get("action", "refresh"))
    if action == "close":
        return await event.edit_message(
            "⚙️ Панель настроек закрыта.",
            keyboard=Keyboard(one_time=False, inline=True).get_json(),
        )

    if action == "toggle":
        key = str(payload.get("key", ""))
        if key not in CHAT_SETTING_FIELDS:
            return await event.show_snackbar("Неизвестная настройка")
        cursor.execute(f"UPDATE chat_settings SET {key} = CASE WHEN {key} = 1 THEN 0 ELSE 1 END WHERE chat_id = ?", (target_cid,))
        if cursor.rowcount == 0:
            get_chat_settings(target_cid)
            cursor.execute(f"UPDATE chat_settings SET {key} = CASE WHEN {key} = 1 THEN 0 ELSE 1 END WHERE chat_id = ?", (target_cid,))
        conn.commit()
        logging.info("Settings panel toggle: user=%s peer=%s target=%s key=%s", user_id, control_peer, target_cid, key)

    if action == "global_bans" and get_network_access(user_id) < 3:
        return await event.show_snackbar("Глобальный бан-лист доступен с сетевого ранга 3+")

    if action == "more":
        text_value = ui_box("📚 ДОПОЛНИТЕЛЬНЫЕ НАСТРОЙКИ", [
            "Выберите нужный раздел:",
            "Наказания игроков, список банов текущей беседы, ГБАНЫ всей сети или правила беседы."
        ])
        keyboard = settings_more_keyboard(target_cid)
    elif action == "texts":
        text_value = settings_texts_page(target_cid)
        keyboard = (
            Keyboard(one_time=False, inline=True)
            .add(Callback("⬅ Назад", payload={"cmd": "chat_settings", "action": "refresh", "target": target_cid}))
            .add(Callback("✖ Закрыть", payload={"cmd": "chat_settings", "action": "close", "target": target_cid}))
            .get_json()
        )
    elif action in {"penalties", "local_bans", "global_bans", "rules"}:
        text_value = settings_subpage_text(target_cid, action)
        keyboard = settings_subpage_keyboard(target_cid, action)
    else:
        text_value = settings_panel_text(target_cid)
        keyboard = settings_panel_keyboard(target_cid)

    try:
        await event.edit_message(text_value, keyboard=keyboard)
    except Exception:
        logging.exception("Could not edit chat settings panel in peer %s", control_peer)
        try:
            await event.show_snackbar("Не удалось обновить панель. Откройте настройки заново.")
        except Exception:
            pass


@bot.on.chat_message()
async def handler(m: Message):
    try:
        # Внешний защитный барьер: замученный пользователь не может получить
        # ни ответ на неизвестную команду, ни общий ответ об ошибке обработчика.
        if is_user_muted_in_chat(m.peer_id, m.from_id):
            try:
                cmid = getattr(m, "conversation_message_id", None)
                if cmid:
                    await bot.api.messages.delete(
                        peer_id=m.peer_id, cmids=[cmid], delete_for_all=True
                    )
            except Exception as exc:
                logging.error(
                    "Could not delete muted user's message %s in peer %s: %s",
                    m.from_id, m.peer_id, exc
                )
            return

        await process_message(m)
    except Exception as exc:
        logging.exception("Unhandled error while processing VK message")
        # На случай ошибки в основном обработчике ещё раз проверяем мут:
        # не отвечаем замученному участнику ни при каких командах.
        try:
            if is_user_muted_in_chat(m.peer_id, m.from_id):
                return
            error_hint = str(exc).replace(TOKEN, "[токен скрыт]")[:180]
            await m.answer(
                "⚠️ Команда не выполнена из-за внутренней ошибки. "
                f"Тип: {type(exc).__name__}. Подробности: {error_hint or 'см. bot_errors.log'}."
            )
        except Exception:
            pass

bot.run()
