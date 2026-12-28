"""A1 全局心情（机械版）：05:00 换日，16 条场景确定性轮转；精力轴 + 8 维情绪双轴。

规则（2026-12-27 改版）：
- 只维护全局心情，不是对某个人的态度；关系基线（fav/intim/阶段/印象）始终优先，
  心情只修饰语气；
- 双轴：精力 energy（0~100，场景 + 夜间修正）与 8 维情绪（joy/trust/anticipation/
  surprise/sadness/disgust/anger/fear，各 0~100）；
- 更新来源：active 请求前扫描本轮用户消息关键词（否定/程度/感叹号/单条封顶）；
  active 判定结果（fav/int 生效量）轻度联动；两者都不落原文、不进日志；
- 衰减：每轮向当日基线回落 15%，无对话时每 30 分钟向当日基线靠 30%（最多 3 小时）；
  05:00 换日切到新场景基线；
- 对外只输出一个状态短语（不含缘由、不暴露维度/分数），短语切换 1 小时防抖；
- 只输出固定短语池（22 个）内的词；写入仅发生在 active 模式。
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import re
import time
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta
from functools import lru_cache
from typing import Any

from .settings import BondSettings

MOOD_META_KEY = "global_mood"

# 本地 05:00 换日；23:00–05:59 为夜间（精力基线 -10）
MOOD_DAY_START_HOUR = 5
NIGHT_START_HOUR = 23
NIGHT_END_HOUR = 5
NIGHT_ENERGY_PENALTY = 10.0

# 8 维情绪顺序（固定，存储与测试均以此为准）
MOOD_DIMS: tuple[str, ...] = (
    "joy", "trust", "anticipation", "surprise",
    "sadness", "disgust", "anger", "fear",
)
NEGATIVE_DIMS = frozenset({"sadness", "disgust", "anger", "fear"})

# 主导阈值与精力档位
DOMINANT_THRESHOLD = 25
ENERGY_HIGH = 70
ENERGY_MID = 45
ENERGY_VERY_LOW = 28

# 衰减与防抖
TURN_DECAY = 0.85
TIME_DECAY_UNIT = 1800
TIME_DECAY_FACTOR = 0.7
TIME_DECAY_MAX_UNITS = 6
LABEL_THROTTLE_SECONDS = 3600

# 单条消息信号上限
SIGNAL_EMOTION_CAP = 6
SIGNAL_ENERGY_CAP = 8
KEYWORD_MAX_COUNT_PER_MSG = 2


@dataclass(frozen=True)
class MoodScenario:
    """一条日常场景：只提供当日精力与 8 维情绪的基线（没有任何缘由文案）。"""

    key: str
    energy: float
    emotions: dict[str, int]


# 固定场景池（16 条，16 天一轮确定性轮转）；数值为场景底色，可按体验调整
SCENARIOS: tuple[MoodScenario, ...] = (
    MoodScenario("good_recording", 84.0, {"joy": 46, "trust": 26, "anticipation": 38, "surprise": 10}),
    MoodScenario("inspiration", 80.0, {"joy": 38, "trust": 22, "anticipation": 42, "surprise": 10}),
    MoodScenario("new_outfit", 76.0, {"joy": 36, "trust": 20, "anticipation": 26, "surprise": 8}),
    MoodScenario("xiaolongbao", 74.0, {"joy": 34, "trust": 24, "anticipation": 14}),
    MoodScenario("outing_with_ling", 78.0, {"joy": 38, "trust": 30, "anticipation": 22}),
    MoodScenario("praised", 68.0, {"joy": 30, "trust": 28, "anticipation": 18, "surprise": 6}),
    MoodScenario("sunny_window", 70.0, {"joy": 26, "trust": 22, "anticipation": 16}),
    MoodScenario("sing_along", 68.0, {"joy": 32, "trust": 20, "anticipation": 20}),
    MoodScenario("homemade_snack", 66.0, {"joy": 28, "trust": 26, "anticipation": 12}),
    MoodScenario("ordinary", 56.0, {"joy": 18, "trust": 22, "anticipation": 12}),
    MoodScenario("lazy_afternoon", 44.0, {"joy": 16, "trust": 20, "anticipation": 10}),
    MoodScenario("quiet_rain", 46.0, {"joy": 12, "trust": 18, "anticipation": 10, "sadness": 8}),
    MoodScenario("rainy_evening", 40.0, {"joy": 10, "trust": 18, "anticipation": 8, "sadness": 12}),
    MoodScenario("creative_block", 42.0, {"joy": 10, "trust": 14, "anticipation": 8, "sadness": 14, "anger": 14}),
    MoodScenario("late_sleep", 30.0, {"joy": 10, "trust": 14, "anticipation": 6, "sadness": 10, "anger": 8}),
    MoodScenario("overpractice", 26.0, {"joy": 8, "trust": 12, "anticipation": 6, "sadness": 14, "anger": 12}),
)
SCENARIO_BY_KEY = {item.key: item for item in SCENARIOS}

# ==================== 日历层：季节修饰 + 节日覆盖（v2.1.9） ====================

@dataclass(frozen=True)
class CalendarProfile:
    """某心情日期的日历画像：季节 + 生效节日（空串=无节日）。"""

    season: str
    festival: str = ""
    override: MoodScenario | None = None


SEASON_BY_MONTH: dict[int, str] = {
    1: "winter", 2: "winter", 3: "spring", 4: "spring", 5: "spring",
    6: "summer", 7: "summer", 8: "summer", 9: "autumn", 10: "autumn",
    11: "autumn", 12: "winter",
}

# 季节修饰：(精力增量, 情绪增量)；叠加在日常场景基线上（节日覆盖时不叠加）
SEASON_MODIFIERS: dict[str, tuple[float, dict[str, int]]] = {
    "spring": (6.0, {"joy": 6, "anticipation": 4}),
    "summer": (2.0, {"joy": 4, "anticipation": 2}),
    "autumn": (-2.0, {"trust": 4, "joy": 2}),
    "winter": (-6.0, {"trust": 4, "joy": 2}),
}

FESTIVAL_PRIORITY: dict[str, int] = {
    "tianyi_birthday": 100,
    "new_years_eve": 50,
    "spring_festival": 50,
    "lantern_festival": 50,
    "dragon_boat": 50,
    "qixi": 50,
    "mid_autumn": 50,
    "double_ninth": 50,
    "new_year": 20,
    "national_day": 20,
    "christmas": 20,
}

FESTIVAL_SCENARIOS: dict[str, MoodScenario] = {
    "tianyi_birthday": MoodScenario("tianyi_birthday", 90.0, {"joy": 56, "trust": 32, "anticipation": 42, "surprise": 8}),
    "new_years_eve": MoodScenario("new_years_eve", 70.0, {"joy": 42, "trust": 28, "anticipation": 30}),
    "spring_festival": MoodScenario("spring_festival", 84.0, {"joy": 46, "trust": 30, "anticipation": 36}),
    "lantern_festival": MoodScenario("lantern_festival", 72.0, {"joy": 40, "trust": 28, "anticipation": 30}),
    "dragon_boat": MoodScenario("dragon_boat", 68.0, {"joy": 36, "trust": 24, "anticipation": 24}),
    "qixi": MoodScenario("qixi", 74.0, {"joy": 42, "trust": 30, "anticipation": 34}),
    "mid_autumn": MoodScenario("mid_autumn", 76.0, {"joy": 42, "trust": 34, "anticipation": 28}),
    "double_ninth": MoodScenario("double_ninth", 62.0, {"joy": 26, "trust": 32, "anticipation": 16}),
    "new_year": MoodScenario("new_year", 78.0, {"joy": 40, "trust": 26, "anticipation": 38}),
    "national_day": MoodScenario("national_day", 78.0, {"joy": 40, "trust": 26, "anticipation": 32}),
    "christmas": MoodScenario("christmas", 74.0, {"joy": 40, "trust": 26, "anticipation": 30}),
}

# 公历固定节日（月, 日）→ 节日 key
SOLAR_FESTIVALS: dict[tuple[int, int], str] = {
    (1, 1): "new_year",
    (7, 12): "tianyi_birthday",
    (10, 1): "national_day",
    (12, 25): "christmas",
}

# 农历节日预计算表 2026–2035（"月-日" → 节日 key；无第三方依赖；2036 起需续表）
_LUNAR_FESTIVAL_ROWS: dict[int, dict[str, str]] = {
    2026: {"02-16": "new_years_eve", "02-17": "spring_festival", "03-03": "lantern_festival", "06-19": "dragon_boat", "08-19": "qixi", "09-25": "mid_autumn", "10-18": "double_ninth"},
    2027: {"02-05": "new_years_eve", "02-06": "spring_festival", "02-20": "lantern_festival", "06-09": "dragon_boat", "08-08": "qixi", "09-15": "mid_autumn", "10-08": "double_ninth"},
    2028: {"01-25": "new_years_eve", "01-26": "spring_festival", "02-09": "lantern_festival", "05-28": "dragon_boat", "08-26": "qixi", "10-03": "mid_autumn", "10-26": "double_ninth"},
    2029: {"02-12": "new_years_eve", "02-13": "spring_festival", "02-27": "lantern_festival", "06-16": "dragon_boat", "08-16": "qixi", "09-22": "mid_autumn", "10-16": "double_ninth"},
    2030: {"02-02": "new_years_eve", "02-03": "spring_festival", "02-17": "lantern_festival", "06-05": "dragon_boat", "08-05": "qixi", "09-12": "mid_autumn", "10-05": "double_ninth"},
    2031: {"01-22": "new_years_eve", "01-23": "spring_festival", "02-06": "lantern_festival", "06-24": "dragon_boat", "08-24": "qixi", "10-01": "mid_autumn", "10-24": "double_ninth"},
    2032: {"02-10": "new_years_eve", "02-11": "spring_festival", "02-25": "lantern_festival", "06-12": "dragon_boat", "08-12": "qixi", "09-19": "mid_autumn", "10-12": "double_ninth"},
    2033: {"01-30": "new_years_eve", "01-31": "spring_festival", "02-14": "lantern_festival", "06-01": "dragon_boat", "08-01": "qixi", "09-08": "mid_autumn", "10-01": "double_ninth"},
    2034: {"02-18": "new_years_eve", "02-19": "spring_festival", "03-05": "lantern_festival", "06-20": "dragon_boat", "08-20": "qixi", "09-27": "mid_autumn", "10-20": "double_ninth"},
    2035: {"02-07": "new_years_eve", "02-08": "spring_festival", "02-22": "lantern_festival", "06-10": "dragon_boat", "08-10": "qixi", "09-16": "mid_autumn", "10-09": "double_ninth"},
}
LUNAR_FESTIVAL_DATES: dict[int, dict[tuple[int, int], str]] = {
    year: {tuple(int(x) for x in md.split("-")): key for md, key in row.items()}
    for year, row in _LUNAR_FESTIVAL_ROWS.items()
}


# 对外短语池（22 个）；只允许输出这里的词
VALID_LABELS: tuple[str, ...] = (
    "精神不错", "平静", "懒懒的", "有点累、犯困",
    "特别开心", "轻快", "心情不错", "轻松惬意", "懒洋洋的惬意",
    "跃跃欲试", "有点期待", "心里暖暖的", "安心", "有点意外",
    "有点低落", "蔫蔫的", "有点紧张", "有点不安",
    "有点烦躁", "闷闷的", "有点嫌弃", "提不起劲",
)
_VALID_LABEL_SET = frozenset(VALID_LABELS)


# ==================== 场景与基线 ====================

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
    """每 16 天一个由日期序号播种的确定性排列（块内 16 条各出现一次）。"""
    digest = hashlib.sha256(f"bond-mood-block:{int(block)}".encode("ascii")).digest()
    rng = random.Random(int.from_bytes(digest[:8], "big"))
    order = list(range(len(SCENARIOS)))
    rng.shuffle(order)
    return tuple(order)


@lru_cache(maxsize=128)
def _block_perm(block: int) -> tuple[int, ...]:
    """修正块边界：若本块首条与上一块末条相同，交换本块前两位。"""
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


def scenario_emotions(scenario: MoodScenario) -> dict[str, int]:
    """补齐 8 维（未写的维度为 0）。"""
    return {dim: int(scenario.emotions.get(dim, 0)) for dim in MOOD_DIMS}


def _calendar_enabled(settings: Any) -> bool:
    return bool(getattr(settings, "mood_calendar_enabled", True))


def calendar_profile_for_day(day_key: str) -> CalendarProfile:
    """按心情日期键返生日历画像：季节 + 生效节日（纯函数；同节日多候选按优先级取高者）。"""
    day = date.fromisoformat(str(day_key))
    season = SEASON_BY_MONTH.get(day.month, "winter")
    candidates: list[str] = []
    solar = SOLAR_FESTIVALS.get((day.month, day.day))
    if solar:
        candidates.append(solar)
    lunar = LUNAR_FESTIVAL_DATES.get(day.year, {}).get((day.month, day.day))
    if lunar:
        candidates.append(lunar)
    festival = ""
    if candidates:
        # 优先级高者胜；优先级相同时按出现顺序（公历在前，实际无同日并列）
        festival = max(candidates, key=lambda k: FESTIVAL_PRIORITY.get(k, 0))
    override = FESTIVAL_SCENARIOS.get(festival) if festival else None
    return CalendarProfile(season=season, festival=festival, override=override)


def _effective_day_base(
    day_key: str, *, calendar: bool = True
) -> tuple[str, float, dict[str, int], CalendarProfile]:
    """当日有效场景与基线：日历开启时节日覆盖 / 季节修饰；关闭时返回原始 16 场景。"""
    daily = scenario_for_mood_day(day_key)
    if not calendar:
        return daily.key, float(daily.energy), scenario_emotions(daily), CalendarProfile(season="")
    profile = calendar_profile_for_day(day_key)
    if profile.override is not None:
        eff = profile.override
        return eff.key, float(eff.energy), scenario_emotions(eff), profile
    energy = float(daily.energy)
    emo = scenario_emotions(daily)
    d_energy, d_emotions = SEASON_MODIFIERS.get(profile.season, (0.0, {}))
    energy += float(d_energy)
    for dim, delta in d_emotions.items():
        emo[dim] = int(max(0, min(100, int(emo.get(dim, 0)) + int(delta))))
    return daily.key, energy, emo, profile


def base_for_day(
    now: int | float, *, calendar: bool = True
) -> tuple[str, int, dict[str, int]]:
    """当日基线：返回 (day_key, energy, emotions)；日历开启时含节日覆盖/季节修饰；夜间对精力 -10。"""
    ts = int(now)
    day = mood_day_key(ts)
    _key, energy, emo, _profile = _effective_day_base(day, calendar=calendar)
    hour = datetime.fromtimestamp(ts).hour
    if hour >= NIGHT_START_HOUR or hour < NIGHT_END_HOUR:
        energy -= NIGHT_ENERGY_PENALTY
    energy = max(0.0, min(100.0, energy))
    return day, int(round(energy)), emo


# ==================== 双轴 → 短语 ====================

def dominant_emotion(emotions: dict[str, Any]) -> tuple[str | None, int]:
    """最大情绪维度（并列时按 MOOD_DIMS 顺序取先者）；低于阈值返回 None。"""
    best_dim: str | None = None
    best_val = 0
    for dim in MOOD_DIMS:
        try:
            val = int(emotions.get(dim, 0) or 0)
        except (TypeError, ValueError):
            val = 0
        if val > best_val:
            best_val = val
            best_dim = dim
    if best_val < DOMINANT_THRESHOLD:
        return None, best_val
    return best_dim, best_val


def label_for_state(energy: float, emotions: dict[str, Any]) -> str:
    """精力 × 主导情绪 → 对外状态短语（两层查表，确定性）。"""
    e = float(energy)
    dim, val = dominant_emotion(emotions)
    high = e >= ENERGY_HIGH
    mid = e >= ENERGY_MID
    low = not mid
    if dim is None:
        if high:
            return "精神不错"
        if mid:
            return "平静"
        return "有点累、犯困" if e < ENERGY_VERY_LOW else "懒懒的"
    if dim == "joy":
        if high:
            return "特别开心" if val >= 55 else "轻快"
        if mid:
            return "心情不错" if val >= 35 else "轻松惬意"
        return "懒洋洋的惬意"
    if dim == "anticipation":
        return "跃跃欲试" if high else "有点期待"
    if dim == "trust":
        return "心里暖暖的" if high else "安心"
    if dim == "surprise":
        return "有点意外"
    if dim == "sadness":
        return "蔫蔫的" if low else "有点低落"
    if dim == "fear":
        return "有点紧张" if high else "有点不安"
    if dim == "anger":
        return "闷闷的" if low else "有点烦躁"
    if dim == "disgust":
        return "提不起劲" if low else "有点嫌弃"
    return "平静"


# ==================== 关键词扫描（纯本地、不落盘） ====================

EMOTION_KEYWORDS: dict[str, tuple[str, int]] = {
    # 喜悦
    "太棒了": ("joy", 3), "好耶": ("joy", 3), "开心": ("joy", 3), "高兴": ("joy", 3),
    "哈哈": ("joy", 3), "嘿嘿": ("joy", 3), "嘻嘻": ("joy", 3), "喜欢": ("joy", 3),
    "爱你": ("joy", 3), "快乐": ("joy", 3), "笑死": ("joy", 3), "好棒": ("joy", 3),
    # 信任
    "谢谢": ("trust", 2), "感谢": ("trust", 2), "相信": ("trust", 2), "靠谱": ("trust", 2),
    "放心": ("trust", 2), "依赖": ("trust", 2), "安慰": ("trust", 2), "陪我": ("trust", 2),
    # 期待
    "期待": ("anticipation", 2), "等不及": ("anticipation", 2), "快点": ("anticipation", 2),
    "下次": ("anticipation", 2), "什么时候": ("anticipation", 2), "将来": ("anticipation", 2),
    "想要": ("anticipation", 2), "约好": ("anticipation", 2),
    # 惊讶
    "真的假的": ("surprise", 2), "不会吧": ("surprise", 2), "没想到": ("surprise", 2),
    "居然": ("surprise", 2), "竟然": ("surprise", 2), "震惊": ("surprise", 2),
    "哇塞": ("surprise", 2), "哇": ("surprise", 2),
    # 悲伤
    "舍不得": ("sadness", 3), "难过": ("sadness", 3), "伤心": ("sadness", 3),
    "委屈": ("sadness", 3), "想哭": ("sadness", 3), "失落": ("sadness", 3),
    "孤单": ("sadness", 3), "心累": ("sadness", 3),
    # 嫌弃
    "受不了": ("disgust", 3), "恶心": ("disgust", 3), "嫌弃": ("disgust", 3),
    "反感": ("disgust", 3), "呕吐": ("disgust", 3),
    # 烦躁
    "傻逼": ("anger", 4), "他妈的": ("anger", 4), "妈的": ("anger", 4),
    "闭嘴": ("anger", 3), "烦死": ("anger", 3), "气死": ("anger", 3),
    "生气": ("anger", 3), "火大": ("anger", 3), "讨厌": ("anger", 3),
    "滚开": ("anger", 3), "滚蛋": ("anger", 3),
    # 担心
    "害怕": ("fear", 2), "担心": ("fear", 2), "紧张": ("fear", 2), "焦虑": ("fear", 2),
    "不安": ("fear", 2), "好怕": ("fear", 2), "我怕": ("fear", 2),
    "心慌": ("fear", 2), "慌张": ("fear", 2),
}

ENERGY_KEYWORDS: dict[str, int] = {
    "没睡好": -6, "没睡": -6, "打哈欠": -4, "累死了": -6, "好累": -6, "很累": -6,
    "太累": -6, "有点累": -3, "累了": -5, "困了": -5, "好困": -6,
    "有点困": -3, "犯困": -5, "熬夜": -6,
    "失眠": -5, "没精神": -5, "精神不错": 4, "睡饱": 5, "有劲": 4, "精神": 4, "起床": 3,
}

_KEYWORD_KIND: dict[str, tuple[str, str, int]] = {}
for _w, (_dim, _d) in EMOTION_KEYWORDS.items():
    _KEYWORD_KIND[_w] = ("emotion", _dim, _d)
for _w, _d in ENERGY_KEYWORDS.items():
    _KEYWORD_KIND[_w] = ("energy", "energy", _d)
_KEYWORD_PATTERN = re.compile(
    "|".join(re.escape(w) for w in sorted(_KEYWORD_KIND, key=len, reverse=True))
)
_NEG_TOKENS = ("不是", "没有", "并不", "毫不", "不", "没", "无", "未")
_UP_TOKENS = ("特别", "非常", "十分", "真的", "太", "很", "超", "好")
_DOWN_TOKENS = ("有点", "稍微", "有些", "一点")
_NEG_ENERGY_BOOST = 2


def _clean_message_text(text: Any) -> str:
    """扫描前的轻量清洗：去命令、URL、CQ/At 占位、控制符并截断。"""
    t = str(text or "").strip()
    if not t or t.startswith("/"):
        return ""
    t = re.sub(r"https?://\S+", " ", t)
    t = re.sub(r"\[CQ:[^\]]*\]", " ", t)
    t = re.sub(r"\[At:[^\]]*\]", " ", t)
    t = re.sub(r"@\S+", " ", t)
    t = re.sub(r"[\x00-\x1f\x7f]", " ", t)
    return t[:200]


def _half_away(value: float) -> int:
    if value == 0:
        return 0
    return int(math.copysign(math.floor(abs(value) + 0.5), value))


def scan_keyword_signals(text: Any) -> dict[str, Any]:
    """扫描用户消息 → 8 维情绪增量与精力增量（纯本地、确定、无存储）。

    - 否定：命中词前 3 字内含 不/没/无/未/不是/没有/并不/毫不 时：
      正向情绪取消；负向情绪取消并改加 trust +1；精力负向词改 +2，精力正向词取负；
    - 程度：前 3 字内有 很/超/太/特别/非常/真的/十分/好 → ×1.5；有点/稍微/有些/一点 → ×0.5；
    - 感叹号存在时所有非零增量 ×1.2；
    - 同一词单条消息最多计 2 次；每维封顶 ±6，精力封顶 ±8。
    """
    cleaned = _clean_message_text(text)
    emo_raw: dict[str, float] = {d: 0.0 for d in MOOD_DIMS}
    energy_raw = 0.0
    if not cleaned:
        return {"emotions": {d: 0 for d in MOOD_DIMS}, "energy": 0}
    counts: Counter[str] = Counter()
    for m in _KEYWORD_PATTERN.finditer(cleaned):
        word = m.group(0)
        counts[word] += 1
        if counts[word] > KEYWORD_MAX_COUNT_PER_MSG:
            continue
        kind, dim, base = _KEYWORD_KIND[word]
        prev = cleaned[max(0, m.start() - 3): m.start()]
        negated = any(tok in prev for tok in _NEG_TOKENS)
        factor = 1.0
        if not negated:
            if any(tok in prev for tok in _UP_TOKENS):
                factor = 1.5
            elif any(tok in prev for tok in _DOWN_TOKENS):
                factor = 0.5
        if kind == "emotion":
            if negated:
                if dim in NEGATIVE_DIMS:
                    emo_raw["trust"] += 1.0
                continue
            emo_raw[dim] += base * factor
        else:
            delta = float(base)
            if negated:
                if delta < 0:
                    delta = float(_NEG_ENERGY_BOOST)
                else:
                    delta = -abs(delta)
            else:
                delta = delta * factor
            energy_raw += delta
    if "!" in cleaned or "！" in cleaned:
        emo_raw = {d: (v * 1.2 if v else 0.0) for d, v in emo_raw.items()}
        energy_raw = energy_raw * 1.2 if energy_raw else 0.0
    emotions = {
        d: max(-SIGNAL_EMOTION_CAP, min(SIGNAL_EMOTION_CAP, _half_away(emo_raw[d])))
        for d in MOOD_DIMS
    }
    energy = max(-SIGNAL_ENERGY_CAP, min(SIGNAL_ENERGY_CAP, _half_away(energy_raw)))
    return {"emotions": emotions, "energy": energy}


# ==================== 判定信号轻度联动 ====================

def judgment_mood_delta(
    fav_applied: float,
    int_applied: float,
    fav_raw: float,
) -> dict[str, Any]:
    """active 判定结果的轻度情绪联动（单轮总幅度不超过 ±4）。"""
    emo = {d: 0 for d in MOOD_DIMS}
    try:
        fa, ia, fr = float(fav_applied), float(int_applied), float(fav_raw)
    except (TypeError, ValueError):
        return {"emotions": emo, "energy": 0}
    if fr <= -3 or fa <= -3:
        emo["sadness"] = 2
        emo["anger"] = 1
        emo["joy"] = -1
    elif fa >= 2:
        emo["joy"] = 2
        emo["trust"] = 1
        emo["anticipation"] = 1
    elif ia >= 2:
        emo["trust"] = 1
    return {"emotions": emo, "energy": 0}


# ==================== 状态读写与演化 ====================

def _clamp_int(value: Any, low: int = 0, high: int = 100) -> int:
    try:
        num = int(round(float(value)))
    except (TypeError, ValueError):
        num = 0
    return max(low, min(high, num))


def _fresh_state(
    day_key: str,
    energy: float,
    base_emo: dict[str, int],
    ts: int,
    label_at: int,
) -> dict[str, Any]:
    emo = {d: _clamp_int(base_emo.get(d, 0)) for d in MOOD_DIMS}
    e = _clamp_int(energy)
    return {
        "day_key": day_key,
        "energy": e,
        "emotions": emo,
        "label": label_for_state(e, emo),
        "label_at": int(label_at),
        "updated_at": int(ts),
    }


def _decay_toward_base(
    prev: dict[str, Any],
    base_energy: float,
    base_emo: dict[str, int],
    ts: int,
) -> dict[str, Any]:
    """时间衰减（每 30 分钟向基线靠 30%，最多 3 小时）+ 本轮回落（×0.85）。"""
    units = 0
    last = int(prev.get("updated_at") or 0)
    if last > 0 and ts > last:
        units = min(TIME_DECAY_MAX_UNITS, int((ts - last) // TIME_DECAY_UNIT))
    factor = (TIME_DECAY_FACTOR ** units) * TURN_DECAY
    energy = float(base_energy) + (float(prev["energy"]) - float(base_energy)) * factor
    emo: dict[str, int] = {}
    for d in MOOD_DIMS:
        cur = float(prev["emotions"].get(d, 0))
        base_val = float(base_emo.get(d, 0))
        emo[d] = _clamp_int(base_val + (cur - base_val) * factor)
    return {
        "day_key": prev["day_key"],
        "energy": _clamp_int(energy),
        "emotions": emo,
        "label": str(prev.get("label") or ""),
        "label_at": int(prev.get("label_at") or 0),
        "updated_at": ts,
    }


def _apply_signal(state: dict[str, Any], signal: dict[str, Any]) -> dict[str, Any]:
    out = {
        "day_key": state["day_key"],
        "energy": _clamp_int(float(state["energy"]) + float(signal.get("energy", 0))),
        "emotions": dict(state["emotions"]),
        "label": state["label"],
        "label_at": state["label_at"],
        "updated_at": state["updated_at"],
    }
    sig_emo = signal.get("emotions") or {}
    for d in MOOD_DIMS:
        out["emotions"][d] = _clamp_int(float(out["emotions"].get(d, 0)) + float(sig_emo.get(d, 0)))
    return out


def _resolve_label(
    prev: dict[str, Any] | None,
    new_day: bool,
    state: dict[str, Any],
    ts: int,
) -> tuple[str, int]:
    cand = label_for_state(state["energy"], state["emotions"])
    if new_day or prev is None:
        return cand, ts
    prev_label = str(prev.get("label") or "")
    prev_at = int(prev.get("label_at") or 0)
    if cand == prev_label:
        return prev_label, prev_at
    if ts - prev_at >= LABEL_THROTTLE_SECONDS:
        return cand, ts
    return (prev_label or cand), prev_at if prev_label else ts


def read_stored_mood(store: Any) -> dict[str, Any] | None:
    """读取 meta['global_mood'] 并校验；旧版结构（缺 energy/emotions）视为缺失返回 None。"""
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
    if not day_key or label not in _VALID_LABEL_SET:
        return None
    if "energy" not in data or not isinstance(data.get("emotions"), dict):
        return None
    try:
        energy = int(round(float(data.get("energy"))))
        updated_at = int(data.get("updated_at") or 0)
        label_at = int(data.get("label_at") or 0)
    except (TypeError, ValueError):
        return None
    if not 0 <= energy <= 100:
        return None
    emo_raw = data["emotions"]
    emo: dict[str, int] = {}
    for d in MOOD_DIMS:
        if d not in emo_raw:
            return None
        try:
            val = int(round(float(emo_raw[d])))
        except (TypeError, ValueError):
            return None
        if not 0 <= val <= 100:
            return None
        emo[d] = val
    return {
        "day_key": day_key,
        "energy": energy,
        "emotions": emo,
        "label": label,
        "label_at": label_at,
        "updated_at": updated_at,
    }


def _save_state(store: Any, state: dict[str, Any]) -> None:
    store.set_meta(
        MOOD_META_KEY,
        json.dumps(state, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
    )


def ensure_mood(
    store: Any,
    settings: BondSettings,
    now: int | float | None = None,
    message_text: str | None = None,
) -> dict[str, Any] | None:
    """active 请求前更新全局心情（单事务比较写入）。

    - mood_enabled=false 或非 active：不计算、不写库、返回 None；
    - 跨 mood_day_key：直接用新场景基线（立即换 label）；
    - 同日：时间衰减 + 本轮回落 + 本条消息关键词信号 → 保存；
      对外 label 切换需距 label_at 满 1 小时（内部向量每轮照常更新）。
    """
    if not bool(getattr(settings, "mood_enabled", True)):
        return None
    if str(getattr(settings, "mode", "active") or "") != "active":
        return None
    ts = int(time.time() if now is None else now)
    with store.write_tx():
        prev = read_stored_mood(store)
        day, base_energy, base_emo = base_for_day(ts, calendar=_calendar_enabled(settings))
        new_day = prev is None or prev["day_key"] != day
        if new_day:
            state = _fresh_state(day, base_energy, base_emo, ts, label_at=ts)
        else:
            state = _decay_toward_base(prev, base_energy, base_emo, ts)
        if message_text:
            signal = scan_keyword_signals(message_text)
            state = _apply_signal(state, signal)
        label, label_at = _resolve_label(prev if not new_day else None, new_day, state, ts)
        state["label"] = label
        state["label_at"] = label_at
        state["updated_at"] = ts
        _save_state(store, state)
        return state


def apply_judgment_mood(
    store: Any,
    settings: BondSettings,
    *,
    now: int | float | None = None,
    fav_applied: float = 0.0,
    int_applied: float = 0.0,
    fav_raw: float = 0.0,
) -> dict[str, Any] | None:
    """active 判定后把轻微情绪联动写入全局心情（不额外衰减；observe/off 返回 None）。"""
    if not bool(getattr(settings, "mood_enabled", True)):
        return None
    if str(getattr(settings, "mode", "active") or "") != "active":
        return None
    ts = int(time.time() if now is None else now)
    delta = judgment_mood_delta(fav_applied, int_applied, fav_raw)
    with store.write_tx():
        prev = read_stored_mood(store)
        day, base_energy, base_emo = base_for_day(ts, calendar=_calendar_enabled(settings))
        new_day = prev is None or prev["day_key"] != day
        if new_day:
            state = _fresh_state(day, base_energy, base_emo, ts, label_at=ts)
        else:
            state = {**prev, "emotions": dict(prev["emotions"])}
        state = _apply_signal(state, delta)
        label, label_at = _resolve_label(prev if not new_day else None, new_day, state, ts)
        state["label"] = label
        state["label_at"] = label_at
        state["updated_at"] = ts
        _save_state(store, state)
        return state


def compute_mood(store: Any, settings: Any, now: int | float) -> dict[str, Any]:
    """只读计算当日基线状态（不读关键词、不写库）。"""
    ts = int(now)
    day, base_energy, base_emo = base_for_day(ts, calendar=_calendar_enabled(settings))
    return _fresh_state(day, base_energy, base_emo, ts, label_at=0)


def peek_mood(
    store: Any,
    settings: BondSettings,
    now: int | float | None = None,
) -> dict[str, Any] | None:
    """只读获取用于展示的今日状态（不写库）。

    - mood_enabled=false 或非 active：None；
    - 同一天已有存储记录则展示已存（与模型实际看到的一致）；否则只读计算当日基线。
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
        day, base_energy, base_emo = base_for_day(ts, calendar=_calendar_enabled(settings))
    except Exception:
        return None
    if prev is not None and prev.get("day_key") == day:
        return prev
    return _fresh_state(day, base_energy, base_emo, ts, label_at=0)


def describe_mood(mood: dict[str, Any] | None) -> str:
    """展示用状态短语（仅 label）；空/无效返回空串。"""
    if not mood:
        return ""
    return str(mood.get("label") or "").strip()


def mood_snapshot(store: Any, settings: Any, now: int | float | None = None) -> dict[str, Any]:
    """面板「全局心情」只读快照：精力 + 8 维情绪当前值、当日基线与节流状态（不写库）。

    - 非 active 或 mood_enabled=false 时 current 为 None，但 baseline 与机制参数照常给出；
    - 不返回任何消息文本、关键词或内部中间值。
    """
    ts = int(time.time() if now is None else now)
    enabled = bool(getattr(settings, "mood_enabled", True))
    mode = str(getattr(settings, "mode", "observe") or "observe")
    active = enabled and mode == "active"
    day = mood_day_key(ts)
    hour = datetime.fromtimestamp(ts).hour
    night = hour >= NIGHT_START_HOUR or hour < NIGHT_END_HOUR
    calendar_enabled = _calendar_enabled(settings)
    eff_key, eff_energy, eff_emotions, profile = _effective_day_base(
        day, calendar=calendar_enabled
    )
    _, base_energy, base_emotions = base_for_day(ts, calendar=calendar_enabled)
    baseline = {
        "day_key": day,
        "energy": int(base_energy),
        "emotions": {d: int(base_emotions.get(d, 0)) for d in MOOD_DIMS},
        "scenario_key": eff_key,
        "scenario_energy": int(round(eff_energy)),
        "scenario_emotions": eff_emotions,
        "season": profile.season if calendar_enabled else "",
        "festival": profile.festival if calendar_enabled else "",
        "night_penalty_applied": bool(night),
    }
    current: dict[str, Any] | None = None
    next_label_change_at: int | None = None
    if active:
        cur = peek_mood(store, settings, ts)
        if cur:
            label_at = int(cur.get("label_at") or 0)
            current = {
                "day_key": str(cur.get("day_key") or ""),
                "energy": _clamp_int(cur.get("energy")),
                "emotions": {
                    d: _clamp_int((cur.get("emotions") or {}).get(d, 0)) for d in MOOD_DIMS
                },
                "label": str(cur.get("label") or ""),
                "label_at": label_at,
                "updated_at": int(cur.get("updated_at") or 0),
            }
            if label_at > 0 and ts < label_at + LABEL_THROTTLE_SECONDS:
                next_label_change_at = label_at + LABEL_THROTTLE_SECONDS
    return {
        "enabled": enabled,
        "mode": mode,
        "active": active,
        "dims": list(MOOD_DIMS),
        "negative_dims": [d for d in MOOD_DIMS if d in NEGATIVE_DIMS],
        "current": current,
        "baseline": baseline,
        "next_label_change_at": next_label_change_at,
        "label_throttle_seconds": LABEL_THROTTLE_SECONDS,
        "night_penalty": NIGHT_ENERGY_PENALTY,
        "dominant_threshold": DOMINANT_THRESHOLD,
        "energy_bands": {
            "high": ENERGY_HIGH,
            "mid": ENERGY_MID,
            "very_low": ENERGY_VERY_LOW,
        },
        "decay": {
            "turn": TURN_DECAY,
            "time_unit_seconds": TIME_DECAY_UNIT,
            "time_factor": TIME_DECAY_FACTOR,
            "time_max_units": TIME_DECAY_MAX_UNITS,
        },
    }
