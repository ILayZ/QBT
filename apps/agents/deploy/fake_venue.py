"""Persisted fake paper venue for private staging; no network or market orders."""

import json
import sqlite3
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path

from apps.agents.venue_contract import OrderIntent, VenueOrder, VenueRejected, VenueUnavailable


class FakeVenue:
    """SQLite stands in for venue-owned state surviving worker death."""

    def __init__(self, path: Path, *, lose_reply: bool = False):
        self.path = path
        self.lose_reply = lose_reply
        with self._connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS orders (id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS attempts (id TEXT NOT NULL)")

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        try:
            with db:
                yield db
        finally:
            db.close()

    def submit(self, order: OrderIntent) -> VenueOrder:
        doc = {
            "symbol": order.symbol,
            "side": order.side,
            "quantity": str(order.quantity),
            "limit_price": str(order.limit_price),
        }
        payload = json.dumps(doc, sort_keys=True)
        with self._connect() as db:
            db.execute("INSERT INTO attempts VALUES (?)", (order.client_order_id,))
            existed = db.execute("SELECT payload FROM orders WHERE id=?", (order.client_order_id,)).fetchone()
            if existed is None:
                db.execute("INSERT INTO orders VALUES (?,?)", (order.client_order_id, payload))
        if existed is not None:
            raise VenueRejected("duplicate client order ID")
        if self.lose_reply:
            raise VenueUnavailable("simulated lost response after accepted fill")
        return self._snapshot(order.client_order_id, doc)

    @staticmethod
    def _snapshot(client_order_id, doc):
        return VenueOrder(
            client_order_id,
            doc["symbol"],
            "filled",
            Decimal(doc["quantity"]),
            Decimal(doc["limit_price"]),
            "fake-" + client_order_id,
        )

    def lookup(self, client_order_id: str, symbol: str) -> VenueOrder | None:
        with self._connect() as db:
            row = db.execute("SELECT payload FROM orders WHERE id=?", (client_order_id,)).fetchone()
        if row is None:
            return None
        doc = json.loads(row[0])
        if doc["symbol"] != symbol:
            raise VenueRejected("instrument mismatch")
        return self._snapshot(client_order_id, doc)

    def cancel(self, client_order_id: str, symbol: str) -> VenueOrder:
        order = self.lookup(client_order_id, symbol)
        if order is None:
            raise VenueRejected("unknown client order ID")
        return order

    def counters(self) -> tuple[int, int]:
        with self._connect() as db:
            fills = db.execute("SELECT count(*) FROM orders").fetchone()[0]
            attempts = db.execute("SELECT count(*) FROM attempts").fetchone()[0]
        return fills, attempts
