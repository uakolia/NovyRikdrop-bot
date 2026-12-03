"""Prepare outstanding NovaPay waybills and send issued receipts via SMS Club."""
from collections import defaultdict
from contextlib import closing
from decimal import Decimal
import os
from uuid import UUID
from urllib.parse import quote
import re

import novapay_receipts as nr


async def include_outstanding():
    import catalog
    import novaposhta
    import np_store
    import sheets_store
    rows, err = await sheets_store.fetch_orders(0, 1000000)
    if err:
        raise RuntimeError("Не вдалося прочитати замовлення")
    orders = defaultdict(list)
    with closing(nr.database()) as db:
        known = {r[0] for r in db.execute("SELECT ttn FROM drafts")}
    for row in rows:
        ttn = str(row.get("ttn") or "").strip()
        if ttn.isdigit() and len(ttn) == 14 and ttn not in known:
            orders[ttn].append(row)
    sender = np_store.get("phone")
    numbers = list(orders)
    for offset in range(0, len(numbers), 100):
        docs = [{"DocumentNumber": n, "Phone": sender} for n in numbers[offset:offset+100]]
        tracking = await novaposhta._call("TrackingDocument", "getStatusDocuments", {"Documents": docs})
        for entry in tracking:
            ttn = str(entry.get("Number", ""))
            if ttn not in orders or str(entry.get("StatusCode")) not in {"1","4","5","6","7","8"}:
                continue
            amount = Decimal(str(entry.get("AfterpaymentOnGoodsCost") or 0))
            if amount <= 0:
                continue
            group = orders[ttn]
            if not any("ялинк" in catalog.category_of({"article":str(r.get("article") or ""), "model_ua":str(r.get("product") or "")}).lower() for r in group):
                continue
            if len({str(r["order_no"]) for r in group}) != 1:
                nr.log.warning("Conflicting order numbers for TTN %s", ttn)
                continue
            try:
                nr.queue(group, {"ttn":ttn, "sender_phone":sender,"payment_control":amount})
            except Exception:
                nr.log.exception("Перевірте проєкт чека для ТТН %s", ttn)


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
    token = os.environ["SMSCLUB_VIBER_TOKEN"]
    phone = payload["receipt_body"]["delivery"]["phone"]
    if not re.fullmatch(r"380[0-9]{9}", phone):
        raise ValueError("Перевірте номер покупця")
    fiscal_url = "https://check.checkbox.ua/" + quote(str(receipt["fiscal_code"]), safe="")
    message = {"sender":os.environ["SMSCLUB_VIBER_SENDER"], "phones":[phone],
               "message":"Дякуємо за покупку! Ваш фіскальний чек за ялинку доступний за посиланням.",
               "button_txt":"Відкрити чек", "button_url":fiscal_url}
    with db:
        if not db.execute("UPDATE drafts SET state='viber_sending' WHERE ttn=? AND state='linked'", (ttn,)).rowcount:
            return
    async with session().post("https://im.smsclub.mobi/vibers/send",headers={"Authorization":f"Bearer {token}"},json=message) as response:
        response.raise_for_status()
        answer = await response.json()
    if not answer or not isinstance(answer, dict) or answer.get("errors") or answer.get("error"):
        raise ValueError("Перевірте відповідь SMS Club")
    with db:
        db.execute("UPDATE drafts SET state='viber_submitted' WHERE ttn=?", (ttn,))
