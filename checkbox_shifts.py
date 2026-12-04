"""Manage the dedicated register against Checkbox's confirmed shift state."""
from datetime import datetime
import logging
from time import monotonic
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)
KYIV = ZoneInfo("Europe/Kyiv")


class ShiftManager:
    def __init__(self):
        self.next_poll = 0
        self.ready = False
        self.day = None
        self.headers = None
        self.refresh_at = 0

    async def check(self, db, demand, login, request):
        now = datetime.now(KYIV)
        deadline = now.replace(hour=23, minute=50, second=0, microsecond=0)
        closing = now >= deadline
        if monotonic() < self.next_poll and self.day == now.date():
            return self.ready and not closing
        self.ready = False
        self.next_poll = 0
        if self.headers is None or monotonic() >= self.refresh_at:
            self.headers = await login()
            self.refresh_at = monotonic() + 600
        try:
            self.ready = await self.sync(db, demand, now, deadline, request)
        except Exception:
            self.headers = None
            raise
        interval = 15 if demand or closing else 45
        if not closing:
            interval = min(interval, (deadline - now).total_seconds())
        self.next_poll = monotonic() + interval
        self.day = now.date()
        return self.ready and not closing

    async def sync(self, db, demand, now, deadline, request):
        register = await request("GET", "/cash-registers/info", self.headers)
        db.execute("CREATE TABLE IF NOT EXISTS tracked_shift (slot INTEGER PRIMARY KEY, id TEXT NOT NULL)")
        saved = db.execute("SELECT id FROM tracked_shift WHERE slot=1").fetchone()
        if saved:
            shift = await request("GET", "/shifts/" + saved[0], self.headers)
            if shift["status"] == "CLOSED":
                if not shift.get("z_report"):
                    raise ValueError("Checkbox: закрита зміна без підтвердженого Z-звіту")
                log.info("Checkbox confirmed CLOSED with Z-report for shift %s", shift["id"])
                with db:
                    db.execute("DELETE FROM tracked_shift WHERE slot=1 AND id=?", saved)
                saved = None
        if not saved:
            if register["has_shift"]:
                shift = await request("GET", "/cashier/shift", self.headers)
            elif demand and now < deadline:
                # Stable ID makes retries after a lost open response idempotent.
                sid = str(uuid5(NAMESPACE_URL, f"checkbox:{register['id']}:{now.date()}"))
                shift = await request("POST", "/shifts", self.headers,
                                      json={"id": sid, "auto_close_at": deadline.isoformat()})
            else:
                return False
            if shift["cash_register"]["id"] != register["id"]:
                raise ValueError("Checkbox: зміна іншої каси")
            with db:
                db.execute("INSERT OR REPLACE INTO tracked_shift VALUES (1, ?)", (shift["id"],))
        if shift["cash_register"]["id"] != register["id"] or shift["status"] != "OPENED":
            return False
        opened = datetime.fromisoformat(shift["opened_at"])
        if opened.tzinfo is None:
            raise ValueError("Checkbox: час відкриття без часового поясу")
        if now < deadline and opened.astimezone(KYIV).date() == now.date():
            return True
        # The provider's auto_close_at also covers a bot outage.
        pending = await request("GET", "/transactions", self.headers,
                                params=[("status", s) for s in ("CREATED", "PENDING", "SIGNED", "DELIVERED", "OFFLINE")] + [("limit", "1")])
        if not pending["results"]:
            current = await request("GET", "/cashier/shift", self.headers)
            if current and current["id"] == shift["id"] and current["status"] == "OPENED":
                await request("POST", "/shifts/close", self.headers, json={})
        return False
