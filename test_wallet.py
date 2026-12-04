"""Financial ledger tests: temporary databases, no production operations."""
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from wallet_core import Ledger, WalletError, payment_plan


class WalletTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/"wallet.sqlite3"
        self.db=Ledger(self.path)

    def deposit(self,uid=1,amount=10000,auto=False,key="a"):
        return self.db.topup(uid,"Test",amount,"file-"+key,"unique-"+key,"hash-"+key,"photo",auto)

    def rows(self,no=101,uid=1,total=8000,cod=0):
        return [{"order_no":no,"dropshipper_id":uid,"price_drop":total,"cod_amount":cod}]

    def debit(self,tx="order1",no=101,total=8000,cod=0,expected=8000,uid=1):
        return self.db.debit_order(uid,"Test",tx,no,total,cod,expected,self.rows(no,uid,total,cod))

    def test_initial_zero_and_pending(self):
        self.assertEqual(self.db.balance(1),0)
        row=self.deposit()
        self.assertEqual(row["status"],"pending")
        self.assertEqual(self.db.balance(1),0)
        approved,changed=self.db.decide(row["tx"],True,99)
        self.assertTrue(changed)
        self.assertEqual(approved["balance_after"],10000)
        self.assertEqual(self.db.balance(1),10000)
        self.assertFalse(self.db.decide(row["tx"],True,99)[1])
        self.assertEqual(self.db.balance(1),10000)

    def test_rejected(self):
        row=self.deposit()
        self.db.decide(row["tx"],False,99)
        self.assertEqual(self.db.balance(1),0)
        self.assertFalse(self.db.decide(row["tx"],True,99)[1])

    def test_auto_only_for_authorized_caller_and_isolated_accounts(self):
        row=self.deposit(auto=True)
        self.assertEqual(row["actor"],"auto:Lana")
        self.assertEqual(self.db.balance(1),10000)
        self.assertEqual(self.db.balance(2),0)

    def test_receipt_duplicate_cross_user_and_renamed(self):
        self.deposit(auto=True)
        with self.assertRaises(WalletError):
            self.deposit(uid=2,key="a",auto=True)
        with self.assertRaises(WalletError):
            self.db.topup(2,"Other",10000,"new-file","different-id","hash-a","document",True)
        self.assertEqual(self.db.balance(2),0)

    def test_full_order_and_replay_after_restart(self):
        self.deposit(auto=True)
        row,created=self.debit()
        self.assertTrue(created)
        self.assertEqual(row["balance_after"],2000)
        self.db=Ledger(self.path)
        self.assertFalse(self.debit()[1])
        self.assertEqual(self.db.balance(1),2000)
        self.assertEqual(self.db.max_order_no(),101)
        pending=self.db.unsynced_orders()
        self.assertEqual(len(pending),1)
        self.assertEqual(json.loads(pending[0]["rows_json"]),self.rows())
        self.db.mark_order_synced("order1")
        self.assertEqual(self.db.unsynced_orders(),[])

    def test_partial_payment(self):
        self.deposit(amount=5000,auto=True)
        with self.assertRaises(WalletError):
            self.debit(cod=2999,expected=5000)
        self.assertEqual(self.db.balance(1),5000)
        row,_=self.debit(cod=3000,expected=5000)
        self.assertEqual(row["amount"],-5000)
        self.assertEqual(self.db.balance(1),0)

    def test_quote_change_no_debit(self):
        self.deposit(amount=9000,auto=True)
        with self.assertRaises(WalletError):
            self.debit(expected=5000,cod=3000)
        self.assertEqual(self.db.balance(1),9000)
        self.assertEqual(self.db.unsynced_orders(),[])

    def test_multi_item_total_and_mismatched_rows(self):
        self.deposit(auto=True)
        rows=self.rows(total=3000)+self.rows(total=5000)
        row,created=self.db.debit_order(1,"Test","multi",101,8000,0,8000,rows)
        self.assertTrue(created)
        self.assertEqual(row["amount"],-8000)
        self.assertEqual(len(json.loads(self.db.order("multi")["rows_json"])),2)

    def test_refund_exactly_once(self):
        self.deposit(auto=True)
        self.debit()
        row,created=self.db.refund(101,99,"cancelled")
        self.assertTrue(created)
        self.assertEqual(row["amount"],8000)
        self.assertFalse(self.db.refund(101,99,"retry")[1])
        self.assertEqual(self.db.balance(1),10000)

    def test_concurrent_confirmation_never_overdraws(self):
        self.deposit(auto=True)
        def attempt(n):
            try:
                return self.debit(tx=f"order{n}",no=100+n)[1]
            except WalletError:
                return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(attempt,[1,2]))
        self.assertEqual(sum(results),1)
        self.assertEqual(self.db.balance(1),2000)

    def test_reject_invalid_amounts(self):
        for amount in (0,-1,True,1.5):
            with self.assertRaises(WalletError):
                self.deposit(amount=amount)
        self.assertEqual(self.db.balance(1),0)

    def test_dirty_ack_does_not_erase_pending_approval(self):
        row=self.deposit()
        self.db.decide(row["tx"],True,99)
        self.db.mark_clean(row)
        self.assertEqual(len(self.db.dirty()),1)
        self.assertEqual(self.db.dirty()[0]["status"],"approved")

    def test_payment_plan_bounds(self):
        self.assertEqual(payment_plan(10000,8000,0),8000)
        self.assertEqual(payment_plan(5000,8000,3000),5000)
        for vals in [(0,8000,8000),(5000,8000,2999),(10000,8000,-1)]:
            with self.assertRaises(WalletError):
                payment_plan(*vals)
