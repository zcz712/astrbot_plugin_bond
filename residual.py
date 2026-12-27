"""对单个用户的短期情绪余温（v2.1）。

区别于「全局心情」（所有人生效的精力 + 8 维情绪）与长期关系（fav/intim/阶段），
这里维护**针对当前用户**的短期情绪余温：

- 不快余温（residual_level -3..-1）：本轮判定 ``fav_raw <= -3`` 触发（``<= -5`` 一次加两档），
  同向叠加上限 -3，持续 ``RESIDUAL_UPSET_MINUTES`` 分钟；
- 暖意余温（+1..+2）：正被介意时 ``fav_applied >= 2`` 视为和好 → 清除介意并转为 +1（60 分钟）；
  否则 ``fav_applied >= 3`` 让暖意 +1（上限 +2）；
- 仅 active 模式更新（observe/off 不写任何状态）；不拒回、不拦截回复、不改全局心情；
- 到期惰性清除（读取时视为无）；只存整型档位与到期时间，不存文本、不记缘由。
"""

from __future__ import annotations

from typing import Any

RESIDUAL_UPSET_MINUTES = 120
RESIDUAL_WARM_MINUTES = 60
RESIDUAL_MIN_LEVEL = -3
RESIDUAL_MAX_LEVEL = 2

_UPSET_SECONDS = RESIDUAL_UPSET_MINUTES * 60
_WARM_SECONDS = RESIDUAL_WARM_MINUTES * 60

_PHRASES = {
    -3: "还在气头上",
    -2: "仍有些介意",
    -1: "还留着一点介意",
    1: "和好后的暖意",
    2: "被哄得暖暖的",
}


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _clamp_level(level: int) -> int:
    return max(RESIDUAL_MIN_LEVEL, min(RESIDUAL_MAX_LEVEL, level))


def residual_phrase(level: Any) -> str:
    """余温档位对应的短语；0/未知返回空串。"""
    return _PHRASES.get(_to_int(level), "")


def residual_remaining_text(minutes: Any) -> str:
    """把剩余分钟转成简短文案（如「约剩 1 小时 30 分钟」）。"""
    m = max(1, _to_int(minutes, 1))
    if m < 60:
        return f"约剩 {m} 分钟"
    hours, rest = divmod(m, 60)
    if rest:
        return f"约剩 {hours} 小时 {rest} 分钟"
    return f"约剩 {hours} 小时"


def residual_view(user: dict[str, Any] | None, now: int | float) -> dict[str, Any] | None:
    """只读视图：有未过期的余温时返回 {level, phrase, until, remaining_minutes}，否则 None。"""
    if not isinstance(user, dict):
        return None
    level = _clamp_level(_to_int(user.get("residual_level")))
    until = _to_int(user.get("residual_until"))
    ts = int(now)
    if level == 0 or until <= ts:
        return None
    return {
        "level": level,
        "phrase": residual_phrase(level),
        "until": until,
        "remaining_minutes": max(1, (until - ts + 59) // 60),
    }


def residual_injection_line(view: dict[str, Any] | None) -> str:
    """动态行里的【余温】行（无余温返回空串）。"""
    if not view:
        return ""
    level = _to_int(view.get("level"))
    if level < 0:
        return "【余温】对 TA 仍有些介意（语气略收，别主动提起这件事）"
    if level > 0:
        return "【余温】和 TA 之间还留着一点暖意（语气可自然柔和些）"
    return ""


def next_residual(
    level: Any,
    until: Any,
    *,
    fav_raw: float = 0.0,
    fav_applied: float = 0.0,
    now: int | float,
) -> tuple[int, int]:
    """按本轮判定计算新的 (level, until)；旧状态到期先惰性清零。纯函数。"""
    ts = int(now)
    lvl = _clamp_level(_to_int(level))
    exp = _to_int(until)
    if exp <= ts:
        lvl, exp = 0, 0
    raw = float(fav_raw or 0)
    applied = float(fav_applied or 0)

    if raw <= -3:
        step = 2 if raw <= -5 else 1
        new_level = lvl - step if lvl < 0 else -step
        return _clamp_level(new_level), ts + _UPSET_SECONDS
    if applied >= 2 and lvl < 0:
        return 1, ts + _WARM_SECONDS
    if applied >= 3:
        base = lvl if lvl > 0 else 0
        return _clamp_level(min(RESIDUAL_MAX_LEVEL, base + 1)), ts + _WARM_SECONDS
    return lvl, exp


def apply_judgment_residual(
    store: Any,
    settings: Any,
    *,
    user_id: str,
    now: int | float,
    fav_applied: float = 0.0,
    fav_raw: float = 0.0,
) -> dict[str, Any] | None:
    """active 判定结果落地：更新该用户的短期余温；无变化不写库。"""
    if store is None:
        return None
    uid = str(user_id or "").strip()
    if not uid:
        return None
    if str(getattr(settings, "mode", "") or "") != "active":
        return None
    user = store.get_user(uid)
    if not user:
        return None
    old_level = _to_int(user.get("residual_level"))
    old_until = _to_int(user.get("residual_until"))
    level, until = next_residual(
        old_level, old_until, fav_raw=fav_raw, fav_applied=fav_applied, now=now
    )
    if level == old_level and until == old_until:
        return None
    store.set_residual(uid, level, until, now=int(now))
    return {"level": level, "until": until, "prev_level": old_level}
