"""Створити накладну для вже записаного замовлення: /ttn <номер>.

Потрібно, коли НП відмовила при оформленні — через символ в описі, неоднозначне
відділення, збій зв'язку. Раніше єдиним виходом було переоформлювати замовлення
заново, і дропшипер мусив удруге вводити отримувача.

Дані беремо з таблиці замовлень, а не в дропшипера. Але в таблиці зберігаються
НАЗВИ міста й відділення, а НП для накладної потрібні довідники (Ref), тож їх
доводиться шукати за назвою — і саме тут можлива неоднозначність. Якщо місто або
відділення не знаходяться однозначно, накладну НЕ створюємо й кажемо, що саме
не вийшло: створити накладну не туди гірше, ніж не створити.
"""
import logging
import re

import article_key
import catalog
import shipment_boxes
import order_pricing

log = logging.getLogger(__name__)


class RetryError(Exception):
    """Накладну створити не можемо — з текстом причини для адміна."""


def _num(value) -> float:
    s = re.sub(r"[^\d.,-]", "", str(value or "").replace("\xa0", ""))
    s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return 0.0


def _int(value, default: int = 1) -> int:
    n = _num(value)
    return int(n) if n > 0 else default


async def find_order(order_no: str, limit: int = 200):
    """Усі рядки замовлення з таблиці. Кидає RetryError, якщо не знайдено."""
    import sheets_store
    rows, err = await sheets_store.fetch_orders(0, limit)   # 0 — без фільтра
    if err:
        raise RetryError(f"таблиця не відповіла: {err}")
    want = str(order_no).strip()
    mine = [r for r in (rows or [])
            if str(r.get("order_no") or "").strip() == want]
    if not mine:
        raise RetryError(f"замовлення №{want} не знайдено серед останніх "
                         f"{limit} рядків таблиці")
    return mine


_PLACE_TYPE = re.compile(
    r"^(місто|селище міського типу|селище|село|смт|с-ще|м|с)(?:\.\s*,?\s*|,\s*|\s+)", re.I)
_TYPE_NAMES = {"м": "місто", "с": "село", "смт": "селище міського типу", "с-ще": "селище"}


def _city_parts(label):
    value = " ".join(label.casefold().replace("’", "'").replace("ʼ", "'").split())
    prefix = _PLACE_TYPE.match(value)
    kind = ""
    if prefix:
        kind = _TYPE_NAMES.get(prefix[1], prefix[1])
        value = value[prefix.end():]
    name, *details = (part.strip() for part in value.split(","))
    return kind, name, details


def _city_matches(city, wanted):
    kind, name, details = wanted
    candidate_kind, _, _ = _city_parts(city.get("label") or "")
    if _city_parts(city["name"])[1] != name or (kind and candidate_kind and kind != candidate_kind):
        return False
    area = re.sub(r"\s+(область|обл\.?)$", "", (city.get("area") or "").casefold().strip())
    district = re.sub(r"\s+(район|р-н\.?)$", "", (city.get("region") or "").casefold().strip())
    for detail in details:
        if re.search(r"\s+(область|обл\.?)$", detail):
            if detail.rsplit(" ", 1)[0] != area:
                return False
        elif re.search(r"\s+(район|р-н\.?)$", detail):
            if detail.rsplit(" ", 1)[0] != district:
                return False
        elif not detail or detail not in (area, district):
            return False
    return True


async def _resolve_city(np, label):
    wanted = _city_parts(label)
    page = 1
    matches = {}
    suggestions = []
    while True:
        result = await np.search_city_page(wanted[1], page=page, limit=50)
        for city in result["cities"]:
            if len(suggestions) < 5:
                suggestions.append(city.get("label") or city["name"])
            if _city_matches(city, wanted):
                identity = (city.get("settlement_ref") or "", city["ref"])
                matches[identity] = city
        if not result["has_next"] or len(matches) > 1:
            break
        page += 1
    if len(matches) == 1:
        return next(iter(matches.values()))
    reason = "знайдено кілька збігів" if matches else "немає точного збігу"
    raise RetryError(f"місто «{label}»: {reason}. НП пропонує: "
                     + (", ".join(suggestions) or "нічого"))


async def resolve_destination(rows):
    """(city_ref, warehouse_ref, опис) за назвами з таблиці."""
    import novaposhta as np
    head = rows[0]
    city_name = str(head.get("city") or "").strip()
    wh_text = str(head.get("warehouse") or "").strip()
    delivery = str(head.get("delivery") or "").lower()

    if "адрес" in delivery:
        raise RetryError(
            "це замовлення з адресною доставкою, а в таблиці зберігається лише "
            "текст адреси без довідників вулиці. Таку накладну доведеться "
            "оформити вручну в кабінеті НП або переоформити замовлення в боті")
    if not city_name:
        raise RetryError("у замовленні не вказано місто")

    city = await _resolve_city(np, city_name)

    number = re.sub(r"\D", "", wh_text.split(":")[0])   # «Відділення №1: …» → 1
    if not number:
        raise RetryError(f"з тексту відділення «{wh_text}» не видно номера")
    whs = await np.cargo_warehouses(city["ref"])
    match = [w for w in whs if str(w["number"]) == number]
    if not match:
        whs = await np.all_warehouses(city["ref"])
        match = [w for w in whs if str(w["number"]) == number]
    if len(match) != 1:
        raise RetryError(f"у місті {city['name']} не знайшлося рівно одного "
                         f"відділення №{number} (знайдено {len(match)})")
    return city, match[0]


async def create_for_order(order_no: str, force: bool = False):
    """Створити накладну для замовлення. Повертає (рядки, дані ТТН).

    Рядки повертаються вже з ТТН і статусом, записаними в таблицю.
    """
    import novaposhta as np
    import orders
    import sheets_store

    rows = await find_order(order_no)
    existing = [r.get("ttn") for r in rows if str(r.get("ttn") or "").strip()]
    if existing and not force:
        raise RetryError(f"у замовлення №{order_no} вже є накладна "
                         f"{existing[0]}. Якщо це помилка й потрібна нова — "
                         f"«/ttn {order_no} force»")

    city, warehouse = await resolve_destination(rows)
    head = rows[0]

    # вага, обʼєм, місця й вартість — як при звичайному оформленні
    weight = volume = 0.0
    seats = 0
    cost = 0
    unknown = []
    packaging_items = []
    for r in rows:
        item = catalog.by_article(str(r.get("article") or ""))
        qty = _int(r.get("qty"))
        seats += qty
        cost += int(_num(r.get("price_drop")))
        if item is None:
            unknown.append(r.get("article"))
            continue
        packaging_items.append((item, qty))
    if unknown:
        raise RetryError("у каталозі немає артикулів: " + ", ".join(unknown)
                         + ". Спробуйте /reload")

    try:
        shipment = order_pricing.priced_shipment(packaging_items, order_pricing.line_values(rows))
    except shipment_boxes.PackagingError as exc:
        raise RetryError(str(exc)) from exc
    weight, volume, seats = shipment["weight"], shipment["volume"], shipment["seats"]
    for warning in shipment["warnings"]:
        log.warning("Параметри упаковки: %s", warning)

    # страхова сума — ціна продажу клієнту (одна на замовлення), не дроп-ціна
    cost = shipment["cost"]
    first = catalog.by_article(str(head.get("article") or ""))
    if len(rows) == 1:
        description = catalog.ttn_description(first,
                                              head.get("dropshipper_id"))
    else:
        pairs = [(catalog.by_article(str(r.get("article") or "")), _int(r.get("qty")))
                 for r in rows]
        description = catalog.ttn_description_multi(
            [(i, q) for i, q in pairs if i], head.get("dropshipper_id"))

    res = await np.create_ttn(
        recipient_city_ref=city["ref"],
        recipient_warehouse_ref=warehouse["ref"],
        fio=str(head.get("recipient_fio") or ""),
        phone=str(head.get("recipient_phone") or ""),
        description=description,
        cost=cost,
        weight=weight,
        volume=volume or None,
        seats=seats,
        options_seat=shipment["options_seat"],
        fallback_volume=shipment_boxes.catalog_volume(packaging_items),
        cod_amount=_num(head.get("cod_amount")),
        to_door=False,
    )

    for r in rows:
        r["ttn"] = res["ttn"]
        r["status"] = "ТТН створено"
        r["warehouse"] = warehouse["name"]
        r["city"] = city["name"]
    try:
        import novapay_receipts
        novapay_receipts.queue(rows, res)
    except Exception as exc:
        log.error("Checkbox queue failed for TTN %s: %s", res["ttn"], type(exc).__name__)
        warning = "⚠️ Checkbox: перевірте проєкт чека вручну для ТТН " + str(res["ttn"])
        for row in rows:
            row["comment"] = order_pricing.keep_comment(row.get("comment"), warning)
        res["receipt_warning"] = warning
    # запис ідемпотентний: рядки з тим самим номером і артикулом оновляться
    err = await sheets_store.push_order_rows(rows)
    if err:
        log.warning("ТТН %s створено, але в таблицю не записалось: %s",
                    res["ttn"], err)
        res["sheet_error"] = err
    return rows, res


def report(order_no: str, rows, res) -> str:
    """Текст для адміна."""
    lines = [f"✅ <b>Накладну для замовлення №{order_no} створено</b>",
             f"📦 ТТН: <code>{res['ttn']}</code>"]
    if res.get("receipt_warning"):
        lines.append(res["receipt_warning"])
    if res.get("estimated_date"):
        lines.append(f"🗓 Орієнтовна доставка: {res['estimated_date']}")
    if len(rows) > 1:
        lines.append(f"Позицій: {len(rows)}")
    for r in rows:
        lines.append(f"🌲 {r.get('product', '')} — {r.get('size', '')} × "
                     f"{r.get('qty', '')}")
    lines.append(f"📍 {rows[0].get('city', '')}, {rows[0].get('warehouse', '')}")
    if res.get("sheet_error"):
        lines.append(f"\n⚠️ У таблицю не записалось: {res['sheet_error']}\n"
                     "ТТН уже існує — впишіть номер у таблицю вручну, "
                     "щоб бот не створив другу.")
    return "\n".join(lines)
