"""Persist Telegram order conversations on the service volume."""
import json
import os
import sqlite3
from pathlib import Path

from aiogram.fsm.storage.memory import MemoryStorage

import config


def db_path(name):
    root = Path(os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or config.DATA_DIR)
    root.mkdir(parents=True, exist_ok=True)
    return root / name


class OrderStorage(MemoryStorage):
    def __init__(self, path=None):
        super().__init__()
        self.db = sqlite3.connect(path or db_path("order-drafts.sqlite3"))
        self.db.execute("CREATE TABLE IF NOT EXISTS drafts (id TEXT PRIMARY KEY, state TEXT, data TEXT)")

    def _id(self, key):
        return json.dumps(vars(key), sort_keys=True)

    def _row(self, key):
        return self.db.execute("SELECT state,data FROM drafts WHERE id=?", (self._id(key),)).fetchone()

    async def get_state(self, key):
        row = self._row(key)
        return row[0] if row else await super().get_state(key)

    async def get_data(self, key):
        row = self._row(key)
        return json.loads(row[1]) if row else await super().get_data(key)

    async def set_state(self, key, state=None):
        value = getattr(state, "state", state)
        if value and value.startswith(("Order:", "AIOrder:", "Deposit:")):
            data = await self.get_data(key)
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO drafts VALUES(?,?,?)",
                                (self._id(key), value, json.dumps(data, ensure_ascii=False)))
            self.storage.pop(key, None)
        else:
            with self.db:
                self.db.execute("DELETE FROM drafts WHERE id=?", (self._id(key),))
            await super().set_state(key, state)

    async def set_data(self, key, data):
        with self.db:
            result = self.db.execute("UPDATE drafts SET data=? WHERE id=?",
                                     (json.dumps(dict(data), ensure_ascii=False), self._id(key)))
        if not result.rowcount:
            await super().set_data(key, data)

    async def get_value(self, key, dict_key, default=None):
        return (await self.get_data(key)).get(dict_key, default)

    async def begin_deposit(self, key, deposit_state):
        """Pause an order and start the wallet flow in one durable transaction."""
        previous = await self.get_state(key)
        data = await self.get_data(key)
        if previous and previous.startswith("Deposit:"):
            return
        if previous and not previous.startswith(("Order:", "AIOrder:")):
            raise ValueError("Finish the current non-order flow first")
        snapshot = {"wallet_resume_state": previous, "wallet_resume_data": data if previous else {}}
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO drafts VALUES(?,?,?)",
                            (self._id(key), deposit_state, json.dumps(snapshot,ensure_ascii=False)))
        self.storage.pop(key,None)

    async def finish_deposit(self,key):
        """Restore the exact paused state/data atomically, including after restart."""
        row = self._row(key)
        if not row or not row[0].startswith("Deposit:"):
            return False
        data=json.loads(row[1])
        previous=data.get("wallet_resume_state")
        restore=data.get("wallet_resume_data") or {}
        if previous and not previous.startswith(("Order:","AIOrder:")):
            raise ValueError("Invalid saved order state")
        with self.db:
            if previous:
                self.db.execute("UPDATE drafts SET state=?,data=? WHERE id=?",
                                (previous,json.dumps(restore,ensure_ascii=False),self._id(key)))
            else:
                self.db.execute("DELETE FROM drafts WHERE id=?",(self._id(key),))
        self.storage.pop(key,None)
        return bool(previous)

    async def close(self):
        self.db.close()
