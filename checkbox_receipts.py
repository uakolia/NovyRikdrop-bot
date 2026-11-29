"""Checkbox transport for a verified, fully paid, single-settlement retail sale."""
import re
from uuid import UUID, uuid5

from http_client import session


def sale_payload(*, register_id, order_no, phone, goods, gross_kopecks,
                 seller, partner_answer, paid_in_full):
    """goods contains Checkbox item codes, names, unit prices (kopecks) and unit counts."""
    if seller != "supplier" or partner_answer != "no" or paid_in_full is not True:
        raise ValueError("Receipt issuer or full settlement is unconfirmed")
    if not re.fullmatch(r"[1-9][0-9]*", str(order_no)):
        raise ValueError("Missing order number")
    phone = phone.removeprefix("+")
    if not re.fullmatch(r"380[0-9]{9}", phone):
        raise ValueError("Invalid buyer phone")
    lines, total = [], 0
    for item in goods:
        code, name = item["code"], item["name"]
        price, quantity = item["unit_kopecks"], item["quantity"]
        if not code or not name or any(type(n) is not int or n <= 0 for n in (price, quantity)):
            raise ValueError("Invalid item on receipt")
        good = {"code": code, "name": name, "price": price}
        if "tax" in item:
            good["tax"] = item["tax"]
        lines.append({"good": good, "quantity": quantity * 1000})
        total += price * quantity
    if type(gross_kopecks) is not int or not lines or total != gross_kopecks:
        raise ValueError("Item total differs from verified gross payment")
    return {"id": str(uuid5(UUID(register_id), f"retail-sale:{order_no}")),
            "goods": lines, "delivery": {"phone": phone},
            "payments": [{"type": "CASHLESS", "value": total}]}


async def submit_sale(payload, *, cashier_token, client_name, client_version):
    """Return provider state. A pending receipt must be reconciled by its UUID."""
    url = "https://api.checkbox.ua/api/v1/receipts"
    headers = {"Authorization": f"Bearer {cashier_token}", "X-Client-Name": client_name,
               "X-Client-Version": client_version}
    async with session().get(f"{url}/{payload['id']}", headers=headers) as response:
        if response.status != 404:
            response.raise_for_status()
            return await response.json()
    async with session().post(f"{url}/sell", json=payload, headers=headers) as response:
        response.raise_for_status()
        return await response.json()
