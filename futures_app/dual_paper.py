"""A second IF paper broker, paired once with the existing account while flat."""
from __future__ import annotations

import queue
import threading

from .broker import PaperBroker, THEORY_VERSION
from .common import parse_time
from .dual_metrics import PeriodStats, capture
from .feed import CONTRACT
from .regime_signals import latest_signal
from .strategy import timestamp
from .trials import valid_quote


RULES = {"breakout": "海龟日内突破", "elder": "埃尔德顺势回调", "range": "区间回归"}
WAIT = {
    "cold": "指标预热中，等待完整的同合约分钟线。",
    "shock": "波动突然放大，暂停开仓。",
    "transition": "趋势方向不明，等待行情走清楚。",
    "range": "等待价格从布林带外回到带内。",
    "strong_up": "强势上涨，等待向上突破。",
    "strong_down": "强势下跌，等待向下突破。",
    "up": "上涨趋势，等待回调后重新走强。",
    "down": "下跌趋势，等待反弹后重新走弱。",
}


class DualPaper:
    def __init__(self, primary, directory, config, running):
        self.primary = primary
        self.path = directory / "theory.sqlite3"
        self.config = config
        self.running = running
        self.broker = self.baseline = None
        self.symbol = self.error = None
        self.cursor = {}
        self._invalid = False
        self._lock = threading.RLock()
        self._queue = queue.Queue(maxsize=8)
        self._worker = None
        self._generation = 0
        self._connect()

    def _connect(self):
        """Only pair a new, empty account. Never silently reset a lost ledger."""
        with self.primary._lock:
            try:
                link = self.primary._state("dual_start")
                if bool(link) != self.path.exists():
                    raise ValueError("未找到配对账本")
                main = link["main"] if link else capture(self.primary)
                if main is None:
                    return  # existing main trade remains entirely outside the comparison
                if main["created_at"] != self.primary._state("account")["created_at"]:
                    raise ValueError("主盘起点不匹配")
                cfg = dict(self.config, account=dict(self.config["account"], initial_balance_cny=main["equity"]))
                self.broker = PaperBroker(self.path, cfg, theory=True)
                if link:
                    if (link != self.broker._state("dual_start")
                            or link["theory"]["created_at"] != self.broker._state("account")["created_at"]):
                        raise ValueError("理论盘起点不匹配")
                    self.running = self.broker._state("running") is True
                    self.cursor = self.broker._state("signal_cursor") or {}
                else:
                    theory = capture(self.broker)
                    theory["started_at"] = main["started_at"]
                    link = {"main": main, "theory": theory}
                    with self.broker._transaction():
                        self.broker._set_state("dual_start", link)
                        self.broker._set_state("running", self.running)
                    with self.primary._transaction():
                        self.primary._set_state("dual_start", link)
                self.main_stats = PeriodStats(self.primary, main)
                self.theory_stats = PeriodStats(self.broker, link["theory"])
                self.baseline = main
                self._watch(self.broker.snapshot())
            except Exception as exc:
                if self.broker:
                    self.broker.close()
                    self.broker = None
                self._invalid = True
                self.error = f"双盘账本无法配对（{type(exc).__name__}），已停止理论盘，请核对两份账本。"

    def _watch(self, snapshot):
        self.symbol = (snapshot.get("position") or {}).get("symbol")

    def start(self):
        if not self._invalid:
            self._worker = threading.Thread(target=self._consume, name="theory-paper", daemon=True)
            self._worker.start()

    def close(self):
        if self._worker and self._worker.is_alive():
            self._queue.put(None)
            self._worker.join()
        if self.broker:
            self.broker.close()

    def submit(self, market, calendar):
        # No theory database or indicator work in the main account's risk loop.
        if self._invalid:
            return
        packet = (market, calendar, self._generation)
        try:
            self._queue.put_nowait(packet)
        except queue.Full:
            self.error = "理论盘未能及时处理全部报价，已暂停开仓，持仓保护继续运行。"
            self._generation += 1

    def _consume(self):
        while True:
            args = self._queue.get()
            if args is None:
                return
            try:
                with self._lock:
                    self._observe(*args)
            except Exception as exc:
                self.error = f"理论盘处理异常（{type(exc).__name__}），已暂停开仓，继续检查持仓。"

    def _quote(self, market, calendar, symbol):
        if (market.get("status") != "connected" or not calendar.get("session_open")
                or not calendar.get("calendar_verified")):
            return None
        now = self.broker._now()
        for key in ("quote", "active_quote", "theory_quote", "previous_quote"):
            q = market.get(key) or {}
            if q.get("symbol") == symbol and valid_quote(q, now):
                return dict(q, session_open=True, calendar_verified=True)
        return None

    def _record(self, quote, action, reason):
        self.cursor["last_decision"] = dict(time=quote["datetime"], action=action, reason=reason)
        with self.broker._transaction():
            self.broker._set_state("signal_cursor", self.cursor)

    def _result(self, quote, result):
        self._watch(result)
        action = (result.get("trade") or {}).get("action", result["status"])
        self._record(quote, action, result["reason"])

    def _exit(self, quote, code):
        result = self.broker.execute(dict(action="close", strategy_version=THEORY_VERSION,
                                          origin="theory_exit", exit_code=code), quote)
        self._result(quote, result)

    def _observe(self, market, calendar, generation):
        if self.broker is None:
            if not self._invalid:
                self._connect()
            return
        focus = market.get("symbol") or (market.get("quote") or {}).get("symbol")
        active = market.get("main_symbol") or focus
        quote = self._quote(market, calendar, self.symbol or active)
        if not quote:
            if self.symbol:
                # Run clock-based expiry and 14:55 guards even during outages.
                # An empty quote cannot mark a position, settle it or fill it.
                self.broker.on_quote({})
            return
        stamp = parse_time(quote["datetime"])
        if stamp < parse_time(self.baseline["started_at"]):
            return
        minute = int(stamp.timestamp() // 60)
        if not self.symbol and minute <= self.cursor.get("minute", -1):
            return
        snapshot = self.broker.on_quote(quote)
        if not snapshot["quote_accepted"]:
            return
        self._watch(snapshot)
        if snapshot["risk_action"]:
            self.cursor["minute"] = minute
            self._result(quote, snapshot["risk_action"])
            return
        position = snapshot["position"]
        if not CONTRACT.fullmatch(str(active)):
            return
        if position and self.symbol != active:
            self.cursor["minute"] = minute
            self._exit(quote, "roll")
            return
        if minute <= self.cursor.get("minute", -1):
            return
        bars = market.get("bars_1m" if focus == active else "active_bars_1m") or []
        if self.cursor.get("contract") not in (None, active):
            self.cursor["since"] = stamp.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        self.cursor["contract"] = active
        if not any(timestamp(row.get("datetime")) == (minute - 1) * 60 and
                   row.get("completed") is not False and row.get("complete") is not False
                   for row in bars[-3:]):
            return  # first quote may precede the last complete bar
        signal = latest_signal(bars[-1201:], stamp, since=self.cursor.get("since"))
        self.cursor.update(minute=minute, regime=signal.switch_regime)
        if position:
            direction = 1 if position["side"] == "long" else -1
            if signal.switch_exits.get(position["rule"]) == direction:
                self._exit(quote, "reverse")
            else:
                self._record(quote, "hold", f"按{RULES[position['rule']]}的入场规则保护已有持仓。")
            return
        entry = signal.entries.get("switch")
        if not self.running or self.error or generation != self._generation:
            self._record(quote, "hold", "理论盘已暂停新开仓。")
        elif not entry:
            self._record(quote, "hold", WAIT[signal.switch_regime])
        else:
            plan = dict(rule=entry.rule, regime=signal.switch_regime, distance=entry.distance,
                        reward=entry.reward, target=entry.target)
            decision = dict(action="open_long" if entry.direction > 0 else "open_short",
                            reason=RULES[entry.rule] + ("做多" if entry.direction > 0 else "做空"),
                            theory_plan=plan, origin="theory", strategy_version=THEORY_VERSION)
            # Claim before execution so a crash can't replay this entry after a restart.
            self._record(quote, "hold", "本分钟信号已登记，等待撮合结果。")
            self._result(quote, self.broker.execute(decision, quote))

    def control(self, action, market=None, calendar=None, position_id=None):
        with self._lock:
            if action in ("theory_start", "theory_pause") and not self._invalid:
                running = action == "theory_start"
                if self.broker:
                    with self.broker._transaction():
                        self.broker._set_state("running", running)
                self._generation += 1
                self.running = running
                if running:
                    self.error = None
                message = "理论盘自动模拟已启动。" if running else "理论盘暂停开仓，持仓保护继续运行。"
                if self.broker:
                    self.broker.record_event("control", message)
                return dict(status="ok", message=message)
            if self.broker is None:
                return dict(status="blocked", message=self.error or "等待主盘空仓后建立同期比较。")
            position = self.broker.snapshot()["position"]
            if action != "theory_close" or not position or position["opened_at"] != position_id:
                return dict(status="blocked", message="理论盘持仓已变化，请重新核对。")
            quote = self._quote(market, calendar, position["symbol"])
            if not quote:
                return dict(status="blocked", message="等待交易时段内理论盘持仓合约的新鲜行情。")
            result = self.broker.execute(dict(action="close", strategy_version=THEORY_VERSION,
                                              origin="manual", reason="用户手动平仓（理论盘）"), quote)
            self.cursor["minute"] = int(timestamp(quote["datetime"]) // 60)
            self._result(quote, result)
            return dict(status=result["status"], message=result["reason"])

    def state(self, main_name):
        with self._lock:
            result = dict(enabled=True, main_name=main_name, theory_name="理论盘 · 分行情组合",
                          running=bool(self.broker and self.running and not self.error),
                          regime=self.cursor.get("regime"), last_decision=self.cursor.get("last_decision"),
                          main=None, theory=None, started_at=None, initial_equity=None, delta=None,
                          error=self.error)
            if self.broker is None:
                result["error"] = self.error or "主盘已有持仓，等平仓后再按两盘相同权益开始统计。"
                return result
            try:
                main, theory = self.main_stats.state(), self.theory_stats.state()
                result.update(started_at=self.baseline["started_at"], initial_equity=self.baseline["equity"],
                              main=main, theory=theory, delta=round(theory["pnl"] - main["pnl"], 2))
            except Exception as exc:
                result["error"] = f"双盘统计暂时无法读取（{type(exc).__name__}）。"
            return result
