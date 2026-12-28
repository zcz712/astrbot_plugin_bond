"""动态行：锚点插值、近事选取、隐私护栏与 token 预算。

零 astrbot 依赖，纯函数便于逐字符断言。
"""

from __future__ import annotations

from typing import Any

from .residual import residual_injection_line
from .settings import BondSettings

DAY_SECONDS = 86400
IMPRESSION_SUFFIX = "（本轮更新印象）"


def anchor_phrase(value: float, anchors: Any) -> str:
    """按 PLAN §5.3 把数值转成锚点描述词。"""
    pairs: list[tuple[str, float]]
    if isinstance(anchors, dict):
        pairs = [(str(k), float(v)) for k, v in anchors.items()]
    else:
        pairs = [(str(k), float(v)) for k, v in anchors]
    pairs.sort(key=lambda item: item[1])
    if not pairs:
        return ""
    if value < pairs[0][1]:
        return pairs[0][0]
    if value > pairs[-1][1]:
        return pairs[-1][0]
    for name, score in pairs:
        if value == score:
            return name
    for (name_a, score_a), (name_b, score_b) in zip(pairs, pairs[1:]):
        if score_a < value < score_b:
            p = (value - score_a) / (score_b - score_a)
            if p < 0.3:
                return f"介于 {name_a} 与 {name_b} 之间，偏 {name_a}"
            if p <= 0.7:
                return f"介于 {name_a} 与 {name_b} 之间"
            return f"介于 {name_a} 与 {name_b} 之间，偏 {name_b}"
    return pairs[-1][0]


def relative_time(ts: int | float, now: int | float, *, for_event: bool = False) -> str:
    """相对时间：刚刚 / 今天 / 昨天 / N 天前 / N 个月前（事件 30~59 天为“上个月”）。"""
    delta = max(0, int(now) - int(ts))
    if delta < 3600:
        return "刚刚"
    if delta < DAY_SECONDS:
        return "今天"
    if delta < 2 * DAY_SECONDS:
        return "昨天"
    days = delta // DAY_SECONDS
    if days < 30:
        return f"{days}天前"
    if for_event and days < 60:
        return "上个月"
    months = max(1, days // 30)
    return f"{months}个月前"


def _signed(value: float) -> str:
    number = float(value)
    if number == 0:
        return "+0"
    if number.is_integer():
        return f"{int(number):+d}"
    text = f"{number:+.2f}".rstrip("0").rstrip(".")
    return text


def _event_id(event: dict[str, Any]) -> Any:
    value = event.get("id")
    return value if value is not None else ("obj", id(event))


def select_events(
    events: list[dict[str, Any]],
    now: int | float,
    settings: BondSettings,
    *,
    is_group: bool,
) -> list[dict[str, Any]]:
    """近事选取：最近 N 条 + 窗口内最显著 M 条，去重。

    隐私护栏：私聊来源事件（scope=="private"）在群聊注入时机械过滤掉；
    群聊来源事件可以在私聊出现。
    """
    allowed = []
    for event in events or []:
        if is_group and str(event.get("scope") or "") == "private":
            continue
        allowed.append(event)

    allowed.sort(
        key=lambda e: (int(e.get("created_at") or 0), int(e.get("id") or 0)),
        reverse=True,
    )

    recent_n = max(0, int(settings.events_inject_recent))
    recent_desc = allowed[:recent_n] if recent_n else []
    # 最近若干条按时间正序展示（旧 -> 新），贴合示例文本
    selected = list(reversed(recent_desc))
    selected_ids = {_event_id(e) for e in selected}

    sig_n = max(0, int(settings.events_inject_sig))
    window_seconds = max(0.0, float(settings.events_sig_window_days)) * DAY_SECONDS
    earliest = int(now) - int(window_seconds)
    # 事件分层：窗口内事件 + 全部置顶事件（置顶不受显著事件时间窗限制）；
    # 显著事件排序优先 置顶 > 重要 > 变化幅度 > 时间。
    significant = [
        e
        for e in allowed
        if int(e.get("created_at") or 0) >= earliest or int(e.get("pinned") or 0)
    ]
    significant.sort(
        key=lambda e: (
            int(e.get("pinned") or 0),
            int(e.get("importance") or 0),
            abs(float(e.get("fav_delta") or 0)),
            int(e.get("created_at") or 0),
            int(e.get("id") or 0),
        ),
        reverse=True,
    )
    for event in significant:
        if len(selected) >= len(recent_desc) + sig_n:
            break
        eid = _event_id(event)
        if eid in selected_ids:
            continue
        selected.append(event)
        selected_ids.add(eid)

    return selected


def format_event(event: dict[str, Any], now: int | float) -> str:
    rel = relative_time(int(event.get("created_at") or now), now, for_event=True)
    text = str(event.get("text") or "")
    delta = _signed(float(event.get("fav_delta") or 0))
    return f"{rel} {text} ({delta})"


def should_request_impression(user: dict[str, Any] | None, settings: BondSettings) -> bool:
    """何时在下一轮动态行末尾索取印象（PLAN §4.11）。"""
    if not user:
        return False
    if int(user.get("im_pending") or 0):
        return True
    turns = int(user.get("im_turns") or 0)
    if turns >= max(1, int(settings.im_every)):
        return True
    impression = str(user.get("impression") or "").strip()
    if not impression and turns >= 5:
        return True
    return False


def estimate_tokens(text: str) -> int:
    """保守的轻量 token 估算：CJK/全角字符按 1，其余非空白按 4 字符 1 个。"""
    cjk = 0
    other = 0
    for ch in text:
        if ch.isspace():
            continue
        if ord(ch) >= 0x2E80:
            cjk += 1
        else:
            other += 1
    return cjk + (other + 3) // 4


def _fit_budget(lines: list[str], budget: int) -> str:
    lines = list(lines)

    def joined() -> str:
        return "\n".join(lines)

    text = joined()
    if estimate_tokens(text) <= budget:
        return text

    # 先裁印象（从末尾逐字缩短），不动阶段/态度/熟识骨架
    for idx, line in enumerate(lines):
        if line.startswith("印象："):
            prefix = "印象："
            content = line[len(prefix) :]
            while content and estimate_tokens(joined()) > budget:
                content = content[:-1]
                if content:
                    lines[idx] = prefix + content
                else:
                    lines.pop(idx)
                    break
            break

    # 再缩短/移除定位
    if estimate_tokens(joined()) > budget:
        for idx, line in enumerate(lines):
            if line.startswith("定位："):
                prefix = "定位："
                content = line[len(prefix) :]
                while content and estimate_tokens(joined()) > budget:
                    content = content[:-1]
                    if content:
                        lines[idx] = prefix + content
                    else:
                        lines.pop(idx)
                        break
                break

    # 再丢同场末尾行（背景信息优先级最低：先于近事尾部裁掉）
    while estimate_tokens(joined()) > budget:
        idx = next(
            (i for i in range(len(lines) - 1, -1, -1) if lines[i].startswith("【同场】")),
            None,
        )
        if idx is None:
            break
        lines.pop(idx)

    # 再丢掉短期余温行（临时情绪色彩，优先级低于近事事实）
    while estimate_tokens(joined()) > budget:
        idx = next(
            (i for i in range(len(lines) - 1, -1, -1) if lines[i].startswith("【余温】")),
            None,
        )
        if idx is None:
            break
        lines.pop(idx)

    # 再依次丢弃最不优先的近事（列表尾部）
    while estimate_tokens(joined()) > budget:
        found = False
        for idx in range(len(lines) - 1, -1, -1):
            if lines[idx].startswith("近事："):
                prefix = "近事："
                items = lines[idx][len(prefix) :].split("｜")
                if len(items) > 1:
                    lines[idx] = prefix + "｜".join(items[:-1])
                else:
                    lines[idx] = prefix + "无"
                found = True
                break
        if not found or lines[idx] == "近事：无":
            break

    text = joined()
    while text and estimate_tokens(text) > budget:
        text = text[:-1]
    return text


def build_dynamic_line(
    user: dict[str, Any] | None,
    events: list[dict[str, Any]],
    settings: BondSettings,
    now: int | float,
    *,
    is_group: bool,
    mood: dict[str, Any] | None = None,
    mentions: list[str] | None = None,
    residual: dict[str, Any] | None = None,
) -> str:
    """构造【关系】动态行（不落盘）；mood 前置【今日】，residual 加【余温】，mentions 仅群聊末尾追加【同场】。"""
    data = user or {}
    stage = str(data.get("stage_shown") or settings.base_stage)
    if user is None:
        # 尚无档案的新用户：按配置的初始基线预览（与首次建档写入的 12/10 一致）
        fav = float(getattr(settings, "initial_fav", 0.0) or 0.0)
        intim = float(getattr(settings, "initial_intim", 0.0) or 0.0)
    else:
        fav = float(data.get("fav") or 0)
        intim = float(data.get("intim") or 0)
    last_seen = int(data.get("last_seen_at") or now)

    first = (
        f"【关系】阶段：{stage}"
        f"｜熟识：{anchor_phrase(intim, settings.familiarity_anchors)}"
        f"｜态度：{anchor_phrase(fav, settings.attitude_anchors)}"
        f"｜上次见面：{relative_time(last_seen, now)}"
    )
    lines = [first]
    # A1 全局心情：仅加状态短语（不含缘由、分数不注入）；预算裁剪时最后才动它
    mood_data = mood or {}
    mood_label = str(mood_data.get("label") or "").strip()
    if mood_label:
        lines.insert(0, f"【今日】{mood_label}")
    residual_line = residual_injection_line(residual)
    if residual_line:
        lines.append(residual_line)
    impression = str(data.get("impression") or "").strip()
    if impression:
        lines.append(f"印象：{impression}")
    # B1 关系定位：紧跟在印象之后；无值不注入
    relation = " ".join(str(data.get("relation_label") or "").split())[:12]
    if relation:
        lines.append(f"定位：{relation}")

    chosen = select_events(events, now, settings, is_group=is_group)
    if chosen:
        lines.append("近事：" + "｜".join(format_event(e, now) for e in chosen))
    else:
        lines.append("近事：无")

    # B2 同场多人：仅群聊；每行只含昵称+粗粒度关系词（不含 QQ/印象/近事/数值）
    if is_group and mentions:
        for line in mentions:
            text = " ".join(str(line or "").split())
            if text:
                lines.append(text)

    # 印象索取标记放在动态行最末尾（M4 实测：放在首行时模型 im 依从仅 5/10，放到末尾后 10/10）
    suffix = IMPRESSION_SUFFIX if should_request_impression(user, settings) else ""
    budget = max(1, int(settings.tail_budget))
    if suffix:
        budget = max(1, budget - estimate_tokens(suffix) - 1)
    text = _fit_budget(lines, budget)
    if suffix:
        text = (text + "\n" + suffix) if text else suffix
    return text
