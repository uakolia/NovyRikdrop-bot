"""Wallet integration tests with mocked APIs, never creates a real TTN."""
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import handlers_order as flow
import handlers_wallet as wallet
import keyboards
import wallet_checkout as checkout


class CheckoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_lana_only_verified_id(self):
        with patch.dict(os.environ,{"WALLET_LANA_ID":"12345"}):
            self.assertTrue(await wallet.lana_auto(12345))
            self.assertFalse(await wallet.lana_auto(12346))
        with patch.dict(os.environ,{"WALLET_LANA_ID":""}):
            self.assertFalse(await wallet.lana_auto(12345))

    async def test_stale_button_no_checkout(self):
        cb=SimpleNamespace(data="wconfirm:old",answer=AsyncMock())
        state=SimpleNamespace(get_data=AsyncMock(return_value={"payment":"з балансу","wallet_token":"new"}))
        with patch.object(checkout,"_confirm_locked",new_callable=AsyncMock) as submit:
            await checkout.confirm(cb,state)
            submit.assert_not_awaited()
            cb.answer.assert_awaited_once()

    async def test_ai_draft_cannot_debit(self):
        cb=SimpleNamespace(data="wconfirm:token",answer=AsyncMock())
        state=SimpleNamespace(get_data=AsyncMock(return_value={"payment":"з балансу","wallet_token":"token","ai_draft":True}))
        with patch.object(checkout,"_confirm_locked",new_callable=AsyncMock) as submit:
            await checkout.confirm(cb,state)
            submit.assert_not_awaited()

    async def test_wallet_cannot_use_old_confirmation(self):
        cb=SimpleNamespace(answer=AsyncMock())
        state=SimpleNamespace(get_data=AsyncMock(return_value={"payment":"з балансу"}))
        with patch.object(flow,"_finalize",new_callable=AsyncMock) as finish:
            await flow.confirm_order(cb,state)
            finish.assert_not_awaited()
            cb.answer.assert_awaited_once()

    def test_wallet_menu_option(self):
        callbacks=lambda kb:[b.callback_data for row in kb.inline_keyboard for b in row]
        self.assertIn("pay:з балансу",callbacks(keyboards.payment_kb(True)))
        self.assertNotIn("pay:з балансу",callbacks(keyboards.payment_kb(False)))
        self.assertIn("wallet:open",callbacks(keyboards.main_menu(1)))
        self.assertIn("pay:післяплата",callbacks(keyboards.payment_kb(True)))

    def test_multi_item_row_snapshot(self):
        user=SimpleNamespace(id=123,username="test",full_name="Test")
        data={"sale_price":12000,"cod_amount":3000,"fio":"Test Test","phone":"0000000000",
              "city":{"name":"Test City"},"warehouse":{"name":"Test office"}}
        cart=[{"article":"A","qty":2,"unit_sale_price":4000},{"article":"B","qty":1,"unit_sale_price":4000}]
        def lookup(article):
            return {"article":article,"model_ua":"Test","price":2500 if article=="A" else 3000}
        with patch.object(flow.catalog,"by_article",side_effect=lookup),patch.object(flow.catalog,"drop_price",side_effect=lambda item,uid:item["price"]),patch.object(flow.catalog,"size_label",return_value="2 м"):
            rows=checkout.prepare_rows(flow,user,data,cart,101,"test-tx",5000)
        self.assertEqual(sum(row["price_drop"] for row in rows),8000)
        self.assertTrue(all(row["cod_amount"]==3000 for row in rows))
        self.assertTrue(all("Баланс ID: test-tx" in row["comment"] for row in rows))
        self.assertTrue(all(row["payment_proof"]=="списано з балансу" for row in rows))


class WalletDraftTests(unittest.IsolatedAsyncioTestCase):
    async def test_view_does_not_clear_order(self):
        cb=SimpleNamespace(from_user=SimpleNamespace(id=42),answer=AsyncMock(),
                           message=SimpleNamespace(answer=AsyncMock()))
        state=SimpleNamespace(get_state=AsyncMock(return_value="Order:phone"),clear=AsyncMock())
        with patch.object(wallet,"enabled",return_value=True),patch.object(wallet,"ledger",return_value=SimpleNamespace(balance=lambda uid:5000)):
            await wallet.open_wallet(cb,state)
        state.clear.assert_not_awaited()
        cb.message.answer.assert_awaited_once()

    async def test_deposit_preserves_draft_across_restart(self):
        import tempfile
        from pathlib import Path
        from aiogram.fsm.storage.base import StorageKey
        from order_storage import OrderStorage
        key=StorageKey(bot_id=1,chat_id=42,user_id=42)
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/"draft.sqlite3"
            store=OrderStorage(path)
            await store.set_state(key,"Order:phone")
            draft={"cart":[{"article":"A","qty":2}],"phone":"test","wallet_tx":"keep"}
            await store.set_data(key,draft)
            await store.begin_deposit(key,"Deposit:amount")
            self.assertEqual(await store.get_state(key),"Deposit:amount")
            data=await store.get_data(key)
            data["wallet_amount"]=5000
            await store.set_data(key,data)
            await store.set_state(key,"Deposit:receipt")
            await store.close()
            store=OrderStorage(path)
            self.assertEqual(await store.get_state(key),"Deposit:receipt")
            self.assertEqual((await store.get_data(key))["wallet_amount"],5000)
            self.assertTrue(await store.finish_deposit(key))
            self.assertEqual(await store.get_state(key),"Order:phone")
            self.assertEqual(await store.get_data(key),draft)
            await store.close()

    async def test_deposit_without_order_restores_empty(self):
        import tempfile
        from pathlib import Path
        from aiogram.fsm.storage.base import StorageKey
        from order_storage import OrderStorage
        key=StorageKey(bot_id=1,chat_id=42,user_id=42)
        with tempfile.TemporaryDirectory() as directory:
            store=OrderStorage(Path(directory)/"draft.sqlite3")
            await store.begin_deposit(key,"Deposit:amount")
            self.assertFalse(await store.finish_deposit(key))
            self.assertIsNone(await store.get_state(key))
            self.assertEqual(await store.get_data(key),{})
            await store.close()

class PreorderTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_partners_can_preorder_any_tree_but_not_accessories(self):
        trees = {"A": {"article": "A", "model_ua": "Грандія Преміум", "stock_sheet": 0},
                 "B": {"article": "B", "model_ua": "Грандія Преміум", "stock_sheet": 3},
                 "WR-A": {"article": "WR-A", "model_ua": "Вінок", "stock_sheet": 0}}
        with patch.object(flow.catalog, "by_article", side_effect=trees.get), patch.object(flow.stock, "row_for", new=AsyncMock(return_value=None)):
            for uid in (123, 456):
                self.assertIsNone(await flow.stock.order_limit(uid, "A"))
                self.assertEqual(await flow.stock.order_limit(uid, "WR-A"), 0)
            self.assertTrue(flow.stock.preorder_required("A", 0, 1))
            self.assertTrue(flow.stock.preorder_required("A", -1, 1))
            self.assertFalse(flow.stock.preorder_required("B", 3, 3))
            self.assertTrue(flow.stock.preorder_required("B", 3, 4))
            self.assertFalse(flow.stock.preorder_required("WR-A", 0, 1))
            self.assertFalse(flow.stock.preorder_required("A", None, 1))

    async def test_out_of_stock_qty_requires_preorder_button(self):
        item = {"article": "A", "model_ua": "Грандія Преміум", "stock_sheet": 0}
        cb = SimpleNamespace(data="qty:1", from_user=SimpleNamespace(id=42), answer=AsyncMock())
        state = SimpleNamespace(get_data=AsyncMock(return_value={"article": "A", "cart": []}), update_data=AsyncMock())
        with patch.object(flow.catalog, "by_article", return_value=item), patch.object(flow.stock, "available", new=AsyncMock(return_value=0)), patch.object(flow, "_send", new=AsyncMock()) as send, patch.object(flow, "show_cart", new=AsyncMock()) as show_cart:
            await flow.pick_qty(cb, state)
            state.update_data.assert_not_awaited()
            self.assertIn(flow.stock.PREORDER_WARNING, send.await_args.args[1])
            button = send.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
            self.assertEqual(button.callback_data, "preqty:1")
            cb.data = button.callback_data
            await flow.pick_qty(cb, state)
            state.update_data.assert_awaited_once_with(cart=[{"article": "A", "qty": 1, "preorder": True}])
            show_cart.assert_awaited_once()

    async def test_confirmation_marks_ai_or_newly_unavailable_tree(self):
        item = {"article": "A", "model_ua": "Грандія Преміум"}
        cart = [{"article": "A", "qty": 2, "unit_sale_price": 1000}]
        with patch.object(flow.catalog, "by_article", return_value=item), patch.object(flow.stock, "available", new=AsyncMock(return_value=1)):
            marked = await flow.mark_preorders(42, cart)
            self.assertTrue(marked[0]["preorder"])
            self.assertNotIn("preorder", cart[0])
        with patch.object(flow.stock, "available", new=AsyncMock(return_value=9)):
            self.assertEqual(await flow.mark_preorders(42, marked), marked)
