from datetime import datetime
import sqlite3
import unittest
from unittest.mock import AsyncMock

from checkbox_shifts import KYIV, ShiftManager


class ShiftTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.manager = ShiftManager()
        self.register = {"id": "r", "has_shift": False}
        self.shift = {"id": "s", "cash_register": {"id": "r"}, "status": "OPENED",
                      "opened_at": "2026-12-04T08:00:00+02:00"}
        self.close_at = datetime(2026, 12, 4, 23, 50, tzinfo=KYIV)
        self.start = self.close_at.replace(hour=9, minute=0)

    async def run_sync(self, demand, now, *responses):
        self.api = AsyncMock(side_effect=responses)
        return await self.manager.sync(self.db, demand, now, self.close_at, self.api)

    async def test_open_only_on_demand_and_confirm(self):
        self.assertFalse(await self.run_sync(False, self.start, self.register))
        self.assertFalse(await self.run_sync(True, self.start, self.register, dict(self.shift, status="CREATED")))
        self.assertEqual(self.api.await_args.kwargs["json"]["auto_close_at"], self.close_at.isoformat())
        self.assertTrue(await self.run_sync(True, self.start, self.register, self.shift))

    async def test_restart_close_and_confirm_without_new_orders(self):
        register = dict(self.register, has_shift=True)
        self.assertFalse(await self.run_sync(False, self.close_at, register, self.shift,
                                             {"results": [1]}))
        self.assertFalse(await self.run_sync(False, self.close_at, register, self.shift,
                                             {"results": []}, self.shift, {"status": "CLOSING"}))
        self.assertEqual(self.api.await_args.args[:2], ("POST", "/shifts/close"))
        closed = dict(self.shift, status="CLOSED", z_report={"id": "z"})
        self.assertFalse(await self.run_sync(True, self.close_at, self.register, closed))
        self.assertIsNone(self.db.execute("select id from tracked_shift").fetchone())

    async def test_foreign_register_and_late_open(self):
        self.assertFalse(await self.run_sync(True, self.close_at, self.register))
        with self.assertRaises(ValueError):
            await self.run_sync(True, self.start, dict(self.register, has_shift=True),
                                dict(self.shift, cash_register={"id": "other"}))
