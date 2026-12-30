"""Application coordinator. Quote/risk loop never waits on model HTTP requests."""
from __future__ import annotations

import copy
from concurrent.futures import Future
import datetime as dt
import json
from pathlib import Path
import threading
import time
import uuid

from futures_probe.secrets import get_secret
from .ai import DEFAULT_MODEL, LunaAnalyst
from .broker import PaperBroker
from .calendar import ExchangeCalendar
from .common import ROOT, connect_db, iso_now, now_china, parse_time, safe_json
from .evolution import StrategyEvolution
from .feed import MarketFeed
from .daily_rules import DAILY_BOUNDS, DailyRules
from .dual_paper import DualPaper
from .global_market import FACTORS, GlobalMarketFeed
from .regime_trials import RegimeTrials
from .strategy import baseline_decision, build_context
from .trial_specs import BY_ID, adopted_spec, fixed_strategy
from .trials import Trials


class TradingService:
    def __init__(self, root: Path = ROOT, *, feed=None, broker=None, analyst=None, evolution=None, global_feed=None):
        self.root = Path(root)
        self.config = json.loads((self.root / "config.json").read_text(encoding="utf-8"))
        self.db_path = self.root / self.config.get("app", {}).get("database", "data/futures.sqlite3")
        self.db = connect_db(self.db_path)
        self.db.execute("CREATE TABLE IF NOT EXISTS app_settings(key TEXT PRIMARY KEY,value TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS app_reviews(id INTEGER PRIMARY KEY, trading_day TEXT NOT NULL, created_at TEXT NOT NULL,payload TEXT NOT NULL)")
        self.db.commit()
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._model_lock = threading.Lock()
        self.calendar = ExchangeCalendar(self.root / "calendar.json")
        self.feed = feed or MarketFeed(self.root / "data" / "market-cache.json")
        self.broker = broker or PaperBroker(self.db_path, self.config)
        self.analyst = analyst or LunaAnalyst(self.db_path, self.config)
        self.evolution = evolution or StrategyEvolution(self.db_path, self.config)
        self.daily_enabled = bool(self.config.get("daily_rules", {}).get("enabled", False))
        self.daily_rules = DailyRules(self.db_path, self.config["daily_rules"]) if self.daily_enabled else None
        self.trials = (Trials(self.root / "data", self.config)
                       if self.daily_enabled and self.config.get("trials", {}).get("enabled") else None)
        self.regimes = (RegimeTrials(self.root / "data", self.config)
                        if self.config.get("regimes", {}).get("enabled") else None)
        self._studies = tuple(s for s in (self.trials, self.regimes) if s is not None)
        row = self.db.execute("SELECT value FROM app_settings WHERE key='adopted_trial'").fetchone()
        self._adopted = None
        if row and self.trials:
            selection = json.loads(row[0])
            if selection and selection["signature"] == self.trials.signature:
                self._adopted = selection["id"]
        self.global_feed = global_feed or GlobalMarketFeed(self.config.get("daily_rules", {}))
        row = self.db.execute("SELECT value FROM app_settings WHERE key='running'").fetchone()
        running = bool(json.loads(row[0])) if row else bool(self.config.get("automatic_trading_enabled", False))
        self.runtime = {"running": running, "started_at": iso_now(), "last_error": None, "model_busy": False}
        self.dual = (DualPaper(self.broker, self.root / "data", self.config, running)
                     if isinstance(self.broker, PaperBroker) and self.config.get("dual_paper", {}).get("enabled")
                     else None)
        self.ai_state = {"status": "等待分析", "last_decision": None, "next_analysis_at": None}
        last_decision = self.db.execute("SELECT value FROM app_settings WHERE key='last_decision'").fetchone()
        if last_decision:
            self.ai_state["last_decision"] = json.loads(last_decision[0])
        self._last_analysis = 0.0
        self._last_signal_check = 0.0
        row = self.db.execute("SELECT value FROM app_settings WHERE key='last_signal_review'").fetchone()
        self._last_signal_review = json.loads(row[0]) if row else None
        row = self.db.execute("SELECT value FROM app_settings WHERE key='last_rule_signal'").fetchone()
        self._last_rule_signal = json.loads(row[0]) if row else None
        self._last_quote_key = None
        self._last_risk_check = 0.0
        self._last_error_time = 0.0
        self._last_review_check = 0.0
        self._last_daily_check = 0.0
        row = self.db.execute("SELECT value FROM app_settings WHERE key='market_supplement'").fetchone()
        self._market_supplement = json.loads(row[0]) if row else {}
        self._market_worker: threading.Thread | None = None
        self._market_fetch: Future | None = None
        self._threads: list[threading.Thread] = []

    def _watch_trial_contract(self) -> None:
        if not isinstance(self.feed, MarketFeed):
            return
        # Keep the old month subscribed across reconnects for a pending roll.
        # An empty study must not displace the contract of an open position.
        symbol = None
        for study in self._studies:
            current = study.forward["symbol"]
            if current and any(b["position"] for b in study.forward["books"].values()):
                symbol = current
                break
            symbol = symbol or current
        self.feed.trial_symbol = symbol
        self.feed.theory_symbol = self.dual.symbol if self.dual else None

    def start(self) -> None:
        snapshot = self.broker.snapshot()
        position = snapshot.get("position")
        self._watch_trial_contract()
        if self.dual:
            self.dual.start()
        for study in self._studies:
            study.start()
        self.feed.start(position.get("symbol") if position else None)
        self._thread = threading.Thread(target=self._run, name="paper-trading-risk-loop", daemon=True)
        self._thread.start()
        self.broker.record_event("system", "本地模拟服务已启动，账户与持仓从账本恢复。")
        if self.daily_enabled:
            self.request_daily_rules()

    def stop(self) -> None:
        self._stop.set()
        self.feed.stop()
        if hasattr(self, "_thread"):
            self._thread.join(timeout=5)
        if self.dual:
            self.dual.close()
        for study in self._studies:
            study.close()
        with self._lock:
            workers = self._threads + ([self._market_worker] if self._market_worker else [])
        for thread in workers:
            thread.join(timeout=2)
        if any(thread.is_alive() for thread in workers):
            return  # Process exit ends daemon jobs; never close their DB mid-transaction.
        for component in (self.broker, self.analyst, self.evolution):
            if hasattr(component, "close"):
                component.close()
        self.db.close()

    def _market(self) -> tuple[dict, dict, dict]:
        market = self.feed.snapshot()
        calendar = self.calendar.context()
        quote = copy.deepcopy(market.get("quote") or {})
        quote["session_open"] = calendar["session_open"]
        quote["calendar_verified"] = calendar["calendar_verified"]
        stamp = parse_time(quote.get("datetime"))
        quote_age = (now_china() - stamp).total_seconds() if stamp else None
        market["quote_age_seconds"] = round(quote_age, 3) if quote_age is not None else None
        market["quote_is_fresh"] = bool(quote_age is not None and -2 <= quote_age <= 10)
        market["session"] = calendar["session"]
        market["quote"] = quote or None
        return market, calendar, quote

    def _context(self, market: dict, calendar: dict, quote: dict) -> dict:
        account = self.broker.snapshot(quote or None)
        position = account.get("position")
        daily = self.daily_rules.state(now_china().date().isoformat()) if self.daily_enabled else None
        strategy = daily["strategy"] if daily else self.evolution.current_strategy()
        if self._adopted:
            strategy = fixed_strategy(self._adopted)
        if position and position.get("strategy_version"):
            held = adopted_spec(position["strategy_version"])
            strategy = fixed_strategy(held["id"]) if held else self.evolution.strategy_for_version(position["strategy_version"])
        context = build_context(
            quote, market.get("bars_1m", []), market.get("bars_5m", []),
            account, calendar, strategy,
        )
        context["execution_allowed"] = bool(calendar["session_open"] and market.get("quote_is_fresh") and market.get("status") == "connected")
        context["cost_assumptions"] = self.config["simulation_policy"]
        context["information_gaps"] = [calendar["known_events_note"]]
        if not context["execution_allowed"]:
            context["eligible_actions"] = ["hold"]
        elif daily and not daily["active"] and not position and not self._adopted:
            context["eligible_actions"] = ["hold"]
            context["data_note"] = "今日规则准备中，等待生成完成。"
        return context

    def _run(self) -> None:
        while not self._stop.wait(0.5):
            try:
                market, calendar, quote = self._market()
                if self.dual:
                    self.dual.submit(market, calendar)
                    if isinstance(self.feed, MarketFeed):
                        self.feed.theory_symbol = self.dual.symbol
                if self.daily_enabled and time.monotonic() - self._last_daily_check >= 30:
                    self._last_daily_check = time.monotonic()
                    self.request_daily_rules()
                if quote.get("datetime"):
                    key = tuple(quote.get(field) for field in (
                        "symbol", "datetime", "last_price", "bid_price1", "ask_price1", "bid_volume1", "ask_volume1", "settlement"
                    ))
                    changed = key != self._last_quote_key
                    holding_needs_clock_check = time.monotonic() - self._last_risk_check >= 1 and bool(self.broker.snapshot().get("position"))
                    if changed or holding_needs_clock_check:
                        self._last_quote_key = key
                        self._last_risk_check = time.monotonic()
                        result = self.broker.on_quote(quote)
                        position = result.get("position")
                        self.feed.watch_position(position.get("symbol") if position else None)
                        if changed:
                            self.evolution.observe(quote, market.get("bars_1m", []), market.get("bars_5m", []))
                            for study in self._studies:
                                study.submit(market, quote, self.runtime["running"])
                            self._watch_trial_contract()
                interval = self.config["model"]["analysis_interval_seconds"]
                if self.runtime["running"] and (self.daily_enabled or not self.runtime["model_busy"]) and calendar["session_open"] and market.get("quote_is_fresh") and market.get("status") == "connected":
                    if time.monotonic() - self._last_signal_check >= interval:
                        self._last_signal_check = time.monotonic()
                        self.request_analysis(signal_only=True)
                remaining = max(0, interval - (time.monotonic() - self._last_signal_check))
                with self._lock:
                    self.ai_state["next_analysis_at"] = (now_china() + dt.timedelta(seconds=remaining)).isoformat() if self.runtime["running"] and calendar["session_open"] else None
                if time.monotonic() - self._last_review_check > 30:
                    self._last_review_check = time.monotonic()
                    review_time = self.config.get("app", {}).get("review_time", "15:10")
                    if self.runtime["running"] and calendar["is_trading_day"] and now_china().strftime("%H:%M") >= review_time and market.get("bars_1m"):
                        day = now_china().date().isoformat()
                        with self._lock:
                            exists = self.db.execute("SELECT 1 FROM app_reviews WHERE trading_day=? LIMIT 1", (day,)).fetchone()
                            row = self.db.execute("SELECT value FROM app_settings WHERE key=?", ("review_attempt:" + day,)).fetchone()
                        attempt = json.loads(row[0]) if row else {}
                        retry_at = parse_time(attempt.get("at"))
                        retry_ready = retry_at is None or (now_china() - retry_at).total_seconds() >= 300
                        if not exists and attempt.get("count", 0) < 3 and retry_ready:
                            self.request_review()
            except Exception as exc:
                with self._lock:
                    self.runtime["last_error"] = f"后台处理暂时失败（{type(exc).__name__}）"
                if time.monotonic() - self._last_error_time > 60:
                    self._last_error_time = time.monotonic()
                    self.broker.record_event("error", "后台处理异常，等待重试。", {"error_code": type(exc).__name__})

    def _launch_model_job(self, target, label: str) -> dict:
        if not self._model_lock.acquire(blocking=False):
            return {"status": "busy", "message": "已有模型任务运行，完成后再试。"}
        with self._lock:
            self.runtime["model_busy"] = True
            self.ai_state["status"] = label

        def job():
            try:
                target()
            except Exception as exc:
                with self._lock:
                    self.ai_state["status"] = "模型任务失败，程序风控继续运行"
                    self.runtime["last_error"] = f"模型任务失败（{type(exc).__name__}）"
                self.broker.record_event("error", "模型任务失败，程序风控继续运行。", {"error_code": type(exc).__name__})
            finally:
                with self._lock:
                    self.runtime["model_busy"] = False
                self._model_lock.release()

        thread = threading.Thread(target=job, name="model-task", daemon=True)
        self._threads = [item for item in self._threads if item.is_alive()]
        self._threads.append(thread)
        thread.start()
        return {"status": "accepted", "message": label}

    @staticmethod
    def _signal_review(context: dict) -> tuple[dict, str | None]:
        """Narrow the reviewer to the local proposal; never invent a trade."""
        candidate = baseline_decision(context)
        action = candidate["action"]
        bar = context.get("indicators", {}).get("last_closed_1m", {})
        if (not context.get("execution_allowed") or not context.get("data_ready")
                or action == "hold" or action not in context.get("eligible_actions", [])
                or not bar.get("datetime")):
            return context, None
        context = copy.deepcopy(context)
        context["eligible_actions"] = ["hold", action]
        context["local_proposal"] = candidate
        context["review_role"] = "审核本地规则信号：只能同意候选动作或hold拒绝；规则改进在收盘复盘后独立验证。"
        position = context.get("broker", {}).get("position") or {}
        key = json.dumps([context["quote"].get("symbol"), context["strategy"]["version"],
                          bar["datetime"], action, position.get("opened_at")], ensure_ascii=False)
        return context, key

    def request_analysis(self, *, signal_only: bool = False) -> dict:
        if self.daily_enabled:
            return self._execute_rules() if signal_only else self.request_daily_rules(force=True)
        market, calendar, quote = self._market()
        if not quote.get("datetime") or not market.get("bars_1m"):
            return {"status": "blocked", "message": "等待行情和K线就绪。"}
        context = self._context(market, calendar, quote)
        signal_key = None
        if signal_only:
            context, signal_key = self._signal_review(context)
            if signal_key is None or signal_key == self._last_signal_review:
                with self._lock:
                    self.ai_state["status"] = "本地检查完成：等待新信号" if signal_key is None else "该K线信号已送审，等待新K线"
                return {"status": "skipped", "message": self.ai_state["status"]}
        started = time.monotonic()

        def task():
            self._last_analysis = started
            key = get_secret("OPENAI_API_KEY")
            if not key:
                with self._lock:
                    self.ai_state["status"] = "模型密钥未配置"
                return
            if signal_key is not None:
                with self._lock:
                    self._last_signal_review = signal_key
                    self.db.execute("INSERT OR REPLACE INTO app_settings(key,value) VALUES('last_signal_review',?)", (json.dumps(signal_key),))
                    self.db.commit()
            decision = self.analyst.analyze(context, key)
            current, current_calendar, fresh_quote = self._market()
            signal_valid = True
            if signal_key is not None:
                fresh_context, fresh_key = self._signal_review(self._context(current, current_calendar, fresh_quote))
                signal_valid = fresh_key == signal_key and decision.get("action") in fresh_context.get("eligible_actions", [])
            can_execute = (
                self.runtime["running"] and current_calendar["session_open"]
                and current.get("quote_is_fresh") and current.get("status") == "connected"
                and fresh_quote.get("symbol") == quote.get("symbol")
                and time.monotonic() - started <= self.config["model"]["request_timeout_seconds"]
                and signal_valid
            )
            position = self.broker.snapshot(fresh_quote).get("position")
            if position and decision.get("action") in ("close", "hold"):
                decision["strategy_version"] = position.get("strategy_version")
            if can_execute and decision.get("status") in ("ok", "success", "passed", None):
                result = self.broker.execute(decision, fresh_quote, context.get("indicators"))
                decision["execution"] = {key: result.get(key) for key in ("status", "reason")}
            else:
                decision["execution"] = {"status": "not_executed", "reason": "仅分析：当前休市、行情过期、模拟已暂停、信号已变化，或模型请求未通过。"}
            with self._lock:
                self.ai_state["last_decision"] = decision
                self.ai_state["status"] = "分析完成" if decision.get("status") == "ok" else "本次观望"
                self.runtime["last_error"] = None
                self.db.execute("INSERT OR REPLACE INTO app_settings(key,value) VALUES('last_decision',?)", (json.dumps(safe_json(decision), ensure_ascii=False),))
                self.db.commit()
            self.broker.record_event("analysis", str(decision.get("reason", "已完成一次模型分析。"))[:1000], {"action": decision.get("action"), "execution": decision.get("execution")})

        return self._launch_model_job(task, "正在审核信号" if signal_only else "正在分析")

    def _save_market_supplement(self, supplement: dict) -> None:
        self.db.execute("INSERT OR REPLACE INTO app_settings VALUES('market_supplement',?)",
                        (json.dumps(supplement, ensure_ascii=False),))
        self.db.commit()
        self._market_supplement = supplement

    @staticmethod
    def _market_generation(daily: dict) -> list:
        return [daily["strategy"]["version"], daily.get("generated_at")]

    def _fetch_global_market(self) -> dict:
        # A manual rule retry may need the same public quotes as an in-flight supplement.
        with self._lock:
            pending = self._market_fetch
            if pending is None:
                self._market_fetch = Future()
                request = self._market_fetch
        if pending is not None:
            return pending.result()
        try:
            result = self.global_feed.collect()
            request.set_result(result)
            return result
        except Exception as exc:
            request.set_exception(exc)
            raise
        finally:
            with self._lock:
                self._market_fetch = None

    def _supplement_market(self, daily: dict) -> None:
        generation = self._market_generation(daily)
        with self._lock:
            if self._stop.is_set() or (self._market_worker and self._market_worker.is_alive()):
                return
            if daily["status"] == "fallback" and self._model_lock.locked():
                return
            saved = self._market_supplement if self._market_supplement.get("generation") == generation else {}
            market = saved.get("market") or daily.get("market") or {}
            available = {row["id"] for row in market.get("factors", []) if row.get("status") == "available"}
            if all(identifier in available for identifier, *_ in FACTORS):
                return
            last = parse_time(saved.get("attempt_at") or market.get("as_of") or daily.get("generated_at"))
            now = now_china()
            if last and (now - last).total_seconds() < 900:
                return
            attempt = {**saved, "generation": generation, "attempt_at": now.isoformat()}
            self._save_market_supplement(attempt)

            self._market_worker = threading.Thread(target=self._collect_supplement, args=(daily["trading_day"], attempt, market),
                                                   name="global-market-supplement", daemon=True)
            self._market_worker.start()

    def _collect_supplement(self, day: str, attempt: dict, previous: dict) -> None:
        try:
            fresh = self._fetch_global_market()
        except (OSError, ValueError, RuntimeError):
            return
        if not fresh.get("available_count"):
            return

        # Preserve earlier recoveries when sources fail intermittently, but recheck their age.
        as_of = parse_time(fresh.get("as_of")) or now_china()
        max_age = self.config["daily_rules"].get("max_observation_age_hours", 120) * 3600
        factors = {}
        for row in previous.get("factors", []):
            observed = parse_time(row.get("observed_at"))
            if observed:
                age = max(0, (as_of - observed).total_seconds())
                row = {**row, "age_hours": round(age / 3600, 2)}
                if age > max_age:
                    row["status"] = "stale"
            factors[row["id"]] = row
        quality = {"unavailable": 0, "stale": 1, "available": 2}
        for row in fresh.get("factors", []):
            prior = factors.get(row["id"], {})
            new_rank = (quality.get(row.get("status"), 0), row.get("observed_at") or "")
            old_rank = (quality.get(prior.get("status"), 0), prior.get("observed_at") or "")
            if new_rank >= old_rank:
                factors[row["id"]] = row
        snapshot = {"as_of": as_of.isoformat(), "factors": list(factors.values()),
                    "available_count": sum(row.get("status") == "available" for row in factors.values())}
        with self._lock:
            if self._stop.is_set():
                return
            current = self.daily_rules.state(day)
            if current["status"] != "generating" and self._market_generation(current) == attempt["generation"]:
                self._save_market_supplement({**attempt, "market": snapshot})

    def request_daily_rules(self, *, force: bool = False) -> dict:
        calendar = self.calendar.context()
        if not calendar.get("is_trading_day") or not calendar.get("calendar_verified"):
            return {"status": "skipped", "message": "等待已核验的交易日生成今日规则。"}
        day = now_china().date().isoformat()
        daily = self.daily_rules.state(day)
        if daily["status"] == "ready":
            self._supplement_market(daily)
            return {"status": "ok", "message": "已复用今日规则 " + daily["strategy"]["version"]}
        if not force and daily["status"] == "fallback" and daily["attempts"] >= self.config["daily_rules"].get("max_attempts_per_day", 3):
            self._supplement_market(daily)
            return {"status": "skipped", "message": daily["message"]}
        if not force and daily.get("next_attempt_at", 0) > time.time():
            return {"status": "skipped", "message": daily["message"]}

        def task():
            token = self.daily_rules.claim(day, force=force)
            if token is None:
                return
            market = {}
            try:
                market = self._fetch_global_market()
                key = get_secret("OPENAI_API_KEY")
                if not market.get("available_count"):
                    response = {"status": "failed", "error_code": "GLOBAL_MARKET_UNAVAILABLE"}
                elif not key:
                    response = {"status": "failed", "error_code": "MISSING_MODEL_KEY"}
                else:
                    response = self.analyst.generate_daily_rules({
                        "trading_day": day, "base_strategy": self.daily_rules.base,
                        "allowed_parameters": {name: {"min": bounds[0], "max": bounds[1], "integer": bounds[2] is int}
                                               for name, bounds in DAILY_BOUNDS.items()},
                        "global_market": market, "calendar": calendar,
                        "risk_limits": self.config["account"], "cost_assumptions": self.config["simulation_policy"],
                    }, key)
            except Exception as exc:
                response = {"status": "failed", "error_code": type(exc).__name__}
            daily = self.daily_rules.finish(day, token, market, response)
            self.broker.record_event("daily_rules", daily["message"],
                                     {"version": daily["strategy"]["version"], "status": daily["status"],
                                      "changes": daily.get("changes", []), "error_code": daily.get("error_code")})
            with self._lock:
                self.ai_state["status"] = daily["message"]

        return self._launch_model_job(task, "正在生成今日规则")

    def _execute_rules(self) -> dict:
        market, calendar, quote = self._market()
        if not self.runtime["running"] or not quote.get("datetime") or not market.get("bars_1m"):
            return {"status": "skipped", "message": "等待自动模拟运行及行情就绪。"}
        context = self._context(market, calendar, quote)
        decision = baseline_decision(context)
        bar = context.get("indicators", {}).get("last_closed_1m", {})
        position = context.get("broker", {}).get("position") or {}
        if (decision["action"] == "hold" or not context.get("execution_allowed")
                or decision["action"] not in context["eligible_actions"] or not bar.get("datetime")):
            return {"status": "skipped", "message": context.get("data_note", "等待规则信号。")}
        signal = json.dumps([quote.get("symbol"), context["strategy"]["version"], bar["datetime"],
                             decision["action"], position.get("opened_at")], ensure_ascii=False)
        with self._lock:
            # A human may have changed the rule between signal and execution.
            if not position:
                version = adopted_spec(decision["strategy_version"])
                if (version and version["id"]) != self._adopted:
                    return {"status": "skipped", "message": "策略已变更，等待下一次信号。"}
            if signal == self._last_rule_signal or not self.runtime["running"]:
                return {"status": "skipped", "message": "该规则信号已处理，等待下一根K线。"}
            self._last_rule_signal = signal
            self.db.execute("INSERT OR REPLACE INTO app_settings VALUES('last_rule_signal',?)", (json.dumps(signal),))
            self.db.commit()
            decision.update(origin="rules", status="ok", created_at=iso_now())
            result = self.broker.execute(decision, quote, context.get("indicators"))
            if result.get("status") == "executed" and decision["action"].startswith("open_"):
                filled_position = result.get("position") or {}
                decision.update({key: filled_position[key] for key in ("stop_loss", "take_profit") if key in filled_position})
            decision["execution"] = {key: result.get(key) for key in ("status", "reason")}
            self.ai_state["last_decision"] = decision
            self.db.execute("INSERT OR REPLACE INTO app_settings VALUES('last_decision',?)",
                            (json.dumps(safe_json(decision), ensure_ascii=False),))
            self.db.commit()
        self.broker.record_event("rule_signal", result.get("reason", decision["reason"]),
                                 {"action": decision["action"], "version": decision["strategy_version"],
                                  "status": result.get("status")})
        return result

    def request_review(self) -> dict:
        market, calendar, quote = self._market()
        if not market.get("bars_1m"):
            return {"status": "blocked", "message": "等待行情历史就绪。"}

        def task():
            key = get_secret("OPENAI_API_KEY")
            if not key:
                with self._lock:
                    self.ai_state["status"] = "模型密钥未配置"
                return
            history = self.broker.history(limit=1000)
            day = now_china().date().isoformat()
            with self._lock:
                row = self.db.execute("SELECT value FROM app_settings WHERE key=?", ("review_attempt:" + day,)).fetchone()
                attempt = json.loads(row[0]) if row else {}
                self.db.execute("INSERT OR REPLACE INTO app_settings(key,value) VALUES(?,?)", ("review_attempt:" + day, json.dumps({"at": iso_now(), "count": attempt.get("count", 0) + 1})))
                self.db.commit()
            day_trades = [trade for trade in history.get("trades", []) if trade.get("trading_day") == day]
            day_decisions = [decision for decision in self.analyst.recent_decisions(limit=60) if str(decision.get("created_at", "")).startswith(day) and decision.get("kind") == "decision"]
            # A limited context keeps review and optimization within the same daily budget.
            review = self.analyst.daily_review({
                "trading_day": day, "account": self.broker.snapshot(quote),
                "trades": day_trades[:100],
                "decisions": day_decisions[:30],
                "record_scope": "trades和decisions仅含所标交易日；account是累计账户快照。平仓net_pnl是整笔交易净收益，可能包含以前交易日的开仓费，不等同当日盈亏；当日总盈亏以account.account.daily_pnl为准。",
                "market": {"symbol": market.get("symbol"), "quote": quote, "recent_bars": market.get("bars_1m", [])[-60:]},
                "closure_risk": calendar,
                "cost_assumptions": self.config["simulation_policy"],
            }, key)
            if review.get("status") == "ok":
                with self._lock:
                    self.db.execute("INSERT INTO app_reviews(trading_day,created_at,payload) VALUES(?,?,?)", (day, iso_now(), json.dumps(safe_json(review), ensure_ascii=False)))
                    self.db.commit()
                self.broker.record_event("review", "当日复盘已保存。")
                try:
                    if not self.daily_enabled:
                        evolution = self.evolution.maybe_review(history, market.get("bars_1m", []), key, self.analyst)
                        self.broker.record_event("strategy", "策略候选检查完成。", safe_json(evolution))
                except Exception as exc:
                    self.broker.record_event("strategy", "策略检查暂未完成，继续沿用当前版本。", {"error_code": type(exc).__name__})
                with self._lock:
                    self.ai_state["status"] = "复盘已完成"
            else:
                with self._lock:
                    self.ai_state["status"] = "复盘暂未完成，稍后可重试"

        return self._launch_model_job(task, "正在生成复盘")

    def _change_trial(self, action, key, token):
        if not self.trials or key not in BY_ID or key == "base":
            return {"status": "blocked", "message": "方案不可用。"}
        with self._lock, self.trials.lock:
            if token != self.trials.token or self.trials.busy:
                return {"status": "blocked", "message": "验证结果已变化，请刷新后重新确认。"}
            if self.broker.snapshot().get("position"):
                return {"status": "blocked", "message": "请在模拟盘空仓时确认切换。"}
            if action == "adopt":
                if self._adopted or not self.trials.can_adopt(key, token):
                    return {"status": "blocked", "message": "当前不可切换，请核对验收结果和正在使用的方案。"}
                selection = {"id": key, "signature": self.trials.signature}
                message = "已确认切换至固定 v2 · " + BY_ID[key]["name"]
            else:
                if key != self._adopted:
                    return {"status": "blocked", "message": "当前使用的方案已变化。"}
                selection = None
                message = "已确认恢复每日规则。"
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO app_settings VALUES('adopted_trial',?)",
                                (json.dumps(selection),))
            self._adopted = key if selection else None
            self.trials.token = uuid.uuid4().hex
        self.broker.record_event("control", message, {"trial": key, "action": action})
        return {"status": "ok", "message": message}

    def control(self, action: str, *, trial_id=None, token=None, position_id=None) -> dict:
        if action in ("theory_start", "theory_pause", "theory_close"):
            if not self.dual:
                return {"status": "blocked", "message": "理论盘未启用。"}
            if action == "theory_close":
                market, calendar, _ = self._market()
                return self.dual.control(action, market, calendar, position_id)
            return self.dual.control(action)
        if action == "regime_backtest":
            if not self.regimes:
                return {"status": "blocked", "message": "行情切换回测未启用。"}
            return self.regimes.backtest()
        if action == "backtest" and self.trials:
            return self.trials.backtest()
        if action in ("adopt", "restore"):
            return self._change_trial(action, trial_id, token)
        if action in ("start", "pause"):
            running = action == "start"
            with self._lock:
                self.runtime["running"] = running
                self.db.execute("INSERT OR REPLACE INTO app_settings(key,value) VALUES('running',?)", (json.dumps(running),))
                self.db.commit()
            message = "自动模拟已启动。" if running else "已暂停新开仓，已有持仓的程序风控继续运行。"
            self.broker.record_event("control", message)
            return {"status": "ok", "message": message}
        if action == "close":
            market, calendar, quote = self._market()
            position = self.broker.snapshot(quote).get("position")
            if not position:
                return {"status": "blocked", "message": "当前没有持仓。"}
            result = self.broker.execute({"action": "close", "reason": "用户手动平仓", "strategy_version": position.get("strategy_version")}, quote)
            return {"status": result.get("status"), "message": result.get("reason", "已提交模拟平仓检查。")}
        if action == "analyze":
            return self.request_analysis()
        if action == "review":
            return self.request_review()
        if action == "check":
            market, calendar, _ = self._market()
            ready = market.get("status") == "connected"
            return {"status": "ok" if ready else "blocked", "message": ("行情连接正常；" + calendar["session"] + "。") if ready else "行情正在连接或重连。", "market_status": market.get("status"), "model_key_configured": bool(get_secret("OPENAI_API_KEY"))}
        return {"status": "blocked", "message": "未知操作。"}

    def state(self) -> dict:
        market, calendar, quote = self._market()
        snapshot = self.broker.snapshot(quote or None)
        history = self.broker.history(limit=100)
        with self._lock:
            runtime = copy.deepcopy(self.runtime)
            ai = copy.deepcopy(self.ai_state)
            rows = self.db.execute("SELECT id,trading_day,created_at,payload FROM app_reviews ORDER BY id DESC LIMIT 20").fetchall()
        ai.update(usage=self.analyst.usage_today(), decisions=self.analyst.recent_decisions(limit=30),
                  model=self.config["model"].get("model", DEFAULT_MODEL))
        strategy = self.evolution.state()
        if self.daily_enabled:
            daily = self.daily_rules.state(now_china().date().isoformat())
            ai["daily_rules"] = daily
            runtime["daily_rules_ready"] = daily["active"]
            strategy.update(current=daily["strategy"], base=daily["base"], daily=daily, mode="daily",
                            last_review={"message": daily["message"]})
            if self._adopted:
                strategy["current"] = fixed_strategy(self._adopted)
            with self._lock:
                if daily["status"] != "generating" and self._market_supplement.get("generation") == self._market_generation(daily):
                    strategy["latest_market"] = self._market_supplement.get("market")
        if ai["last_decision"] is None and ai["decisions"]:
            ai["last_decision"] = ai["decisions"][0]
        reviews = [{"id": row["id"], "trading_day": row["trading_day"], "created_at": row["created_at"], **json.loads(row["payload"])} for row in rows]
        # Historical bars are saved in full locally; only the recent section is needed by the UI.
        market["bars_1m"] = market.get("bars_1m", [])[-240:]
        market["bars_5m"] = market.get("bars_5m", [])[-180:]
        market.pop("active_bars_1m", None)
        main_name = ("V2 主盘 · 每日调参" if self.daily_enabled and not self._adopted else
                     (strategy.get("current") or {}).get("name") or "主盘")
        return safe_json({
            "server_time": iso_now(), "market": market, "calendar": calendar,
            "runtime": runtime, "account": snapshot.get("account", {}), "position": snapshot.get("position"),
            "orders": history.get("orders", []), "trades": history.get("trades", []),
            "equity_curve": history.get("equity_curve", history.get("equity", [])),
            "ai": ai, "strategy": strategy, "reviews": reviews,
            "trials": self.trials.state(self._adopted) if self.trials else None,
            "regimes": self.regimes.state() if self.regimes else None,
            "dual": self.dual.state(main_name) if self.dual else None,
            "risk_limits": self.config["account"], "cost_assumptions": self.config["simulation_policy"],
            "events": self.broker.events(limit=80),
        })
