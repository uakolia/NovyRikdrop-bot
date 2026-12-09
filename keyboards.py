"""Інлайн-клавіатури."""
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import aliases
import ai_order_access
import catalog
import config
import stock

PER_PAGE = 8


def main_menu(user_id: int | None = None):
    rows = [[InlineKeyboardButton(text="🌲 Нове замовлення", callback_data="order:new")]]
    if ai_order_access.allowed(user_id):
        label = "✨ AI Замовлення (тест)" if config.AI_ORDER_DRY_RUN else "✨ AI Замовлення"
        rows.append([InlineKeyboardButton(text=label, callback_data="ai:new")])
    return InlineKeyboardMarkup(inline_keyboard=rows + [
        [InlineKeyboardButton(text="📋 Мої замовлення", callback_data="my:orders")],
        [InlineKeyboardButton(text="💳 Мій баланс", callback_data="wallet:open")],
        [InlineKeyboardButton(text="ℹ️ Допомога", callback_data="help")],
        [InlineKeyboardButton(text="✍️ Повідомити про проблему",
                              callback_data="support:new")],
    ])


def support_only_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✍️ Написати менеджеру",
                              callback_data="support:new")],
    ])


def categories_kb():
    rows = [[InlineKeyboardButton(text=c, callback_data=f"cat:{i}")]
            for i, c in enumerate(catalog.categories())]
    rows.append([InlineKeyboardButton(text="✖️ Скасувати", callback_data="order:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def models_kb(cat_idx: int, page: int = 0, user_id: int | None = None):
    cats = catalog.categories()
    ms = catalog.models_for(user_id, cats[cat_idx])
    chunk = ms[page * PER_PAGE:(page + 1) * PER_PAGE]
    rows = []
    for i, m in enumerate(chunk):
        # зірочка = модель із вашого передзамовлення, такі стоять першими
        mark = "⭐ " if catalog.model_in_stock(user_id, m) else ""
        rows.append([InlineKeyboardButton(
            text=mark + catalog.model_label(m, user_id),
            callback_data=f"mdl:{cat_idx}:{page * PER_PAGE + i}")])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️", callback_data=f"mdlp:{cat_idx}:{page - 1}"))
    if (page + 1) * PER_PAGE < len(ms):
        nav.append(InlineKeyboardButton(text="➡️", callback_data=f"mdlp:{cat_idx}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="back:model"),
                 InlineKeyboardButton(text="✖️ Скасувати", callback_data="order:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def variants_kb(cat_idx: int, model_idx: int, user_id: int | None = None):
    cats = catalog.categories()
    model = catalog.models_for(user_id, cats[cat_idx])[model_idx]
    rows = []
    for i, v in enumerate(catalog.variants(model)):
        price = catalog.drop_price(v, user_id)
        label = f"{catalog.size_label(v)} — {price:,.0f} грн".replace(",", " ")
        # залишок показуємо лише там, де він ведеться (C5: решта — як раніше)
        left = stock.cached_available(user_id, v["article"])
        if left is not None:
            label += " · " + stock.balance_label(left, stock.has_row(user_id, v["article"]))
        if stock.preorder_required(v["article"], left, 1):
            label += " · Передзамовлення"
        rows.append([InlineKeyboardButton(text=label, callback_data=f"var:{i}")])
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="back:variant"),
                 InlineKeyboardButton(text="✖️ Скасувати", callback_data="order:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def qty_kb():
    row = [InlineKeyboardButton(text=str(n), callback_data=f"qty:{n}") for n in range(1, 6)]
    return InlineKeyboardMarkup(inline_keyboard=[
        row,
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="back:qty"),
         InlineKeyboardButton(text="✖️ Скасувати", callback_data="order:cancel")],
    ])


def payment_kb(wallet_available=False):
    rows = [[InlineKeyboardButton(text="💳 Оплата з балансу", callback_data="pay:з балансу")]] if wallet_available else []
    return InlineKeyboardMarkup(inline_keyboard=rows + [
        [InlineKeyboardButton(text="📦 Післяплата (вся сума при отриманні)",
                              callback_data="pay:післяплата")],
        [InlineKeyboardButton(text="🔸 Часткова передплата",
                              callback_data="pay:часткова")],
        [InlineKeyboardButton(text="✅ Передплата (вже оплачено повністю)",
                              callback_data="pay:передплата")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="back:payment"),
         InlineKeyboardButton(text="✖️ Скасувати", callback_data="order:cancel")],
    ])


def warehouses_kb(warehouses, page: int = 0, back_step: str = "warehouse"):
    chunk = warehouses[page * PER_PAGE:(page + 1) * PER_PAGE]
    rows = []
    for i, w in enumerate(chunk):
        mark = "🏗" if w["cargo"] else "🏢"
        limit = f" (до {w['max_weight']:g} кг)" if w.get("max_weight") else ""
        name = w["name"]
        if len(name) + len(limit) > 55:
            name = name[:52 - len(limit)] + "…"
        rows.append([InlineKeyboardButton(text=f"{mark} {name}{limit}",
                                          callback_data=f"whref:{w['ref']}")])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️", callback_data=f"whp:{page - 1}"))
    if (page + 1) * PER_PAGE < len(warehouses):
        nav.append(InlineKeyboardButton(text="➡️", callback_data=f"whp:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton(text="🔄 Оновити (якщо не бачите відділення)", callback_data="wh_refresh")])
    rows.append([InlineKeyboardButton(text="⬅️ Назад",
                                      callback_data=f"back:{back_step}"),
                 InlineKeyboardButton(text="✖️ Скасувати", callback_data="order:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def cart_kb(items: list[dict]):
    """Кошик: рядок на позицію з ✖️, далі «додати ще» і «до оформлення».

    items = [{"label": що показати, "idx": номер у кошику}]
    """
    rows = [[InlineKeyboardButton(text=f"✖️ {it['label']}",
                                  callback_data=f"cart:del:{it['idx']}")]
            for it in items]
    rows.append([InlineKeyboardButton(text="➕ Додати ще товар",
                                      callback_data="cart:add")])
    rows.append([InlineKeyboardButton(text="✅ Перейти до оформлення",
                                      callback_data="cart:done")])
    rows.append([InlineKeyboardButton(text="✖️ Скасувати",
                                      callback_data="order:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def confirm_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Підтвердити замовлення", callback_data="confirm:yes")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="back:confirm"),
         InlineKeyboardButton(text="✖️ Скасувати", callback_data="order:cancel")],
    ])


def approve_kb(user_id: int):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Схвалити", callback_data=f"approve:{user_id}"),
         InlineKeyboardButton(text="🚫 Відхилити", callback_data=f"deny:{user_id}")],
    ])


def my_orders_menu(page: int = 0, has_next: bool = False,
                   choices: list[tuple[int, str, str]] | None = None):
    """Ten order-detail buttons and navigation; refresh reads saved Sheets data."""
    rows = []
    for index, order_no, token in (choices or []):
        number = str(order_no or "без номера").replace("\n", " ").strip()[:30]
        rows.append([InlineKeyboardButton(
            text=f"🔎 №{number} · Деталі",
            callback_data=f"my:detail:{page}:{index}:{token}",
        )])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(
            text="⬅️ Назад", callback_data=f"my:page:{page - 1}"))
    if has_next:
        nav.append(InlineKeyboardButton(
            text="Далі ➡️", callback_data=f"my:page:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton(
        text="🔄 Оновити список", callback_data=f"my:page:{page}")])
    rows.append([InlineKeyboardButton(
        text="🌲 Нове замовлення", callback_data="order:new")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def my_order_detail_menu(page: int):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ До списку", callback_data=f"my:page:{page}")],
        [InlineKeyboardButton(text="🔄 Оновити список", callback_data=f"my:page:{page}")],
    ])

def ai_confirm_kb(dry_run: bool = True):
    """Pilot confirmation is explicitly labelled and can never silently ship."""
    label = ("🧪 Перевірити тест (без ТТН)" if dry_run
             else "✅ Підтвердити реальне замовлення")
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data="confirm:yes")],
        [InlineKeyboardButton(text="✏️ Виправити через AI", callback_data="ai:edit")],
        [InlineKeyboardButton(text="✖️ Скасувати", callback_data="order:cancel")],
    ])
