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

    def test_legacy_queue_cannot_be_enrolled_again(self):
        import sys, types
        with tempfile.TemporaryDirectory() as d:
            store = types.SimpleNamespace(db_path=lambda name: Path(d) / name)
            with patch.dict(sys.modules, order_storage=store):
                nr.queue(self.rows, self.shipment)
                with nr.database() as db:
                    db.execute("DELETE FROM newly_issued_waybills")
                nr.queue(self.rows, self.shipment)
                with nr.database() as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM newly_issued_waybills").fetchone(), (0,))
                fresh = dict(self.shipment, ttn="20450000000001")
                nr.queue([dict(self.rows[0], order_no=43)], fresh)
                with nr.database() as db:
                    self.assertEqual(db.execute("SELECT ttn FROM newly_issued_waybills").fetchall(),
                                     [(fresh["ttn"],)])

    def test_only_pickup_codes_authorize_delivery(self):
        import asyncio, sys
        from unittest.mock import AsyncMock, MagicMock
        import receipt_delivery
        with patch.dict(sys.modules, config=MagicMock()):
            import np_tracking
        ttn = self.shipment["ttn"]
        for code in ("", "3", "7", "8", "9", "10", "11", "103", "106"):
            fetch = AsyncMock(return_value={ttn: {"code": code, "pickup_time": "04.12.2026 00:00:00"}})
            with self.subTest(code=code), patch.object(np_tracking, "fetch_statuses", fetch), patch.dict(sys.modules, np_tracking=np_tracking), patch.object(receipt_delivery, "eligible_pickup_time", return_value=True):
                allowed = asyncio.run(receipt_delivery.claimed(MagicMock(), ttn, "380501234567"))
                self.assertEqual(allowed, code in {"9", "10", "11"})

    def test_checkbox_sale_payload_for_existing_queued_rows(self):
        import json
        raw = json.dumps(nr.draft(self.rows, self.shipment))
        body = nr.checkbox_payload(raw)["receipt_body"]
        self.assertTrue(body["goods"])
        self.assertTrue(all(item["is_return"] is False for item in body["goods"]))
        self.assertEqual(body["delivery"], {})
        self.assertEqual(body["payments"][0]["value"], 1189000)

    def test_pickup_cutoff_is_kyiv_time_and_fails_closed(self):
        from receipt_delivery import eligible_pickup_time, KYIV
        from datetime import datetime
        now = datetime(2026, 12, 5, 1, tzinfo=KYIV)
        for value, expected in [
            ("03.12.2026 23:59:59", False), ("04.12.2026 00:00:00", True),
            ("2026-12-03T21:59:59Z", False), ("2026-12-03T22:00:00Z", True),
            ("2026-12-06T10:00:00", False), (None, False), ("", False), ("?", False)
        ]:
            with self.subTest(value=value):
                self.assertEqual(eligible_pickup_time(value, now), expected)
