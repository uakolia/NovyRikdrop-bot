"""Глобальний фільтр доступу: усе, крім /start і звернень, лише для схвалених."""
from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject

import keyboards as kb
import storage

# що дозволено НЕсхваленому користувачу
ALLOWED_COMMANDS = {"/start", "/help", "/id"}
ALLOWED_CALLBACKS = {"help", "support:new", "support:back"}

DENIED = ("⛔️ Доступ до бота ще не відкрито.\n\n"
          "Ваш запит у менеджера — щойно вас схвалять, прийде повідомлення. "
          "Якщо чекаєте довго, напишіть менеджеру напряму.")


class ApprovalMiddleware(BaseMiddleware):
    async def __call__(self, handler, event: TelegramObject, data: dict):
        user = data.get("event_from_user")
        if user is None or storage.is_approved(user.id):
            return await self.approved(handler,event,data)

        # Не знайшли в списку — можливо, список просто не підтягнувся при
        # старті (після редеплою локального файлу немає). Перечитуємо аркуш,
        # перш ніж відмовляти; частота обмежена в storage.
        if await storage.ensure_synced(user.id):
            return await self.approved(handler,event,data)

        # НЕсхвалений: пропускаємо лише /start, допомогу та звернення
        if isinstance(event, Message):
            text = (event.text or "").strip().split()[0].lower() if event.text else ""
            state = data.get("state")
            cur = await state.get_state() if state else None
            if text in ALLOWED_COMMANDS or (cur or "").startswith("Support"):
                return await handler(event, data)
            await event.answer(DENIED)
            return None

        if isinstance(event, CallbackQuery):
            if event.data in ALLOWED_CALLBACKS:
                return await handler(event, data)
            await event.answer("Доступ ще не схвалено менеджером", show_alert=True)
            return None

        return None


    async def approved(self,handler,event,data):
        state=data.get("state")
        if state and (await state.get_state() or "").startswith("Deposit:"):
            if isinstance(event,CallbackQuery) and not (event.data or "").startswith("wallet:"):
                await event.answer("Спочатку завершіть або скасуйте поповнення балансу.",show_alert=True)
                return None
            if isinstance(event,Message) and (event.text or "").startswith("/"):
                command=event.text.split()[0].split("@")[0].lower()
                if command in ("/start","/cancel"):
                    resumed=await state.storage.finish_deposit(state.key)
                    await event.answer("Поповнення скасовано. Чернетку замовлення збережено." if resumed else "Поповнення скасовано.",
                                       reply_markup=kb.main_menu(event.from_user.id))
                else:
                    await event.answer("Спочатку завершіть поповнення або надішліть /cancel.")
                return None
        return await handler(event,data)


def guest_menu():
    return kb.support_only_menu()
