"""Read-only, since-start comparisons for two independent paper accounts."""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from copy import deepcopy
from decimal import Decimal
import json


@contextmanager
def _read(broker):
    """Keep ledger boundaries and balances in the same SQLite read snapshot."""
    with broker._lock:
        db = broker._db
        own = not db.in_transaction
        if own:
            db.execute("BEGIN")
        try:
            yield db
        finally:
            if own:
                db.rollback()


def _money(value):
    amount = Decimal(str(value))
    if not amount.is_finite():
        raise ValueError("模拟账本金额无效")
    return amount


def capture(broker):
    """Persist the returned boundary once. A pre-existing position must close first."""
    with _read(broker) as db:
        if broker._state("position") is not None:
            return None
        account = broker._state("account")
        boundary = {
            "started_at": broker._now().isoformat(), "created_at": account["created_at"],
            # No open position, so there is no unrealized PnL to add to cash.
            "equity": float(_money(account["cash"])),
            "total_fees": float(_money(account["total_fees"])),
            "closed_trade_net_pnl": float(_money(account["closed_trade_net_pnl"])),
        }
        for key, table in (("trade_id", "paper_trades"), ("order_id", "paper_orders"),
                           ("equity_id", "paper_equity")):
            boundary[key] = db.execute(f"SELECT coalesce(max(id), 0) FROM {table}").fetchone()[0]
        return boundary


def _extremes(points):
    low = min(points, key=lambda point: point[2])
    high = max(points, key=lambda point: point[2])
    return (low,) if low == high else tuple(sorted((low, high)))


class PeriodStats:
    """Replay the complete interval once, then consume only newer ledger IDs."""

    def __init__(self, broker, baseline):
        self.broker = broker
        self._start = dict(baseline)
        self._equity = _money(baseline["equity"])
        self._peak = self._equity
        self._drawdown = Decimal(0)
        self._trade_id = baseline["trade_id"]
        self._order_id = baseline["order_id"]
        self._equity_id = baseline["equity_id"]
        self._trades = self._wins = 0
        self._fills = deque(maxlen=50)
        self._orders = deque(maxlen=50)
        self._samples = 0
        self._width = 1
        self._buckets = []

    def _details(self, db):
        for row_id, payload in db.execute(
                "SELECT id,payload FROM paper_trades WHERE id>? ORDER BY id", (self._trade_id,)):
            trade = json.loads(payload)
            if trade["action"] == "close":
                self._wins += int(_money(trade["net_pnl"]) > 0)
                self._trades += 1
            self._fills.appendleft({**trade, "id": row_id})
            self._trade_id = row_id
        # Rejections can be numerous. Only the newest 50 orders are needed.
        recent = db.execute("SELECT id,payload FROM paper_orders WHERE id>? ORDER BY id DESC LIMIT 50",
                            (self._order_id,)).fetchall()
        for row_id, payload in reversed(recent):
            self._orders.appendleft({**json.loads(payload), "id": row_id})
            self._order_id = row_id

    def _sample(self, row_id, stamp, equity):
        self._peak = max(self._peak, equity)
        self._drawdown = max(self._drawdown, self._peak - equity)
        # For display only, retain min and max in time order per bucket. At
        # 98 complete buckets, pair them and double the span for future samples.
        point = (row_id, stamp, float(equity - self._equity))
        if self._samples % self._width == 0:
            self._buckets.append((point,))
        else:
            self._buckets[-1] = _extremes((*self._buckets[-1], point))
        self._samples += 1
        if self._samples == 98 * self._width:
            self._buckets = [_extremes(a + b) for a, b in zip(self._buckets[::2], self._buckets[1::2])]
            self._width *= 2
        self._equity_id = row_id

    def _curve(self, now, pnl):
        points = [{"time": self._start["started_at"], "pnl": 0.0}]
        for bucket in self._buckets:
            for _, stamp, value in bucket:
                point = {"time": stamp, "pnl": value}
                if point != points[-1]:
                    points.append(point)
        current = {"time": now, "pnl": float(pnl)}
        if current != points[-1]:
            points.append(current)
        return points

    def state(self):
        with _read(self.broker) as db:
            raw = self.broker._state("account")
            if raw["created_at"] != self._start["created_at"]:
                raise ValueError("模拟账本与对比起点不匹配")
            snapshot = self.broker._snapshot(raw, self.broker._state("position"), load=False)
            self._details(db)
            for row_id, payload in db.execute(
                    "SELECT id,payload FROM paper_equity WHERE id>? ORDER BY id", (self._equity_id,)):
                row = json.loads(payload)
                self._sample(row_id, row["time"], _money(row["equity"]))
            equity = _money(snapshot["account"]["equity"])
            pnl = equity - self._equity
            # The latest mark may be newer than the last persisted 30s sample.
            # Don't let polling frequency change the stored sample sequence.
            drawdown = max(self._drawdown, self._peak - equity)
            return {
                "account": snapshot["account"], "position": snapshot["position"],
                "pnl": float(pnl), "return_rate": float(pnl / self._equity) if self._equity else None,
                "closed_net": float(_money(raw["closed_trade_net_pnl"]) - _money(self._start["closed_trade_net_pnl"])),
                "fees": float(_money(raw["total_fees"]) - _money(self._start["total_fees"])),
                "trades": self._trades, "wins": self._wins,
                "win_rate": self._wins / self._trades if self._trades else None,
                "max_drawdown": float(drawdown),
                "fills": deepcopy(list(self._fills)), "orders": deepcopy(list(self._orders)),
                "curve": self._curve(self.broker._now().isoformat(), pnl),
            }
