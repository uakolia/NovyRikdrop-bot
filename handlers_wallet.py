"""Telegram wallet UI and durable spreadsheet mirror."""
import asyncio
import hashlib
import io
import logging
import os
import re
import uuid
from html import escape

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import config
import keyboards as kb
import payment
import sheets_api
import sheets_store
import storage
import wallet_core
from order_storage import db_path

router = Router()
log = logging.getLogger(__name__)
TAB = "Баланс дропшиперів"
HEADERS = ["ID операції","Дата UTC","Telegram ID","Дропшипер","Операція","Сума грн","Статус","Замовлення","Квитанція (Telegram ID)","Хто підтвердив","Дата підтвердження UTC","Залишок після операції","Примітка"]
_db = None
_ready = False
_sync_lock = asyncio.Lock()


class Deposit(StatesGroup):
    amount = State()
    receipt = State()


def configured():
    return bool(os.getenv("RAILWAY_VOLUME_MOUNT_PATH") and sheets_api.enabled() and config.ADMIN_CHAT_ID)


def enabled():
    return configured() and _ready


def ledger():
    global _db
    if not configured():
        raise wallet_core.WalletError("Баланс тимчасово недоступний")
    if _db is None:
        _db = wallet_core.Ledger(db_path("wallet.sqlite3"))
    return _db


def menu(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label,callback_data=key) for label,key in row] for row in rows])


def wallet_menu():
    return menu([("Поповнити баланс","wallet:deposit")],[("Історія операцій","wallet:history")],[("До меню","wallet:back")])


async def lana_auto(uid):
    fixed = (os.getenv("WALLET_LANA_ID") or "").strip()
    return fixed.isdigit() and str(uid) == fixed


async def mirror():
    global _ready
    if not configured():
        return
    async with _sync_lock:
        db = ledger()
        sid = config.ORDERS_SHEET_ID
        await sheets_api.ensure_tab(sid,TAB,HEADERS)
        def read():
            return sheets_api._build().spreadsheets().values().get(
                spreadsheetId=sid,range=f"'{TAB}'!A:M",valueRenderOption="UNFORMATTED_VALUE").execute()
        table = (await sheets_api._run(read,"wallet journal")).get("values",[])
        if not table:
            def header():
                return sheets_api._build().spreadsheets().values().update(
                    spreadsheetId=sid,range=f"'{TAB}'!A1:M1",valueInputOption="RAW",
                    body={"values":[HEADERS]}).execute()
            await sheets_api._run(header,"wallet header")
            table = [HEADERS]
        if table[0] != HEADERS:
            _ready = False
            raise wallet_core.WalletError("Неправильні заголовки журналу балансу")
        entries = db.all_entries()
        known = {r["tx"] for r in entries}
        positions = {}
        for n, r in enumerate(table[1:],2):
            if not any(v != "" for v in r):
                continue
            tx = str(r[0]) if r else ""
            if tx not in known or tx in positions:
                _ready = False
                raise wallet_core.WalletError("Журнал містить невідому або повторну операцію; потрібна звірка")
            positions[tx] = n
        new_pos = len(table)+1
        data = []
        mirrored = []
        for r in entries:
            n = positions.get(r["tx"])
            if not n:
                n = new_pos
                new_pos += 1
            values = [r["tx"],r["created"],r["uid"],r["name"],
                {"topup":"Поповнення","debit":"Списання","refund":"Повернення"}[r["kind"]],
                r["amount"],{"approved":"Підтверджено","pending":"Очікує","rejected":"Відхилено"}[r["status"]],
                r["reference"],r["file_unique"],r["actor"],r["decided"],
                r["balance_after"] if r["balance_after"] is not None else "",r["reason"]]
            old = table[n-1] if n<=len(table) else []
            old = list(old)+[""]*(len(values)-len(old))
            if old != values:
                data.append({"range":f"'{TAB}'!A{n}:M{n}","values":[values]})
            mirrored.append(r)
        if data:
            await ensure_grid(sid,TAB,new_pos-1)
            def write():
                return sheets_api._build().spreadsheets().values().batchUpdate(
                    spreadsheetId=sid,body={"valueInputOption":"RAW","data":data}).execute()
            await sheets_api._run(write,"wallet mirror")
        for r in mirrored:
            if r["dirty"]:
                db.mark_clean(r)
        if not _ready:
            log.info("Wallet ledger ready; Google Sheets journal verified: %s",TAB)
        _ready = True


async def ensure_grid(sid, tab, required):
    def meta():
        return sheets_api._build().spreadsheets().get(spreadsheetId=sid,
            fields="sheets(properties(sheetId,title,gridProperties(rowCount)))").execute()
    grids = (await sheets_api._run(meta,"wallet grid")).get("sheets",[])
    props = next(x["properties"] for x in grids if x["properties"]["title"]==tab)
    if required>props["gridProperties"]["rowCount"]:
        def grow():
            return sheets_api._build().spreadsheets().batchUpdate(spreadsheetId=sid,body={
                "requests":[{"updateSheetProperties":{"properties":{"sheetId":props["sheetId"],
                "gridProperties":{"rowCount":required+100}},"fields":"gridProperties.rowCount"}}]}).execute()
        await sheets_api._run(grow,"wallet expand")


async def try_mirror():
    try:
        await mirror()
    except Exception:
        log.exception("Wallet sheet sync failed; durable ledger retained")


order_lock = asyncio.Lock()


async def worker(bot):
    while True:
        try:
            if configured():
                await mirror()
                if enabled():
                    import wallet_checkout
                    async with order_lock:
                        await wallet_checkout.recover(bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Wallet worker failed")
        await asyncio.sleep(60)


@router.callback_query(F.data=="wallet:open")
async def open_wallet(cb,state):
    try:
        if not enabled():
            raise wallet_core.WalletError("Баланс тимчасово недоступний")
        balance = ledger().balance(cb.from_user.id)
    except wallet_core.WalletError as e:
        await cb.answer(str(e),show_alert=True)
        return
    await cb.message.answer(f"<b>Ваш баланс: {balance:,} грн</b>".replace(","," "),reply_markup=wallet_menu())
    await cb.answer()


@router.callback_query(F.data=="wallet:back")
async def back(cb,state):
    resumed=await state.storage.finish_deposit(state.key)
    await cb.message.answer("Чернетку замовлення збережено. Натисніть «Нове замовлення», щоб продовжити." if resumed else "Головне меню",reply_markup=kb.main_menu(cb.from_user.id))
    await cb.answer()


@router.callback_query(F.data=="wallet:deposit")
async def deposit(cb,state):
    if not enabled() or not config.ADMIN_CHAT_ID:
        await cb.answer("Поповнення тимчасово недоступне.",show_alert=True)
        return
    cur=await state.get_state()
    if cur and not cur.startswith(("Deposit:","Order:","AIOrder:")):
        await cb.answer("Спочатку завершіть поточну дію.",show_alert=True)
        return
    if cur == Deposit.receipt.state:
        data=await state.get_data()
        await cb.message.answer(payment.details_text(data["wallet_amount"]).replace("Оплата за ялинку","Аванс за ялинки"),reply_markup=menu([("Скасувати","wallet:back")]))
        await cb.answer()
        return
    await state.storage.begin_deposit(state.key,Deposit.amount.state)
    await cb.message.answer("Введіть суму поповнення у гривнях, цілим числом.",reply_markup=menu([("Скасувати","wallet:back")]))
    await cb.answer()


@router.message(Deposit.amount,F.text,~F.text.startswith("/"))
async def amount(msg,state):
    text=re.sub(r"\s","",msg.text or "")
    if not re.fullmatch(r"[0-9]{1,7}",text) or not 1 <= int(text) <= 500000:
        await msg.answer("Введіть ціле число від 1 до 500 000 грн.")
        return
    await state.update_data(wallet_amount=int(text))
    await state.set_state(Deposit.receipt)
    await msg.answer(payment.details_text(int(text)).replace("Оплата за ялинку","Аванс за ялинки"),reply_markup=menu([("Скасувати","wallet:back")]))


@router.message(Deposit.receipt,F.photo|F.document)
async def receipt(msg,state):
    f=msg.photo[-1] if msg.photo else msg.document
    if (f.file_size or 0)>20_000_000:
        await msg.answer("Файл має бути меншим за 20 МБ.")
        return
    data=await state.get_data()
    try:
        if not enabled():
            raise wallet_core.WalletError("Баланс тимчасово недоступний; спробуйте пізніше")
        dest=io.BytesIO()
        await msg.bot.download(f.file_id,destination=dest)
        raw=dest.getvalue()
        if not raw:
            raise wallet_core.WalletError("Не вдалося прочитати квитанцію")
        auto=await lana_auto(msg.from_user.id)
        row=ledger().topup(msg.from_user.id,msg.from_user.full_name,
            data["wallet_amount"],f.file_id,f.file_unique_id,hashlib.sha256(raw).hexdigest(),
            "photo" if msg.photo else "document",auto)
    except wallet_core.WalletError as e:
        await msg.answer(str(e))
        return
    except Exception:
        log.exception("Wallet receipt failed")
        await msg.answer("Не вдалося зареєструвати квитанцію. Спробуйте ще раз.")
        return
    resumed=await state.storage.finish_deposit(state.key)
    await msg.answer(f"Поповнення {row['amount']} грн: "+("зараховано автоматично." if auto else "очікує підтвердження менеджера.")+
        f"\nБаланс: {ledger().balance(msg.from_user.id)} грн"+("\nЧернетку замовлення збережено. Поверніться до головного меню, щоб продовжити." if resumed else ""),reply_markup=wallet_menu())
    await notify_admin(msg.bot,row)
    await try_mirror()


@router.message(Deposit.receipt,~F.text.startswith("/"))
async def wrong_receipt(msg):
    await msg.answer("Надішліть фото або файл квитанції.")


async def notify_admin(bot,row):
    text=(f"<b>Поповнення балансу</b>\n{escape(row['name'])} · ID {row['uid']}\n"
          f"Сума: {row['amount']} грн\nID: <code>{row['tx']}</code>\n"
          +("Автоматично підтверджено (Lana)" if row["status"]=="approved" else "Очікує підтвердження"))
    markup=None if row["status"]!="pending" else menu([("Підтвердити","wallet:ok:"+row["tx"]),("Відхилити","wallet:no:"+row["tx"])])
    try:
        send=bot.send_photo if row["file_kind"]=="photo" else bot.send_document
        await send(config.ADMIN_CHAT_ID,row["file_id"],caption=text,reply_markup=markup)
    except Exception:
        log.exception("Wallet notification failed; /wallet_pending can recover it")


@router.callback_query(F.data.startswith("wallet:ok:")|F.data.startswith("wallet:no:"))
async def decide(cb):
    if not storage.is_admin(cb.from_user.id):
        await cb.answer("Немає доступу",show_alert=True)
        return
    _,action,tx=cb.data.split(":")
    try:
        if not enabled():
            raise wallet_core.WalletError("Баланс тимчасово недоступний")
        row,changed=ledger().decide(tx,action=="ok",cb.from_user.id)
    except wallet_core.WalletError as e:
        await cb.answer(str(e),show_alert=True)
        return
    await cb.answer("Збережено" if changed else "Уже оброблено")
    if changed:
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
            await cb.bot.send_message(int(row["uid"]),
                f"Поповнення {row['amount']} грн: "+("підтверджено." if row["status"]=="approved" else "відхилено.")+
                f"\nБаланс: {ledger().balance(row['uid'])} грн")
        except Exception:
            log.exception("Wallet decision notification failed")
        await try_mirror()


@router.callback_query(F.data=="wallet:history")
async def history(cb):
    try:
        if not enabled():
            raise wallet_core.WalletError("Баланс тимчасово недоступний")
        rows=ledger().history(cb.from_user.id)
        balance=ledger().balance(cb.from_user.id)
    except wallet_core.WalletError as e:
        await cb.answer(str(e),show_alert=True)
        return
    labels={"topup":"Поповнення","debit":"Замовлення","refund":"Повернення"}
    statuses={"approved":"підтверджено","pending":"очікує","rejected":"відхилено"}
    lines=[f"<b>Баланс: {balance} грн</b>"]
    for row in rows:
        lines.append(f"{row['created'][:10]} · {labels[row['kind']]} {row['amount']:+d} грн · {statuses[row['status']]}"+(f" · №{row['reference']}" if row["reference"] else ""))
    await cb.message.answer("\n".join(lines),reply_markup=wallet_menu())
    await cb.answer()


@router.message(Command("wallet_pending"))
async def pending(msg):
    if not storage.is_admin(msg.from_user.id):
        return
    try:
        rows=ledger().pending()
    except wallet_core.WalletError as e:
        await msg.answer(str(e))
        return
    await msg.answer(f"Непідтверджених поповнень: {len(rows)}")
    for row in rows:
        await notify_admin(msg.bot,row)


@router.message(Command("wallet_balances"))
async def balances(msg):
    if not storage.is_admin(msg.from_user.id):
        return
    try:
        db=ledger()
        rows=db.query("SELECT uid,MAX(name) name,SUM(amount) balance FROM ledger WHERE status='approved' GROUP BY uid ORDER BY name")
        await msg.answer("\n".join([f"{escape(r['name'])} ({r['uid']}): {r['balance']} грн" for r in rows]) or "Балансів ще немає.")
    except wallet_core.WalletError as e:
        await msg.answer(str(e))


@router.message(Command("wallet_refund"))
async def refund(msg):
    if not storage.is_admin(msg.from_user.id):
        return
    parts=(msg.text or "").split(maxsplit=2)
    if len(parts)!=3:
        await msg.answer("Формат: /wallet_refund номер_замовлення причина. Спочатку перевірте скасування та ТТН.")
        return
    try:
        if not enabled():
            raise wallet_core.WalletError("Баланс тимчасово недоступний")
        async with order_lock:
            rows = [r for r in await sheets_api._order_rows()
                    if str(r.get("order_no")) == parts[1]]
            if not rows or not all(any(word in str(r.get("status","")).casefold()
                                      for word in ("скасов","відмін","видален")) for r in rows):
                raise wallet_core.WalletError("Спочатку скасуйте всі позиції замовлення у таблиці та перевірте ТТН")
            db=ledger()
            debits=db.query("SELECT * FROM ledger WHERE reference=? AND kind='debit'",(parts[1],))
            if len(debits)!=1:
                raise wallet_core.WalletError("Списання не знайдено")
            debit=debits[0]
            import json
            import article_key
            snapshot=json.loads(db.order(debit["tx"])["rows_json"])
            expected={article_key.canon(r["article"]) for r in snapshot}
            actual={article_key.canon(r.get("article")) for r in rows}
            if actual!=expected or len(rows)!=len(snapshot) or any(
                str(r.get("dropshipper_id"))!=debit["uid"] or
                "Баланс ID: "+debit["tx"] not in str(r.get("comment","")) for r in rows):
                raise wallet_core.WalletError("Рядки замовлення не збігаються із фінансовим журналом")
            row,changed=db.refund(parts[1],msg.from_user.id,parts[2])
        await msg.answer(f"Повернення: {row['amount']} грн. "+("Зараховано." if changed else "Вже було зараховано."))
        await try_mirror()
    except wallet_core.WalletError as e:
        await msg.answer(str(e))
