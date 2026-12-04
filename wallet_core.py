"""Durable wallet ledger. Amounts are integer UAH; no network calls in transactions."""
import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone


class WalletError(Exception):
    pass


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def positive(value):
    if type(value) is not int or not 0 < value <= 10_000_000:
        raise WalletError("Некоректна сума")
    return value


def payment_plan(balance, total, cod):
    positive(total)
    if type(balance) is not int or balance <= 0:
        raise WalletError("На балансі немає коштів")
    debit = min(balance, total)
    if type(cod) is not int or cod < total - debit:
        raise WalletError(f"Мінімальний контроль оплати: {total-debit} грн")
    return debit


class Ledger:
    def __init__(self, path):
        self.path = str(path)
        with self.transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS ledger(
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    tx TEXT NOT NULL UNIQUE, uid TEXT NOT NULL, name TEXT NOT NULL,
                    kind TEXT NOT NULL, amount INTEGER NOT NULL,
                    status TEXT NOT NULL, reference TEXT NOT NULL DEFAULT '',
                    file_id TEXT NOT NULL DEFAULT '', file_unique TEXT NOT NULL DEFAULT '',
                    file_hash TEXT NOT NULL DEFAULT '', file_kind TEXT NOT NULL DEFAULT '',
                    actor TEXT NOT NULL DEFAULT '', created TEXT NOT NULL,
                    decided TEXT NOT NULL DEFAULT '', balance_after INTEGER,
                    reason TEXT NOT NULL DEFAULT '', dirty INTEGER NOT NULL DEFAULT 1
                );
                CREATE UNIQUE INDEX IF NOT EXISTS receipt_hash ON ledger(file_hash) WHERE file_hash != '';
                CREATE UNIQUE INDEX IF NOT EXISTS receipt_id ON ledger(file_unique) WHERE file_unique != '';
                CREATE UNIQUE INDEX IF NOT EXISTS order_debit ON ledger(reference) WHERE kind='debit';
                CREATE UNIQUE INDEX IF NOT EXISTS order_refund ON ledger(reference) WHERE kind='refund';
                CREATE INDEX IF NOT EXISTS wallet_user ON ledger(uid,status);
                CREATE TABLE IF NOT EXISTS pending_orders(
                    tx TEXT PRIMARY KEY REFERENCES ledger(tx),
                    rows_json TEXT NOT NULL, synced INTEGER NOT NULL DEFAULT 0
                );
            """)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=15000")
        db.execute("PRAGMA synchronous=FULL")
        return db

    @contextmanager
    def transaction(self):
        db = self.connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def query(self, sql, args=()):
        db = self.connect()
        try:
            return [dict(r) for r in db.execute(sql, args)]
        finally:
            db.close()

    def meta(self, key):
        rows = self.query("SELECT value FROM meta WHERE key=?", (key,))
        return rows[0]["value"] if rows else None

    def set_meta(self, key, value):
        with self.transaction() as db:
            db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, str(value)))

    @staticmethod
    def _balance(db, uid):
        return int(db.execute("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE uid=? AND status='approved'", (str(uid),)).fetchone()[0])

    def balance(self, uid):
        db = self.connect()
        try:
            return self._balance(db, uid)
        finally:
            db.close()

    def get(self, tx):
        rows = self.query("SELECT * FROM ledger WHERE tx=?", (tx,))
        return rows[0] if rows else None

    def topup(self, uid, name, amount, file_id, unique, digest, kind, auto=False):
        positive(amount)
        if not file_id or not unique or not digest or kind not in ("photo", "document"):
            raise WalletError("Потрібна квитанція")
        tx = uuid.uuid4().hex
        with self.transaction() as db:
            if db.execute("SELECT 1 FROM ledger WHERE file_hash=? OR file_unique=?", (digest, unique)).fetchone():
                raise WalletError("Цю квитанцію вже зареєстровано")
            stamp = now()
            db.execute("""INSERT INTO ledger(tx,uid,name,kind,amount,status,file_id,file_unique,file_hash,file_kind,actor,created,decided,balance_after)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (tx,str(uid),name,"topup",amount,"approved" if auto else "pending",
                 file_id,unique,digest,kind,"auto:Lana" if auto else "",stamp,
                 stamp if auto else "",self._balance(db,uid)+amount if auto else None))
        return self.get(tx)

    def decide(self, tx, approved, actor):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM ledger WHERE tx=? AND kind='topup'", (tx,)).fetchone()
            if row is None:
                raise WalletError("Запит не знайдено")
            if row["status"] != "pending":
                return dict(row), False
            bal = self._balance(db,row["uid"])
            db.execute("UPDATE ledger SET status=?,actor=?,decided=?,balance_after=?,dirty=1 WHERE tx=?",
                       ("approved" if approved else "rejected",str(actor),now(),bal+row["amount"] if approved else bal,tx))
        return self.get(tx), True

    def debit_order(self, uid, name, tx, order_no, total, cod, expected, rows):
        positive(expected)
        if not rows or sum(int(r["price_drop"]) for r in rows) != total:
            raise WalletError("Некоректна сума позицій замовлення")
        if any(str(r["order_no"]) != str(order_no) or str(r["dropshipper_id"]) != str(uid)
               or int(r.get("cod_amount") or 0) != cod for r in rows):
            raise WalletError("Некоректні дані замовлення")
        with self.transaction() as db:
            existing = db.execute("SELECT * FROM ledger WHERE tx=?", (tx,)).fetchone()
            if existing:
                if existing["uid"] != str(uid) or existing["kind"] != "debit":
                    raise WalletError("Некоректний ідентифікатор замовлення")
                return dict(existing), False
            bal = self._balance(db,uid)
            debit = payment_plan(bal,total,cod)
            if debit != expected:
                raise WalletError("Баланс або ціна змінилися. Перевірте замовлення ще раз")
            stamp = now()
            db.execute("""INSERT INTO ledger(tx,uid,name,kind,amount,status,reference,actor,created,decided,balance_after,reason)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (tx,str(uid),name,"debit",-debit,"approved",str(order_no),"order",stamp,stamp,bal-debit,
                 f"Дроп-ціна: {total} грн; контроль оплати: {cod} грн"))
            db.execute("INSERT INTO pending_orders(tx,rows_json) VALUES(?,?)",
                       (tx,json.dumps(rows,ensure_ascii=False)))
        return self.get(tx), True

    def save_order(self, tx, rows):
        with self.transaction() as db:
            result = db.execute("UPDATE pending_orders SET rows_json=?,synced=0 WHERE tx=?",
                                (json.dumps(rows,ensure_ascii=False),tx))
            if result.rowcount != 1:
                raise WalletError("Замовлення балансу не знайдено")

    def order(self, tx):
        records = self.query("SELECT * FROM pending_orders WHERE tx=?", (tx,))
        return records[0] if records else None

    def all_entries(self):
        return self.query("SELECT * FROM ledger ORDER BY seq")

    def max_order_no(self):
        rows = self.query("SELECT COALESCE(MAX(CAST(reference AS INTEGER)),0) AS n FROM ledger WHERE kind='debit'")
        return int(rows[0]["n"])

    def unsynced_orders(self):
        return self.query("SELECT tx, rows_json FROM pending_orders WHERE synced=0 ORDER BY rowid")

    def mark_order_synced(self, tx):
        with self.transaction() as db:
            db.execute("UPDATE pending_orders SET synced=1 WHERE tx=?", (tx,))

    def refund(self, order_no, actor, reason, cancelled_rows=None):
        if not reason.strip():
            raise WalletError("Вкажіть причину повернення")
        with self.transaction() as db:
            row = db.execute("SELECT * FROM ledger WHERE reference=? AND kind='debit'", (str(order_no),)).fetchone()
            if not row:
                raise WalletError("Списання не знайдено")
            old = db.execute("SELECT * FROM ledger WHERE reference=? AND kind='refund'", (str(order_no),)).fetchone()
            if old:
                return dict(old), False
            tx, stamp = uuid.uuid4().hex, now()
            amount = -row["amount"]
            db.execute("""INSERT INTO ledger(tx,uid,name,kind,amount,status,reference,actor,created,decided,balance_after,reason)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (tx,row["uid"],row["name"],"refund",amount,"approved",str(order_no),str(actor),
                 stamp,stamp,self._balance(db,row["uid"])+amount,reason))
            if cancelled_rows is not None:
                db.execute("UPDATE pending_orders SET rows_json=?,synced=0 WHERE tx=?",
                           (json.dumps(cancelled_rows,ensure_ascii=False),row["tx"]))
        return self.get(tx), True

    def history(self, uid, limit=10):
        return self.query("SELECT * FROM ledger WHERE uid=? ORDER BY seq DESC LIMIT ?", (str(uid),limit))

    def pending(self):
        return self.query("SELECT * FROM ledger WHERE kind='topup' AND status='pending' ORDER BY seq")

    def dirty(self):
        return self.query("SELECT * FROM ledger WHERE dirty=1 ORDER BY seq LIMIT 100")

    def mark_clean(self, row):
        # An approval can happen while a pending row is being mirrored.
        with self.transaction() as db:
            db.execute("UPDATE ledger SET dirty=0 WHERE tx=? AND status=? AND decided=?",
                       (row["tx"],row["status"],row["decided"]))
