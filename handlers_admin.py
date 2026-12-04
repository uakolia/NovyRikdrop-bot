"""Адмін-команди: схвалення дропшиперів, налаштування НП, оновлення прайсу."""
import re

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message)

import aliases
import catalog, config, keyboards as kb, sheets_store, storage
import novaposhta as np
import np_store

router = Router()


def _is_admin(user_id: int) -> bool:
    return user_id in config.ADMIN_IDS


# ---------- Налаштування Нової Пошти прямо в боті: /np_setup ----------

class NPSetup(StatesGroup):
    api_key = State()
    phone = State()
    city = State()
    city_pick = State()
    wh_pick = State()


@router.message(Command("ttn"))
async def cmd_ttn(msg: Message):
    """/ttn <номер> — створити накладну для вже записаного замовлення."""
    if not _is_admin(msg.from_user.id):
        return
    parts = msg.text.split()
    if len(parts) < 2 or not parts[1].strip().isdigit():
        await msg.answer("Використання: <code>/ttn 7</code> — створити накладну "
                         "для замовлення №7.\nЯкщо накладна вже є, а потрібна "
                         "нова: <code>/ttn 7 force</code>")
        return
    order_no = parts[1].strip()
    force = len(parts) > 2 and parts[2].lower() in ("force", "-f", "заново")
    import ttn_retry
    await msg.answer(f"⏳ Шукаю замовлення №{order_no} і створюю накладну…")
    try:
        rows, res = await ttn_retry.create_for_order(order_no, force=force)
    except ttn_retry.RetryError as e:
        await msg.answer(f"⚠️ <b>Накладну не створено</b>\n{e}")
        return
    except np.NPError as e:
        await msg.answer(f"⚠️ Нова Пошта відмовила: {e}")
        return
    except Exception as e:  # noqa: BLE001
        await msg.answer(f"⚠️ Не вдалося: {e}")
        return
    await msg.answer(ttn_retry.report(order_no, rows, res)[:4000])


@router.message(Command("sync_stock"))
async def cmd_sync_stock(msg: Message):
    """Перенести залишки зі складської таблиці в прайс прямо зараз."""
    if not _is_admin(msg.from_user.id):
        return
    import warehouse_sync
    await msg.answer("⏳ Читаю складську таблицю…")
    try:
        report = await warehouse_sync.sync_once()
    except warehouse_sync.WarehouseError as e:
        await msg.answer(f"⚠️ <b>Залишки не синхронізовано</b>\n{e}")
        return
    except Exception as e:  # noqa: BLE001
        await msg.answer(f"⚠️ Не вдалося: {e}")
        return
    await msg.answer(warehouse_sync.report_text(report)[:4000])


@router.message(Command("testorder"))
async def cmd_testorder(msg: Message):
    """Перевірити шлях замовлення очима дропшипера, без Нової Пошти."""
    if not _is_admin(msg.from_user.id):
        return
    import order_selftest
    import sheets_api
    parts = (msg.text or "").split()
    do_write = len(parts) > 1 and parts[1].lower() in ("write", "запис")
    uid = None
    for p in parts[1:]:
        if p.isdigit():
            uid = int(p)
    uid = uid or order_selftest._who()
    if not uid:
        await msg.answer("⚠️ Не знаю, кого перевіряти: немає ні "
                         "<code>DROPSHIPPER_EXPORT_SHEETS_JSON</code>, ні "
                         "ID у команді. Спробуйте <code>/testorder write "
                         "545995767</code>")
        return

    import stock
    await stock.rows_for(uid)                 # щоб були персональні назви
    order_no = "T-" + config.now().strftime("%H%M%S")
    rows, info = order_selftest.build(uid, order_no)
    body = [f"🧪 <b>Перевірка замовлення</b> (№{order_no})", ""]
    body += order_selftest.preview(uid, rows, info)
    if not do_write:
        body += ["", "Нічого не записано. Щоб перевірити й запис у таблиці — "
                 "<code>/testorder write</code>"]
        await msg.answer("\n".join(body))
        return
    if not sheets_api.enabled():
        body += ["", "⚠️ Прямий доступ вимкнено — запис пішов би через Apps "
                 "Script, і прибрати за собою бот не зможе. Перевірте "
                 "/sheetcheck"]
        await msg.answer("\n".join(body))
        return
    await msg.answer("\n".join(body))
    await msg.answer("⏳ Пишу тестове замовлення…")
    report = await order_selftest.write_and_clean(rows, order_no)
    await msg.answer("\n".join(["🧪 <b>Запис і прибирання</b>", ""] + report))


@router.message(Command("sheetcheck"))
async def cmd_sheetcheck(msg: Message):
    """Перевірити прямий доступ до таблиці (Sheets API) і схему аркушів."""
    if not _is_admin(msg.from_user.id):
        return
    import sheets_api
    import sheets_store
    if not sheets_api.enabled():
        await msg.answer(
            "ℹ️ <b>Прямий доступ вимкнено</b> — бот ходить у таблицю через "
            "Apps Script.\n\nОсь що бот бачить у змінних:\n"
            + "\n".join(sheets_api.settings_report())
            + "\n\nЯкщо змінна тут «не задано», а в Railway вона є — "
              "перевірте назву (без пробілів), той самий сервіс і середовище, "
              "і що після додавання був новий деплой.")
        return
    await msg.answer("⏳ Читаю таблицю напряму…")
    import time
    t = time.perf_counter()
    lines, ok = await sheets_api.check()
    ms = (time.perf_counter() - t) * 1000
    head = ("✅ <b>Прямий доступ працює</b>" if ok
            else "⚠️ <b>Схема аркушів розійшлася</b>")
    body = ([head, f"Читання заголовків: {ms:.0f} мс", ""]
            + sheets_api.settings_report() + [""] + lines)
    if ok:
        import dropshipper_export
        body += ["", "📊 " + await sheets_api.counts(),
                 "", "<b>Таблиці дропшиперів</b>"] + await dropshipper_export.check()
    else:
        body += ["", "Поки схема не зійдеться, прямим читанням довіряти не "
                 "можна: бот брав би сусідню колонку. Приведіть заголовки до "
                 "очікуваних або приберіть <code>ORDERS_SHEET_ID</code>."]
    await msg.answer("\n".join(body))


@router.message(Command("recount"))
async def cmd_recount(msg: Message):
    """Перерахувати «Зарезервовано» й «Отримано» з таблиці замовлень."""
    if not _is_admin(msg.from_user.id):
        return
    import stock_recount
    parts = (msg.text or "").split()
    do_write = len(parts) > 1 and parts[1].lower() in ("write", "запис")
    await msg.answer("⏳ Рахую залишки з таблиці замовлень…")
    lines, n, err = await stock_recount.run(write=do_write)
    if err:
        await msg.answer(f"⚠️ {err}")
        return
    head = (f"✅ <b>Залишки перераховано</b>, виправлено рядків: {n}"
            if do_write else "🧮 <b>Перерахунок залишків</b> (нічого не "
                             "записано)")
    tail = ([] if do_write else
            ["", "Щоб застосувати — <code>/recount write</code>"])
    await msg.answer("\n".join([head, ""] + lines + tail)[:4000])
    if do_write:
        import stock
        stock.invalidate()


@router.message(Command("npttn"))
async def cmd_np_ttn(msg: Message):
    """/npttn <номер> — спитати НП про одну накладну й виправити таблицю.

    Потрібно, коли в таблиці стоїть статус, який більше не відповідає
    дійсності: бот опитує не всі рядки (накладні з кінцевим статусом
    свідомо пропускає), тож одна команда рятує від ручного правлення.
    """
    if not _is_admin(msg.from_user.id):
        return
    parts = (msg.text or "").split()
    ttn = re.sub(r"\D", "", parts[1]) if len(parts) > 1 else ""
    if not ttn:
        await msg.answer("Використання: <code>/npttn 20451554177513</code>")
        return
    import np_tracking
    import sheets_api
    await msg.answer(f"⏳ Питаю НП про <code>{ttn}</code>…")

    rows, err = await sheets_store.fetch_orders(0, 500)
    if err:
        await msg.answer(f"⚠️ Таблиця не відповіла: {err}")
        return
    mine = [r for r in (rows or []) if str(r.get("ttn") or "").strip() == ttn]
    was = str((mine[0].get("np_status") if mine else "") or "").strip()
    phone = str((mine[0].get("recipient_phone") if mine else "") or "").strip()

    try:
        statuses = await np_tracking.fetch_statuses([{"ttn": ttn, "phone": phone}])
    except Exception as e:  # noqa: BLE001
        await msg.answer(f"⚠️ НП не відповіла: {e}")
        return
    fresh = statuses.get(ttn)
    if not fresh:
        await msg.answer(
            f"❔ НП не дала статусу по <code>{ttn}</code>.\n"
            f"У таблиці: <b>{was or '—'}</b>\n\n"
            "Найчастіше це означає, що номера немає в НП (видалено назовсім) "
            "або телефон отримувача в таблиці не той, що в накладній.")
        return

    body = [f"📦 <code>{ttn}</code>",
            f"У таблиці: <b>{was or '—'}</b>",
            f"НП каже: <b>{fresh['status']}</b> (код {fresh['code']})"]
    if not mine:
        body.append("\n⚠️ Рядка з цією накладною в таблиці немає — писати "
                    "нікуди. Перевірте номер.")
    elif fresh["status"] == was:
        body.append("\nЗбігається, правити нічого.")
    else:
        n, perr = await sheets_store.push_ttn_statuses(
            [{"ttn": ttn, "np_status": fresh["status"]}])
        body.append(f"\n✅ Оновлено рядків: {n}" if not perr
                    else f"\n⚠️ Не записалось: {perr}")
        body.append(f"Замовлення №{mine[0].get('order_no', '?')}")
    await msg.answer("\n".join(body))


@router.message(Command("np_sync"))
async def cmd_np_sync(msg: Message):
    """Перевірити статуси НП прямо зараз, не чекаючи щогодинного циклу."""
    if not _is_admin(msg.from_user.id):
        return
    import np_tracking
    await msg.answer("⏳ Питаю Нову Пошту про статуси…")
    stats = {}
    try:
        n, err = await np_tracking.poll_once(msg.bot, stats)
    except Exception as e:  # noqa: BLE001
        await msg.answer(f"⚠️ Не вдалося: {e}")
        return
    if err:
        await msg.answer(f"⚠️ {err}")
        return
    # «Оновлено 0» однаково виглядає і коли накладних немає, і коли НП не
    # відповіла, і коли статуси справді ті самі — тому показуємо, що саме
    body = [f"✅ <b>Готово. Оновлено рядків: {n}</b>", ""]
    last = np_tracking.LAST_RUN
    if last.get("at"):
        body.append(f"🕑 Щогодинний цикл: остання перевірка {last['at']}, "
                    f"накладних {last.get('ttns', 0)}, оновлено "
                    f"{last.get('updated', 0)}"
                    + (f", помилка: {last['error']}" if last.get("error") else ""))
    else:
        body.append(f"🕑 Щогодинний цикл ще не проходив (перша перевірка через "
                    f"{np_tracking.FIRST_RUN_DELAY} с після старту, далі кожні "
                    f"{config.TTN_POLL_SECONDS // 60} хв)")
    body.append("")
    rows, ttns = stats.get("rows", 0), stats.get("ttns", 0)
    answered = stats.get("answered", 0)
    if not rows:
        body.append("У таблиці немає накладних для перевірки: або ТТН ще не "
                    "створені, або в усіх уже кінцевий статус (отримано, "
                    "повернуто, видалено).")
    else:
        body.append(f"Накладних у роботі: <b>{ttns}</b> (рядків {rows}), "
                    f"НП відповіла про <b>{answered}</b>")
        if answered < ttns:
            body.append("❔ Про решту НП статусу не дала — перевірте номер "
                        "накладної й телефон отримувача в таблиці: для "
                        "повного статусу вони мусять збігатися з накладною.")
        if n == 0 and answered:
            body.append("Статуси в НП ті самі, що в таблиці — писати нічого.")
        lines = stats.get("lines") or []
        if lines:
            body += ["", "<b>Що каже НП</b>"] + lines[:15]
            if len(lines) > 15:
                body.append(f"…і ще {len(lines) - 15}")
    await msg.answer("\n".join(body)[:4000])


@router.message(Command("np_setup"))
async def cmd_np_setup(msg: Message, state: FSMContext):
    if not _is_admin(msg.from_user.id):
        return
    await state.clear()
    await state.set_state(NPSetup.api_key)
    await msg.answer(
        "🔧 <b>Налаштування Нової Пошти</b>\n\n"
        "Надішліть ваш <b>API-ключ</b> одним повідомленням.\n"
        "Взяти його: new.novaposhta.ua → Налаштування → Безпека → API-ключі.\n\n"
        "Скасувати: /cancel")


@router.message(Command("cancel"))
async def cmd_cancel(msg: Message, state: FSMContext):
    if not _is_admin(msg.from_user.id):
        return
    await state.clear()
    await msg.answer("Скасовано.")


@router.message(NPSetup.api_key, F.text)
async def np_key(msg: Message, state: FSMContext):
    key = msg.text.strip()
    if len(key) < 20:
        await msg.answer("⚠️ Це не схоже на API-ключ. Спробуйте ще раз:")
        return
    await msg.answer("⏳ Перевіряю ключ…")
    try:
        info = await np.get_sender_info(key)
    except np.NPError as e:
        await msg.answer(f"⚠️ Нова Пошта відповіла: {e}\n"
                         "Перевірте ключ і надішліть ще раз:")
        return
    np_store.save(api_key=key, sender_ref=info["sender_ref"],
                  contact_ref=info["contact_ref"])
    await state.update_data(contact_name=info["contact_name"])
    text = (f"✅ Ключ працює!\n"
            f"Відправник: <b>{info['sender_name']}</b>\n"
            f"Контактна особа: {info['contact_name']}\n\n")
    if info["phone"]:
        np_store.save(phone="+" + re.sub(r"\D", "", info["phone"])
                      if not info["phone"].startswith("+") else info["phone"])
        await state.set_state(NPSetup.city)
        await msg.answer(text + "🏙 Тепер введіть <b>місто, з якого відправляєте</b>:")
    else:
        await state.set_state(NPSetup.phone)
        await msg.answer(text + "📞 Введіть <b>телефон відправника</b> "
                                "(наприклад 0671234567):")


@router.message(NPSetup.phone, F.text)
async def np_phone(msg: Message, state: FSMContext):
    digits = re.sub(r"\D", "", msg.text)
    if digits.startswith("380") and len(digits) == 12:
        phone = "+" + digits
    elif digits.startswith("0") and len(digits) == 10:
        phone = "+38" + digits
    else:
        await msg.answer("⚠️ Невірний формат. Приклад: 0671234567. Ще раз:")
        return
    np_store.save(phone=phone)
    await state.set_state(NPSetup.city)
    await msg.answer("🏙 Введіть <b>населений пункт, з якого відправляєте</b>:")


@router.message(NPSetup.city, F.text)
async def np_city(msg: Message, state: FSMContext):
    query = msg.text.strip()
    try:
        found = await np.search_city_page(query)
    except np.NPError as e:
        await msg.answer(f"⚠️ Помилка НП: {e}\nСпробуйте ще раз:")
        return
    if not found["cities"]:
        await msg.answer("⚠️ Не знайдено. Введіть назву населеного пункту ще раз:")
        return
    await state.update_data(cities=found["cities"], city_query=query,
                            city_page=1, city_total=found["total"],
                            city_has_next=found["has_next"])
    await state.set_state(NPSetup.city_pick)
    await msg.answer("Оберіть населений пункт:",
                     reply_markup=_npc_kb(found["cities"], 1, found["has_next"]))


def _npc_kb(cities, page: int, has_next: bool):
    rows = [[InlineKeyboardButton(text=c["label"][:90],
                                  callback_data=f"npc:{page}:{i}")]
            for i, c in enumerate(cities)]
    nav = []
    if page > 1:
        nav.append(InlineKeyboardButton(text="⬅️ Попередні",
                                       callback_data=f"npcp:{page - 1}"))
    if has_next:
        nav.append(InlineKeyboardButton(text="Наступні ➡️",
                                       callback_data=f"npcp:{page + 1}"))
    if nav:
        rows.append(nav)
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.startswith("npcp:"), NPSetup.city_pick)
async def np_city_page(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    page = int(cb.data.split(":")[1])
    if page < 1 or page > data["city_page"] + 1 or (
            page > data["city_page"] and not data.get("city_has_next")):
        await cb.answer("Сторінка недоступна", show_alert=True)
        return
    try:
        found = await np.search_city_page(data["city_query"], page=page)
    except np.NPError as e:
        await cb.answer(f"Помилка НП: {e}"[:180], show_alert=True)
        return
    if not found["cities"]:
        await cb.answer("Більше населених пунктів немає", show_alert=True)
        return
    await state.update_data(cities=found["cities"], city_page=page,
                            city_total=found["total"],
                            city_has_next=found["has_next"])
    await cb.message.edit_text(
        f"Оберіть населений пункт (сторінка {page}):",
        reply_markup=_npc_kb(found["cities"], page, found["has_next"]))
    await cb.answer()


def _wh_kb(whs, page: int):
    per = 8
    chunk = whs[page * per:(page + 1) * per]
    rows = [[InlineKeyboardButton(
        text=(w["name"][:55] + "…") if len(w["name"]) > 55 else w["name"],
        callback_data=f"npw:{page * per + i}")] for i, w in enumerate(chunk)]
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️", callback_data=f"npwp:{page - 1}"))
    if (page + 1) * per < len(whs):
        nav.append(InlineKeyboardButton(text="➡️", callback_data=f"npwp:{page + 1}"))
    if nav:
        rows.append(nav)
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.startswith("npc:"), NPSetup.city_pick)
async def np_city_pick(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    try:
        _, page, index = cb.data.split(":")
        if int(page) != data["city_page"]:
            raise ValueError("stale city selection")
        city = data["cities"][int(index)]
    except (IndexError, ValueError, KeyError):
        await cb.answer("Сторінку змінено. Оберіть пункт ще раз.", show_alert=True)
        return
    try:
        whs = await np.all_warehouses(city["ref"])
    except np.NPError as e:
        await cb.message.edit_text(f"⚠️ Помилка НП: {e}")
        await cb.answer()
        return
    np_store.save(city_ref=city["ref"], city_name=city.get("label", city["name"]))
    await state.update_data(whs=whs)
    await state.set_state(NPSetup.wh_pick)
    await cb.message.edit_text(
        f"📍 {city.get('label', city['name'])} — оберіть <b>відділення, з якого відправляєте</b>:",
        reply_markup=_wh_kb(whs, 0))
    await cb.answer()


@router.callback_query(F.data.startswith("npwp:"), NPSetup.wh_pick)
async def np_wh_page(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    await cb.message.edit_reply_markup(
        reply_markup=_wh_kb(data["whs"], int(cb.data.split(":")[1])))
    await cb.answer()


@router.callback_query(F.data.startswith("npw:"), NPSetup.wh_pick)
async def np_wh_pick(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    wh = data["whs"][int(cb.data.split(":")[1])]
    np_store.save(warehouse_ref=wh["ref"], warehouse_name=wh["name"])
    await state.clear()
    await cb.message.edit_text(
        "🎉 <b>Нову Пошту налаштовано!</b>\n\n"
        f"Відправка: {np_store.get('city_name')}, {wh['name']}\n"
        f"Телефон: {np_store.get('phone')}\n\n"
        "Бот уже може створювати ТТН. ❗️Щоб налаштування пережили "
        "перезапуск хостингу, додайте в Railway → Variables ці рядки "
        "(надішлю наступним повідомленням).")
    await cb.message.answer(f"<code>{np_store.env_lines()}</code>")
    await cb.answer()


@router.message(Command("np_check"))
async def cmd_np_check(msg: Message):
    if not _is_admin(msg.from_user.id):
        return
    if np_store.is_ready():
        await msg.answer("✅ НП налаштовано.\n"
                         f"Відправка: {np_store.get('city_name') or '—'}, "
                         f"{np_store.get('warehouse_name') or '—'}\n"
                         f"Телефон: {np_store.get('phone')}")
    else:
        missing = [k for k, v in np_store.all_values().items() if not v]
        await msg.answer("⚠️ НП не налаштовано повністю. Бракує: "
                         + ", ".join(missing) + "\nЗапустіть /np_setup")


@router.callback_query(F.data.startswith("approve:"))
async def cb_approve(cb: CallbackQuery):
    if not _is_admin(cb.from_user.id):
        await cb.answer("Лише для адміністратора", show_alert=True)
        return
    user_id = int(cb.data.split(":")[1])
    who = f"@{cb.from_user.username}" if cb.from_user.username else str(cb.from_user.id)
    info, err = await storage.approve(user_id, who)
    note = f"\n\n✅ Схвалено ({info.get('name', '')})"
    if err:
        note += (f"\n⚠️ У таблицю не записалось: {err}\n"
                 "Доступ діятиме до перезапуску — перевірте SHEET_WEBHOOK_URL")
    await cb.message.edit_text(cb.message.html_text + note)
    try:
        await cb.bot.send_message(
            user_id, "✅ Вам відкрито доступ! Можете оформлювати замовлення.",
            reply_markup=kb.main_menu())
    except Exception:  # noqa: BLE001
        pass
    await cb.answer("Схвалено")


@router.callback_query(F.data.startswith("deny:"))
async def cb_deny(cb: CallbackQuery):
    if not _is_admin(cb.from_user.id):
        await cb.answer("Лише для адміністратора", show_alert=True)
        return
    user_id = int(cb.data.split(":")[1])
    who = f"@{cb.from_user.username}" if cb.from_user.username else str(cb.from_user.id)
    await storage.deny(user_id, who)
    await cb.message.edit_text(cb.message.html_text + "\n\n🚫 Відхилено")
    await cb.answer("Відхилено")


@router.message(Command("users"))
async def cmd_users(msg: Message):
    if not _is_admin(msg.from_user.id):
        return
    users = storage.approved_users()
    if not users:
        await msg.answer("Схвалених дропшиперів поки немає.")
        return
    lines = [f"• {u.get('name', '?')} (@{u.get('username') or '—'}, id {uid})"
             for uid, u in users.items()]
    await msg.answer("👥 <b>Схвалені дропшипери:</b>\n" + "\n".join(lines))


@router.message(Command("block"))
async def cmd_block(msg: Message):
    if not _is_admin(msg.from_user.id):
        return
    parts = msg.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        await msg.answer("Використання: <code>/block ID_користувача</code>")
        return
    who = f"@{msg.from_user.username}" if msg.from_user.username else str(msg.from_user.id)
    await storage.deny(int(parts[1]), who)
    await msg.answer("🚫 Доступ закрито.")


@router.message(Command("reload"))
async def cmd_reload(msg: Message):
    if not _is_admin(msg.from_user.id):
        return
    before = len(catalog.items())
    await msg.answer("⏳ Оновлюю каталог із Google Таблиці (усі вкладки)…")
    n, err = await catalog.reload_from_google()
    if err:
        await msg.answer(f"⚠️ Не вдалося: {err}")
    else:
        cats = "\n".join(
            f"• {c} — {sum(1 for i in catalog.items() if catalog.category_of(i) == c)}"
            for c in catalog.categories())
        rep = catalog.last_report()
        tabs = ("\n\n<i>Вкладки: " + "; ".join(rep) + "</i>") if rep else ""
        await msg.answer(f"✅ Каталог оновлено: <b>{n}</b> товарів "
                         f"(було {before}).\n\n{cats}{tabs}"[:4000])


@router.message(Command("pending"))
async def cmd_pending(msg: Message):
    """Хто чекає на схвалення."""
    if not _is_admin(msg.from_user.id):
        return
    p = storage.pending_users()
    if not p:
        await msg.answer("Заявок на доступ немає.")
        return
    for uid, u in list(p.items())[:20]:
        uname = f"@{u.get('username')}" if u.get("username") else "без username"
        await msg.answer(f"⏳ <b>{u.get('name', '?')}</b> ({uname}, "
                         f"id <code>{uid}</code>)",
                         reply_markup=kb.approve_kb(int(uid)))


@router.message(Command("sync"))
async def cmd_sync(msg: Message):
    """Перечитати список дропшиперів із Google Таблиці."""
    if not _is_admin(msg.from_user.id):
        return
    n, err = await storage.sync_from_sheet(force=True)
    if err:
        await msg.answer(f"⚠️ Не вдалося: {err}")
        return
    n_alias, alias_err = await aliases.sync_from_sheet()
    users = storage.approved_users()
    lines = [f"• {u.get('name') or '?'} (@{u.get('username') or '—'}, id {uid})"
             for uid, u in users.items()]
    tail = f"\n🏷 Власних назв: {n_alias}"
    if alias_err:
        tail += f" ⚠️ {alias_err}"
    await msg.answer(f"✅ Синхронізовано: {n} схвалених\n" + "\n".join(lines[:30]) + tail)


ALIAS_HELP = (
    "🏷 <b>Власні назви товарів</b>\n\n"
    "Дропшипер бачить свої назви, а в ТТН і журналі лишається наша.\n\n"
    "<b>Задати:</b>\n"
    "<code>/alias ID ключ = Своя назва</code>\n\n"
    "Ключ — <b>модель</b> (діє на всі розміри) або <b>артикул</b> (лише цей розмір):\n"
    "<code>/alias 123456 Грандія = Ялинка Лапландія</code>\n"
    "<code>/alias 123456 Cr6G-220 = Лапландія 2.2</code>\n\n"
    "<b>Прибрати:</b> <code>/alias ID ключ =</code>\n"
    "<b>Подивитися:</b> <code>/aliases ID</code>\n\n"
    "Так само можна правити в таблиці, аркуш «Назви товарів», далі /sync"
)


@router.message(Command("alias"))
async def cmd_alias(msg: Message):
    if not _is_admin(msg.from_user.id):
        return
    body = msg.text.split(maxsplit=1)
    if len(body) < 2 or "=" not in body[1]:
        await msg.answer(ALIAS_HELP)
        return
    left, name = body[1].split("=", 1)
    parts = left.split(maxsplit=1)
    if len(parts) < 2 or not parts[0].isdigit():
        await msg.answer(ALIAS_HELP)
        return
    uid, key, name = int(parts[0]), parts[1].strip(), name.strip()

    if not name:
        removed = aliases.remove_alias(uid, key)
        err = await sheets_store.push_alias(uid, key, "")
        txt = "🗑 Назву прибрано." if removed else "Такої назви не було."
        await msg.answer(txt + (f"\n⚠️ У таблиці не оновилось: {err}" if err else ""))
        return

    # перевіряємо, що ключ існує в каталозі
    item = catalog.by_article(key)
    known = bool(item) or any(m.lower() == key.lower()
                              for c in catalog.categories()
                              for m in catalog.models(c))
    aliases.set_alias(uid, key, name)
    err = await sheets_store.push_alias(uid, key, name)
    warn = "" if known else ("\n⚠️ У каталозі немає такої моделі/артикула — "
                             "назва збережена, але може не показатись")
    if err:
        warn += f"\n⚠️ У таблицю не записалось: {err}"
    await msg.answer(f"✅ Для id <code>{uid}</code>: «{key}» → <b>{name}</b>{warn}")


@router.message(Command("aliases"))
async def cmd_aliases(msg: Message):
    if not _is_admin(msg.from_user.id):
        return
    parts = msg.text.split()
    if len(parts) == 2 and parts[1].isdigit():
        d = aliases.for_user(int(parts[1]))
        if not d:
            await msg.answer("Для цього дропшипера власних назв немає.")
            return
        lines = [f"• <code>{k}</code> → {v}" for k, v in d.items()]
        await msg.answer(f"🏷 Назви для id <code>{parts[1]}</code>:\n" + "\n".join(lines))
        return
    # без ID — зведення по всіх
    total = 0
    blocks = []
    for uid in list(aliases._cache):
        d = aliases.for_user(int(uid))
        total += len(d)
        blocks.append(f"<b>id {uid}</b> — {len(d)} назв")
    if not blocks:
        await msg.answer("Власних назв ще немає.\n\n" + ALIAS_HELP)
        return
    await msg.answer(f"🏷 Усього назв: {total}\n" + "\n".join(blocks)
                     + "\n\nДеталі: <code>/aliases ID</code>")


GIDS_HELP = (
    "🔢 <b>Вкладки прайсу</b>\n\n"
    "Бот читає прайс по вкладках. Якщо якісь не підтягуються — задайте "
    "їх номери вручну.\n\n"
    "<b>Де взяти номер:</b> відкрийте потрібну вкладку прайсу — в адресі "
    "браузера в кінці буде <code>#gid=123456</code>. Це і є номер.\n\n"
    "<b>Задати:</b> <code>/gids 0 123456 789012</code> (через пробіл або кому)\n"
    "<b>Скинути:</b> <code>/gids auto</code> — бот шукатиме сам\n"
    "<b>Показати:</b> <code>/gids</code>"
)


@router.message(Command("gids"))
async def cmd_gids(msg: Message):
    if not _is_admin(msg.from_user.id):
        return
    import gids_store
    parts = msg.text.split(maxsplit=1)
    if len(parts) == 1:
        cur = gids_store.get()
        state = ("вручну: " + ", ".join(cur)) if cur else "автоматично"
        await msg.answer(f"Зараз: <b>{state}</b>\n\n" + GIDS_HELP)
        return
    arg = parts[1].strip().lower()
    if arg in ("auto", "авто", "скинути", "reset"):
        gids_store.clear()
        await msg.answer("✅ Скинуто — бот шукатиме вкладки сам. "
                         "Тепер запустіть /reload")
        return
    nums = [x for x in re.split(r"[\s,;]+", arg) if x.isdigit()]
    if not nums:
        await msg.answer(GIDS_HELP)
        return
    gids_store.save(nums)
    await msg.answer(f"✅ Збережено вкладок: {len(nums)}\n"
                     + ", ".join(nums) + "\n\nТепер запустіть /reload")


@router.message(Command("catalog"))
async def cmd_catalog(msg: Message):
    if not _is_admin(msg.from_user.id):
        return
    items = catalog.items()
    lines = [f"📦 <b>Каталог: {len(items)} товарів</b>", ""]
    for c in catalog.categories():
        n = sum(1 for i in items if catalog.category_of(i) == c)
        lines.append(f"• {c} — {n}")
    est = [i["article"] for i in items if i.get("weight_estimated")]
    if est:
        lines += ["", f"⚠️ Вага оцінена (немає в прайсі) у {len(est)}: "
                      + ", ".join(est[:12])]
    await msg.answer("\n".join(lines))


@router.message(Command("id"))
async def cmd_id(msg: Message):
    await msg.answer(f"ID цього чату: <code>{msg.chat.id}</code>\n"
                     f"Ваш ID: <code>{msg.from_user.id}</code>")



@router.message(Command("registry_lana", "registry", "registry_other"))
async def cmd_registry_lana(msg: Message):
    """Окремі реєстри Lana і решти дропшиперів; preview не створює ТТН."""
    if not msg.from_user or not _is_admin(msg.from_user.id):
        return
    import lana_registry
    import logging
    parts = (msg.text or "").split()
    command = parts[0].split("@", 1)[0].lower() if parts else ""
    scope = "lana" if command == "/registry_lana" else "other"
    args = parts[1:]
    if args not in ([], ["preview"], ["create"]):
        await msg.answer(f"Використання: {command} або {command} preview", parse_mode=None)
        return
    label = "Lana" if scope == "lana" else "всіх дропшиперів, крім Lana"
    await msg.answer(f"Звіряю замовлення {label} з Новою Поштою…")
    try:
        lines = await lana_registry.run(preview=args == ["preview"], scope=scope)
    except lana_registry.RegistryError as e:
        await msg.answer(str(e), parse_mode=None)
        return
    except Exception:
        logging.getLogger(__name__).warning("Lana registry check failed")
        await msg.answer("Не вдалося завершити перевірку. Перевірте кабінет НП перед повтором; ТТН не редагувалися.", parse_mode=None)
        return
    # No HTML interpolation and no recipient names or phone numbers.
    chunk = ""
    for line in lines:
        if len(chunk) + len(line) + 1 > 3900:
            await msg.answer(chunk, parse_mode=None)
            chunk = ""
        chunk += line[:3800] + "\n"
    if chunk:
        await msg.answer(chunk, parse_mode=None)
