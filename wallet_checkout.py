"""Wallet checkout: confirm exactly once, persist before Nova Poshta, recover safely."""
import asyncio
import json
import logging
import re
import uuid

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import article_key
import config
import handlers_wallet as wallet
import order_pricing
import orders
import sheets_api
import stock
import storage
from wallet_core import WalletError, payment_plan

log = logging.getLogger(__name__)
PAYMENT = "з балансу"


def marker(tx):
    return "Баланс ID: " + tx


def markup(tx):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Підтвердити та списати з балансу",callback_data="wconfirm:"+tx)],
        [InlineKeyboardButton(text="Назад",callback_data="back:confirm"),
         InlineKeyboardButton(text="Скасувати",callback_data="order:cancel")]])


async def show_cod(target,state):
    import handlers_order as flow
    data=await state.get_data()
    uid=flow._uid(target)
    if not wallet.enabled():
        await flow._send(target,"Баланс тимчасово недоступний. Оберіть інший спосіб оплати.")
        return await flow.show_payment(target,state)
    total=flow.cart_total(uid,flow.cart_of(data))
    balance=wallet.ledger().balance(uid)
    debit=min(balance,total)
    if debit<=0:
        await flow._send(target,"На балансі немає коштів. Поповніть баланс або оберіть іншу оплату.")
        return await flow.show_payment(target,state)
    minimum=total-debit
    sale=int(data.get("sale_price") or 0)
    if minimum>sale:
        await flow._send(target,"Ціни продажу недостатньо для мінімального контролю оплати. Перевірте ціни.")
        return await flow.show_sale_price(target,state)
    await state.set_state(flow.Order.wallet_cod)
    await flow._send(target,
        f"<b>Оплата з балансу</b>\nВаш баланс: {balance} грн\n"
        f"Дроп-ціна: {total} грн\nБуде списано: {debit} грн\n"
        f"Мінімальний контроль оплати: {minimum} грн\n\n"
        f"Введіть суму контролю оплати НП від {minimum} до {sale} грн, цілим числом."
        + ("\nЯкщо клієнт уже оплатив товар, введіть 0." if minimum==0 else ""),
        reply_markup=flow._back_kb("wallet_cod"))


async def input_cod(msg,state):
    import handlers_order as flow
    data=await state.get_data()
    raw=re.sub(r"\s","",msg.text or "")
    if not re.fullmatch(r"[0-9]{1,8}",raw):
        await msg.answer("Введіть цілу суму у гривнях.")
        return
    cod=int(raw)
    try:
        if not wallet.enabled():
            raise WalletError("Баланс тимчасово недоступний")
        total=flow.cart_total(msg.from_user.id,flow.cart_of(data))
        debit=payment_plan(wallet.ledger().balance(msg.from_user.id),total,cod)
        if cod>int(data["sale_price"]):
            raise WalletError("Контроль оплати не може перевищувати ціну продажу")
    except WalletError as exc:
        await msg.answer(str(exc))
        return await show_cod(msg,state)
    await state.update_data(cod_amount=cod,prepaid=int(data["sale_price"])-cod,
                            wallet_debit=debit,wallet_total=total,due_amount=0)
    await flow.show_lname(msg,state)


async def confirmation(target,state,data,cart):
    """Return (fresh data, markup), or redirect if a valid quote is impossible."""
    import handlers_order as flow
    uid=flow._uid(target)
    tx=data.get("wallet_tx")
    if not tx or not wallet.enabled():
        await flow.show_payment(target,state)
        return None
    existing=wallet.ledger().get(tx)
    if existing:
        await state.clear()
        await flow._send(target,f"Замовлення №{existing['reference']} уже прийнято. Повторного списання немає.",
                         reply_markup=flow.kb.main_menu(uid))
        return None
    total=flow.cart_total(uid,cart)
    cod=int(data.get("cod_amount") or 0)
    try:
        debit=payment_plan(wallet.ledger().balance(uid),total,cod)
        if cod>int(data["sale_price"]):
            raise WalletError("Некоректний контроль оплати")
    except WalletError as exc:
        await flow._send(target,str(exc))
        await show_cod(target,state)
        return None
    token=uuid.uuid4().hex
    await state.update_data(wallet_total=total,wallet_debit=debit,wallet_token=token)
    return await state.get_data(),markup(token)


def prepare_rows(flow,user,data,cart,no,tx,debit):
    common=dict(order_no=no,source="telegram",dropshipper_id=user.id,
        dropshipper=f"@{user.username}" if user.username else user.full_name,
        payment=PAYMENT,sale_price=int(data["sale_price"]),prepaid=int(data["sale_price"])-int(data["cod_amount"]),
        cod_amount=int(data["cod_amount"]),recipient_fio=data["fio"],recipient_phone=data["phone"],
        city=data["city"].get("label",data["city"]["name"]),
        warehouse=(flow._address_line(data).split(": ",1)[-1] if data.get("to_door") else data["warehouse"]["name"]),
        delivery=("адресна доставка" if data.get("to_door") else "відділення"),
        due_amount=0,payment_proof="списано з балансу")
    items=[]
    for it in cart:
        v=flow.catalog.by_article(it["article"])
        qty=int(it["qty"])
        if not v or qty<=0 or int(it.get("unit_sale_price") or 0)<=0:
            raise WalletError("Перевірте позиції замовлення")
        items.append(dict(article=v["article"],product=v["model_ua"],size=flow.catalog.size_label(v),
            qty=qty,price_drop=int(flow.catalog.drop_price(v,user.id)*qty),
            comment=(order_pricing.sale_comment(it["unit_sale_price"],qty)
                     + ("; " + stock.PREORDER_COMMENT if it.get("preorder") else "")
                     + f"\n{marker(tx)}; списано за все замовлення: {debit} грн.")))
    rows=orders.new_rows(items,**common)
    for r in rows:
        r["status"]="ТТН НЕ створено" if config.NP_AUTO_TTN else "нове"
    return rows


async def sync_order(rows,tx):
    """Append missing rows once; verify every row; never overwrite existing TTN or status."""
    sid=sheets_api._sheet_id()
    keys=sheets_api.ORDER_KEYS
    no=str(rows[0]["order_no"])
    wanted={article_key.canon(r["article"]):r for r in rows}
    if len(wanted)!=len(rows):
        raise WalletError("Повторний артикул у кошику")
    async with sheets_api._orders_lock():
        async def inspect():
            found={}
            for r in await sheets_api._order_rows():
                if str(r.get("order_no"))!=no:
                    continue
                art=article_key.canon(r.get("article"))
                if art not in wanted or art in found or marker(tx) not in str(r.get("comment","")) or str(r.get("dropshipper_id"))!=str(rows[0]["dropshipper_id"]):
                    raise WalletError(f"Конфлікт замовлення №{no}; перевірте таблицю вручну")
                found[art]=r
            return found
        found=await inspect()
        missing=[r for a,r in wanted.items() if a not in found]
        if missing:
            def append():
                return sheets_api._build().spreadsheets().values().append(
                    spreadsheetId=sid,range=f"'{sheets_api.ORDERS_TAB}'!A1",
                    valueInputOption="RAW",insertDataOption="INSERT_ROWS",
                    body={"values":[[r.get(k,"") for k in keys] for r in missing]}).execute(num_retries=0)
            # Never blindly retry an append after an ambiguous network failure.
            await sheets_api._run(append,"wallet order append",retry=False)
            found=await inspect()
        if set(found)!=set(wanted):
            raise WalletError(f"Не всі позиції №{no} підтверджено в таблиці")
    wallet.ledger().mark_order_synced(tx)
    try:
        import dropshipper_export
        err=await dropshipper_export.push(list(found.values()))
        if err:
            log.warning("Wallet order export failed: %s",err)
    except Exception:
        log.exception("Wallet order export failed")


async def recover(bot):
    db=wallet.ledger()
    for pending in db.unsynced_orders():
        try:
            rows=json.loads(pending["rows_json"])
            await sync_order(rows,pending["tx"])
            if config.ADMIN_CHAT_ID:
                await bot.send_message(config.ADMIN_CHAT_ID,
                    f"Відновлено запис замовлення №{rows[0]['order_no']} з балансу. "
                    "Перевірте ТТН; автоматично повторно не створювали.")
        except Exception:
            log.exception("Wallet recovery failed for %s",pending["tx"])


async def confirm(cb,state):
    import handlers_order as flow
    data=await state.get_data()
    token=cb.data.split(":",1)[1]
    if data.get("payment")!=PAYMENT or token!=data.get("wallet_token") or data.get("ai_draft"):
        return await cb.answer("Це підтвердження вже неактуальне.",show_alert=True)
    if not wallet.enabled():
        return await cb.answer("Баланс тимчасово недоступний.",show_alert=True)
    await cb.answer()
    async with wallet.order_lock:
        await _confirm_locked(cb,state,flow)


async def _confirm_locked(cb,state,flow):
    data=await state.get_data()
    user=cb.from_user
    tx=data["wallet_tx"]
    db=wallet.ledger()
    existing=db.get(tx)
    if existing:
        await state.clear()
        return await cb.message.answer(f"Замовлення №{existing['reference']} вже прийнято.",
                                       reply_markup=flow.kb.main_menu(user.id))
    cart=flow.cart_of(data)
    if not cart or any(not it.get("unit_sale_price") for it in cart):
        return await flow.show_payment(cb,state)
    if stock.writes_enabled():
        return await cb.message.answer("Оплата з балансу тимчасово недоступна при ручному резервуванні.")
    short=await flow.cart_shortage(user.id,cart)
    if short:
        return await cb.message.answer(stock.not_enough_text(short),reply_markup=flow.kb.cart_kb(
            [{"idx":i,"label":f"{it['article']} × {it['qty']}"} for i,it in enumerate(cart)]))
    updated=await flow.mark_preorders(user.id,cart)
    if updated != cart:
        await state.update_data(cart=updated)
        return await flow.show_confirm(cb,state)
    try:
        total=flow.cart_total(user.id,cart)
        cod=int(data["cod_amount"])
        debit=payment_plan(db.balance(user.id),total,cod)
        if debit!=data.get("wallet_debit") or total!=data.get("wallet_total"):
            raise WalletError("Баланс або ціна змінилися. Перевірте замовлення ще раз.")
        if cod>int(data["sale_price"]):
            raise WalletError("Некоректний контроль оплати")
        # Require a live, successful read before allocating the order number.
        maxno,err=await sheets_api.read_max_order_no()
        if err:
            raise WalletError("Таблиця недоступна. Кошти не списано.")
        storage.apply_max_order_no(max(maxno or 0,db.max_order_no()))
        no=storage.next_order_no()
        rows=prepare_rows(flow,user,data,cart,no,tx,debit)
        entry,created=db.debit_order(user.id,user.full_name,tx,no,total,cod,debit,rows)
    except WalletError as exc:
        await cb.message.answer(str(exc))
        return await flow.show_confirm(cb,state)
    except Exception:
        log.exception("Wallet confirmation failed")
        # The transaction may have committed before a later failure.
        existing=db.get(tx)
        if existing:
            await state.clear()
            return await cb.message.answer(f"Замовлення №{existing['reference']} прийнято. Запис відновиться автоматично.",
                                           reply_markup=flow.kb.main_menu(user.id))
        return await cb.message.answer("Не вдалося оформити. Кошти не списано; спробуйте ще раз.")
    if not created:
        await state.clear()
        return await cb.message.answer(f"Замовлення №{entry['reference']} уже прийнято.")
    # The financial debit and full order snapshot are committed before any external shipment.
    await state.clear()
    note=""
    if config.NP_AUTO_TTN:
        try:
            ok,note=await flow._create_ttn(rows,data,user,bool(data.get("to_door")))
            if not ok:
                await flow._tell_admin(cb.bot,f"Замовлення №{no} з балансу: ТТН не створено. Перевірте НП вручну.")
                note="\nТТН потребує перевірки менеджером."
        except Exception:
            log.exception("Wallet order TTN uncertain; do not retry automatically")
            note="\nТТН потребує перевірки менеджером."
    db.save_order(tx,rows)
    sync_error=False
    try:
        await sync_order(rows,tx)
    except Exception:
        sync_error=True
        log.exception("Wallet order sheet sync failed; saved durably")
        await flow._tell_admin(cb.bot,f"Замовлення №{no} з балансу збережено в БД; синхронізація таблиці повториться.")
    for row in rows:
        try:
            orders.save_csv(row)
            orders.save_local(row)
        except Exception:
            log.exception("Local order cache failed")
    try:
        await flow._tell_admin(cb.bot,orders.admin_text_multi(rows)+f"\nЗ балансу списано: {debit} грн.")
    except Exception:
        log.exception("Wallet order admin message failed")
    await cb.message.answer(f"<b>Замовлення №{no} прийнято!</b>\n"
        f"Дроп-ціна: {total} грн\nСписано з балансу: {debit} грн\n"
        f"Контроль оплати: {cod} грн\nЗалишок балансу: {entry['balance_after']} грн"+note+
        ("\nЗамовлення збережено; таблиця синхронізується пізніше." if sync_error else ""),
        reply_markup=flow.kb.main_menu(user.id))
    await wallet.try_mirror()
    if not sync_error and config.STOCK_RECOUNT:
        try:
            import stock_recount
            await stock_recount.run(write=True)
            stock.invalidate()
            await stock.refresh()
        except Exception:
            log.exception("Wallet order stock recount failed")
