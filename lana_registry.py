"""Separate Nova Poshta registries for Lana and other dropshippers.

Live Google Sheets ownership, tracking and ScanSheetNumber are required.
Only Lana has the three-name exclusion policy. No TTN or order edits.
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


def is_ttn(number):
    return bool(re.fullmatch(r"\d{14}", number))


def target_owners(drops, lana_uid, scope):
    if scope == "lana":
        return {lana_uid}
    if scope != "other":
        raise RegistryError("Невідома група реєстру.")
    # Use the registered dropshipper IDs, including inactive accounts with
    # outstanding orders. Do not guess ownership of anonymous/manual orders.
    return {ident(r.get("tg_id")) for r in drops
            if ident(r.get("tg_id")).isdigit() and int(ident(r.get("tg_id"))) > 0
            and ident(r.get("tg_id")) != lana_uid}


def group_orders(rows, uid, owner_ids=None):
    selected = {uid} if owner_ids is None else set(owner_ids)
    groups = defaultdict(list)
    skipped = {}
    for row in rows:
        number = ident(row.get("ttn"))
        if is_ttn(number):
            groups[number].append(row)
        elif ident(row.get("dropshipper_id")) in selected and number:
            skipped["Замовлення №" + ident(row.get("order_no"))] = "некоректний номер ТТН"
    out = {}
    for number, entries in groups.items():
        ids = {ident(r.get("dropshipper_id")) for r in entries}
        if not (ids & selected):
            continue
        # Never move a TTN that is shared with another owner, including Lana.
        if len(ids) != 1 or not ids <= selected or len({ident(r.get("order_no")) for r in entries}) != 1:
            skipped[number] = "конфлікт власника або номера замовлення"
            continue
        # Historical spelling must not send a Lana order into the general registry.
        if uid not in selected and any(is_lana(r.get("dropshipper")) for r in entries):
            skipped[number] = "можливе замовлення Lana — перевірте власника"
            continue
        out[number] = entries
    return out, skipped


# Only these factory names are prohibited in Lana's registry. A manual TTN
# with an article or another description is acceptable.
FORBIDDEN_NAMES = (
    ("Грандія", r"(?<!\w)грандія(?!\w)"),
    ("Українська Преміум", r"(?<!\w)українська[\s\-–—]+преміум(?!\w)"),
    ("Нордія", r"(?<!\w)нордія(?!\w)"),
)


def forbidden_names(doc):
    fields = [normal(doc.get(k)).replace("\u200b", "").replace("\ufeff", "")
              for k in ("Description", "AdditionalInformation")]
    return [name for name, pattern in FORBIDDEN_NAMES
            if any(re.search(pattern, field) for field in fields)]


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


def assess(groups, statuses, documents, sender, scope='lana'):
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
        if scope == "lana":
            if not any(k in d for k in ("Description", "AdditionalInformation")):
                skipped[number] = "НП не повернула поля опису ТТН"
                continue
            prohibited = forbidden_names(d)
            if prohibited:
                skipped[number] = "заводська назва в ТТН Lana: " + ", ".join(prohibited)
                continue
        ready[number] = d
    return ready, skipped, already


async def collect(scope='lana'):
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
    drops = bootstrap.get("dropshippers", [])
    uid = find_lana(drops, rows)
    groups, conflicts = group_orders(rows, uid, target_owners(drops, uid, scope))
    # Valid unique TTNs in the selected scope, including ownership conflicts.
    # Malformed references are reported separately.
    total = len(groups) + sum(is_ttn(n) for n in conflicts)
    if not groups:
        return {}, conflicts, 0, total
    tracking = await tracking_statuses(groups)
    pending = {n: rs for n, rs in groups.items()
               if text(tracking.get(n, {}).get("code")) == "1"}
    docs = await documents_for(pending)
    ready, skipped, already = assess(groups, tracking, docs, np_store.all_values(), scope=scope)
    skipped.update(conflicts)
    return ready, skipped, already, total


def registry_name(number, created, scope='lana'):
    d = parsed_date(created)
    if not d:
        raise RegistryError("НП не повернула коректну дату створення реєстру.")
    if scope not in ("lana", "other"):
        raise RegistryError("Невідома група реєстру.")
    prefix = "Реєстр Лана Гордійчук М.С." if scope == "lana" else "Реєстр Гордійчук М.С."
    return f"{prefix} №{number} від {d.day}.{d.month}.{d.year}"


async def create_registry(ready, scope='lana'):
    if scope not in ("lana", "other"):
        raise RegistryError("Невідома група реєстру.")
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
        name = registry_name(number, result.get("Date"), scope=scope)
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


def is_historical_status(reason):
    match = re.fullmatch(r"не очікує передачі НП \(код (\d+)\)", reason)
    # Known carrier states after handover or cancellation, not unknown codes.
    return bool(match and match.group(1) in {
        "2", "4", "5", "6", "7", "8", "9", "10", "11", "12",
        "41", "101", "102", "103", "104", "105", "106", "111", "112"
    })


async def run(preview=False, scope='lana'):
    if scope not in ('lana', 'other'):
        raise RegistryError('Невідома група реєстру.')
    if lock.locked():
        raise RegistryError("Перевірка реєстру вже виконується.")
    async with lock:
        check_read_cooldown()
        try:
            ready, skipped, already, total = await collect(scope=scope)
        except RegistryError as e:
            log.warning("Lana registry read stopped: %s", e)
            raise
        except Exception as e:
            import traceback
            frame = traceback.extract_tb(e.__traceback__)[-1]
            log.warning("Lana registry unexpected failure: %s in %s:%d", type(e).__name__, frame.name, frame.lineno)
            raise RegistryError(f"Помилка перевірки: {type(e).__name__} ({frame.name}:{frame.lineno}). Реєстр не створено.") from None
        label = "Lana" if scope == "lana" else "Дропшипери (крім Lana)"
        # Historical shipped/received shipments are not actionable here.
        # Keep unknown tracking results and ownership/description failures visible.
        skipped = {n: reason for n, reason in skipped.items()
                   if not is_historical_status(reason)}
        skipped_ttns = sum(is_ttn(n) for n in skipped)
        total = len(ready) + already + skipped_ttns
        lines = [f"{label}: перевірено {total} унікальних ТТН.",
                 f"Уже в реєстрах (серед непереданих): {already}.",
                 f"Готові до реєстру: {len(ready)}.",
                 f"Пропущено ТТН: {skipped_ttns}."]
        if len(skipped) > skipped_ttns:
            lines.append(f"Окремо: {len(skipped) - skipped_ttns} замовл. із некоректним номером ТТН.")
        if preview:
            lines.append("Попередній перегляд. Реєстр не створено.")
            lines.extend(f"{n} — готова" for n in ready)
        elif len(ready) > MAX_DOCUMENTS:
            lines.append("Понад 200 ТТН; один реєстр не створено. Потрібна ручна перевірка.")
        elif ready:
            res = await create_registry(ready, scope=scope)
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
