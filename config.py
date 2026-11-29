import os

from dotenv import load_dotenv

load_dotenv()


# Часовий пояс, у якому живуть дати в таблиці. Береться з TZ (Railway), але
# навіть якщо змінна зникне при перезбірці контейнера, лишиться Europe/Kyiv:
# мовчазний відкат на UTC зсунув би вік замовлень на 2-3 години.
TIMEZONE = os.getenv("TZ") or "Europe/Kyiv"


def tz():
    """ZoneInfo для TIMEZONE; якщо зони немає в системі — UTC і гучний лог."""
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    for name in (TIMEZONE, "Europe/Kyiv", "Europe/Kiev"):
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError, KeyError):
            continue
    import datetime as _dt
    import logging
    logging.getLogger(__name__).warning(
        "Часовий пояс %r не знайдено — рахуємо час за UTC. Перевірте TZ і "
        "пакет tzdata", TIMEZONE)
    return _dt.timezone.utc


def now():
    """Поточний час у часовому поясі таблиці (завжди з зоною)."""
    import datetime as _dt
    return _dt.datetime.now(tz())


def _ids(s):
    return [int(x) for x in (s or "").replace(";", ",").split(",") if x.strip().isdigit()]


BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_IDS = _ids(os.getenv("ADMIN_IDS"))
# куди слати сповіщення про замовлення (група або особистий чат); типово — перший адмін
ADMIN_CHAT_ID = int(os.getenv("ADMIN_CHAT_ID") or (ADMIN_IDS[0] if ADMIN_IDS else 0))

# Нова Пошта
NP_API_KEY = os.getenv("NP_API_KEY", "")
NP_SENDER_REF = os.getenv("NP_SENDER_REF", "")             # Ref контрагента-відправника
NP_SENDER_CONTACT_REF = os.getenv("NP_SENDER_CONTACT_REF", "")
NP_SENDER_CITY_REF = os.getenv("NP_SENDER_CITY_REF", "")
NP_SENDER_WAREHOUSE_REF = os.getenv("NP_SENDER_WAREHOUSE_REF", "")
NP_SENDER_PHONE = os.getenv("NP_SENDER_PHONE", "")
# хто платить за доставку: Sender або Recipient
NP_PAYER_TYPE = os.getenv("NP_PAYER_TYPE", "Recipient")
# мінімальна вантажопідйомність відділення, кг (вимога: вантажні відділення)
NP_MIN_WAREHOUSE_WEIGHT = float(os.getenv("NP_MIN_WAREHOUSE_WEIGHT", "30"))
# створювати ТТН автоматично одразу після підтвердження замовлення
NP_AUTO_TTN = os.getenv("NP_AUTO_TTN", "1") == "1"
# додавати в ТТН «Контроль оплати» на суму «При отриманні» (1 — так)
NP_PAYMENT_CONTROL = os.getenv("NP_PAYMENT_CONTROL", "1") == "1"

# який дроп-тариф показувати дропшиперам: drop1 / drop2 / drop3
PRICE_TIER = os.getenv("PRICE_TIER", "drop3")

# Google Apps Script вебхук для запису замовлень у таблицю
# Чи веде бот резерв у «Залишках дропшиперів» (колонка «Зарезервовано»).
# Вимкнено: Лана свої передзамовлення не перепродасть, а запис резерву був
# єдиним місцем, де збій зв'язку з таблицею міг зірвати вже оплачене
# замовлення. Персональну кількість показуємо як баланс передзамовлення,
# який може бути від'ємним. Увімкнути прирости назад: STOCK_RESERVE=1.
STOCK_RESERVE = os.getenv("STOCK_RESERVE", "0").strip() in ("1", "true", "yes")

# Щогодини зводити «Зарезервовано» й «Отримано» з аркушем «Замовлення».
# Без цього, з вимкненим резервом, обидві колонки застигли б назавжди.
STOCK_RECOUNT = os.getenv("STOCK_RECOUNT", "1").strip() in ("1", "true", "yes")

SHEET_WEBHOOK_URL = os.getenv("SHEET_WEBHOOK_URL", "")

# ID таблиці замовлень. Якщо задано (і є GOOGLE_SERVICE_ACCOUNT_JSON, а
# сервісний акаунт — редактор цієї таблиці), читання й операції із залишками
# ідуть напряму через Sheets API, без Apps Script. Порожнє — усе як раніше.
# Приймаємо обидві назви: в Railway змінну завели як ORDER_SHEET_ID, і
# ламати робоче налаштування через одну літеру не варто.
ORDERS_SHEET_ID = (os.getenv("ORDERS_SHEET_ID", "")
                   or os.getenv("ORDER_SHEET_ID", "")).strip()

# Куди дублювати замовлення дропшиперам: {"<telegram id>": "<id таблиці>"}.
# Той самий формат, що був у Властивостях Apps Script.
DROPSHIPPER_EXPORT_SHEETS_JSON = os.getenv("DROPSHIPPER_EXPORT_SHEETS_JSON", "")
# спільний секрет із Властивостями Apps Script (без нього скрипт відхиляє запити)
SHEETS_API_SECRET = os.getenv("SHEETS_API_SECRET", "")

# як часто перечитувати з таблиці схвалених, тарифи, назви й залишки, секунд
# (0 — лише при старті). Без цього зміна тарифу діє тільки після перезапуску.
SHEET_SYNC_SECONDS = int(os.getenv("SHEET_SYNC_SECONDS", "600"))

# як часто перепитувати статуси ТТН у Нової Пошти, секунд (0 — не опитувати)
TTN_POLL_SECONDS = int(os.getenv("TTN_POLL_SECONDS", "3600"))

# Складський файл у Drive (.xlsx або Google-таблиця — тип визначається сам)
WAREHOUSE_SHEET_ID = os.getenv("WAREHOUSE_SHEET_ID", "")
# як часто переносити залишки, секунд (0 — не переносити).
# Поки інтеграцію не перевірено на живому файлі — типово ВИМКНЕНО: увімкнути
# можна змінною WAREHOUSE_SYNC_SECONDS=3600. Ручний /sync_stock працює завжди.
WAREHOUSE_SYNC_SECONDS = int(os.getenv("WAREHOUSE_SYNC_SECONDS", "0"))
# вкладки прайсу, куди дозволено писати залишок; порожньо — усі, де є колонка
WAREHOUSE_TABS = os.getenv("WAREHOUSE_TABS", "")
# ключ службового акаунта Google: сам JSON або шлях до файла
GOOGLE_SERVICE_ACCOUNT_JSON = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "")

# Google Sheet прайс-лист (для /reload)
PRICELIST_SHEET_ID = os.getenv("PRICELIST_SHEET_ID", "18OkfzTnujb_VFTX0UuDlkEwCBNiR1pFy5OeafHugYFg")
# вкладки прайсу: (gid, назва). Номер видно в URL таблиці: #gid=...
# Змінити можна командою /gids у боті або змінною PRICELIST_GIDS.
PRICELIST_TABS = [
    ("878017772", "PE Umbrella System"),
    ("1028706328", "NEW 2026 PE Umbrella System"),
    ("1450227207", "Christmas tree in a pot"),
    ("2086408970", "Wreaths"),
    ("1211818706", "Garlands"),
    ("33952076", "Ikebana"),
    ("498807060", "New Fly Tree"),
    ("525872130", "NEW Wall Tree"),
    ("1680206781", "Mini Tree"),
]

_env_gids = [g.strip() for g in os.getenv("PRICELIST_GIDS", "").replace(";", ",").split(",")
             if g.strip().isdigit()]
PRICELIST_GIDS = _env_gids or [g for g, _ in PRICELIST_TABS]
TAB_NAMES = {g: n for g, n in PRICELIST_TABS}

# Вебхук для замовлень із сайту (Weblium через Zapier/Make тощо)
WEBLIUM_SECRET = os.getenv("WEBLIUM_SECRET", "")
PORT = int(os.getenv("PORT", "8080"))

DATA_DIR = os.getenv("DATA_DIR", os.path.join(os.path.dirname(__file__), "data"))

# AI order intake is OFF by default; explicitly enable in Railway for a pilot.
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
AI_ORDER_MODEL = os.getenv("AI_ORDER_MODEL", "gpt-6-luna").strip() or "gpt-6-luna"
AI_ORDER_ENABLED = os.getenv("AI_ORDER_ENABLED", "0").strip().lower() in ("1", "true", "yes")
# Separate audience switch: all APPROVED dropshippers (not pending/unknown IDs).
AI_ORDER_ALL_APPROVED = os.getenv("AI_ORDER_ALL_APPROVED", "0").strip().lower() in ("1", "true", "yes")
AI_ORDER_DRY_RUN = os.getenv("AI_ORDER_DRY_RUN", "1").strip().lower() not in ("0", "false", "no")
# Every authorized AI user must be explicitly allowlisted. Never turn this into
# unrestricted access by accident when the environment variable is empty.
AI_ORDER_PILOT_IDS = set(_ids(os.getenv("AI_ORDER_PILOT_IDS", "260287389")))
