"""管理命令的纯逻辑：手动改值、查看与重置格式化。

零 astrbot 依赖，便于离线单测；命令 handler 只做参数解析与 yield。
"""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any

from .dynamic import anchor_phrase, format_event
from .mention import extract_at_targets
from .mood import describe_mood
from .residual import residual_remaining_text, residual_view
from .settings import BondSettings
from .stages import advance_stage

FAV_MIN, FAV_MAX = -100.0, 100.0
INTIM_MIN, INTIM_MAX = 0.0, 100.0
RELATION_LABEL_MAX = 12
DECAY_KIND_LABELS = {
    "fav_inactive": "好感自然衰减",
    "intim_neglect": "长期冷落",
    "intim_penalty": "冒犯扣亲密",
}

COMMAND_HELP = (
    "【情感好感度 · 命令帮助】\n"
    "· /好感 —— 查看自己的阶段、好感/亲密、态度与今日状态\n"
    "管理员命令：\n"
    "· /设置好感 <@某人|QQ号> <数值>（-100~100）\n"
    "· /设置亲密 <@某人|QQ号> <数值>（0~100）\n"
    "· /查看关系 <@某人|QQ号> —— 完整档案、近事与判定\n"
    "· /重置关系 <@某人|QQ号> —— 删除该用户关系档案\n"
    "· /好感备份 —— 立即创建备份快照\n"
    "· /好感恢复 <文件名> —— 从备份恢复\n"
    "面板：AstrBot 管理后台 → 插件 → 情感好感度"
)


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def fmt_num(value: float) -> str:
    number = float(value)
    if number.is_integer():
        return str(int(number))
    return f"{number:.2f}".rstrip("0").rstrip(".")


def fmt_ts(ts: Any) -> str:
    try:
        n = int(ts or 0)
    except (TypeError, ValueError):
        return "—"
    if n <= 0:
        return "—"
    return datetime.fromtimestamp(n).strftime("%Y-%m-%d %H:%M")


def stage_label(user: dict[str, Any] | None, settings: BondSettings) -> str:
    """给人看的阶段名：fav<0 时附「最近有点疏远」，不贴反感/敌对标签。"""
    data = user or {}
    stage = str(data.get("stage_shown") or settings.base_stage)
    if float(data.get("fav") or 0) < 0:
        return f"{stage}（最近有点疏远）"
    return stage


def parse_float(raw: Any) -> float:
    """解析数值参数；拒绝 NaN/Inf 与非法字符串。"""
    text = str(raw or "").strip()
    if not text:
        raise ValueError("缺少数值")
    text = text.replace("＋", "+").replace("－", "-")
    try:
        value = float(text)
    except (TypeError, ValueError):
        raise ValueError(f"不是合法数字：{raw}") from None
    if value != value or value in (float("inf"), float("-inf")):
        raise ValueError(f"不是合法数字：{raw}")
    return value


def parse_user_id(raw: Any) -> str:
    uid = str(raw or "").strip()
    if not uid or not uid.isdigit():
        raise ValueError("QQ 号必须是纯数字")
    return uid


def set_user_values(
    store: Any,
    user_id: str,
    settings: BondSettings,
    *,
    fav: float | None = None,
    intim: float | None = None,
    now: int | float | None = None,
) -> dict[str, Any]:
    """管理员手动设置好感/亲密（夹限到合法范围，重置连续同向计数）。

    返回 {"user": dict, "created": bool, "stage_before": str, "stage_after": str,
          "stage_changed": bool, "fav": float, "intim": float}。
    """
    uid = parse_user_id(user_id)
    ts = int(time.time() if now is None else now)
    # 读-算-写整段放在同一事务：避免与判定/被动累积交错时覆盖对方的 fav/intim/stage
    with store.write_tx():
        existing = store.get_user(uid)
        created = existing is None
        if existing is None:
            existing = store.ensure_user(
                uid,
                now=ts,
                stage=settings.base_stage,
                fav=settings.initial_fav,
                intim=settings.initial_intim,
            )
        old_fav = float(existing.get("fav") or 0)
        old_intim = float(existing.get("intim") or 0)
        new_fav = _clamp(
            float(fav) if fav is not None else old_fav, FAV_MIN, FAV_MAX
        )
        new_intim = _clamp(
            float(intim) if intim is not None else old_intim, INTIM_MIN, INTIM_MAX
        )
        stage_before = str(existing.get("stage_shown") or settings.base_stage)
        decision = advance_stage(
            stage_before,
            new_fav,
            new_intim,
            existing.get("below_since"),
            ts,
            settings,
        )
        last_drop = existing.get("last_fav_drop_at")
        if new_fav < old_fav:
            last_drop = ts
        store.update_user(
            uid,
            fav=new_fav,
            intim=new_intim,
            stage_shown=decision.stage,
            below_since=decision.below_since,
            last_seen_at=existing.get("last_seen_at") or ts,
            last_fav_drop_at=last_drop,
            streak_dir=0,
            streak_len=0,
            now=ts,
        )
        if decision.change is not None:
            store.add_stage_log(
                uid,
                decision.change.from_stage,
                decision.change.to_stage,
                fav=new_fav,
                intim=new_intim,
                reason="手动设置",
                created_at=ts,
            )
        user = store.get_user(uid)
    return {
        "user": user,
        "created": created,
        "stage_before": stage_before,
        "stage_after": decision.stage,
        "stage_changed": decision.change is not None,
        "fav": new_fav,
        "intim": new_intim,
    }


def _single_line_text(value: Any) -> str:
    text = str(value).replace("\r", " ").replace("\n", " ")
    return " ".join(text.split()).strip()


def update_user_profile(
    store: Any,
    user_id: str,
    *,
    settings: BondSettings | None = None,
    impression: str | None = None,
    relation_label: str | None = None,
    now: int | float | None = None,
) -> dict[str, Any]:
    """管理员编辑关系定位（≤12 字）/印象（≤im_max_chars），人工刷新计数清零。

    - 校验失败不写库（不截断、不部分写入）；
    - 写入 `im_turns=0, im_pending=0`，视为人工刷新（短期内不被模型覆盖）；
    - 不触发阶段重算/`stage_log`，不改 fav/intim/事件/判定台账。
    """
    uid = parse_user_id(user_id)
    ts = int(time.time() if now is None else now)
    existing = store.get_user(uid)
    if existing is None:
        raise ValueError("未找到该用户的档案")
    if impression is None and relation_label is None:
        raise ValueError("至少提供印象或关系定位之一")
    max_imp = int(getattr(settings, "im_max_chars", 120)) if settings is not None else 120
    max_imp = max(1, max_imp)

    updates: dict[str, Any] = {}
    changed: list[str] = []
    if impression is not None:
        if not isinstance(impression, str):
            raise ValueError("印象必须是文本")
        imp_text = _single_line_text(impression)
        if len(imp_text) > max_imp:
            raise ValueError(f"印象最多 {max_imp} 字（当前 {len(imp_text)} 字）")
        updates["impression"] = imp_text
        if imp_text != str(existing.get("impression") or ""):
            changed.append("impression")
    if relation_label is not None:
        if not isinstance(relation_label, str):
            raise ValueError("关系定位必须是文本")
        rel_text = _single_line_text(relation_label)
        if len(rel_text) > RELATION_LABEL_MAX:
            raise ValueError(
                f"关系定位最多 {RELATION_LABEL_MAX} 字（当前 {len(rel_text)} 字）"
            )
        updates["relation_label"] = rel_text
        if rel_text != str(existing.get("relation_label") or ""):
            changed.append("relation_label")

    updates.update(im_turns=0, im_pending=0)
    user = store.update_user(uid, now=ts, **updates)
    if user is None:
        raise ValueError("未找到该用户的档案")
    return {
        "user": user,
        "changed": changed,
        "im_turns": 0,
        "im_pending": 0,
    }


def format_self_view(
    user: dict[str, Any] | None,
    settings: BondSettings,
    *,
    mood: dict[str, Any] | None = None,
    now: int | float | None = None,
) -> str:
    """`/好感` 自查文本：阶段（纯阶段名）、好感/亲密数值、态度、熟识、关系定位（有则显示）、今日状态、此刻余温。

    尚无档案时按初始基线（settings.initial_fav / initial_intim / base_stage）显示，
    与首次建档及动态行预览口径一致。
    """
    data = user or {}
    if user is None:
        fav = float(getattr(settings, "initial_fav", 0.0) or 0.0)
        intim = float(getattr(settings, "initial_intim", 0.0) or 0.0)
    else:
        fav = float(data.get("fav") or 0)
        intim = float(data.get("intim") or 0)
    stage = str(data.get("stage_shown") or settings.base_stage)
    lines = [
        "洛天依这边对你的印象：",
        f"阶段：{stage}",
        f"好感：{fmt_num(fav)} / 100　亲密：{fmt_num(intim)} / 100",
        f"态度：{anchor_phrase(fav, settings.attitude_anchors)}",
        f"熟识：{anchor_phrase(intim, settings.familiarity_anchors)}",
    ]
    relation = str(data.get("relation_label") or "").strip()
    if relation:
        lines.append(f"定位：{relation}")
    mood_text = describe_mood(mood)
    if mood_text:
        lines.append(f"今日状态：{mood_text}")
    residual = residual_view(data, int(time.time() if now is None else now))
    if residual:
        lines.append(
            f"此刻：{residual['phrase']}（{residual_remaining_text(residual['remaining_minutes'])}）"
        )
    return "\n".join(lines)


def format_admin_view(
    user: dict[str, Any] | None,
    events: list[dict[str, Any]],
    stage_logs: list[dict[str, Any]],
    settings: BondSettings,
    now: int | float | None = None,
    *,
    decay_logs: list[dict[str, Any]] | None = None,
    judgments: list[dict[str, Any]] | None = None,
    mood: dict[str, Any] | None = None,
) -> str:
    """`/查看关系` 完整档案 + 事件流 + 阶段变更 + 判定台账 + 自动回落 + 今日状态。"""
    ts_now = int(time.time() if now is None else now)
    if user is None:
        return "未找到该用户的档案。"
    fav = float(user.get("fav") or 0)
    intim = float(user.get("intim") or 0)
    below = user.get("below_since")
    relation = str(user.get("relation_label") or "").strip()
    lines = [
        f"【关系档案】{user.get('user_id')}",
        f"阶段：{stage_label(user, settings)}",
        f"好感：{fmt_num(fav)} / 100　亲密：{fmt_num(intim)} / 100",
        f"定位：{relation or '（尚无）'}",
        f"印象：{str(user.get('impression') or '').strip() or '（尚无）'}",
        f"印象计数：距上次更新 {int(user.get('im_turns') or 0)} 轮"
        f"｜待更新={'是' if int(user.get('im_pending') or 0) else '否'}",
        f"最近判定：{fmt_ts(user.get('last_judged_at'))}"
        f"｜最近出现：{fmt_ts(user.get('last_seen_at'))}"
        f"｜首次建档：{fmt_ts(user.get('first_seen_at'))}",
        f"降级计时起点：{fmt_ts(below) if below is not None else '—'}",
        f"今日已用：好感↑{fmt_num(user.get('fav_up_today') or 0)}/{fmt_num(settings.fav_up_daily)}"
        f"　好感↓{fmt_num(user.get('fav_down_today') or 0)}/{fmt_num(settings.fav_down_daily)}"
        f"　亲密{fmt_num(user.get('intim_today') or 0)}/{fmt_num(settings.intim_daily)}"
        f"　亲密↓{fmt_num(user.get('intim_down_today') or 0)}/{fmt_num(settings.intim_down_daily)}"
        f"　在场{fmt_num(user.get('passive_today') or 0)}/{fmt_num(settings.passive_daily_cap)}",
    ]
    mood_text = describe_mood(mood)
    if mood_text:
        lines.append(f"今日状态：{mood_text}")
    residual = residual_view(user, ts_now)
    if residual:
        lines.append(
            f"此刻余温：{residual['phrase']}（{residual_remaining_text(residual['remaining_minutes'])}）"
        )
    if events:
        lines.append("── 近事（最近 {0} 条）──".format(min(10, len(events))))
        for e in events[:10]:
            lines.append("· " + format_event(e, ts_now))
    else:
        lines.append("── 近事：暂无 ──")
    if stage_logs:
        lines.append("── 阶段变更（最近 10 条）──")
        for log in stage_logs[:10]:
            lines.append(
                f"· {fmt_ts(log.get('created_at'))} "
                f"{log.get('from_stage')} → {log.get('to_stage')}"
                f"（{log.get('reason')}，{fmt_num(log.get('fav') or 0)}"
                f"/{fmt_num(log.get('intim') or 0)}）"
            )
    else:
        lines.append("── 阶段变更：暂无 ──")
    judgment_list = list(judgments or [])
    if judgment_list:
        lines.append(f"── 最近判定（最近 {min(10, len(judgment_list))} 条）──")
        for j in judgment_list[:10]:
            when = fmt_ts(j.get("created_at"))
            if int(j.get("missed") or 0):
                lines.append(f"· {when} 漏标（未判定）")
                continue
            ev_text = str(j.get("ev") or "").strip()
            im_text = "｜im刷新" if int(j.get("im_updated") or 0) else ""
            lines.append(
                f"· {when} {j.get('mode') or 'active'} "
                f"raw {fmt_num(j.get('fav_raw') or 0)}/{fmt_num(j.get('int_raw') or 0)}"
                f" → 生效 {fmt_num(j.get('fav_applied') or 0)}/{fmt_num(j.get('int_applied') or 0)}"
                f"{im_text}" + (f"｜ev:{ev_text}" if ev_text else "")
            )
    else:
        lines.append("── 最近判定：暂无 ──")
    decay_list = list(decay_logs or [])
    if decay_list:
        lines.append(f"── 自动回落（最近 {min(10, len(decay_list))} 条）──")
        for log in decay_list[:10]:
            kind_raw = str(log.get("kind") or "")
            kind = DECAY_KIND_LABELS.get(kind_raw, kind_raw)
            reason = str(log.get("reason") or "").strip()
            suffix = f"（{reason}）" if reason else ""
            lines.append(
                f"· {fmt_ts(log.get('created_at'))} {kind} "
                f"{fmt_num(log.get('delta') or 0)}"
                f"（{fmt_num(log.get('before_value') or 0)} → "
                f"{fmt_num(log.get('after_value') or 0)}）{suffix}"
            )
    else:
        lines.append("── 自动回落：暂无 ──")
    return "\n".join(lines)


def extract_command_args(message_str: str, command: str) -> list[str]:
    """从消息文本中取命令后的原始参数列表（兼容命令词带/不带前导斜杠）。"""
    parts = [p for p in str(message_str or "").strip().split() if p]
    if parts:
        head = parts[0].lstrip("/")
        if head == command:
            parts = parts[1:]
    return parts


def _last_number_token(parts: list[str]) -> str | None:
    """取参数里最后一个可解析为数字的 token（@ 场景下定位数值，容忍占位符 token）。"""
    for tok in reversed(parts):
        try:
            parse_float(tok)
        except ValueError:
            continue
        return tok
    return None


def parse_command_target(
    event: Any,
    command: str,
    *,
    need_value: bool = False,
) -> tuple[str | None, str | None, str | None]:
    """解析命令目标（@ 优先，兼容 QQ 号）与可选数值。

    返回 ``(uid, value_token, error)``；成功时 error 为 None。
    - 消息链中有 @（非 bot 自身）：目标取该 @ 的 QQ；一次只允许 @ 一人；
      need_value=True 时，从命令参数中取最后一个可解析为数字的 token 作为数值；
    - 消息链中没有有效 @：沿用旧逻辑（命令后的第一个 token 为 QQ 号）。
    """
    parts = extract_command_args(getattr(event, "message_str", "") or "", command)
    ats = extract_at_targets(event)
    if len(ats) > 1:
        return None, None, "一次只能 @ 一位用户"
    if len(ats) == 1:
        uid = ats[0]
        if not need_value:
            return uid, None, None
        tok = _last_number_token(parts)
        if tok is None:
            return None, None, "缺少数值"
        try:
            parse_float(tok)
        except ValueError as e:
            return None, None, str(e)
        return uid, tok, None
    # 无 @：原有 QQ 号路径
    if need_value:
        if len(parts) < 2:
            return None, None, "缺少目标或数值"
        try:
            uid = parse_user_id(parts[0])
            parse_float(parts[1])
        except ValueError as e:
            return None, None, str(e)
        return uid, parts[1], None
    if not parts:
        return None, None, "缺少目标"
    try:
        uid = parse_user_id(parts[0])
    except ValueError as e:
        return None, None, str(e)
    return uid, None, None
