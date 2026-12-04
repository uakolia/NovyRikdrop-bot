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
    db.execute("CREATE TABLE IF NOT EXISTS newly_issued_waybills (ttn TEXT PRIMARY KEY)")
    db.execute("CREATE TABLE IF NOT EXISTS checkbox_diagnostics (ttn TEXT PRIMARY KEY, detail TEXT NOT NULL)")
    return db


def queue(rows, shipment):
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
        # Only a new insert from a successful TTN creation may enroll a shipment.
        if inserted:
            db.execute("INSERT OR IGNORE INTO newly_issued_waybills VALUES (?)", (ttn,))


def checkbox_payload(raw):
    payload = json.loads(raw)
    body = payload["receipt_body"]
    body["delivery"] = {}
    for item in body["goods"]:
        item["is_return"] = False
    return payload


async def checkbox_request(method, path, headers, **kwargs):
    from http_client import session
    async with session().request(method, API + path, headers=headers, **kwargs) as response:
        response.raise_for_status()
        return await response.json()


async def cashier_login():
    headers = {"X-License-Key": os.environ["CHECKBOX_LICENSE_KEY"],
               "X-Client-Name": "NovyRikdrop", "X-Client-Version": "1.0"}
    result = await checkbox_request("POST", "/cashier/signinPinCode", headers,
                                    json={"pin_code": os.environ["CHECKBOX_CASHIER_PIN"]})
    headers["Authorization"] = "Bearer " + result["access_token"]
    return headers


async def process(bot, shifts):
    from http_client import session
    import config
    with closing(database()) as db:
        row = db.execute("SELECT ttn, payload FROM drafts WHERE ttn IN (SELECT ttn FROM newly_issued_waybills) AND state='pending' ORDER BY rowid LIMIT 1").fetchone()
        demand = row is not None or db.execute("""
            SELECT 1 FROM drafts JOIN newly_issued_waybills USING(ttn)
            WHERE state='linked' LIMIT 1""").fetchone() is not None
        ready = await shifts.check(db, demand, cashier_login, checkbox_request)
        if not ready:
            row = None
        delivery = db.execute("""SELECT d.ttn, d.payload, d.provider_id, d.state FROM drafts d
            LEFT JOIN delivery_checks c ON c.ttn=d.ttn WHERE state IN ('sms_submitted','linked')
            AND d.ttn IN (SELECT ttn FROM newly_issued_waybills)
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
        headers = shifts.headers
        if not row:
            from receipt_delivery import send_ready
            await send_ready(db, headers, delivery[:3])
            return True
        ttn, payload = row
        provider_payload = checkbox_payload(payload)
        with db:
            if not db.execute("UPDATE drafts SET state='sending' WHERE ttn=? AND state='pending'", (ttn,)).rowcount:
                return True
        detail = "Не отримано відповіді на запит до Checkbox."
        try:
            async with session().post(f"{API}/ettn", headers=headers, json=provider_payload) as response:
                detail = f"Checkbox відповів HTTP {response.status}."
                response.raise_for_status()
                detail += " Відповідь не вдалося прочитати."
                result = await response.json()
            mismatch = []
            if not isinstance(result, dict):
                raise ValueError("Checkbox: unexpected response")
            if str(result.get("ettnNumber")) != ttn:
                mismatch.append("номер ТТН")
            if not result.get("id"):
                mismatch.append("ID проєкту")
            if result.get("totalSum") != provider_payload["receipt_body"]["payments"][0]["value"]:
                mismatch.append("сума")
            if mismatch:
                detail = "У відповіді Checkbox не підтверджено: " + ", ".join(mismatch) + "."
                raise ValueError("Checkbox: mismatched draft")
        except Exception:
            with db:
                db.execute("INSERT OR REPLACE INTO checkbox_diagnostics VALUES (?, ?)", (ttn, detail))
            log.warning("Checkbox ETTN %s: %s", ttn, detail)
            raise
        with db:
            db.execute("UPDATE drafts SET state='linked', provider_id=? WHERE ttn=?", (result["id"], ttn))
    return True


async def run(bot):
    import config
    from checkbox_shifts import ShiftManager
    shifts = ShiftManager()
    while True:
        try:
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
                    "SELECT ttn, state FROM drafts WHERE ttn IN (SELECT ttn FROM newly_issued_waybills) AND state IN (?, ?, ?, ?, ?)", tuple(reasons)
                ).fetchall():
                    if config.ADMIN_CHAT_ID:
                        diagnostic = db.execute("SELECT detail FROM checkbox_diagnostics WHERE ttn=?", (ttn,)).fetchone()
                        reason = diagnostic[0] if state == "sending" and diagnostic else reasons[state]
                        await bot.send_message(config.ADMIN_CHAT_ID,
                            f"⚠️ ТТН {ttn}: {reason} Автоповтор призупинено.")
                        with db:
                            db.execute("UPDATE drafts SET state='review' WHERE ttn=? AND state=?", (ttn, state))
            busy = await process(bot, shifts)
            await asyncio.sleep(1 if busy else 15)
        except Exception as exc:
            log.warning("NovaPay receipt worker: %s (HTTP %s)", type(exc).__name__, getattr(exc, "status", "—"))
            await asyncio.sleep(60)
