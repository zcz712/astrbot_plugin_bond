"""范围门：复用 livingmemory 白名单配置作为唯一数据源。

依据 VERIFIED-FACTS 第 6 节与 PLAN 第 8 节：
- 配置文件带 UTF-8 BOM，必须用 ``utf-8-sig`` 读取；
- ``access_control.whitelist_enabled`` 为布尔；
- ``access_control.allowed_ids`` 是分隔字符串（逗号 / 分号 / 换行），不是数组；
- ``filtering_settings.group_blacklist`` 为字符串数组，黑名单优先且绝对封闭；
- **文件读不到或解析失败时全禁**（绝不退化成全放行）。

零 astrbot 依赖，便于独立单测；日志器由调用方注入。
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_ALLOWED_SEPARATORS = re.compile(r"[,;\r\n]+")
WARN_INTERVAL_SECONDS = 600

# 失败原因标签（不对外暴露，只用于内部判断与测试）
REASON_CONFIG_UNAVAILABLE = "config_unavailable"
REASON_BLACKLISTED = "blacklisted"
REASON_WHITELIST_DISABLED = "whitelist_disabled"
REASON_WHITELIST_EMPTY = "whitelist_empty"
REASON_WHITELIST_HIT = "whitelist_hit"
REASON_NOT_IN_WHITELIST = "not_in_whitelist"


class GateConfigError(ValueError):
    """livingmemory 范围门配置结构不合法。"""


@dataclass(frozen=True)
class GatePolicy:
    """解析后的范围门策略。allowed_ids 已做大小写折叠与去重。"""

    whitelist_enabled: bool
    allowed_ids: frozenset[str]
    group_blacklist: tuple[str, ...]
    identity_aliases: tuple[tuple[str, str], ...] = ()


def _norm(value: Any) -> str:
    """候选标识归一化：去首尾空白并按不区分大小写比较。"""
    return str(value or "").strip().casefold()


def _parse_value_list(value: Any) -> list[str]:
    """与 livingmemory 的 parse_value_list 对齐：接受字符串或列表。

    字符串按逗号 / 分号 / 换行分隔；列表逐项转字符串；去首尾空白并去重保序。
    """
    if isinstance(value, (list, tuple)):
        items = [str(item) for item in value]
    else:
        items = _ALLOWED_SEPARATORS.split(str(value or ""))
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = str(item).strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


def _parse_identity_aliases(value: Any) -> tuple[tuple[str, str], ...]:
    """解析 ``source=canonical`` 逐行映射（与 livingmemory 同义）。"""
    aliases: dict[str, str] = {}
    for line in str(value or "").splitlines():
        source, sep, target = line.partition("=")
        source, target = source.strip(), target.strip()
        if sep and source and target:
            aliases[source.casefold()] = target
    return tuple(aliases.items())


class ScopeGate:
    """读取 livingmemory 配置并判定某个会话/发送者是否在范围内。"""

    def __init__(self, config_path: str | Path, logger: Any = None):
        self.config_path = Path(config_path)
        self._logger = logger or logging.getLogger("astrbot_plugin_bond")
        self._cache_key: tuple[int, int] | None = None
        self._cache_policy: GatePolicy | None = None
        self._cache_loaded = False
        self._warn_last_at = 0.0
        self._warn_last_detail = ""

    # ---------- 读取与解析 ----------

    def _warn_unavailable(self, detail: str) -> None:
        # 失败即全禁；日志只说原因，不输出配置内容；同一原因 10 分钟最多告警一次
        now = time.monotonic()
        if (
            detail == self._warn_last_detail
            and self._warn_last_at > 0
            and now - self._warn_last_at < WARN_INTERVAL_SECONDS
        ):
            return
        self._warn_last_detail = detail
        self._warn_last_at = now
        self._logger.warning(f"[bond] 范围门配置不可用，已全禁：{detail}")

    def _stat_key(self) -> tuple[int, int] | None:
        try:
            st = os.stat(self.config_path)
        except OSError:
            return None
        return (int(st.st_mtime_ns), int(st.st_size))

    def load(self) -> GatePolicy | None:
        """读取并解析配置（按 mtime/size 缓存）；失败返回 None 并告警。"""
        key = self._stat_key()
        if key is None:
            self._cache_key = None
            self._cache_policy = None
            self._cache_loaded = False
            self._warn_unavailable(f"文件不存在（{self.config_path}）")
            return None
        if self._cache_loaded and key == self._cache_key:
            return self._cache_policy
        detail: str | None = None
        policy: GatePolicy | None = None
        try:
            # utf-8-sig：兼容带/不带 BOM 的文件
            with open(self.config_path, encoding="utf-8-sig") as f:
                data = json.load(f)
            policy = self._parse(data)
        except FileNotFoundError:
            detail = f"文件不存在（{self.config_path}）"
        except GateConfigError as e:
            detail = f"配置结构不合法（{e}）"
        except Exception as e:
            detail = f"{type(e).__name__}: {e}"
        self._cache_key = key
        self._cache_policy = policy
        self._cache_loaded = True
        if detail is not None:
            # 失败结果同样按 mtime/size 缓存，避免每条消息重复解析与刷屏
            self._warn_unavailable(detail)
        return policy

    @staticmethod
    def _parse(data: Any) -> GatePolicy:
        if not isinstance(data, dict):
            raise GateConfigError("根节点不是对象")

        access = data.get("access_control")
        if not isinstance(access, dict):
            raise GateConfigError("缺少 access_control 对象")

        enabled = access.get("whitelist_enabled")
        if not isinstance(enabled, bool):
            raise GateConfigError("whitelist_enabled 不是布尔值")

        raw_allowed = access.get("allowed_ids", "")
        if not isinstance(raw_allowed, (str, list, tuple)):
            raise GateConfigError("allowed_ids 必须是字符串或字符串列表")
        if isinstance(raw_allowed, (list, tuple)) and any(
            not isinstance(item, (str, int)) for item in raw_allowed
        ):
            raise GateConfigError("allowed_ids 列表项必须是字符串")

        filtering = data.get("filtering_settings")
        if not isinstance(filtering, dict):
            raise GateConfigError("缺少 filtering_settings 对象")

        raw_blacklist = filtering.get("group_blacklist", [])
        if not isinstance(raw_blacklist, (list, tuple, str)):
            raise GateConfigError("group_blacklist 必须是数组或分隔字符串")
        if isinstance(raw_blacklist, (list, tuple)) and any(
            not isinstance(item, (str, int)) for item in raw_blacklist
        ):
            raise GateConfigError("group_blacklist 列表项必须是字符串")

        allowed_ids = frozenset(
            part.casefold() for part in _parse_value_list(raw_allowed)
        )
        group_blacklist = tuple(_parse_value_list(raw_blacklist))
        identity_aliases = _parse_identity_aliases(
            access.get("identity_aliases", "")
        )
        return GatePolicy(
            whitelist_enabled=enabled,
            allowed_ids=allowed_ids,
            group_blacklist=group_blacklist,
            identity_aliases=identity_aliases,
        )

    # ---------- 判定 ----------

    def check(
        self,
        sender_id: str = "",
        umo: str = "",
        group_id: str = "",
        platform: str = "",
        sender_name: str = "",
    ) -> tuple[bool, str]:
        """返回 (是否放行, 原因)。配置不可用时返回 (False, config_unavailable)。"""
        policy = self.load()
        if policy is None:
            return False, REASON_CONFIG_UNAVAILABLE

        sender = _norm(sender_id)
        origin = _norm(umo)
        group = _norm(group_id)

        # 1. 黑名单优先，与白名单开关无关
        for item in policy.group_blacklist:
            blocked = item.casefold()
            if group and blocked == group:
                return False, REASON_BLACKLISTED
            if origin and (
                blocked == origin
                or origin.startswith(f"{blocked}:")
                or origin.endswith(f":{blocked}")
            ):
                return False, REASON_BLACKLISTED

        # 2. 白名单未开启：沿用 livingmemory 语义，放行非黑名单会话
        if not policy.whitelist_enabled:
            return True, REASON_WHITELIST_DISABLED

        # 3. 白名单为空：拒绝
        if not policy.allowed_ids:
            return False, REASON_WHITELIST_EMPTY

        # 4. 候选集：发送者 / 完整会话 id / 群号 / 平台名:发送者 id / 身份别名解析结果
        # 注意：昵称（sender_name）是用户可自行修改的展示文本，绝不直接作为白名单候选；
        # 仅在 identity_aliases 显式配置了映射时才作为查表键（由管理员显式建立别名）。
        plat = _norm(platform)
        if not plat and ":" in origin:
            plat = origin.split(":", 1)[0]
        candidates: set[str] = set()
        for value in (sender, origin, group):
            if value:
                candidates.add(value)
        if sender and plat:
            candidates.add(f"{plat}:{sender}")

        # livingmemory 语义：identity_aliases 可把 (平台:发送者 / 发送者 / 昵称) 映射为统一身份
        aliases = dict(policy.identity_aliases)
        identity = ""
        if aliases:
            for probe in (
                f"{plat}:{sender}" if plat and sender else "",
                sender,
                str(sender_name or "").strip().casefold(),
            ):
                if probe and probe.casefold() in aliases:
                    identity = aliases[probe.casefold()]
                    break
        if not identity:
            identity = sender or origin
        if identity:
            candidates.add(identity.casefold())

        if candidates & policy.allowed_ids:
            return True, REASON_WHITELIST_HIT
        return False, REASON_NOT_IN_WHITELIST

    def is_allowed(
        self,
        sender_id: str = "",
        umo: str = "",
        group_id: str = "",
        platform: str = "",
        sender_name: str = "",
    ) -> bool:
        """判定是否放行。"""
        allowed, _ = self.check(sender_id, umo, group_id, platform, sender_name)
        return allowed
