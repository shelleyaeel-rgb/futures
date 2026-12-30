"""Closed-trade statistics and acceptance checks for side-by-side IF trials.

No strategy selection or changes happen here. Callers supply matching periods
and independent validation, holdout and forward books.
"""
from __future__ import annotations

from collections import defaultdict
from math import isfinite


HISTORY_TRADES = 300
FORWARD_DAYS = 60
FORWARD_TRADES = 50
MIN_PROFIT_FACTOR = 1.2
NEIGHBOR_RETENTION = 0.5
# One extra tick per side, one IF contract (0.2 index points × 300 CNY).
EXTRA_SLIPPAGE_CENTS = 2 * 20 * 300


def _cents(amount: float) -> int:
    if isinstance(amount, bool) or not isfinite(amount):
        raise ValueError("试验金额必须为有限数字")
    return round(amount * 100)


def summarize(book: dict) -> dict:
    """Use the net of each round trip once. Group by close date, including gaps.

    Drawdown comes from the marked book so that intratrade losses count.
    Stress keeps fills fixed and charges only costs beyond those already paid.
    """
    daily = defaultdict(int)
    gross = fees = wins = losses = profits = deficits = 0
    trades = book["trades"]
    for trade in trades:
        net = _cents(trade["net"])
        gross += _cents(trade["gross"])
        fees += _cents(trade["fees"])
        daily[trade["day"]] += net
        if net > 0:
            wins += 1
            profits += net
        elif net < 0:
            losses += 1
            deficits -= net

    count = len(trades)
    net = profits - deficits
    best_day = max(daily, key=daily.get, default=None)
    best = daily.get(best_day, 0)
    # If half the fees comes out to half a cent, round the added expense up.
    stressed = net - (fees + 1) // 2 - EXTRA_SLIPPAGE_CENTS * count
    return {
        "days": len(set(book["days"])), "trades": count, "wins": wins, "losses": losses,
        "net": net / 100, "gross": gross / 100, "fees": fees / 100,
        "win_rate": wins / count if count else None,
        "avg_win": profits / wins / 100 if wins else None,
        "avg_loss": deficits / losses / 100 if losses else None,
        "expectancy": net / count / 100 if count else None,
        "profit_factor": profits / deficits if deficits else None,
        "max_drawdown": _cents(book["max_drawdown"]) / 100,
        "stress_net": stressed / 100, "without_best": (net - max(best, 0)) / 100,
        "best_day": best_day if best > 0 else None, "open": book["position"] is not None,
    }


def _complete(stats: dict) -> bool:
    return bool(stats and stats.get("trades") and not stats.get("open"))


def _amount(stats: dict, key: str = "net") -> str:
    if not stats or not stats.get("trades"):
        return "暂无平仓"
    note = "（尚有持仓）" if stats.get("open") else ""
    return f"{stats[key]:,.2f} 元{note}"


def evaluate(stages: dict, baseline: dict, neighbors: list[dict], *, test_name="独立检验") -> list[dict]:
    """Report every gate. Missing evidence never acts as a zero-valued control."""
    checks = []

    def add(label: str, detail: str, ready: bool, passed: bool = True):
        status = ("pass" if passed else "fail") if ready else "pending"
        checks.append({"label": label, "detail": detail, "status": status})

    history = stages.get("history") or {}
    forward = stages.get("forward") or {}
    history_n = history.get("trades", 0)
    forward_n = forward.get("trades", 0)
    forward_days = forward.get("days", 0)
    enough_history = history_n >= HISTORY_TRADES
    enough_forward = forward_days >= FORWARD_DAYS and forward_n >= FORWARD_TRADES
    add("历史样本", f"累计平仓 {history_n} 笔，至少 {HISTORY_TRADES} 笔", enough_history)
    add("并行模拟样本", f"已观察 {forward_days} 个交易日，平仓 {forward_n} 笔，"
        f"至少 {FORWARD_DAYS} 个交易日且 {FORWARD_TRADES} 笔", enough_forward)

    names = {"train": "研究段", "validation": "选参段", "test": test_name,
             "history": "历史合计", "forward": "并行模拟"}
    active = [prefix + names[key] for prefix, group in (("候选", stages), ("原版", baseline))
              for key in names if (group.get(key) or {}).get("open")]
    if any(row and row.get("open") for row in neighbors):
        active.append("相邻参数选参段")
    if active:
        add("持仓检查", "、".join(active) + "仍有持仓，需等平仓", False)
    elif _complete(history) and _complete(forward):
        add("持仓检查", "各组均无未平仓合约", True)
    else:
        add("持仓检查", "等待历史和并行模拟均有平仓记录", False)

    for phase in ("validation", "test", "forward"):
        name = names[phase]
        candidate = stages.get(phase) or {}
        base = baseline.get(phase) or {}
        ready = _complete(candidate) and (enough_forward if phase == "forward" else enough_history)
        paired = ready and _complete(base)
        add(name + "净利润", f"{_amount(candidate)}，须大于 0 元", ready,
            ready and candidate["net"] > 0)
        add(name + "对比", f"候选 {_amount(candidate)}，须高于同期原版 {_amount(base)}",
            paired, paired and candidate["net"] > base["net"])
        if phase == "validation":
            comparable = ready and len(neighbors) == 2 and all(map(_complete, neighbors))
            results = "、".join(_amount(row) for row in neighbors) or "暂无结果"
            add("相邻参数稳健性", f"相邻两组净利润为 {results}，均须为正且至少保留本组净利润的 "
                f"{NEIGHBOR_RETENTION:.0%}", comparable,
                comparable and all(row["net"] > 0 and
                                   row["net"] >= candidate["net"] * NEIGHBOR_RETENTION
                                   for row in neighbors))
            continue

        factor = candidate.get("profit_factor")
        if factor is not None:
            meets_factor = factor >= MIN_PROFIT_FACTOR
            description = f"{factor:.4f}"
            if not meets_factor and float(description) >= MIN_PROFIT_FACTOR:
                description = f"略低于 {MIN_PROFIT_FACTOR}"
        else:
            meets_factor = bool(candidate.get("wins"))
            description = "有盈利且无亏损" if meets_factor else "暂无盈利"
            if not candidate.get("trades"):
                description = "暂无平仓"
        add(name + "盈利因子", f"{description}，须至少为 {MIN_PROFIT_FACTOR}", ready, meets_factor)
        add(name + "最大回撤", f"候选 {_amount(candidate, 'max_drawdown')}，"
            f"不得超过同期原版 {_amount(base, 'max_drawdown')}",
            paired, paired and candidate["max_drawdown"] <= base["max_drawdown"])
        add(name + "成本压力", f"费用增加 50% 且每边多滑 1 跳后净利润 {_amount(candidate, 'stress_net')}，"
            "须大于 0 元", ready, ready and candidate["stress_net"] > 0)
        day = candidate.get("best_day") or "暂无盈利日"
        add(name + "剔除最佳日", f"剔除最大盈利日（{day}）后净利润 {_amount(candidate, 'without_best')}，"
            "须大于 0 元", ready, ready and candidate["without_best"] > 0)
    return checks
