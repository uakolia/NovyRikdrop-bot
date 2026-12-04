"""Lana-only Nova Poshta registry. No edits to orders or waybills.

Source of truth: live orders and aliases in Google Sheets, live NP tracking
and InternetDocument.ScanSheetNumber. Missing or inconsistent data => skip.
"""
import asyncio
from collections import defaultdict
from datetime import date, datetime, timedelta
import logging
import re
import unicodedata
import time
import math
from uuid import UUID

import article_key
import catalog
import config
import novaposhta as np
import np_store
import sheets_api

log = logging.getLogger(__name__)
lock = asyncio.Lock()
MAX_DOCUMENTS = 200
READ_INTERVAL = 3.0
RATE_RETRY_DELAY = 30.0
RATE_COOLDOWN = 120.0
_next_read_at = 0.0
_cooldown_until = 0.0


class RegistryError(Exception):
    pass


def text(value):
    return str(value if value is not None else "").strip()


def ident(value):
    s = sheets_api._as_id(value)
    return re.sub(r"\.0+$", "", s) if re.fullmatch(r"\d+\.0+", s) else s


def normal(value):
    return " ".join(unicodedata.normalize("NFKC", text(value)).casefold().split())


def is_lana(value):
    return bool(re.search(r"(?<!\w)(?:lana|лана)(?!\w)", normal(value)))


def find_lana(drops, rows):
    ids = {ident(r.get("tg_id")) for r in drops
           if is_lana(r.get("name")) or is_lana(r.get("username"))}
    ids.update(ident(r.get("dropshipper_id")) for r in rows
               if is_lana(r.get("dropshipper")))
    ids.discard("")
    if len(ids) != 1 or not next(iter(ids)).isdigit():
        raise RegistryError("Не вдалося однозначно визначити Telegram ID Lana у таблиці. Реєстр не створено.")
    return next(iter(ids))


def group_orders(rows, uid):
    groups = defaultdict(list)
    skipped = {}
    for row in rows:
        number = ident(row.get("ttn"))
        if re.fullmatch(r"\d{14}", number):
            groups[number].append(row)
        elif ident(row.get("dropshipper_id")) == uid and number:
            skipped["Замовлення №" + ident(row.get("order_no"))] = "некоректний номер ТТН"
    out = {}
    for number, entries in groups.items():
        ids = {ident(r.get("dropshipper_id")) for r in entries}
        if uid not in ids:
            continue
        if ids != {uid} or len({ident(r.get("order_no")) for r in entries}) != 1:
            skipped[number] = "конфлікт власника або номера замовлення"
            continue
        out[number] = entries
    return out, skipped


def alias_map(rows, uid):
    names = {}
    for r in rows:
        if ident(r.get("tg_id")) != uid:
            continue
        key, value = article_key.canon(r.get("key")), text(r.get("name"))
        if not key or not value:
            continue
        if key in names and normal(names[key]) != normal(value):
            raise RegistryError("У Lana є суперечливі записи «Назви товарів». Реєстр не створено.")
        names[key] = value
    return names


def expected_tree_names(rows, names, stock_names=None):
    """Never treat a general-price-list name as an explicit Lana alias."""
    out = set()
    stock_names = stock_names or {}
    for r in rows:
        art = text(r.get("article"))
        item = catalog.by_article(art)
        if not item:
            raise RegistryError("артикул відсутній у каталозі: " + art)
        if "ялинки" not in catalog.category_of(item).casefold():
            continue
        name = (names.get(article_key.canon(art))
                or names.get(article_key.canon(item.get("model_ua"))))
        if not name:
            own = stock_names.get(article_key.canon(art), "")
            if normal(catalog.strip_size(own)) != normal(item.get("model_ua")):
                name = own
        if not name:
            raise RegistryError("немає персональної назви для " + art)
        cleaned = catalog.strip_size(name)
        if not cleaned:
            raise RegistryError("порожня персональна назва для " + art)
        out.add(cleaned)
    return out


def names_match(doc, names):
    if not names:
        return True
    fields = [normal(doc.get(k)) for k in ("Description", "AdditionalInformation")
              if text(doc.get(k))]
    if not fields:
        return False
    # Both nonempty fields must agree. Whole-word matching avoids e.g.
    # "Нью Йорк" accidentally matching "Нью Йоркський".
    return all(re.search(r"(?<!\w)" + re.escape(normal(name)) + r"(?!\w)", field)
               for field in fields for name in names)


def parsed_date(value):
    s = text(value)
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).date()
    except ValueError:
        pass
    for fmt in ("%d.%m.%Y", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(s.split()[0], fmt).date()
        except (ValueError, IndexError):
            pass
    return None


def valid_ref(value):
    try:
        return UUID(text(value)).int != 0
    except (ValueError, AttributeError):
        return False


def diagnostic(exc):
    """Show useful read errors without API keys, phone numbers or full refs."""
    if not isinstance(exc, np.NPError):
        return type(exc).__name__
    s = str(exc)
    key = np_store.get("api_key")
    if key:
        s = s.replace(key, "[приховано]")
    s = re.sub(r"https?://\S+", "[URL]", s)
    s = re.sub(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F-]{27,}\b", "[Ref]", s)
    s = re.sub(r"\b[A-Za-z0-9_=-]{24,}\b", "[приховано]", s)
    s = re.sub(r"\+?\d{9,}", "[номер]", s)
    return " ".join(s.split())[:350] or "невідома помилка НП"


def is_rate_limit(message):
    s = message.casefold()
    return bool(re.search(r"\btoo?\s+many\s+requests\b", s)
                or re.search(r"\b429\b", s)
                or "rate limit" in s or "перевищено ліміт" in s)


def check_read_cooldown():
    remaining = math.ceil(_cooldown_until - time.monotonic())
    if remaining > 0:
        raise RegistryError(
            f"НП обмежила запити. Повторіть /registry_lana preview не раніше ніж через {remaining} с. "
            "Реєстр не створено.")


async def np_read(model, method, props):
    global _next_read_at, _cooldown_until
    check_read_cooldown()
    for attempt in range(3):
        delay = _next_read_at - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        _next_read_at = time.monotonic() + READ_INTERVAL
        try:
            data = await np._call(model, method, props)
            if not isinstance(data, list) or any(not isinstance(d, dict) for d in data):
                raise RegistryError(f"НП {model}.{method}: невідомий формат відповіді.")
            return data
        except np.NPError as e:
            message = diagnostic(e)
            if is_rate_limit(message):
                # NP sometimes misspells the error as "To many requests".
                # Retry the same read once after a substantial pause; never
                # fan out into other requests on rate-limit rejection.
                if attempt == 0:
                    await asyncio.sleep(RATE_RETRY_DELAY)
                    continue
                _cooldown_until = time.monotonic() + RATE_COOLDOWN
                raise RegistryError(
                    f"НП {model}.{method}: ліміт запитів ({message}). "
                    "Перевірку зупинено на 120 с; реєстр не створено.") from None
            transient = any(x in message.casefold() for x in
                            ("тимчасово", "не вдалося отримати відповідь", "timeout", "503"))
            if transient and attempt < 2:
                await asyncio.sleep(5 * (attempt + 1))
                continue
            raise RegistryError(f"НП {model}.{method}: {message}") from None
        except RegistryError:
            raise
        except Exception as e:
            raise RegistryError(f"НП {model}.{method}: {diagnostic(e)}") from None


async def tracking_statuses(groups):
    # Status-only lookup does not require the recipient phone. Avoid sending
    # malformed numbers from historic rows or exposing customer data.
    out = {}
    numbers = list(groups)
    for start in range(0, len(numbers), 100):
        chunk = numbers[start:start + 100]
        data = await np_read("TrackingDocument", "getStatusDocuments", {
            "Documents": [{"DocumentNumber": n} for n in chunk],
        })
        for d in data:
            n = ident(d.get("Number"))
            if n in chunk:
                out[n] = {"code": ident(d.get("StatusCode")), "status": text(d.get("Status"))}
    return out


async def documents_for(groups):
    """One bulk read per bounded date window, not one read per waybill.

    NP supports GetFullList=1 for a date range. We keep filtering by exact
    TTN in memory; no stale membership cache is used for creation.
    """
    if not groups:
        return {}
    today = config.now().date()
    dates = [parsed_date(r.get("created_at")) for rs in groups.values() for r in rs]
    known = [d for d in dates if d is not None and d <= today]
    earliest = max(min(known or [today - timedelta(days=365)]) - timedelta(days=1),
                   today - timedelta(days=366))
    if any(d is None or d > today for d in dates):
        earliest = today - timedelta(days=366)
    found = {}
    end = today
    # Newest first; most handover-ready waybills should be in the
    # first response. Each period is at most 14 days, not per-TTN.
    while end >= earliest and len(found) < len(groups):
        start = max(earliest, end - timedelta(days=13))
        data = await np_read("InternetDocument", "getDocumentList", {
            "DateTimeFrom": start.strftime("%d.%m.%Y"),
            "DateTimeTo": end.strftime("%d.%m.%Y"),
            "GetFullList": "1",
        })
        for d in data:
            n = ident(d.get("IntDocNumber"))
            if n not in groups:
                continue
            if n in found and found[n] != d:
                raise RegistryError("НП повернула суперечливі дані для ТТН " + n)
            found[n] = d
        end = start - timedelta(days=1)
    return found


def assess(groups, statuses, documents, names, stock_names, sender):
    ready = {}
    skipped = {}
    already = 0
    for number, rows in groups.items():
        status = statuses.get(number, {})
        if text(status.get("code")) != "1":
            skipped[number] = "не очікує передачі НП (код " + (text(status.get("code")) or "?") + ")"
            continue
        d = documents.get(number)
        if not d:
            skipped[number] = "ТТН не знайдено в списку НП"
            continue
        if "ScanSheetNumber" not in d:
            skipped[number] = "НП не повернула поле ScanSheetNumber"
            continue
        if text(d.get("ScanSheetNumber")):
            already += 1
            continue
        if text(d.get("DeletionMark")) not in ("0", "False", "false", ""):
            skipped[number] = "накладна видалена або стан невідомий"
            continue
        if not valid_ref(d.get("Ref")):
            skipped[number] = "відсутній коректний Ref"
            continue
        if any(not text(sender.get(key)) or
               normal(d.get(field)) != normal(sender.get(key))
               for field, key in (("Sender", "sender_ref"),
                                  ("CitySender", "city_ref"),
                                  ("SenderAddress", "warehouse_ref"))):
            skipped[number] = "відправник або адреса не збігаються з налаштуваннями"
            continue
        try:
            expected = expected_tree_names(rows, names, stock_names)
        except RegistryError as e:
            skipped[number] = str(e)
            continue
        if not names_match(d, expected):
            skipped[number] = "перевірити опис; має бути: " + ", ".join(sorted(expected))
            continue
        ready[number] = d
    return ready, skipped, already


async def collect():
    if not sheets_api.enabled():
        raise RegistryError("Потрібен прямий доступ до таблиці замовлень Google Sheets.")
    try:
        bootstrap, err = await sheets_api.read_all()
    except Exception as e:
        raise RegistryError("Google Sheets, дропшипери/назви: " + type(e).__name__) from None
    if err or not isinstance(bootstrap, dict):
        raise RegistryError("Не вдалося прочитати дропшиперів та персональні назви.")
    try:
        rows, err = await sheets_api.read_orders(0, limit=None)
    except Exception as e:
        raise RegistryError("Google Sheets, замовлення: " + type(e).__name__) from None
    if err or not isinstance(rows, list):
        raise RegistryError("Не вдалося прочитати всі замовлення.")
    uid = find_lana(bootstrap.get("dropshippers", []), rows)
    groups, conflicts = group_orders(rows, uid)
    names = alias_map(bootstrap.get("aliases", []), uid)
    stock_names = {}
    for r in bootstrap.get("stock", []):
        if ident(r.get("tg_id")) == uid:
            key, name = article_key.canon(r.get("article")), text(r.get("name"))
            if key and name:
                if key in stock_names and normal(stock_names[key]) != normal(name):
                    raise RegistryError("Суперечливі персональні назви у залишках Lana.")
                stock_names[key] = name
    if not groups:
        return {}, conflicts, 0, 0
    tracking = await tracking_statuses(groups)
    pending = {n: rs for n, rs in groups.items()
               if text(tracking.get(n, {}).get("code")) == "1"}
    docs = await documents_for(pending)
    ready, skipped, already = assess(groups, tracking, docs, names, stock_names, np_store.all_values())
    skipped.update(conflicts)
    return ready, skipped, already, len(groups)


def registry_name(number, created):
    d = parsed_date(created)
    if not d:
        raise RegistryError("НП не повернула коректну дату створення реєстру.")
    return f"Реєстр Лана Гордійчук М.С. №{number} від {d:%d.%m.%Y}"


async def create_registry(ready):
    if not ready or len(ready) > MAX_DOCUMENTS:
        raise RegistryError("Потрібно від 1 до 200 підтверджених ТТН для одного реєстру.")
    # Single non-retried write. NP also rejects a TTN already in another registry.
    try:
        data = await np._call("ScanSheet", "insertDocuments", {
            "DocumentRefs": [d["Ref"] for d in ready.values()],
        })
    except Exception:
        log.warning("Lana registry insert outcome unknown; no automatic retry")
        raise RegistryError("НП не підтвердила створення. Перевірте реєстри в кабінеті; автоматичного повтору немає.") from None
    if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
        raise RegistryError("Невідома відповідь на створення. Перевірте кабінет НП; не повторюйте наосліп.")
    result = data[0]
    ref, number = text(result.get("Ref")), text(result.get("Number"))
    if not valid_ref(ref) or not re.fullmatch(r"[\d-]+", number):
        raise RegistryError("НП не повернула номер і Ref реєстру. Перевірте кабінет НП.")
    success = result.get("Success")
    confirmed = set()
    if isinstance(success, list):
        refs = {normal(d["Ref"]): n for n, d in ready.items()}
        for item in success:
            if isinstance(item, dict):
                n = ident(item.get("Number")) or refs.get(normal(item.get("Ref")), "")
                if n:
                    confirmed.add(n)
    missing = set(ready) - confirmed
    unexpected = confirmed - set(ready)
    name = ""
    rename_ok = False
    try:
        name = registry_name(number, result.get("Date"))
        if confirmed and not unexpected:
            await np._call("ScanSheet", "updateScanSheet", {"Ref": ref, "Description": name})
            listings = await np._call("ScanSheet", "getScanSheetList", {})
            if isinstance(listings, list):
                rename_ok = any(isinstance(x, dict)
                                and (normal(x.get("Ref")) == normal(ref) or text(x.get("Number")) == number)
                                and text(x.get("Description")) == name
                                for x in listings)
    except Exception:
        log.warning("Lana registry created; rename not verified")
    return {"number": number, "name": name, "rename_ok": rename_ok,
            "confirmed": confirmed & set(ready), "missing": missing,
            "unexpected": unexpected}


async def run(preview=False):
    if lock.locked():
        raise RegistryError("Перевірка реєстру вже виконується.")
    async with lock:
        check_read_cooldown()
        try:
            ready, skipped, already, total = await collect()
        except RegistryError as e:
            log.warning("Lana registry read stopped: %s", e)
            raise
        except Exception as e:
            import traceback
            frame = traceback.extract_tb(e.__traceback__)[-1]
            log.warning("Lana registry unexpected failure: %s in %s:%d", type(e).__name__, frame.name, frame.lineno)
            raise RegistryError(f"Помилка перевірки: {type(e).__name__} ({frame.name}:{frame.lineno}). Реєстр не створено.") from None
        lines = [f"Lana: перевірено {total} унікальних ТТН.",
                 f"Уже в реєстрах (серед непереданих): {already}.",
                 f"Готові до реєстру: {len(ready)}.",
                 f"Пропущено: {len(skipped)}."]
        if preview:
            lines.append("Попередній перегляд. Реєстр не створено.")
            lines.extend(f"{n} — готова" for n in ready)
        elif len(ready) > MAX_DOCUMENTS:
            lines.append("Понад 200 ТТН; один реєстр не створено. Потрібна ручна перевірка.")
        elif ready:
            res = await create_registry(ready)
            lines += [f"Реєстр №{res['number']}: НП підтвердила {len(res['confirmed'])} із {len(ready)} ТТН.",
                      res["name"] or "Дата реєстру потребує перевірки.",
                      "Назву перевірено в НП." if res["rename_ok"] else "Назву не підтверджено — перевірте та перейменуйте в кабінеті."]
            lines.extend(f"{n} — додано" for n in sorted(res["confirmed"]))
            lines.extend(f"{n} — додавання не підтверджене" for n in sorted(res["missing"]))
            if res["unexpected"]:
                lines.append("У відповіді НП є неочікувані ТТН. Перевірте реєстр у кабінеті.")
        else:
            lines.append("Новий реєстр не створено: немає підтверджених ТТН.")
        lines.extend(f"{n} — {reason}" for n, reason in skipped.items())
        return lines
