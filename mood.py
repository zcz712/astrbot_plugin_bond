"""A1 全局心情（机械版）：05:00 换日、8 条场景确定性轮转、时段修正、正向升温、4h 节流。

零 astrbot 依赖；除 ``ensure_mood`` 读写 Store 外均为可注入时间的纯函数。
规则见 PLAN v2 §2：
- 心情是「洛天依自己今天的整体状态」，不是对某个人的态度；优先级低于关系状态；
- 分数只由日期场景、本地时段、当日全局正向判定条数决定，不带任何用户身份/文本；
- 注入仅用五个状态短语，不把分数给模型/用户看；写入仅发生在 active 请求前。
"""

from __future__ import annotations

import hashlib
import json
import random
import time
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta
from functools import lru_cache
from typing import Any

from .settings import BondSettings

MOOD_META_KEY = "global_mood"

# 本地 05:00 换日；23:00–05:59 为夜间（更容易有点累）
MOOD_DAY_START_HOUR = 5
NIGHT_START_HOUR = 23
NIGHT_END_HOUR = 5
NIGHT_PENALTY = 8.0
# 同一 mood_day_key 内 fav_applied>=2 的 active 判定条数：每条 +5，最多 3 条（+15）
POSITIVE_STEP = 5.0
POSITIVE_MAX_COUNT = 3
# 同日标签变更最小间隔
MOOD_MIN_UPDATE_SECONDS = 4 * 3600


@dataclass(frozen=True)
class MoodScenario:
    """一条洛天依日常场景（缘由措辞保持时段中性）。"""

    key: str
    base: float
    reason: str


# 固定场景池（不开放配置，避免把“人格日常”散落配置）
SCENARIOS: tuple[MoodScenario, ...] = (
    MoodScenario("recording", 72.0, "刚录完一首很顺的新歌"),
    MoodScenario("xiaolongbao", 68.0, "刚吃了热乎乎的小笼包"),
    MoodScenario("outing", 64.0, "刚和阿绫出门逛了一圈"),
    MoodScenario("ordinary", 50.0, "今天和平时差不多"),
    MoodScenario("rainy", 46.0, "外面下着雨，待在家里"),
    MoodScenario("late_sleep", 38.0, "这几天睡得有点晚"),
    MoodScenario("practice", 34.0, "练了一上午歌，嗓子有点干"),
    MoodScenario("praise", 58.0, "最近听到不少好听的话"),
)
SCENARIO_BY_KEY = {item.key: item for item in SCENARIOS}

# 由低到高：标签只允许相邻移动一档
LABELS: tuple[str, ...] = ("挺累的", "有点累", "平静", "心情不错", "特别开心")
LABEL_MID: dict[str, float] = {
    "挺累的": 30.0,
    "有点累": 40.0,
    "平静": 55.0,
    "心情不错": 70.0,
    "特别开心": 80.0,
}


def mood_day_key(now: int | float) -> str:
    """本地 05:00 换日的“心情日期键”（与自然日预算互相独立）。"""
    dt = datetime.fromtimestamp(int(now))
    if dt.hour < MOOD_DAY_START_HOUR:
        dt = dt - timedelta(days=1)
    return dt.strftime("%Y-%m-%d")


def mood_day_bounds(day_key: str) -> tuple[int, int]:
    """给定心情日期键，返回本地 05:00 起到次日 05:00 的 [start, end) 时间戳。"""
    day = date.fromisoformat(str(day_key))
    start = datetime.combine(day, dtime(MOOD_DAY_START_HOUR, 0, 0)).timestamp()
    end = (datetime.combine(day, dtime(MOOD_DAY_START_HOUR, 0, 0)) + timedelta(days=1)).timestamp()
    return int(start), int(end)


@lru_cache(maxsize=512)
def _raw_block_perm(block: int) -> tuple[int, ...]:
    """每 8 天一个由日期序号播种的确定性排列（块内 8 条各出现一次）。"""
    digest = hashlib.sha256(f"bond-mood-block:{int(block)}".encode("ascii")).digest()
    rng = random.Random(int.from_bytes(digest[:8], "big"))
    order = list(range(len(SCENARIOS)))
    rng.shuffle(order)
    return tuple(order)


@lru_cache(maxsize=128)
def _block_perm(block: int) -> tuple[int, ...]:
    """修正块边界：若本块首条与上一块末条相同，交换本块前两位。

    只交换前两位，块尾保持不变，因此上一块的末条永远等于其原始排列末位（O(1) 无链式依赖）。
    """
    cur = list(_raw_block_perm(block))
    if block > 0:
        prev = _raw_block_perm(block - 1)
        if cur[0] == prev[-1]:
            cur[0], cur[1] = cur[1], cur[0]
    return tuple(cur)


def scenario_for_mood_day(day_key: str) -> MoodScenario:
    """按心情日期键取当日场景：块内循环轮转，相邻两日（含块边界/跨年/闰日）不重复。"""
    day = date.fromisoformat(str(day_key))
    block, pos = divmod(day.toordinal(), len(SCENARIOS))
    order = _block_perm(block)
    return SCENARIOS[order[pos]]


def label_for(score: float) -> str:
    """分数 → 五个状态短语。"""
    value = float(score)
    if value >= 75:
        return "特别开心"
    if value >= 65:
        return "心情不错"
    if value >= 45:
        return "平静"
    if value >= 35:
        return "有点累"
    return "挺累的"


def score_for(
    now: int | float,
    base: float,
    day_key: str | None = None,
    positive_count: int = 0,
) -> float:
    """当日分数：场景底色 + 夜间修正 -8 + 正向条数升温（每条 +5，最多 3 条）。"""
    value = float(base)
    hour = datetime.fromtimestamp(int(now)).hour
    if hour >= NIGHT_START_HOUR or hour < NIGHT_END_HOUR:
        value -= NIGHT_PENALTY
    try:
        count = max(0, int(positive_count))
    except (TypeError, ValueError):
        count = 0
    value += min(count, POSITIVE_MAX_COUNT) * POSITIVE_STEP
    return max(0.0, min(100.0, value))


def reason_for(day_key_or_scenario: Any) -> str:
    """场景缘由：可传日期键或 MoodScenario。"""
    if isinstance(day_key_or_scenario, MoodScenario):
        return day_key_or_scenario.reason
    return scenario_for_mood_day(str(day_key_or_scenario)).reason


def throttle(
    prev: dict[str, Any] | None,
    cur: dict[str, Any],
    now: int | float,
) -> dict[str, Any]:
    """节流：跨日立即接受；同日同标签保持；标签变化需满 4h 且一次最多移动一档。"""
    if prev is None:
        return cur
    if str(prev.get("day_key") or "") != str(cur.get("day_key") or ""):
        return cur
    prev_label = str(prev.get("label") or "")
    if prev_label not in LABELS:
        return cur

    cur_label = label_for(cur.get("score", 0))
    prev_idx = LABELS.index(prev_label)
    cur_idx = LABELS.index(cur_label)
    if cur_idx == prev_idx:
        return prev

    try:
        prev_updated = int(prev.get("updated_at") or 0)
    except (TypeError, ValueError):
        prev_updated = 0
    if int(now) - prev_updated < MOOD_MIN_UPDATE_SECONDS:
        return prev

    step = 1 if cur_idx > prev_idx else -1
    if abs(cur_idx - prev_idx) <= 1:
        return cur
    # 跨越两档以上：取中间档，4h 后下一窗口再继续
    mid_label = LABELS[prev_idx + step]
    result = dict(cur)
    result["label"] = mid_label
    result["score"] = LABEL_MID[mid_label]
    return result


def read_stored_mood(store: Any) -> dict[str, Any] | None:
    """读取 meta['global_mood']；缺失/损坏/非法返回 None。"""
    try:
        raw = store.get_meta(MOOD_META_KEY)
    except Exception:
        return None
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    day_key = str(data.get("day_key") or "")
    label = str(data.get("label") or "")
    if not day_key or label not in LABELS:
        return None
    try:
        score = float(data.get("score") or 0)
        updated_at = int(data.get("updated_at") or 0)
    except (TypeError, ValueError):
        return None
    return {
        "day_key": day_key,
        "label": label,
        "score": score,
        "reason": str(data.get("reason") or ""),
        "updated_at": updated_at,
        "scenario": str(data.get("scenario") or ""),
    }


def compute_mood(store: Any, settings: Any, now: int | float) -> dict[str, Any]:
    """不写库地计算当前应有心情状态（只读）。"""
    ts = int(now)
    day = mood_day_key(ts)
    scenario = scenario_for_mood_day(day)
    start, end = mood_day_bounds(day)
    try:
        count = int(
            store.count_active_positive_judgments(start, end)
        )
    except Exception:
        count = 0
    score = score_for(ts, scenario.base, day, count)
    return {
        "day_key": day,
        "label": label_for(score),
        "score": float(score),
        "reason": scenario.reason,
        "updated_at": ts,
        "scenario": scenario.key,
    }


def ensure_mood(
    store: Any,
    settings: BondSettings,
    now: int | float | None = None,
) -> dict[str, Any] | None:
    """在 active 请求前更新全局心情（单事务比较写入，多请求只有一个赢家）。

    - ``mood_enabled=false`` 或非 active 模式：不计算、不写库、返回 None；
    - 跨 mood_day_key：立即接受；同日同标签：沿用已存；标签变化需满 4h 且一次一档。
    """
    if not bool(getattr(settings, "mood_enabled", True)):
        return None
    if str(getattr(settings, "mode", "active") or "") != "active":
        return None
    ts = int(time.time() if now is None else now)
    with store.write_tx():
        prev = read_stored_mood(store)
        cur = compute_mood(store, settings, ts)
        accepted = throttle(prev, cur, ts)
        if prev is None or accepted != prev:
            store.set_meta(
                MOOD_META_KEY,
                json.dumps(accepted, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            )
        return accepted


def peek_mood(
    store: Any,
    settings: BondSettings,
    now: int | float | None = None,
) -> dict[str, Any] | None:
    """只读获取用于展示的今日状态（不写库）。

    - ``mood_enabled=false`` 或非 active：None；
    - 同一天已有存储记录则展示已存（与模型实际看到的一致）；否则只读计算今日当前值。
    """
    if store is None:
        return None
    if not bool(getattr(settings, "mood_enabled", True)):
        return None
    if str(getattr(settings, "mode", "active") or "") != "active":
        return None
    ts = int(time.time() if now is None else now)
    try:
        prev = read_stored_mood(store)
        cur = compute_mood(store, settings, ts)
    except Exception:
        return None
    if prev is not None and prev.get("day_key") == cur.get("day_key"):
        return prev
    return cur


def describe_mood(mood: dict[str, Any] | None) -> str:
    """展示用一行：``{短语}｜缘由：{reason}``；空/无效返回空串。"""
    if not mood:
        return ""
    label = str(mood.get("label") or "").strip()
    if not label:
        return ""
    reason = str(mood.get("reason") or "").strip()
    return f"{label}｜缘由：{reason}" if reason else label
