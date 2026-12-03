"""Клієнт API Нової Пошти: міста, вантажні відділення, створення ТТН."""
import asyncio
import np_directory
import re

import aiohttp

import config
import http_client
import perf

API_URL = "https://api.novaposhta.ua/v2.0/json/"

# типи відділень НП
TYPE_CARGO = "9a68df70-0267-42a8-bb5c-37f427e36ee4"      # вантажне відділення
TYPE_POSTOMAT = "f9316480-5f2d-425d-bc2c-ac7cd29decf0"   # поштомат


class NPError(Exception):
    pass


# Нова Пошта відхиляє опис із «чужими» символами: на «Віночок Грейс Ø45 см
# (WR-Gr-Сr6/7-d Ø45)» вона відповіла «Description is not valid». Тому перед
# відправкою опис чистимо: Ø → d, довгі тире й лапки → звичайні, решту
# несподіваного прибираємо. Артикул у таблиці та в прайсі лишається як є —
# правимо тільки те, що їде в накладну.
_NP_REPLACE = {
    "Ø": "d", "ø": "d", "⌀": "d", "Ø": "d",
    "×": "x", "х": "х",
    "–": "-", "—": "-", "‑": "-",
    "’": "'", "‘": "'", "«": '"', "»": '"', "“": '"', "”": '"',
    " ": " ", " ": " ", "​": "",
}
_NP_ALLOWED = re.compile(r"[^0-9A-Za-zА-Яа-яЁёІіЇїЄєҐґ'\"() ./,+-]")


def safe_description(text: str, limit: int = 100) -> str:
    """Опис, який НП точно приймає. Зміст лишається читним для людини."""
    out = str(text or "")
    for bad, good in _NP_REPLACE.items():
        out = out.replace(bad, good)
    out = _NP_ALLOWED.sub(" ", out)
    out = re.sub(r"d\s+d(?=\d)", "d", out)      # «-d d45» → «-d 45»
    out = re.sub(r"\s+", " ", out).strip(" -,.")
    return out[:limit]


async def _call(model, method, props, api_key: str | None = None):
    import np_store
    key = api_key or np_store.get("api_key")
    if not key:
        raise NPError("не задано API-ключ Нової Пошти — адмін: команда /np_setup")
    payload = {
        "apiKey": key,
        "modelName": model,
        "calledMethod": method,
        "methodProperties": props,
    }
    try:
        async with perf.timed(f"НП {model}.{method}"):
            s = http_client.session()
            async with s.post(API_URL, json=payload,
                              timeout=aiohttp.ClientTimeout(total=30)) as r:
                if r.status == 429:
                    raise NPError("Too many requests")
                if r.status >= 500:
                    raise NPError("Сервіс Нової Пошти тимчасово недоступний")
                data = await r.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
        raise NPError("Не вдалося отримати відповідь Нової Пошти") from exc
    if not data.get("success"):
        errs = data.get("errors") or data.get("warnings") or ["невідома помилка НП"]
        raise NPError("; ".join(str(e) for e in errs))
    return data["data"]


CITY_SEARCH_PAGE_SIZE = 8


async def search_city_page(query: str, page: int = 1,
                           limit: int = CITY_SEARCH_PAGE_SIZE) -> dict:
    """Пошук ВСІХ населених пунктів НП (міста, села, селища) із пагінацією.

    searchSettlements повертає індивідуальний населений пункт у SettlementRef,
    але для CityRecipient / getWarehouses потрібен саме DeliveryCity.
    """
    query = (query or "").strip()
    page = max(1, int(page))
    limit = max(1, min(int(limit), 50))
    if len(query) < 2:
        return {"cities": [], "page": page, "total": 0, "has_next": False}

    cached = np_directory.cities(query, page, limit)
    if cached is not None:
        return cached

    data = await _call("Address", "searchSettlements",
                       {"CityName": query, "Page": str(page), "Limit": str(limit)})
    result = (data[0] if isinstance(data, list) and data
              else data if isinstance(data, dict) else {})
    addresses = result.get("Addresses") or []
    cities = []
    for place in addresses:
        city_ref = place.get("DeliveryCity")
        name = (place.get("MainDescription") or "").strip()
        if not city_ref or not name:
            # Немає реального адресата для ТТН / відділень.
            continue
        area = (place.get("Area") or "").strip()
        region = (place.get("Region") or "").strip()
        label = (place.get("Present") or "").strip()
        if not label:
            label = ", ".join(p for p in (
                (place.get("SettlementTypeCode") or "") + " " + name,
                region + " р-н" if region else "",
                area + " обл." if area else "",
            ) if p.strip())
        cities.append({
            "ref": city_ref, "name": name, "label": label,
            "area": area, "region": region,
            "settlement_ref": place.get("SettlementRef") or place.get("Ref") or "",
        })
    try:
        total = int(result.get("TotalCount") or 0)
    except (TypeError, ValueError):
        total = 0
    return {
        "cities": cities, "page": page, "total": total,
        "has_next": (page * limit < total if total else len(addresses) == limit),
    }


async def search_cities(query: str, limit: int = CITY_SEARCH_PAGE_SIZE):
    """Сумісність зі старими викликами; для всіх результатів використовуйте page."""
    return (await search_city_page(query, limit=limit))["cities"]


async def _get_warehouses(city_ref: str, api_key: str | None = None):
    """НП може повертати лише перші 500 відділень, тому читаємо всі сторінки."""
    found, seen = [], set()
    for page in range(1, 101):
        if page > 1:
            await asyncio.sleep(1)
        rows = await _call("Address", "getWarehouses",
                           {"CityRef": city_ref, "Page": str(page), "Limit": "500"},
                           api_key=api_key)
        fresh = [w for w in rows if w.get("Ref") and w["Ref"] not in seen]
        found.extend(fresh)
        seen.update(w["Ref"] for w in fresh)
        if len(rows) < 500 or not fresh:
            return found
    raise NPError("Нова Пошта повернула понад 50 000 відділень: уточніть місто")


async def cargo_warehouses(city_ref: str, min_weight: float | None = None):
    """Вантажні відділення міста (приймають > min_weight кг)."""
    min_w = min_weight if min_weight is not None else config.NP_MIN_WAREHOUSE_WEIGHT
    data = await _get_warehouses(city_ref)
    result = [office for w in data if (office := format_office(w, min_w))]
    result.sort(key=lambda x: (not x["cargo"], _num_key(x["number"])))
    return result


def format_office(w, min_w):
    def _f(v):
        try:
            return float(v or 0)
        except (TypeError, ValueError):
            return 0.0

    if w.get("TypeOfWarehouse") == TYPE_POSTOMAT:
        return None
    # беремо найбільший із двох лімітів НП: на одне місце і на відправлення
    max_w = max(_f(w.get("PlaceMaxWeightAllowed")),
                _f(w.get("TotalMaxWeightAllowed")))
    is_cargo = w.get("TypeOfWarehouse") == TYPE_CARGO
    # 0 у НП означає «без обмежень»; підходить: вантажне, без обмежень,
    # або з лімітом понад min_w кг
    if is_cargo or max_w == 0 or max_w > min_w:
        return {
            "ref": w["Ref"],
            "number": w.get("Number", ""),
            "name": w.get("Description", ""),
            "max_weight": max_w,
            "cargo": is_cargo,
        }


async def city_warehouses(city_ref: str, *, refresh=False):
    """ВСІ відділення міста, вантажні першими.

    Раніше в боті був лише вибір вантажних (понад 30 кг): велика ялинка в
    звичайне відділення не влазить. Але в прайсі є й дрібниця — ікебани,
    віночки, настінні ялинки, — для якої вантажне не потрібне, а дропшипер
    через це не міг оформити доставку в найближче відділення клієнта.

    Поштомати не показуємо: ялинка чи ікебана в комірку не влізає фізично,
    і НП таку накладну або не створить, або не приймуть на відправці.

    Вантажні йдуть першими й позначені в клавіатурі (🏗 проти 🏢), у підписі
    видно ліміт ваги — рішення лишається за дропшипером.
    """
    if refresh:
        return await np_directory.refresh_city(city_ref)
    rows = np_directory.warehouses(city_ref)
    if rows is not None:
        return sorted(rows, key=lambda x: (not x["cargo"], _num_key(x["number"])))
    return await cargo_warehouses(city_ref, min_weight=0)


def _num_key(n):
    try:
        return int(re.sub(r"\D", "", str(n)) or 0)
    except ValueError:
        return 0


def split_fio(fio: str):
    """'Прізвище Ім'я По-батькові' -> (last, first, middle)"""
    parts = fio.split()
    last = parts[0] if parts else ""
    first = parts[1] if len(parts) > 1 else ""
    middle = " ".join(parts[2:]) if len(parts) > 2 else ""
    return last, first, middle


async def create_recipient(fio: str, phone: str):
    """Створити контрагента-отримувача (приватна особа). Повертає (ref, contact_ref)."""
    last, first, middle = split_fio(fio)
    data = await _call("Counterparty", "save", {
        "FirstName": first, "MiddleName": middle, "LastName": last,
        "Phone": phone,
        "CounterpartyType": "PrivatePerson",
        "CounterpartyProperty": "Recipient",
    })
    cp = data[0]
    contact_ref = cp["ContactPerson"]["data"][0]["Ref"]
    return cp["Ref"], contact_ref


async def get_sender_info(api_key: str):
    """Для /np_setup: контрагент-відправник і контактна особа за ключем.

    Повертає {sender_ref, sender_name, contact_ref, contact_name, phone}.
    """
    senders = await _call("Counterparty", "getCounterparties",
                          {"CounterpartyProperty": "Sender", "Page": "1"},
                          api_key=api_key)
    if not senders:
        raise NPError("у цьому кабінеті немає контрагента-відправника")
    sender = senders[0]
    contacts = await _call("Counterparty", "getCounterpartyContactPersons",
                           {"Ref": sender["Ref"], "Page": "1"}, api_key=api_key)
    if not contacts:
        raise NPError("у відправника немає контактної особи")
    contact = contacts[0]
    return {
        "sender_ref": sender["Ref"],
        "sender_name": sender.get("Description", ""),
        "contact_ref": contact["Ref"],
        "contact_name": contact.get("Description", ""),
        "phone": contact.get("Phones", "") or "",
    }


async def all_warehouses(city_ref: str, api_key: str | None = None):
    """Всі відділення міста (для вибору звідки відправляєте)."""
    data = await _get_warehouses(city_ref, api_key=api_key)
    return [{"ref": w["Ref"], "name": w.get("Description", ""),
             "number": w.get("Number", "")}
            for w in data if w.get("TypeOfWarehouse") != TYPE_POSTOMAT]


async def search_streets(city_ref: str, query: str, limit: int = 10):
    """Пошук вулиць у місті. Повертає [{ref, name, type}]."""
    data = await _call("Address", "getStreet",
                       {"CityRef": city_ref, "FindByString": query.strip(),
                        "Limit": str(limit)})
    return [{"ref": s["Ref"], "name": s.get("Description", ""),
             "type": s.get("StreetsTypeDescription", "")} for s in data]


async def create_address(counterparty_ref: str, street_ref: str,
                         building: str, flat: str = ""):
    """Створити адресу отримувача. Повертає Ref адреси."""
    props = {"CounterpartyRef": counterparty_ref, "StreetRef": street_ref,
             "BuildingNumber": building}
    if flat:
        props["Flat"] = flat
    data = await _call("Address", "save", props)
    return data[0]["Ref"]


async def create_ttn(*, recipient_city_ref: str, recipient_warehouse_ref: str,
                     fio: str, phone: str, description: str, cost: float,
                     weight: float, volume: float | None, seats: int = 1,
                     cod_amount: float = 0, to_door: bool = False,
                     street_ref: str = "", building: str = "", flat: str = "",
                     options_seat: list[dict] | None = None,
                      fallback_volume: float | None = None):
    """Створити ТТН. cod_amount > 0 додає «Контроль оплати» на цю суму.

    Повертає {ttn, ref, cost_delivery, estimated_date}.
    """
    if not options_seat:
        raise NPError("Немає індивідуальних параметрів коробок; ТТН не створено")
    if any("cost" in p for p in options_seat):
        try:
            values = [int(p["cost"]) for p in options_seat]
        except (KeyError, TypeError, ValueError) as exc:
            raise NPError("Некоректна оголошена вартість місць") from exc
        if any(v <= 0 for v in values) or sum(values) != int(cost):
            raise NPError("Сума вартості місць не відповідає сумі замовлення")
    import np_store
    if not np_store.is_ready():
        raise NPError("відправника не налаштовано — адмін: команда /np_setup")
    s = np_store.all_values()

    recipient_ref, recipient_contact = await create_recipient(fio, phone)

    if to_door:
        address_ref = await create_address(recipient_ref, street_ref,
                                           building, flat)
        service_type = "WarehouseDoors"
    else:
        address_ref = recipient_warehouse_ref
        service_type = "WarehouseWarehouse"

    props = {
        "PayerType": config.NP_PAYER_TYPE,
        "PaymentMethod": "Cash",
        # дата відправлення — у поясі таблиці: під UTC контейнер після
        # опівночі поставив би вчорашню дату, і НП таку ТТН не прийняла б
        "DateTime": config.now().strftime("%d.%m.%Y"),
        "CargoType": "Cargo",
        "Weight": str(round(max(weight, 0.5), 1)),
        "SeatsAmount": str(seats),
        "ServiceType": service_type,
        "Description": safe_description(description),
        # те саме дублюємо в «Додаткову інформацію про відправлення»: на
        # паперовій накладній це окреме поле, і склад шукає ялинку саме там
        "AdditionalInformation": safe_description(description),
        "Cost": str(int(cost)),
        "CitySender": s["city_ref"],
        "Sender": s["sender_ref"],
        "SenderAddress": s["warehouse_ref"],
        "ContactSender": s["contact_ref"],
        "SendersPhone": s["phone"],
        "CityRecipient": recipient_city_ref,
        "Recipient": recipient_ref,
        "RecipientAddress": address_ref,
        "ContactRecipient": recipient_contact,
        "RecipientsPhone": phone,
    }
    props["OptionsSeat"] = options_seat
    props["SeatsAmount"] = str(len(options_seat))
    props["Weight"] = str(round(sum(float(p["weight"]) for p in options_seat), 2))
    props["VolumeGeneral"] = str(sum(float(p["volumetricVolume"]) for p in options_seat))
    # Контроль оплати: клієнт платить суму у відділенні, НП переказує на IBAN
    if cod_amount and config.NP_PAYMENT_CONTROL:
        props["AfterpaymentOnGoodsCost"] = str(int(cod_amount))
    try:
        data = await _call("InternetDocument", "save", props)
    except NPError as exc:
        # Only an explicit recipient dimension rejection is safe to retry.
        # Carrier-approved aggregate mode: no fabricated dimensions.
        import math
        if (to_door or not fallback_volume or not math.isfinite(fallback_volume)
                or fallback_volume <= 0 or not re.fullmatch(
                    r"Recipient Warehouse max allowed (?:Height|Width|Length) is \d+(?:[.,]\d+)?",
                    str(exc).strip(), re.I)):
            raise
        retry = dict(props)
        retry.pop("OptionsSeat")
        retry["VolumeGeneral"] = str(fallback_volume)
        data = await _call("InternetDocument", "save", retry)
    doc = data[0]
    return {
        "ttn": doc.get("IntDocNumber"),
        "ref": doc.get("Ref"),
        "payment_control": int(props.get("AfterpaymentOnGoodsCost", 0)),
        "sender_phone": s["phone"],
        "cost_delivery": doc.get("CostOnSite"),
        "estimated_date": doc.get("EstimatedDeliveryDate"),
    }
