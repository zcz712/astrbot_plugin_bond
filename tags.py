"""标注解析与剥离。

- 主格式：``[fav:+N|int:+N|ev:…|rel:…|im:…]``，``ev``/``rel``/``im`` 均可选；
- 兜底识别全角方括号 ``【】`` / ``［］``、全角竖线 ``｜``、全角冒号 ``：``；
- 防泄漏优先：末行独立标注、尾随内联标注、正文中的完整标注一律剥离
  （协议要求"另起一行"，但模型未照做时也不能让标注发送给用户）；
- v2.1.7 起 bond 在 on_llm_response 只用 parse_response_tag 解析（不改文本，历史保留标注），
  主剥离改到 on_decorating_result 发送前由 strip_chain_tags 执行；
- 响应对象同时处理 ``result_chain`` 尾部连续 Plain 段与 ``completion_text``；
- ``StreamingTagCleaner`` 是流式跨块清洗的休眠保护（当前框架分块响应不触发
  ``on_llm_response``，仅保留能力并按规格单测）。

零 astrbot 依赖，使用鸭子类型识别 Plain 组件与响应对象，便于离线单测。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# 标注格式：字段顺序固定 fav -> int -> ev? -> rel? -> im?；单行内匹配（不跨行）。
_TAG_PATTERN = (
    r"[\[【［][ \t]*"
    r"fav[ \t]*[:：][ \t]*([+\-＋－]?\d+)"
    r"[ \t]*[|｜][ \t]*int[ \t]*[:：][ \t]*([+\-＋－]?\d+)"
    r"(?:[ \t]*[|｜][ \t]*ev[ \t]*[:：][ \t]*([^|｜\]】］\r\n]*?))?"
    r"(?:[ \t]*[|｜][ \t]*rel[ \t]*[:：][ \t]*([^|｜\]】］\r\n]*?))?"
    r"(?:[ \t]*[|｜][ \t]*im[ \t]*[:：][ \t]*([^\r\n]*?))?"
    r"[ \t]*[\]】］]"
)
# 任意位置匹配：兜底识别模型未另起一行、或标注夹在正文中的情况（防泄漏优先）
_TAG_RE = re.compile(_TAG_PATTERN, re.IGNORECASE)
# 残留字段片段：模型偶尔把 |rel:…|im:… 写在闭合括号外（或整段无 fav 头），发送前/解析时一并清除
_TAG_REMNANT_RE = re.compile(
    r"(?:[ \t]*[|｜(（][ \t]*(?:ev|rel|im)[ \t]*[:：][^|｜\r\n)）]*)+[ \t]*[)）]?[ \t]*$",
    re.IGNORECASE,
)
# 宽松兜底（v2.1.14 防泄漏）：未闭合或畸形标签（如 `[fav:+1|int:+0|im:…` 缺右括号、
# `[l fav:+1|int:+0]` 括号内混入杂字）。只认带 fav 键的方括号片段，避免误伤普通正文。
_LOOSE_TAG_RE = re.compile(
    r"[\[【［][^\r\n\[\]【】［］]{0,16}?fav[ \t]*[:：][ \t]*[+\-＋－]?\d+"
    r"[^\r\n\[\]【】［］]*(?:[\]】］]|$)",
    re.IGNORECASE | re.MULTILINE,
)
_BRACKET_OPEN = ("[", "【", "［")

# 疑似标签残片（用于剥离后的诊断告警：只看形态，不落原文、不参与解析）
_SUSPECT_TAG_RE = re.compile(
    r"[\[【［][^\r\n]{0,32}?(?:fav|int)[ \t]*[:：][ \t]*[+\-＋－]?\d+",
    re.IGNORECASE,
)

REL_LABEL_MAX_CHARS = 12


@dataclass(frozen=True)
class TagValues:
    """解析出的标注原始值（未夹限、未校准）。"""

    fav: int
    intim: int
    ev: str = ""
    im: str | None = None
    rel: str | None = None

    @property
    def has_im(self) -> bool:
        return self.im is not None

    @property
    def has_rel(self) -> bool:
        return bool(self.rel)


def _to_int(text: str) -> int:
    return int(text.replace("＋", "+").replace("－", "-"))


def _clean_rel(raw: str | None) -> str | None:
    """rel 取值：去换行/首尾空白并截断到 12 字；缺失返回 None，空串表示不合法/未写。"""
    if raw is None:
        return None
    text = str(raw).replace("\r", "").replace("\n", "").strip()
    return text[:REL_LABEL_MAX_CHARS].strip()


def _parse_match(m: re.Match[str]) -> TagValues:
    ev = (m.group(3) or "").strip()
    rel = _clean_rel(m.group(4))
    im_raw = m.group(5)
    im = im_raw.strip() if im_raw is not None else None
    return TagValues(
        fav=_to_int(m.group(1)),
        intim=_to_int(m.group(2)),
        ev=ev,
        im=im,
        rel=rel,
    )


def _match_is_standalone_line(text: str, m: re.Match[str]) -> bool:
    """匹配项是否占据独立一行（该行除标注外只有空白）。"""
    line_begin = max(text.rfind("\n", 0, m.start()), text.rfind("\r", 0, m.start())) + 1
    if text[line_begin : m.start()].strip(" \t"):
        return False
    line_end = len(text)
    for ch in ("\n", "\r"):
        pos = text.find(ch, m.end())
        if pos != -1:
            line_end = min(line_end, pos)
    return not text[m.end() : line_end].strip(" \t")


def _cleanup_after_removal(body: str) -> str:
    body = _TAG_REMNANT_RE.sub("", body)
    body = body.rstrip()
    # 清理移除标注后遗留的多余空行
    body = re.sub(r"\n[ \t]*\n[ \t]*\n+", "\n\n", body)
    return body


def _remove_tags(text: str) -> tuple[str, TagValues | None]:
    """移除文本中全部标注（独立行连行删除，内联标注直接移除），返回 (正文, 最后一个标注)。

    完整合法标注按 ``_TAG_RE`` 解析并移除；另外用 ``_LOOSE_TAG_RE`` 清除未闭合/畸形
    标签残片（防泄漏优先，不产生判定值）。无任何标签迹象时原样返回 (text, None)。
    """
    matches = list(_TAG_RE.finditer(text))
    if not matches:
        if not _LOOSE_TAG_RE.search(text):
            return text, None
        body = _LOOSE_TAG_RE.sub("", text)
        body = _LOOSE_TAG_RE.sub("", _TAG_REMNANT_RE.sub("", body))
        return _cleanup_after_removal(body), None

    spans: list[tuple[int, int]] = []
    for m in matches:
        start, end = m.start(), m.end()
        if _match_is_standalone_line(text, m):
            # 连同该行行首空白与行尾换行一起移除，避免残留空行
            line_begin = max(
                text.rfind("\n", 0, start), text.rfind("\r", 0, start)
            ) + 1
            start = line_begin
            if end < len(text) and text[end] == "\r":
                end += 1
            if end < len(text) and text[end] == "\n":
                end += 1
        spans.append((start, end))

    parts: list[str] = []
    cursor = 0
    for start, end in spans:
        if start < cursor:  # 极端重叠（不会出现在本格式），保守跳过
            start = cursor
        if end <= start:
            continue
        parts.append(text[cursor:start])
        cursor = end
    parts.append(text[cursor:])
    body = "".join(parts)
    # 还有其他未闭合/畸形标签残片时一并清除
    if _LOOSE_TAG_RE.search(body):
        body = _LOOSE_TAG_RE.sub("", _TAG_REMNANT_RE.sub("", body))
    return _cleanup_after_removal(body), _parse_match(matches[-1])


def split_trailing_tag(text: str) -> tuple[str, TagValues | None]:
    """剥离文本中的标注（优先尾部独立行／尾随内联，亦清除正文中的孤立标注）。

    返回 (正文, 标注)。找不到合法标注时原样返回 (text, None)。
    防泄漏优先：只要出现完整合法标注即移除，不要求必须独占末行。
    """
    if not isinstance(text, str) or not text:
        return text, None
    body, tag = _remove_tags(text)
    if tag is None and body == text:
        return text, None
    return body, tag


def _is_plain(component: object) -> bool:
    """鸭子类型识别消息链 Plain 段（真实类名与测试假类均可用）。"""
    return component.__class__.__name__ == "Plain"


def _plain_only_text(chain: list[object]) -> str:
    return " ".join(
        str(getattr(comp, "text", "")) for comp in chain if _is_plain(comp)
    )


def strip_chain_tail(chain: list[object]) -> tuple[TagValues | None, bool]:
    """合并消息链尾部连续 Plain 段并剥离标注，原地写回。

    返回 (标注, 是否改动)。
    """
    if not isinstance(chain, list) or not chain:
        return None, False

    start = len(chain)
    while start > 0 and _is_plain(chain[start - 1]):
        start -= 1
    if start == len(chain):
        return None, False

    tail = chain[start:]
    merged = "".join(str(getattr(comp, "text", "")) for comp in tail)
    body, tag = split_trailing_tag(merged)
    if tag is None:
        return None, False

    if body:
        tail[0].text = body
        del chain[start + 1 :]
    else:
        del chain[start:]
    return tag, True


def _set_completion_text(resp: object, text: str) -> None:
    """同步改写 completion_text，同时避免 LLMResponse 的 setter 破坏 result_chain。

    真实 LLMResponse.completion_text 是只读 getter + 破坏性 setter：有
    result_chain 时 setter 会清空全部 Plain 并插到最前面。因此优先写其私有
    存储 ``_completion_text``；对测试用的普通可写属性则直接赋值。
    """
    if "_completion_text" in getattr(resp, "__dict__", {}):
        try:
            resp._completion_text = text
        except Exception:
            pass
    if "completion_text" in getattr(resp, "__dict__", {}):
        try:
            resp.completion_text = text
        except Exception:
            pass
        return
    if not isinstance(getattr(type(resp), "completion_text", None), property):
        try:
            setattr(resp, "completion_text", text)
        except Exception:
            pass


def parse_response_tag(resp: object) -> TagValues | None:
    """只解析响应中的标注，不修改响应文本。

    v2.1.5+：bond 将剥离推迟到发送前（``on_decorating_result``），让 AstrBot 写入
    会话历史的 assistant 文本保留标注；本函数只读取标签供判定记账使用。
    """
    chain_obj = getattr(resp, "result_chain", None)
    chain = getattr(chain_obj, "chain", None) if chain_obj is not None else None
    if isinstance(chain, list) and chain:
        start = len(chain)
        while start > 0 and _is_plain(chain[start - 1]):
            start -= 1
        if start < len(chain):
            merged = "".join(
                str(getattr(comp, "text", "")) for comp in chain[start:]
            )
            _body, tag = split_trailing_tag(merged)
            if tag is not None:
                return tag
    text = getattr(resp, "completion_text", "")
    if isinstance(text, str) and text:
        _body, tag = split_trailing_tag(text)
        if tag is not None:
            return tag
    return None


def strip_chain_tags(chain: list[object]) -> tuple[TagValues | None, bool]:
    """移除消息链所有 Plain 组件中的标注（跨连续 Plain 段合并识别）。

    发送前主剥离使用；返回 (最后一个标注, 是否改动)。移除后为空的 Plain 段会丢弃。
    """
    if not isinstance(chain, list) or not chain:
        return None, False
    last_tag: TagValues | None = None
    changed = False
    new_chain: list[object] = []
    i = 0
    n = len(chain)
    while i < n:
        comp = chain[i]
        if _is_plain(comp):
            j = i
            texts: list[str] = []
            while j < n and _is_plain(chain[j]):
                texts.append(str(getattr(chain[j], "text", "")))
                j += 1
            merged = "".join(texts)
            body, tag = split_trailing_tag(merged)
            if tag is not None:
                changed = True
                last_tag = tag
                if body.strip():
                    comp.text = body
                    new_chain.append(comp)
            else:
                new_chain.extend(chain[i:j])
            i = j
        else:
            new_chain.append(comp)
            i += 1
    if changed:
        chain[:] = new_chain
    return last_tag, changed


def strip_response_tag(resp: object) -> TagValues | None:
    """从响应对象剥离末尾标注，同时改 result_chain 与 completion_text。

    返回解析出的标注；没有则返回 None（不抛异常）。
    """
    parsed: TagValues | None = None

    chain_obj = getattr(resp, "result_chain", None)
    chain = getattr(chain_obj, "chain", None) if chain_obj is not None else None
    if isinstance(chain, list):
        parsed, changed = strip_chain_tail(chain)
        if changed:
            # 让 completion_text 反映剥离后的整条纯文本（与 MessageChain.get_plain_text 一致）
            _set_completion_text(resp, _plain_only_text(chain))

    if parsed is None:
        text = getattr(resp, "completion_text", "")
        if isinstance(text, str) and text:
            body, tag = split_trailing_tag(text)
            if tag is not None:
                _set_completion_text(resp, body)
                parsed = tag
    return parsed


class StreamingTagCleaner:
    """流式跨块清洗器（休眠保护）。

    ``feed()`` 返回当前已确定安全的文本，末尾疑似标注或可能接标注的换行/空白
    会暂存；``flush()`` 在流结束时吐出剩余文本（若是完整末行标注则剥掉）。
    标注跨任意分块边界都不会泄漏到已输出文本。
    """

    def __init__(self) -> None:
        self._buf = ""
        self._pos = 0

    def _safe_end(self, text: str) -> int:
        r = len(text)
        while r > 0 and text[r - 1].isspace():
            r -= 1
        if r == 0:
            return 0

        line_start = max(text.rfind("\n", 0, r), text.rfind("\r", 0, r)) + 1
        line = text[line_start:r]
        if line.lstrip(" \t").startswith(_BRACKET_OPEN):
            end = line_start
            # 候选行在末尾时，把前面的换行一并扣住，剥离后不留下空行
            while end > 0 and text[end - 1] in "\r\n":
                end -= 1
            return end
        # 非标注候选行：末尾空白（可能是下一个标注行的前缀环境）暂扣
        return r

    def feed(self, chunk: str) -> str:
        if not isinstance(chunk, str) or not chunk:
            return ""
        self._buf += chunk
        safe_end = max(self._pos, min(self._safe_end(self._buf), len(self._buf)))
        if safe_end <= self._pos:
            return ""
        out = self._buf[self._pos : safe_end]
        self._pos = safe_end
        return out

    def flush(self) -> str:
        remaining = self._buf[self._pos :]
        self._buf = ""
        self._pos = 0
        if not remaining:
            return ""
        body, tag = split_trailing_tag(remaining)
        if tag is not None:
            return body
        return remaining


def response_plain_text(resp: object) -> str:
    """尽量取响应纯文本（result_chain 的 Plain 段合并，否则 completion_text）；只读。"""
    chain_obj = getattr(resp, "result_chain", None)
    chain = getattr(chain_obj, "chain", None) if chain_obj is not None else None
    if isinstance(chain, list) and chain:
        text = _plain_only_text(chain)
        if text.strip():
            return text
    value = getattr(resp, "completion_text", "")
    return value if isinstance(value, str) else str(value or "")


def tag_residue_detected(text: object) -> bool:
    """剥离后仍存在疑似标签残片（如超长前缀/缺 fav 头的畸形标签）时返回 True。"""
    if not isinstance(text, str) or not text:
        return False
    body, _tag = split_trailing_tag(text)
    return bool(_SUSPECT_TAG_RE.search(body))
