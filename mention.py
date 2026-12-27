"""B2 同场多人感知：从当前消息链提取被 @ / 被引用的人，生成粗粒度【同场】行。

隐私护栏（PLAN v2 §4.2/§9）：
- 只对已有档案者生成，不因被提及建档；
- 只注入昵称 + 态度词 + 熟识词 + 关系定位（有则带），绝不注入印象/近事/事件/
  私聊内容/判定台账/数值，也不把 QQ 号写入提示词；
- 昵称视为不可信文本：清洗换行/控制字符/管道/括号并截断；无昵称则跳过；
- 排除 bot 自身、当前发言者、AtAll、重复目标；@ 优先于引用；
- 纯函数零 astrbot 依赖，按类名识别真实/测试组件（At / AtAll / Reply）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Iterable

from .dynamic import anchor_phrase

MAX_MENTION_COUNT = 5
DEFAULT_MENTION_MAX = 3
MAX_NICKNAME_CHARS = 20


@dataclass(frozen=True)
class MentionTarget:
    """消息链里提取出的一个同场目标（尚未校验档案）。"""

    qq: str
    nickname: str
    source: str  # "at" | "reply"


def _component_name(comp: object) -> str:
    try:
        return comp.__class__.__name__
    except Exception:
        return ""


def event_messages(event: Any) -> list[Any]:
    """从事件对象取消息组件列表（真实 AstrEvent.get_messages 或鸭子类型）。"""
    if event is None:
        return []
    getter = getattr(event, "get_messages", None)
    if callable(getter):
        try:
            msgs = getter()
        except Exception:
            msgs = None
        if isinstance(msgs, (list, tuple)):
            return list(msgs)
    obj = getattr(event, "message_obj", None)
    if obj is not None:
        msgs = getattr(obj, "message", None)
        if isinstance(msgs, (list, tuple)):
            return list(msgs)
    msgs = getattr(event, "messages", None)
    if isinstance(msgs, (list, tuple)):
        return list(msgs)
    return []


def _normalize_qq(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, float):
        if not value.is_integer():
            return ""
        value = int(value)
    text = str(value).strip()
    if not text or text.lower() == "all":
        return ""
    if not text.isdigit():
        return ""
    if text == "0":
        return ""
    return text


def sanitize_nickname(raw: Any) -> str:
    """昵称清洗：去控制符/换行、替换标签/管道类字符、压缩空白并截断。"""
    if raw is None:
        return ""
    text = str(raw)
    for ch in ("\r", "\n", "\t"):
        text = text.replace(ch, " ")
    for ch in ("|", "｜", "[", "]", "【", "】", "［", "］"):
        text = text.replace(ch, " ")
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    text = " ".join(text.split())
    return text[:MAX_NICKNAME_CHARS].strip()


def _event_attr(event: Any, name: str) -> str:
    getter = getattr(event, name, None)
    if callable(getter):
        try:
            return str(getter() or "")
        except Exception:
            pass
    return str(getattr(event, name, "") or "")


def extract_at_targets(event: Any, self_id: str | None = None) -> list[str]:
    """提取消息链里的 @ 目标 QQ（按出现顺序去重；跳过 AtAll 与 bot 自身）。

    供管理命令识别 <@某人>；不依赖 message_str 的文本占位格式。
    """
    me = _normalize_qq(
        self_id if self_id is not None else _event_attr(event, "get_self_id")
    )
    out: list[str] = []
    seen: set[str] = set()
    for comp in event_messages(event):
        if _component_name(comp) != "At":
            continue
        qq = _normalize_qq(getattr(comp, "qq", None))
        if not qq or qq == me or qq in seen:
            continue
        seen.add(qq)
        out.append(qq)
    return out


def extract_mention_targets(
    event: Any,
    *,
    self_id: str | None = None,
    sender_id: str | None = None,
) -> list[MentionTarget]:
    """按 @ 优先、引用其次的顺序提取去重目标（已排除 bot/发言者/AtAll）。"""
    me = _normalize_qq(_event_attr(event, "get_self_id") if self_id is None else self_id)
    sender = _normalize_qq(
        _event_attr(event, "get_sender_id") if sender_id is None else sender_id
    )
    excluded = {x for x in (me, sender) if x}

    at_targets: list[MentionTarget] = []
    reply_targets: list[MentionTarget] = []
    for comp in event_messages(event):
        name = _component_name(comp)
        if name == "AtAll":
            continue
        if name == "At":
            qq_raw = getattr(comp, "qq", None)
            qq = _normalize_qq(qq_raw)
            if not qq or qq in excluded or qq_raw == "all":
                continue
            nick = sanitize_nickname(getattr(comp, "name", None))
            at_targets.append(MentionTarget(qq=qq, nickname=nick, source="at"))
        elif name == "Reply":
            qq = _normalize_qq(getattr(comp, "sender_id", None))
            if not qq or qq in excluded:
                continue
            nick = sanitize_nickname(
                getattr(comp, "sender_nickname", None)
                or getattr(comp, "sender_nick", None)
            )
            reply_targets.append(MentionTarget(qq=qq, nickname=nick, source="reply"))

    merged: dict[str, MentionTarget] = {}
    order: list[str] = []
    for item in at_targets + reply_targets:
        existing = merged.get(item.qq)
        if existing is None:
            merged[item.qq] = item
            order.append(item.qq)
        elif not existing.nickname and item.nickname:
            # 同一人先被 @（无昵称）又被引用（有昵称）：补昵称，来源仍按 @
            merged[item.qq] = MentionTarget(
                qq=existing.qq, nickname=item.nickname, source=existing.source
            )
    return [merged[qq] for qq in order]


def select_mention_entries(
    targets: Iterable[MentionTarget],
    get_user: Callable[[str], dict[str, Any] | None],
    settings: Any,
) -> list[dict[str, Any]]:
    """过滤为已有档案者（且昵称非空），按出现顺序截断到上限。"""
    if not bool(getattr(settings, "mention_context_enabled", True)):
        return []
    try:
        limit = int(getattr(settings, "mention_context_max", DEFAULT_MENTION_MAX))
    except (TypeError, ValueError):
        limit = DEFAULT_MENTION_MAX
    limit = max(1, min(MAX_MENTION_COUNT, limit))
    entries: list[dict[str, Any]] = []
    for target in targets:
        if len(entries) >= limit:
            break
        if not target.nickname:
            continue
        try:
            user = get_user(target.qq)
        except Exception:
            user = None
        if not user:
            continue
        entries.append(
            {
                "qq": target.qq,
                "nickname": target.nickname,
                "source": target.source,
                "user": user,
            }
        )
    return entries


def format_mention_lines(
    entries: Iterable[dict[str, Any]], settings: Any
) -> list[str]:
    """粗粒度【同场】行：昵称 + 态度词 + 熟识词 + 定位（有则带，无则省略）。"""
    lines: list[str] = []
    for entry in entries:
        user = entry.get("user") or {}
        nickname = sanitize_nickname(entry.get("nickname"))
        if not nickname:
            continue
        fav = float(user.get("fav") or 0)
        intim = float(user.get("intim") or 0)
        attitude = anchor_phrase(fav, settings.attitude_anchors)
        familiarity = anchor_phrase(intim, settings.familiarity_anchors)
        line = (
            f"【同场】{nickname}：态度 {attitude}｜熟识 {familiarity}"
        )
        relation = str(user.get("relation_label") or "")
        relation = " ".join(relation.split())[:12]
        if relation:
            line += f"｜定位 {relation}"
        lines.append(line)
    return lines


def build_mention_lines(
    event: Any,
    get_user: Callable[[str], dict[str, Any] | None],
    settings: Any,
    *,
    self_id: str | None = None,
    sender_id: str | None = None,
) -> list[str]:
    """提取 → 过滤有档案/有昵称 → 截断 → 格式化的组合入口（异常静默为空）。"""
    try:
        targets = extract_mention_targets(
            event, self_id=self_id, sender_id=sender_id
        )
        entries = select_mention_entries(targets, get_user, settings)
        return format_mention_lines(entries, settings)
    except Exception:
        return []
