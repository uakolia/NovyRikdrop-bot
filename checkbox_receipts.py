"""Checkbox transport for a verified, fully paid, single-settlement supplier sale."""
import re
from uuid import UUID, uuid5

from http_client import session
from order_pricing import line_values


def sale_payload(*, register_id, order_no, phone, rows, gross_kopecks,
                 supplier_sale_confirmed, paid_in_full):
    """Itemize the verified customer payment received for this order."""
    if supplier_sale_confirmed is not True or paid_in_full is not True:
        raise ValueError("Supplier sale or full settlement is unconfirmed")
    if not re.fullmatch(r"[1-9][0-9]*", str(order_no)):
        raise ValueError("Missing order number")
    phone = phone.removeprefix("+")
    if not re.fullmatch(r"380[0-9]{9}", phone):
        raise ValueError("Invalid buyer phone")
    if type(gross_kopecks) is not int or gross_kopecks <= 0 or not rows:
        raise ValueError("Missing verified payment or order items")
    if len(rows) == 1:
        amounts = [gross_kopecks]
    else:
        drops = [str(row.get("price_drop") or "") for row in rows]
        amounts = [int(v) * 100 for v in drops if re.fullmatch(r"[1-9][0-9]*", v)]
        if len(amounts) != len(rows) or sum(amounts) != gross_kopecks:
            amounts = [value * 100 for value in line_values(rows)]
        if sum(amounts) != gross_kopecks:
            raise ValueError("Itemized prices required for the confirmed payment")
    lines = []
    for row, amount in zip(rows, amounts):
        if str(row["order_no"]) != str(order_no):
            raise ValueError("Mismatched order number")
        code = str(row.get("article") or "").strip()
        name = " ".join(str(row.get(k) or "").strip() for k in ("product", "size")).strip()
        qty = str(row.get("qty") or "")
        if not code or not name or not re.fullmatch(r"[1-9][0-9]*", qty):
            raise ValueError("Invalid item on receipt")
        quantity = int(qty)
        price, remainder = divmod(amount, quantity)
        if remainder:
            raise ValueError("Supplier unit price needs reconciliation")
        good = {"code": code, "name": name, "price": price}
        if "tax" in row:
            good["tax"] = row["tax"]
        lines.append({"good": good, "quantity": quantity * 1000})
    return {"id": str(uuid5(UUID(register_id), f"retail-sale:{order_no}")),
            "goods": lines, "delivery": {"phone": phone},
            "payments": [{"type": "CASHLESS", "value": gross_kopecks}]}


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
