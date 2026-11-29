"""Checkbox transport for a verified, fully paid, single-settlement supplier sale."""
import re
from uuid import UUID, uuid5

from http_client import session


def sale_payload(*, register_id, order_no, phone, rows, gross_kopecks,
                 supplier_sale_confirmed, paid_in_full):
    """Use saved supplier line totals and the independently verified gross payment."""
    if supplier_sale_confirmed is not True or paid_in_full is not True:
        raise ValueError("Supplier sale or full settlement is unconfirmed")
    if not re.fullmatch(r"[1-9][0-9]*", str(order_no)):
        raise ValueError("Missing order number")
    phone = phone.removeprefix("+")
    if not re.fullmatch(r"380[0-9]{9}", phone):
        raise ValueError("Invalid buyer phone")
    lines, total = [], 0
    for row in rows:
        if str(row["order_no"]) != str(order_no):
            raise ValueError("Mismatched order number")
        code = str(row.get("article") or "").strip()
        name = " ".join(str(row.get(k) or "").strip() for k in ("product", "size")).strip()
        qty = str(row.get("qty") or "")
        amount = str(row.get("price_drop") or "")
        if not code or not name or not re.fullmatch(r"[1-9][0-9]*", qty):
            raise ValueError("Invalid item on receipt")
        if not re.fullmatch(r"[1-9][0-9]*", amount):
            raise ValueError("Missing supplier line total")
        quantity = int(qty)
        price, remainder = divmod(int(amount) * 100, quantity)
        if remainder:
            raise ValueError("Supplier unit price needs reconciliation")
        good = {"code": code, "name": name, "price": price}
        if "tax" in row:
            good["tax"] = row["tax"]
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
