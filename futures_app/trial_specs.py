"""Predeclared IF experiments. Change the version for a new experiment."""
from .strategy import base_strategy_v2

VERSION = "trial-v1"
SPECS = (
    dict(id="base", kind="base", value=0, name="原版 v2", neighbors=(),
         description="固定 v2 参数。亏损后等待 10 分钟，允许隔夜，不使用每日调参。"),
    dict(id="cooldown", kind="cooldown", value=10, name="盈利后冷却", neighbors=(8, 12),
         description="只增加盈利后的等待时间。赚钱平仓后，两个方向均等 10 分钟再开仓。"),
    dict(id="cutoff", kind="cutoff", value=885, name="尾盘不开仓", neighbors=(880, 890),
         description="14:45 起不开新仓。已有持仓按原版管理，允许隔夜。"),
    dict(id="flat", kind="flat", value=895, name="收盘前平仓", neighbors=(893, 897),
         description="14:55 起停止开仓，已有持仓在首个可成交盘口退出。"),
    dict(id="trail", kind="trail", value=0.75, name="收紧跟踪止损", neighbors=(0.65, 0.85),
         description="达到原版跟踪条件后，把允许回撤的距离从初始止损距离的 100% 缩短为 75%。"),
)
BY_ID = {spec["id"]: spec for spec in SPECS}


def adopted_spec(version):
    if isinstance(version, str) and version.startswith(VERSION + "-"):
        key = version[len(VERSION) + 1:]
        if key != "base":
            return BY_ID.get(key)
    return None


def fixed_strategy(key):
    spec = BY_ID[key]
    return {**base_strategy_v2(), "version": VERSION + "-" + key,
            "name": "固定 v2 · " + spec["name"], "description": spec["description"]}


def neighbor_name(kind, value):
    if kind in ("cutoff", "flat"):
        return f"{value // 60:02d}:{value % 60:02d}"
    if kind == "trail":
        return f"{value:.0%}"
    return f"{value} 分钟"
