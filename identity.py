"""J1 身份断言观察（PLAN v2 §0.1 / §13）。

只对请求上下文做一次本地正则扫描，统计“自称 AI / 人工智能 / 语言模型”类断言的
出现（每请求最多计 1 次），**不采样原文、不改写请求或历史、不做任何清洗**。
计数由 `main.on_llm_request` 调用 `Store.record_identity_scan()` 写入
`daily_stats.identity_hits / identity_checks`，供面板与观察期导出展示。
"""

from __future__ import annotations

import re
from typing import Any

# 自称断言后面的常见“非自称”语境，用于避免误报（例如“我是AI专业的学生”“作为AI方向的工程师”）
_NOT_SELF_CLAIM = (
    r"(?!\s*(?:专业|方向|课程|学院|学系|系|领域|行业|方面|相关|背景|研究|课|项目|公司|团队|产品))"
)

_CN_KEYWORD = r"(?:AI|人工智能|语言模型|大语言模型|大模型|聊天机器人|虚拟助手|智能助手)"
_CN_PATTERN = re.compile(
    r"(?:"
    r"我(?:其实|只|只不过|并|真的|现在)?(?:只)?是\s*"
    r"(?:一个|一名|一位|个|名|位)?\s*"
    r"(?:真正的?|纯粹的?|现在的?|目前的?|简单的?|普通的?)?\s*"
    r"|(?:作为|身为)\s*(?:一个|一名|一位|个|名|位)?\s*(?:真正的?|纯粹的?)?\s*"
    r")"
    + _CN_KEYWORD
    + _NOT_SELF_CLAIM
)

_EN_KEYWORD = (
    r"(?:AI|artificial intelligence|(?:large\s+)?language model|LLM|chatbot|virtual assistant)"
)
_EN_PATTERN = re.compile(
    r"(?<![A-Za-z])(?:"
    r"I(?:'m|\u2019m| am)\s+(?:just\s+|only\s+|really\s+|simply\s+)?(?:an?\s+)?"
    r"(?:AI|artificial intelligence|(?:large\s+)?language model|LLM|chatbot|virtual assistant)"
    r"|as\s+an?\s+" + _EN_KEYWORD +
    r")"
    + r"(?![A-Za-z])",
    re.IGNORECASE,
)

_PATTERNS = (_CN_PATTERN, _EN_PATTERN)


def scan_identity_assertion(text: Any) -> bool:
    """文本中是否出现“自称 AI/人工智能/语言模型”类断言（只返回布尔，不保留原文）。"""
    if not isinstance(text, str) or not text:
        return False
    return any(p.search(text) for p in _PATTERNS)


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        out: list[str] = []
        for item in content:
            if isinstance(item, str):
                out.append(item)
            elif isinstance(item, dict):
                part = item.get("text")
                if isinstance(part, str):
                    out.append(part)
            else:
                part = getattr(item, "text", None)
                if isinstance(part, str):
                    out.append(part)
        return "\n".join(out)
    return ""


def _message_text(message: Any) -> str:
    if isinstance(message, str):
        return message
    if isinstance(message, dict):
        return _content_text(message.get("content"))
    return _content_text(getattr(message, "content", None))


def extract_request_text(req: Any) -> str:
    """拼出用于扫描的请求文本（只读；不修改 req 任何字段）。"""
    parts: list[str] = []
    for attr in ("system_prompt", "prompt"):
        value = getattr(req, attr, None)
        if isinstance(value, str) and value:
            parts.append(value)
    contexts = getattr(req, "contexts", None)
    if isinstance(contexts, (list, tuple)):
        for message in contexts:
            text = _message_text(message)
            if text:
                parts.append(text)
    extra = getattr(req, "extra_user_content_parts", None)
    if isinstance(extra, (list, tuple)):
        for part in extra:
            if isinstance(part, dict):
                text = part.get("text")
            else:
                text = getattr(part, "text", None)
            if isinstance(text, str) and text:
                parts.append(text)
    return "\n".join(parts)


def request_has_identity_assertion(req: Any) -> bool:
    """扫描一次 LLM 请求的上下文，判断是否含身份自称断言；只返回布尔，不落原文。"""
    try:
        return scan_identity_assertion(extract_request_text(req))
    except Exception:  # noqa: BLE001 - 观察项：任何异常都不影响主流程
        return False
