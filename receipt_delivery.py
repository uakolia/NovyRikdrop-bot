"""Send eligible issued NovaPay receipts via SMS Club."""
from datetime import datetime
from zoneinfo import ZoneInfo
import os
from uuid import UUID
from urllib.parse import quote
import re

import novapay_receipts as nr




KYIV = ZoneInfo("Europe/Kyiv")
FIRST_PICKUP = datetime(2026, 12, 4, tzinfo=KYIV)


def eligible_pickup_time(raw, now):
    if not isinstance(raw, str) or not raw.strip():
        return False
    raw = raw.strip()
    try:
        pickup = datetime.fromisoformat(raw)
    except ValueError:
        for fmt in ("%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M", "%d.%m.%Y"):
            try:
                pickup = datetime.strptime(raw, fmt)
                break
            except ValueError:
                continue
        else:
            return False
    if pickup.tzinfo is None:
        pickup = pickup.replace(tzinfo=KYIV)
    return FIRST_PICKUP <= pickup <= now


async def claimed(db, ttn, sender):
    import np_tracking
    data = await np_tracking.fetch_statuses([{"ttn": ttn, "phone": sender}])
    code = data.get(ttn, {}).get("code")
    if code in np_tracking.REFUSAL_CODES | np_tracking.DEAD_CODES:
        with db:
            db.execute("UPDATE drafts SET state='closed' WHERE ttn=? AND state='linked'", (ttn,))
    return code in np_tracking.RECEIVED_CODES and eligible_pickup_time(
        data[ttn].get("pickup_time"), datetime.now(KYIV)
    )


async def send_ready(db, headers, row):
    from http_client import session
    import json
    ttn, raw, provider_id = row
    payload = json.loads(raw)
    async with session().get(f"{nr.API}/ettn/{provider_id}", headers=headers) as response:
        response.raise_for_status()
        waybill = await response.json()
    if str(waybill.get("ettnNumber")) != ttn:
        raise ValueError("Невідповідність ТТН")
    if str(waybill.get("status")).lower() in {"cancelled","returned"}:
        with db:
            db.execute("UPDATE drafts SET state='closed' WHERE ttn=?", (ttn,))
        return
    rid = waybill.get("receiptId")
    if not rid:
        return
    receipt_id = str(UUID(rid))
    async with session().get(f"{nr.API}/receipts/{receipt_id}", headers=headers) as response:
        if response.status == 404:
            return
        response.raise_for_status()
        receipt = await response.json()
    expected = payload["receipt_body"]["payments"][0]["value"]
    if receipt.get("status") != "DONE" or not receipt.get("fiscal_code"):
        return
    if receipt.get("total_sum") != expected or receipt.get("id") != receipt_id:
        raise ValueError("Невідповідність фіскального чека")
    token = os.environ["SMSCLUB_SMS_TOKEN"]
    phone = payload["receipt_body"]["delivery"]["phone"]
    carrier_phone = str(waybill.get("recipientPhone") or "").strip().lstrip("+")
    if carrier_phone != phone:
        raise ValueError("Номер отримувача експрес-накладної не збігається із замовленням")
    if not re.fullmatch(r"380[0-9]{9}", phone):
        raise ValueError("Перевірте номер покупця")
    fiscal_url = "https://check.checkbox.ua/" + quote(str(receipt["fiscal_code"]), safe="")
    message = {"src_addr": os.environ["SMSCLUB_SMS_SENDER"], "phone": [phone],
               "message": f"Ваш фіскальний чек: {fiscal_url}"}
    if not await claimed(db, ttn, payload["senderPhone"]):
        return
    with db:
        if not db.execute("UPDATE drafts SET state='sms_sending' WHERE ttn=? AND state='linked'", (ttn,)).rowcount:
            return
    answer = await sms_request("send", message, token)
    info = answer.get("success_request", {}).get("info", {})
    ids = [str(key) for key, number in info.items() if str(number) == phone] if isinstance(info, dict) else []
    if len(ids) != 1 or not ids[0].isdigit():
        raise ValueError("SMS Club не підтвердив прийняття SMS")
    with db:
        db.execute("INSERT INTO sms_messages VALUES (?, ?)", (ttn, ids[0]))
        db.execute("UPDATE drafts SET state='sms_submitted' WHERE ttn=?", (ttn,))


async def sms_request(action, data, token):
    from http_client import session
    async with session().post(f"https://im.smsclub.mobi/sms/{action}",
                              headers={"Authorization": f"Bearer {token}"}, json=data) as response:
        response.raise_for_status()
        return await response.json()


async def check_sms(db, ttn):
    message_id = db.execute("SELECT message_id FROM sms_messages WHERE ttn=?", (ttn,)).fetchone()[0]
    answer = await sms_request("status", {"id_sms": [message_id]}, os.environ["SMSCLUB_SMS_TOKEN"])
    status = answer.get("success_request", {}).get("info", {}).get(message_id)
    if status == "DELIVRD":
        with db:
            db.execute("UPDATE drafts SET state='sms_delivered' WHERE ttn=?", (ttn,))
    elif status in {"UNDELIV", "EXPIRED", "REJECTD"}:
        with db:
            db.execute("UPDATE drafts SET state='sms_failed' WHERE ttn=?", (ttn,))
