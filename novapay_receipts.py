"""Queue Checkbox delivery drafts only for payment control on an issued waybill."""
import asyncio
from contextlib import closing
from decimal import Decimal
import time
import json
import logging
import os
import sqlite3
from uuid import NAMESPACE_URL, uuid5

import order_pricing

log = logging.getLogger(__name__)
API = "https://api.checkbox.ua/api/v1"


def draft(rows, shipment):
    kopecks = Decimal(str(shipment["payment_control"])) * 100
    if kopecks <= 0 or kopecks != kopecks.to_integral_value():
        raise ValueError("Некоректна сума контролю оплати")
    amount = int(kopecks)
    ttn = str(shipment["ttn"])
    shares = order_pricing.allocate(amount, order_pricing.line_values(rows))
    goods = []
    for row, share in zip(rows, shares):
        qty = int(row["qty"])
        unit, extra = divmod(share, qty)
        if unit <= 0:
            raise ValueError("Контроль оплати замалий для кількості товарів")
        for price, count in ((unit, qty - extra), (unit + 1, extra)):
            if count:
                good = {"code": row["article"], "name": f"{row['product']} {row['size']}".strip(),
                        "price": price}
                if os.getenv("CHECKBOX_TAX_CODE"):
                    good["tax"] = [int(os.environ["CHECKBOX_TAX_CODE"])]
                goods.append({"good": good, "quantity": count * 1000})
    phone = str(rows[0]["recipient_phone"]).lstrip("+")
    return {"provider": "novapost", "senderPhone": str(shipment["sender_phone"]).lstrip("+"),
            "receipt_body": {"id": str(uuid5(NAMESPACE_URL, "novapay:" + ttn)),
                             "goods": goods, "rounding": True, "delivery": {"phone": phone},
                             "payments": [{"type": "ETTN", "label": "Експрес-накладна",
                                           "value": amount, "ettn": ttn}]}}


def database():
    from order_storage import db_path
    db = sqlite3.connect(db_path("novapay-receipts.sqlite3"))
    db.execute("""CREATE TABLE IF NOT EXISTS drafts (
        ttn TEXT PRIMARY KEY, order_no TEXT UNIQUE, payload TEXT, state TEXT, provider_id TEXT)""")
    db.execute("CREATE TABLE IF NOT EXISTS delivery_checks (ttn TEXT PRIMARY KEY, checked INTEGER)")
    db.execute("CREATE TABLE IF NOT EXISTS sms_messages (ttn TEXT PRIMARY KEY, message_id TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS unclaimed_waybills (ttn TEXT PRIMARY KEY)")
    return db


def queue(rows, shipment, *, observed_unclaimed=False):
    if not shipment.get("payment_control"):
        return
    ttn = str(shipment["ttn"] or "")
    if not ttn.isdigit():
        raise ValueError("Немає номера ТТН для Checkbox")
    payload = json.dumps(draft(rows, shipment), ensure_ascii=False)
    with closing(database()) as db, db:
        inserted = db.execute("INSERT INTO drafts VALUES (?, ?, ?, 'pending', NULL) ON CONFLICT(ttn) DO NOTHING",
                   (ttn, str(rows[0]["order_no"]), payload)).rowcount
        old = db.execute("SELECT payload FROM drafts WHERE ttn=?", (ttn,)).fetchone()[0]
        if old != payload:
            raise ValueError("Змінено дані ТТН, перевірте проєкт чека")
        # Freshly issued waybill, or a positive pre-pickup carrier observation.
        if inserted or observed_unclaimed:
            db.execute("INSERT OR IGNORE INTO unclaimed_waybills VALUES (?)", (ttn,))


def checkbox_payload(raw):
    payload = json.loads(raw)
    body = payload["receipt_body"]
    body["delivery"] = {}
    for item in body["goods"]:
        item["is_return"] = False
    return payload


async def process(bot):
    from http_client import session
    import config
    with closing(database()) as db:
        row = db.execute("SELECT ttn, payload FROM drafts WHERE ttn IN (SELECT ttn FROM unclaimed_waybills) AND state='pending' ORDER BY rowid LIMIT 1").fetchone()
        delivery = db.execute("""SELECT d.ttn, d.payload, d.provider_id, d.state FROM drafts d
            LEFT JOIN delivery_checks c ON c.ttn=d.ttn WHERE (state='sms_submitted' OR
                (state='linked' AND d.ttn IN (SELECT ttn FROM unclaimed_waybills)))
            AND coalesce(c.checked,0) < ? ORDER BY coalesce(c.checked,0) LIMIT 1""",
            (int(time.time())-300,)).fetchone()
        if not row and not delivery:
            return False
        if not row:
            with db:
                db.execute("INSERT OR REPLACE INTO delivery_checks VALUES (?,?)", (delivery[0],int(time.time())))
            if delivery[3] == "sms_submitted":
                from receipt_delivery import check_sms
                await check_sms(db, delivery[0])
                return True
        if delivery and not row:
            from receipt_delivery import claimed
            if not await claimed(db, delivery[0], json.loads(delivery[1])["senderPhone"]):
                return True
        headers = {"X-License-Key": os.environ["CHECKBOX_LICENSE_KEY"],
                   "X-Client-Name": "NovyRikdrop", "X-Client-Version": "1.0"}
        async with session().post(f"{API}/cashier/signinPinCode", headers=headers,
                                  json={"pin_code": os.environ["CHECKBOX_CASHIER_PIN"]}) as response:
            response.raise_for_status()
            headers["Authorization"] = "Bearer " + (await response.json())["access_token"]
        if not row:
            from receipt_delivery import send_ready
            await send_ready(db, headers, delivery[:3])
            return True
        ttn, payload = row
        provider_payload = checkbox_payload(payload)
        with db:
            if not db.execute("UPDATE drafts SET state='sending' WHERE ttn=? AND state='pending'", (ttn,)).rowcount:
                return True
        async with session().post(f"{API}/ettn", headers=headers, json=provider_payload) as response:
            if response.status >= 400:
                log.warning("Checkbox ETTN %s: HTTP %s", ttn, response.status)
                if response.status == 422:
                    with db:
                        db.execute("UPDATE drafts SET state='validation_failed' WHERE ttn=?", (ttn,))
            response.raise_for_status()
            result = await response.json()
        if str(result.get("ettnNumber")) != ttn or not result.get("id") or result.get("totalSum") != json.loads(payload)["receipt_body"]["payments"][0]["value"]:
            raise ValueError("Checkbox не підтвердив номер ТТН і суму")
        with db:
            db.execute("UPDATE drafts SET state='linked', provider_id=? WHERE ttn=?", (result["id"], ttn))
    return True


async def run(bot):
    import config
    from receipt_delivery import include_outstanding
    next_scan = 0
    while True:
        try:
            if time.monotonic() >= next_scan:
                next_scan = time.monotonic() + 1800
                try:
                    await include_outstanding()
                except Exception as exc:
                    log.warning("Outstanding NovaPay scan: %s", type(exc).__name__)
            with closing(database()) as db:
                # An interrupted/ambiguous POST must be reconciled before any repeat.
                reasons = {
                    "sending": "Checkbox: створення проєкту чека не підтверджено.",
                    "validation_failed": "Checkbox відхилив дані проєкту чека (HTTP 422).",
                    "viber_sending": "Відправлення через Viber не підтверджено.",
                    "sms_sending": "SMS Club: прийняття SMS не підтверджено.",
                    "sms_failed": "SMS Club повідомив про невдалу доставку SMS.",
                }
                for ttn, state in db.execute(
                    "SELECT ttn, state FROM drafts WHERE state IN (?, ?, ?, ?, ?)", tuple(reasons)
                ).fetchall():
                    if config.ADMIN_CHAT_ID:
                        await bot.send_message(config.ADMIN_CHAT_ID,
                            f"⚠️ ТТН {ttn}: {reasons[state]} Автоповтор призупинено.")
                        with db:
                            db.execute("UPDATE drafts SET state='review' WHERE ttn=? AND state=?", (ttn, state))
            busy = await process(bot)
            await asyncio.sleep(1 if busy else 15)
        except Exception as exc:
            log.warning("NovaPay receipt worker: %s", type(exc).__name__)
            await asyncio.sleep(60)
