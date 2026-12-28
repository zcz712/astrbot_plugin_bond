"""C1 livingmemory 只读轻整合（群聊印象更新轮）。

边界（PLAN v2 §5）：
- 只在 active + 群聊 + ``should_request_impression(user)`` 为真时调用一次；
- 只读内存服务（不写 livingmemory、不落盘、不缓存原文、不新建表）；
- 查询词优先当前消息前 100 字（剥命令前缀）；当前消息很短（≤ ``SHORT_MESSAGE_CHARS``
  字）且用户有印象时，拼为「当前消息 印象」（总长 ≤100 字）补充话题线索（v2.1.3 起，
  依据 8b 探针：短消息单独检索易 0 命中/跑题）；当前消息为空则最近一条非私聊近事前
  60 字，再空则印象前 60 字；都空则跳过；
- grant 为敏感凭证：不打印、不进日志、不回显、不随异常文本输出；
- 服务缺失 / PermissionError / ServiceUnavailableError / 超时 / 空结果 → 静默跳过，
  不影响本轮动态行与判定；WARN 按原因节流（10 分钟一次），日志不含记忆/查询/grant 原文；
- 结果拼为独立 ``【旧忆】…`` 片段（最多 limit 条、每条 ≤60 字、带相对时间、总长 ≤180 字、
  token 二次上限 220），由调用方作为独立临时 TextPart 追加在动态行之后、格式提醒之前。

零 astrbot 依赖；服务对象通过 ``context.service.require(...)`` duck typing 获取，便于 mock。
"""

from __future__ import annotations

import asyncio
import inspect
import time
from typing import Any

from .dynamic import estimate_tokens, relative_time, should_request_impression

SERVICE_PLUGIN_ID = "lxfight/astrbot_plugin_livingmemory"
SERVICE_NAME = "memory-recall"
RECALL_TIMEOUT = 1.5  # 初值；允许 1.0~2.0 内 v2.0.x 调参
WARN_INTERVAL_SECONDS = 600
MAX_QUERY_CHARS = 100
MAX_FALLBACK_CHARS = 60
SHORT_MESSAGE_CHARS = 8  # ≤8 字的当前消息视为「过短」，拼印象补充检索线索（8b 探针）
MAX_ITEM_CHARS = 60
MAX_TOTAL_CHARS = 180
MAX_TOTAL_TOKENS = 220
OLD_MEMORY_PREFIX = "【旧忆】"


class _ServiceMissing(Exception):
    """内部：服务注册表/服务句柄不存在（不暴露给调用方）。"""


def should_recall(settings: Any, user: dict[str, Any] | None, *, is_group: bool) -> bool:
    """调用条件：开关开 + active + 群聊 + 有档案且本轮请求更新印象。"""
    if not bool(getattr(settings, "livingmemory_recall_enabled", False)):
        return False
    if str(getattr(settings, "mode", "") or "") != "active":
        return False
    if not is_group or not user:
        return False
    return bool(should_request_impression(user, settings))


def _collapse(text: Any) -> str:
    return " ".join(str(text or "").replace("\r", " ").replace("\n", " ").split())


def _strip_command_prefix(text: str) -> str:
    raw = str(text or "").strip()
    if raw[:1] in ("/", "／"):
        parts = raw[1:].split(None, 1)
        return parts[1].strip() if len(parts) == 2 else ""
    return raw


def _event_message_text(event: Any) -> str:
    if event is None:
        return ""
    for name in ("get_message_str", "get_message"):
        getter = getattr(event, name, None)
        if callable(getter):
            try:
                value = getter()
            except Exception:
                value = ""
            if value:
                return str(value)
    return str(getattr(event, "message_str", "") or "")


def build_query(
    event: Any,
    user: dict[str, Any] | None,
    events: list[dict[str, Any]] | None = None,
) -> str:
    """构造检索查询。

    - 当前消息非空且 > ``SHORT_MESSAGE_CHARS`` 字：仅当前消息（≤100 字）；
    - 当前消息 ≤ ``SHORT_MESSAGE_CHARS`` 字且用户有印象：``当前消息 印象``
      （总长 ≤100 字），避免「想我了吗」「这么小气」这类超短消息检索跑题或 0 命中；
    - 当前消息为空（或仅命令）：非私聊近事前 60 字 → 印象前 60 字；都空返回 ""。
    """
    current = _collapse(_strip_command_prefix(_event_message_text(event)))
    if current:
        impression = _collapse(user.get("impression")) if user else ""
        if impression and len(current) <= SHORT_MESSAGE_CHARS:
            combined = f"{current} {impression}"
            return combined[:MAX_QUERY_CHARS].rstrip()
        return current[:MAX_QUERY_CHARS]

    for item in events or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("scope") or "group") == "private":
            continue  # 隐私护栏：私聊近事不进入群聊检索查询
        text = _collapse(item.get("text"))
        if text:
            return text[:MAX_FALLBACK_CHARS]

    if user:
        impression = _collapse(user.get("impression"))
        if impression:
            return impression[:MAX_FALLBACK_CHARS]
    return ""


def _parse_timestamp(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number <= 0 or number == float("inf"):
        return None
    return number


def _clean_memory_text(value: Any) -> str:
    text = str(value or "")
    for ch in ("\r", "\n", "\t"):
        text = text.replace(ch, " ")
    text = text.replace("｜", " ").replace("|", " ")
    text = " ".join(text.split())
    return text[:MAX_ITEM_CHARS].strip()


def format_recalled(
    hits: Any,
    *,
    now: int | float,
    limit: int = 3,
) -> str | None:
    """把服务返回的命中格式化成独立【旧忆】片段；无有效条目返回 None。"""
    try:
        limit_int = int(limit)
    except (TypeError, ValueError):
        limit_int = 3
    limit_int = max(1, min(5, limit_int))
    if not isinstance(hits, (list, tuple)):
        return None

    items: list[str] = []
    for hit in hits:
        if len(items) >= limit_int:
            break
        if not isinstance(hit, dict):
            continue
        text = _clean_memory_text(hit.get("text"))
        if not text:
            continue
        meta = hit.get("metadata")
        meta = meta if isinstance(meta, dict) else {}
        ts = _parse_timestamp(meta.get("create_time"))
        if ts is not None:
            try:
                rel = relative_time(ts, now)
            except Exception:
                rel = ""
            item = f"{rel} {text}" if rel else text
        else:
            item = text
        items.append(item)
    if not items:
        return None

    room_total = MAX_TOTAL_CHARS - len(OLD_MEMORY_PREFIX)
    body = ""
    for item in items:
        if not body:
            if len(item) <= room_total:
                body = item
            else:
                body = item[:room_total].rstrip()
                break
            continue
        # 剩余空间包含分隔符“｜”
        remaining = room_total - len(body) - 1
        if remaining < 4:
            break
        if len(item) <= remaining:
            body += "｜" + item
        else:
            body += "｜" + item[:remaining].rstrip()
            break
    if not body:
        return None

    text = OLD_MEMORY_PREFIX + body
    while text and estimate_tokens(text) > MAX_TOTAL_TOKENS:
        text = text[:-1]
    return text or None


def summarize_recalled(text: Any) -> dict[str, int]:
    """脱敏摘要：只返回【旧忆】条数与总字数，绝不包含任何原文。"""
    value = str(text or "")
    body = value[len(OLD_MEMORY_PREFIX):] if value.startswith(OLD_MEMORY_PREFIX) else value
    items = [part for part in body.split("｜") if part.strip()] if body else []
    return {"items": len(items), "chars": len(value)}


def throttled_warn(
    logger: Any,
    state: dict[str, float] | None,
    key: str,
    message: str,
    now: int | float,
    *,
    interval: float = WARN_INTERVAL_SECONDS,
) -> bool:
    """按原因节流 WARN：默认每 10 分钟最多一次；消息不得含 grant/查询/记忆文本。"""
    ts = int(now)
    if isinstance(state, dict):
        last = state.get(key)
        if last is not None and ts - int(last) < int(interval):
            return False
        state[key] = float(ts)
    if logger is None:
        return True
    warn = getattr(logger, "warning", None)
    if callable(warn):
        try:
            warn(message)
        except Exception:
            pass
    return True


async def _require_service(context: Any) -> Any:
    registry = getattr(context, "service", None)
    require = getattr(registry, "require", None) if registry is not None else None
    if not callable(require):
        raise _ServiceMissing()
    result = require(SERVICE_PLUGIN_ID, SERVICE_NAME, timeout=0)
    if inspect.isawaitable(result):
        result = await result
    return result


async def _search_service(
    context: Any, query: str, grant: str, limit: int
) -> Any:
    service = await _require_service(context)
    search = getattr(service, "search", None)
    if not callable(search):
        raise _ServiceMissing()
    result = search(query, grant=grant, limit=limit)
    if inspect.isawaitable(result):
        result = await result
    return result


async def recall_old_memories(
    context: Any,
    settings: Any,
    *,
    event: Any,
    user: dict[str, Any] | None,
    events: list[dict[str, Any]] | None,
    is_group: bool,
    now: int | float | None = None,
    logger: Any = None,
    warn_state: dict[str, float] | None = None,
    timeout: float | None = None,
) -> str | None:
    """按条件只读召回 livingmemory；任何失败/异常都静默返回 None，不抛出。"""
    if not should_recall(settings, user, is_group=is_group):
        return None
    ts = int(time.time() if now is None else now)
    query = build_query(event, user, events)
    if not query:
        return None

    grant = str(getattr(settings, "livingmemory_recall_grant", "") or "")
    if not grant:
        throttled_warn(
            logger, warn_state, "permission",
            "[bond] livingmemory 召回未授权（未配置授权凭证），本轮跳过", ts,
        )
        return None
    try:
        limit = int(getattr(settings, "livingmemory_recall_limit", 3))
    except (TypeError, ValueError):
        limit = 3
    limit = max(1, min(5, limit))
    wait_seconds = RECALL_TIMEOUT if timeout is None else float(timeout)
    if wait_seconds != wait_seconds or wait_seconds <= 0:
        wait_seconds = RECALL_TIMEOUT

    try:
        hits = await asyncio.wait_for(
            _search_service(context, query, grant, limit),
            timeout=wait_seconds,
        )
    except asyncio.TimeoutError:
        throttled_warn(
            logger, warn_state, "timeout",
            "[bond] livingmemory 召回超时，本轮跳过", ts,
        )
        return None
    except PermissionError:
        throttled_warn(
            logger, warn_state, "permission",
            "[bond] livingmemory 召回未授权或授权失效，本轮跳过", ts,
        )
        return None
    except _ServiceMissing:
        throttled_warn(
            logger, warn_state, "unavailable",
            "[bond] livingmemory 服务不可用，本轮跳过", ts,
        )
        return None
    except ValueError:
        throttled_warn(
            logger, warn_state, "invalid",
            "[bond] livingmemory 召回参数被拒绝，本轮跳过", ts,
        )
        return None
    except Exception as exc:  # noqa: BLE001
        kind = type(exc).__name__
        if kind == "ServiceUnavailableError":
            throttled_warn(
                logger, warn_state, "unavailable",
                "[bond] livingmemory 服务不可用，本轮跳过", ts,
            )
        else:
            # 只记异常类型名，不输出异常消息（可能含服务内部/凭证信息）
            throttled_warn(
                logger, warn_state, "error",
                f"[bond] livingmemory 召回异常（{kind}），本轮跳过", ts,
            )
        return None

    return format_recalled(hits, now=ts, limit=limit)
