import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import novapay_receipts as nr


class PaymentControlTests(unittest.TestCase):
    def setUp(self):
        self.rows = [dict(article="A", product="Ялинка", size="2 м", qty=3,
                          recipient_phone="380991234567", order_no=42, sale_price=15000)]
        self.shipment = dict(payment_control=11890, ttn="20450000000000", sender_phone="380501234567")

    def test_exact_settlement_and_no_double_count(self):
        body = nr.draft(self.rows, self.shipment)["receipt_body"]
        self.assertEqual(body["payments"][0]["value"], 1189000)
        self.assertEqual(sum(g["good"]["price"] * g["quantity"] // 1000 for g in body["goods"]), 1189000)
        self.assertEqual(sum(g["quantity"] for g in body["goods"]), 3000)

    def test_no_control(self):
        with patch.object(nr, "database", side_effect=AssertionError):
            nr.queue(self.rows, dict(self.shipment, payment_control=0))

    def test_duplicate_waybill(self):
        with tempfile.TemporaryDirectory() as d:
            import sys, types
            store = types.SimpleNamespace(db_path=lambda n:Path(d)/n)
            with patch.dict(sys.modules, order_storage=store):
                nr.queue(self.rows, self.shipment)
                nr.queue(self.rows, self.shipment)
                with sqlite3.connect(Path(d)/"novapay-receipts.sqlite3") as db:
                    self.assertEqual(db.execute("select count(*) from drafts").fetchone()[0], 1)
