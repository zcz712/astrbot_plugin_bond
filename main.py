"""astrbot_plugin_bond —— 情感好感度系统（v2.1.14）。

- 范围门（livingmemory 白名单/黑名单复用）；三态模式 off/observe/active；
- 标注注入与判定：固定说明 + 动态行（全局心情/关系/余温/定位/印象/近事/同场）+ 格式提醒，
  回复只在 on_llm_response 解析、发送前在 on_decorating_result 统一剥离（历史保留标注）；
- 状态演化：判定校准/预算/递减、阶段晋级与 7 天迟滞降级、好感衰减与亲密回落、
  在场累积、印象/定位更新、漏标补判（额定配额）与 livingmemory 只读旧忆；
- 交互：/好感、/好感帮助、管理员命令、Web 面板（用户/数值/事件/统计/心情/配置/备份/注入预览）。

数据目录：``plugin_data/astrbot_plugin_bond/bond.db``（SQLite，WAL）。
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import time
import urllib.parse
import weakref
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star
from astrbot.core.agent.message import TextPart
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

from .admin import (
    COMMAND_HELP,
    extract_command_args,
    parse_command_target,
    fmt_num,
    format_admin_view,
    format_self_view,
    parse_float,
    parse_user_id,
    set_user_values,
    update_user_profile,
)
from .dynamic import anchor_phrase, build_dynamic_line, estimate_tokens
from .identity import request_has_identity_assertion
from .fallback_judge import (
    FALLBACK_TIMEOUT,
    MAX_CONCURRENT_FALLBACK,
    MAX_FALLBACK_GLOBAL_PER_DAY,
    MAX_FALLBACK_PER_USER_PER_DAY,
    judge_with_provider,
)
from .judgment import process_fallback_judgment, process_judgment
from .lm_bridge import recall_old_memories, should_recall, summarize_recalled
from .mention import (
    MentionTarget,
    build_mention_lines,
    format_mention_lines,
    select_mention_entries,
)
from .modes import ModePolicy, normalize_mode, policy_for
from .mood import apply_judgment_mood, ensure_mood, mood_snapshot, peek_mood
from .panel_config import (
    apply_updates as apply_config_updates,
    build_config_view,
    load_schema as load_config_schema,
)
from .passive import accumulate_passive
from .reminder import FORMAT_REMINDER
from .residual import apply_judgment_residual, residual_view
from .scope_gate import ScopeGate
from .settings import BondSettings
from .stages import sync_thresholds
from .store import Store
from .tags import (
    parse_response_tag,
    response_plain_text,
    strip_chain_tags,
    tag_residue_detected,
)

try:  # AstrBot 4.30+ 的插件 Web 请求上下文（测试/旧框架可能没有）
    from astrbot.api.web import request as _web_request
except Exception:  # pragma: no cover - 由环境决定
    _web_request = None

PLUGIN_NAME = "astrbot_plugin_bond"
DEFAULT_CONFIG_PATH = "/AstrBot/data/config/astrbot_plugin_livingmemory_config.json"
SCHEMA_PATH = Path(__file__).with_name("_conf_schema.json")

# 当前活跃插件实例（供自定义过滤器回调；不延长生命周期）
_ACTIVE_PLUGIN: "weakref.ReferenceType[BondPlugin] | None" = None


class PassiveAccumulationFilter(filter.CustomFilter):
    """在场累积过滤器：完成记账后恒返回 False，绝不唤醒 bot、不激活 handler。"""

    def __init__(self, raise_error: bool = True, **kwargs: Any):
        super().__init__(raise_error=raise_error, **kwargs)

    def filter(self, event: Any, cfg: Any) -> bool:
        plugin = _ACTIVE_PLUGIN() if _ACTIVE_PLUGIN is not None else None
        if plugin is not None:
            try:
                plugin.handle_passive_event(event)
            except Exception as e:  # 过滤器内异常绝不冒泡中断管线
                try:
                    logger.warning(f"[bond] 在场累积过滤器异常: {e}")
                except Exception:
                    pass
        return False


class BondPlugin(Star):
    """情感好感度插件：M2 核心标注回路（三态由配置 mode 控制）。"""

    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.context = context
        self.config = config if config is not None else {}

        self.data_dir = Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME
        self.db_path = self.data_dir / "bond.db"
        self.store: Store | None = None
        self._gate: ScopeGate | None = None
        self._backup_task: asyncio.Task | None = None
        self._lm_warn_state: dict[str, float] = {}
        self._fallback_tasks: set[asyncio.Task] = set()
        self._fallback_locks: dict[str, asyncio.Lock] = {}
        self._fallback_warn_state: dict[str, float] = {}
        self._fallback_sem: asyncio.Semaphore | None = None
        self._fallback_day: str = ""
        self._fallback_day_global: int = 0
        self._fallback_day_user: dict[str, int] = {}
        global _ACTIVE_PLUGIN
        _ACTIVE_PLUGIN = weakref.ref(self)

    # ==================== 配置（每次调用实时读取） ====================

    @property
    def settings(self) -> BondSettings:
        return BondSettings.from_mapping(self.config)

    @property
    def whitelist_path(self) -> str:
        return self.settings.whitelist_path or DEFAULT_CONFIG_PATH

    @property
    def ignore_list(self) -> list[str]:
        return list(self.settings.ignore_list)

    @property
    def mode(self) -> str:
        """当前运行模式：off / observe / active；非法值回退 observe。"""
        return normalize_mode(self.settings.mode)

    @property
    def mode_policy(self) -> ModePolicy:
        return policy_for(self.mode)

    @property
    def gate(self) -> ScopeGate:
        # whitelist_path 变更时自动换用新配置路径
        path = self.whitelist_path
        if self._gate is None or str(self._gate.config_path) != path:
            self._gate = ScopeGate(path, logger=logger)
        return self._gate

    # ==================== 生命周期 ====================

    async def initialize(self):
        """打开数据库并预热范围门；任何异常只记日志，不阻断管线。"""
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            if self.store is None:
                self.store = Store(
                    str(self.db_path),
                    backups_dir=self.data_dir / "backups",
                    logger=logger,
                )
            if self.store.migration_error:
                logger.error(f"[bond] 数据库迁移未完成: {self.store.migration_error}")
            if self.mode == "active":
                self._sync_thresholds()
            logger.info(
                f"[bond] 初始化完成：mode={self.mode}，db={self.db_path}，"
                f"档案数={self.store.counts()['users']}"
            )
        except Exception as e:
            logger.error(f"[bond] 存储初始化失败，插件暂不可用: {e}")
            self.store = None

        try:
            # 预热：配置读不到时在此告警；之后每次判定仍会重新读取并全禁
            policy = self.gate.load()
            if policy is not None:
                logger.info(
                    f"[bond] 范围门配置已加载：白名单={'开' if policy.whitelist_enabled else '关'}，"
                    f"名单项 {len(policy.allowed_ids)} 个，黑名单 {len(policy.group_blacklist)} 项"
                )
        except Exception as e:
            logger.warning(f"[bond] 范围门预热异常，已按全禁处理: {e}")

        try:
            self.register_routes()
        except Exception as e:
            logger.warning(f"[bond] 面板接口注册异常: {e}")

        try:
            self._start_backup_scheduler()
        except Exception as e:
            logger.warning(f"[bond] 备份调度启动异常: {e}")

    # ==================== V2-M0：定时备份调度 ====================

    def _backup_delay_seconds(self) -> float:
        return float(max(60, int(self.settings.backup_interval_hours) * 3600))

    def _start_backup_scheduler(self) -> None:
        if self.store is None:
            return
        if self._backup_task is not None and not self._backup_task.done():
            return
        self._backup_task = asyncio.create_task(self._backup_loop())

    async def _stop_backup_scheduler(self) -> None:
        task = self._backup_task
        self._backup_task = None
        if task is None:
            return
        if task.done():
            if not task.cancelled():
                try:
                    task.exception()
                except BaseException:
                    pass
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    async def _backup_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(self._backup_delay_seconds())
                if not self.settings.backup_enabled:
                    continue
                if self.store is None:
                    continue
                try:
                    await self._create_backup_async("bond")
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.warning(f"[bond] 定时备份失败: {e}")
        except asyncio.CancelledError:
            raise

    async def _create_backup_async(self, prefix: str = "bond"):
        if self.store is None:
            raise RuntimeError("存储未初始化")
        keep = int(self.settings.backup_keep) if prefix == "bond" else None
        return await asyncio.to_thread(
            self.store.create_backup, prefix, keep=keep
        )

    async def terminate(self):
        global _ACTIVE_PLUGIN
        if _ACTIVE_PLUGIN is not None and _ACTIVE_PLUGIN() is self:
            _ACTIVE_PLUGIN = None
        try:
            await self._stop_backup_scheduler()
        except Exception:
            pass
        for task in list(getattr(self, "_fallback_tasks", set())):
            try:
                if not task.done():
                    task.cancel()
            except Exception:
                pass
        if self.store:
            try:
                self.store.close()
            except Exception:
                pass
            self.store = None

    # ==================== 范围门与事件辅助 ====================

    def is_ignored(self, user_id: str) -> bool:
        """手动忽略名单（预留配置项，默认空）；不区分大小写。"""
        uid = str(user_id or "").strip().casefold()
        if not uid:
            return False
        return uid in {item.casefold() for item in self.ignore_list}

    def is_event_allowed(self, event: Any) -> bool:
        """真实消息是否通过范围门：合成唤醒事件一律拒绝；异常按拒绝处理。"""
        try:
            if getattr(event, "event_kind", "message") == "agent_wakeup":
                return False
            sender = str(event.get_sender_id() or "")
            umo = str(getattr(event, "unified_msg_origin", "") or "")
            group = str(event.get_group_id() or "")
            get_platform = getattr(event, "get_platform_name", None)
            platform = str(get_platform() or "") if callable(get_platform) else ""
            get_name = getattr(event, "get_sender_name", None)
            sender_name = str(get_name() or "") if callable(get_name) else ""
            if not sender or self.is_ignored(sender):
                return False
            return self.gate.is_allowed(sender, umo, group, platform, sender_name)
        except Exception as e:
            logger.warning(f"[bond] 范围门判定异常，已拒绝: {e}")
            return False

    @staticmethod
    def _event_is_group(event: Any) -> bool:
        try:
            if str(event.get_group_id() or ""):
                return True
        except Exception:
            pass
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        return "GroupMessage" in umo

    def _event_scope(self, event: Any) -> str:
        return "group" if self._event_is_group(event) else "private"

    @staticmethod
    def _event_message_text(event: Any) -> str:
        """提取本次事件的消息文本（用于漏标补判）。"""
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

    @staticmethod
    def _turn_processed(event: Any) -> bool:
        """一轮最多判定一次：读取事件上的本轮标记。"""
        try:
            if event.get_extra("_bond_judged"):
                return True
        except Exception:
            pass
        return bool(getattr(event, "_bond_judged", False))

    @staticmethod
    def _mark_turn_processed(event: Any) -> None:
        try:
            event.set_extra("_bond_judged", True)
            return
        except Exception:
            pass
        try:
            setattr(event, "_bond_judged", True)
        except Exception:
            pass

    @staticmethod
    def _mark_turn_injected(event: Any) -> None:
        """打上「本轮已注入协议」标记：即使之后模式/范围门瞬变，响应仍必须剥离标注。"""
        try:
            event.set_extra("_bond_injected", True)
            return
        except Exception:
            pass
        try:
            setattr(event, "_bond_injected", True)
        except Exception:
            pass

    @staticmethod
    def _turn_injected(event: Any) -> bool:
        try:
            if event.get_extra("_bond_injected"):
                return True
        except Exception:
            pass
        return bool(getattr(event, "_bond_injected", False))

    def _sync_thresholds(self) -> None:
        """检测门槛配置变更并重置显示阶段（仅生效模式调用）。"""
        if self.store is None:
            return
        try:
            changes = sync_thresholds(self.store, self.settings, now=int(time.time()))
            if changes:
                logger.info(f"[bond] 门槛配置变更，已重置 {len(changes)} 名用户的显示阶段")
        except Exception as e:
            logger.warning(f"[bond] 门槛配置同步失败: {e}")

    # ==================== 注入辅助 ====================

    @staticmethod
    def _inject_fixed_protocol(req: Any, fixed_protocol: str) -> bool:
        if not fixed_protocol:
            return False
        current = getattr(req, "system_prompt", "") or ""
        if not isinstance(current, str):
            current = str(current)
        # 幂等：已包含固定说明则不重复追加
        if fixed_protocol in current:
            return False
        if current:
            sep = "\n" if current.endswith("\n") else "\n\n"
            req.system_prompt = current + sep + fixed_protocol
        else:
            req.system_prompt = fixed_protocol
        return True

    @staticmethod
    def _append_temp_part(req: Any, text: str) -> None:
        if not text:
            return
        part = TextPart(text=text).mark_as_temp()
        parts = getattr(req, "extra_user_content_parts", None)
        if parts is None:
            parts = []
            req.extra_user_content_parts = parts
        parts.append(part)

    def _prepare_dynamic(
        self, event: Any, settings: BondSettings, now: int
    ) -> dict[str, Any]:
        """读取本轮动态行所需的档案/近事，并构造动态行文本（不写库）。"""
        sender = str(event.get_sender_id() or "")
        user = None
        events: list[dict[str, Any]] = []
        if self.store is not None and sender:
            try:
                user = self.store.get_user(sender)
                if user is not None:
                    events = self.store.list_events(
                        sender,
                        limit=max(60, int(settings.events_keep)),
                        include_pinned=True,
                    )
            except Exception as e:
                logger.warning(f"[bond] 读取关系档案失败，按无档案注入动态行: {e}")
        # A1 全局心情：仅在 active 请求前更新（双轴情绪 + 本轮消息关键词信号；失败不阻断动态行）
        mood = None
        if self.store is not None and settings.mode == "active" and settings.mood_enabled:
            try:
                message_text = str(getattr(event, "message_str", "") or "")
                mood = ensure_mood(self.store, settings, now, message_text=message_text)
            except Exception as e:
                logger.warning(f"[bond] 全局心情更新失败，按无今日状态注入: {e}")
                mood = None
        # B2 同场多人：仅群聊 active；只对已有档案且有昵称者注入粗粒度行
        is_group = self._event_is_group(event)
        mention_lines: list[str] = []
        if (
            is_group
            and self.store is not None
            and settings.mention_context_enabled
        ):
            try:
                get_self = getattr(event, "get_self_id", None)
                self_id = str(get_self() or "") if callable(get_self) else ""
                mention_lines = build_mention_lines(
                    event,
                    self.store.get_user,
                    settings,
                    self_id=self_id,
                    sender_id=sender,
                )
            except Exception as e:
                logger.warning(f"[bond] 同场信息提取失败，已跳过同场行: {e}")
                mention_lines = []
        # 短期情绪余温：只读展示（写入发生在 active 判定后的 on_llm_response）
        residual = residual_view(user, now)
        text = build_dynamic_line(
            user,
            events,
            settings,
            now,
            is_group=is_group,
            mood=mood,
            mentions=mention_lines,
            residual=residual,
        )
        return {
            "sender": sender,
            "user": user,
            "events": events,
            "is_group": is_group,
            "now": now,
            "residual": residual,
            "text": text,
        }

    def _dynamic_for_event(self, event: Any, settings: BondSettings) -> str:
        return self._prepare_dynamic(event, settings, int(time.time()))["text"]

    def _mood_view(self, now: int | None = None) -> dict[str, Any] | None:
        """只读取今日状态（不写库）；异常时返回 None。"""
        if self.store is None:
            return None
        try:
            return peek_mood(
                self.store, self.settings, int(time.time() if now is None else now)
            )
        except Exception as e:
            logger.warning(f"[bond] 读取今日状态失败: {e}")
            return None

    @staticmethod
    def _mood_public(mood: dict[str, Any] | None) -> dict[str, Any] | None:
        """面板/展示用公开字段（不含内部 score）。"""
        if not mood or not str(mood.get("label") or "").strip():
            return None
        return {
            "label": str(mood.get("label") or ""),
            "day_key": str(mood.get("day_key") or ""),
        }

    # ==================== M3：在场累积 ====================

    def handle_passive_event(self, event: Any) -> bool:
        """在场累积入口（由 PassiveAccumulationFilter 调用；任何异常都吞掉）。"""
        try:
            settings = self.settings
            if settings.mode != "active":
                return False
            if getattr(event, "event_kind", "message") == "agent_wakeup":
                return False
            # 触发轮（@ / 唤醒词 / 私聊 / 引用 bot）不重复计，走判定回路
            if getattr(event, "is_at_or_wake_command", False):
                return False
            if not self._event_is_group(event):
                return False
            is_stopped = getattr(event, "is_stopped", None)
            if callable(is_stopped) and is_stopped():
                return False
            sender = str(event.get_sender_id() or "")
            if not sender:
                return False
            get_self = getattr(event, "get_self_id", None)
            self_id = (
                str(get_self() or "")
                if callable(get_self)
                else str(getattr(event, "self_id", "") or "")
            )
            if self_id and sender == self_id:
                return False
            if self.is_ignored(sender):
                return False
            if not self.is_event_allowed(event):
                return False
            if self.store is None:
                return False
            umo = str(getattr(event, "unified_msg_origin", "") or "")
            result = accumulate_passive(
                self.store, sender, settings, umo=umo, now=int(time.time())
            )
            return bool(result.get("applied", 0.0) > 0)
        except Exception as e:
            logger.warning(f"[bond] 在场累积处理异常: {e}")
            return False

    @filter.custom_filter(PassiveAccumulationFilter, False)
    @filter.event_message_type(filter.EventMessageType.ALL, priority=-100)
    async def on_passive_message(self, event: AstrMessageEvent):
        """被动在场监听外壳：过滤器恒 False，本 handler 不会被激活。"""
        return

    # ==================== M3：命令 ====================

    @filter.command("好感")
    async def cmd_bond_status(self, event: AstrMessageEvent):
        """自查关系：阶段、好感/亲密数值、态度、熟识（仅范围门内会话）。"""
        try:
            if getattr(event, "event_kind", "message") == "agent_wakeup":
                return
            if not self.is_event_allowed(event):
                return
            if self.store is None:
                yield event.plain_result("关系数据暂不可用，请稍后再试。")
                return
            uid = str(event.get_sender_id() or "")
            if not uid:
                return
            settings = self.settings
            user = self.store.get_user(uid)
            # 只读展示今日状态：不写 meta['global_mood']
            mood = self._mood_view()
            yield event.plain_result(
                format_self_view(user, settings, mood=mood)
            )
        except Exception as e:
            logger.warning(f"[bond] /好感 处理异常: {e}")

    @filter.command("好感帮助")
    async def cmd_bond_help(self, event: AstrMessageEvent):
        """简短命令帮助（范围门内可用；无管理员权限限制）。"""
        try:
            if getattr(event, "event_kind", "message") == "agent_wakeup":
                return
            if not self.is_event_allowed(event):
                return
            yield event.plain_result(COMMAND_HELP)
        except Exception as e:
            logger.warning(f"[bond] /好感帮助 处理异常: {e}")

    def _set_value_reply(self, event: Any, field: str, command: str, label: str) -> str:
        if self.store is None:
            return "关系数据库暂不可用，请稍后再试。"
        usage = f"用法：/{command} <@某人|QQ号> <数值>"
        uid, value_token, err = parse_command_target(event, command, need_value=True)
        if err or not uid or value_token is None:
            return f"参数错误：{err or '参数不足'}\n{usage}"
        try:
            value = parse_float(value_token)
        except ValueError as e:
            return f"参数错误：{e}\n{usage}"
        try:
            res = set_user_values(self.store, uid, self.settings, **{field: value})
        except Exception as e:
            logger.warning(f"[bond] /{command} 设置失败: {e}")
            return f"设置失败：{e}"
        user = res.get("user") or {}
        msg = (
            f"已设置 {uid} 的{label}为 {fmt_num(res.get(field) or 0)}"
            f"（当前：好感 {fmt_num(user.get('fav') or 0)}，"
            f"亲密 {fmt_num(user.get('intim') or 0)}）。"
        )
        if res.get("stage_changed"):
            msg += f"\n阶段：{res['stage_before']} → {res['stage_after']}"
        return msg

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("设置好感")
    async def cmd_set_fav(self, event: AstrMessageEvent):
        """管理员手动设置好感（-100~100）。"""
        yield event.plain_result(self._set_value_reply(event, "fav", "设置好感", "好感"))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("设置亲密")
    async def cmd_set_intim(self, event: AstrMessageEvent):
        """管理员手动设置亲密（0~100）。"""
        yield event.plain_result(self._set_value_reply(event, "intim", "设置亲密", "亲密"))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("重置关系")
    async def cmd_reset_relation(self, event: AstrMessageEvent):
        """管理员归零删除某人的关系档案。"""
        try:
            if self.store is None:
                yield event.plain_result("关系数据库暂不可用，请稍后再试。")
                return
            usage = "用法：/重置关系 <@某人|QQ号>"
            uid, _, err = parse_command_target(event, "重置关系", need_value=False)
            if err or not uid:
                yield event.plain_result(f"参数错误：{err or '缺少目标'}\n{usage}")
                return
            ok = self.store.delete_user(uid)
            if ok:
                yield event.plain_result(
                    f"已重置关系档案：{uid}（事件 / 判定台账 / 阶段记录一并清除）。"
                )
            else:
                yield event.plain_result(f"未找到 {uid} 的关系档案。")
        except Exception as e:
            logger.warning(f"[bond] /重置关系 处理异常: {e}")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("查看关系")
    async def cmd_view_relation(self, event: AstrMessageEvent):
        """管理员查看完整档案 + 事件流 + 阶段变更。"""
        try:
            if self.store is None:
                yield event.plain_result("关系数据库暂不可用，请稍后再试。")
                return
            usage = "用法：/查看关系 <@某人|QQ号>"
            uid, _, err = parse_command_target(event, "查看关系", need_value=False)
            if err or not uid:
                yield event.plain_result(f"参数错误：{err or '缺少目标'}\n{usage}")
                return
            user = self.store.get_user(uid)
            events = self.store.list_events(uid, limit=10) if user else []
            stage_logs = self.store.list_stage_log(uid, limit=10) if user else []
            decay_logs = self.store.list_decay_log(uid, limit=10) if user else []
            judgments = self.store.list_judgments(uid, limit=10) if user else []
            mood = self._mood_view()
            yield event.plain_result(
                format_admin_view(
                    user,
                    events,
                    stage_logs,
                    self.settings,
                    decay_logs=decay_logs,
                    judgments=judgments,
                    mood=mood,
                )
            )
        except Exception as e:
            logger.warning(f"[bond] /查看关系 处理异常: {e}")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("好感备份")
    async def cmd_backup(self, event: AstrMessageEvent):
        """管理员立即创建 SQLite 备份快照。"""
        try:
            if self.store is None:
                yield event.plain_result("关系数据库暂不可用，请稍后再试。")
                return
            meta = await self._create_backup_async("bond")
            yield event.plain_result(
                f"已创建备份：{meta.get('file')}（{meta.get('size')} 字节，"
                f"完整性 {meta.get('integrity_check')}，schema v{meta.get('schema_version')}）。"
            )
        except Exception as e:
            logger.warning(f"[bond] /好感备份 处理异常: {e}")
            yield event.plain_result(f"备份失败：{e}")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("好感恢复")
    async def cmd_restore(self, event: AstrMessageEvent):
        """管理员从 bond-*.db 快照恢复（恢复前自动生成 pre-restore 快照）。"""
        try:
            if self.store is None:
                yield event.plain_result("关系数据库暂不可用，请稍后再试。")
                return
            parts = extract_command_args(
                getattr(event, "message_str", "") or "", "好感恢复"
            )
            if not parts:
                yield event.plain_result("用法：/好感恢复 <备份文件名>")
                return
            res = await asyncio.to_thread(self.store.restore_backup, parts[0])
            yield event.plain_result(
                f"已恢复备份：{res.get('restored')}（恢复前已自动备份为 "
                f"{res.get('pre_restore')}，schema v{res.get('schema_version')}）。"
            )
        except Exception as e:
            logger.warning(f"[bond] /好感恢复 处理异常: {e}")
            yield event.plain_result(f"恢复失败：{e}")

    # ==================== M3：Web 面板 API ====================

    @staticmethod
    def _ok(data: Any) -> dict[str, Any]:
        return {"status": "ok", "data": data}

    @staticmethod
    def _err(message: str) -> dict[str, Any]:
        return {"status": "error", "message": str(message)}

    def register_routes(self) -> None:
        """显式注册面板接口（路由带插件名前缀；POST 载荷 Base64-URL 放路径段）。"""
        prefix = f"/{PLUGIN_NAME}"
        routes = [
            (f"{prefix}/stats/<days>", self.api_stats, ["GET"], "漂移统计与每日明细"),
            (f"{prefix}/users/<limit>", self.api_users, ["GET"], "用户列表"),
            (f"{prefix}/user/<user_id>", self.api_user, ["GET"], "单个用户档案"),
            (f"{prefix}/events/<limit>", self.api_events, ["GET"], "事件流"),
            (f"{prefix}/adjust/<path:payload>", self.api_adjust, ["POST"], "数值调整"),
            (f"{prefix}/update/<path:payload>", self.api_update, ["POST"], "编辑定位与印象"),
            (f"{prefix}/delete_event/<path:payload>", self.api_delete_event, ["POST"], "删除单条近事"),
            (f"{prefix}/pin_event/<path:payload>", self.api_pin_event, ["POST"], "置顶/取消置顶近事"),
            (f"{prefix}/reset/<path:payload>", self.api_reset, ["POST"], "重置关系档案"),
            (f"{prefix}/backups/<limit>", self.api_backups, ["GET"], "备份快照列表"),
            (f"{prefix}/backup_create/<path:payload>", self.api_backup_create, ["POST"], "创建备份快照"),
            (f"{prefix}/backup_restore/<path:payload>", self.api_backup_restore, ["POST"], "恢复备份快照"),
            (f"{prefix}/config", self.api_config_get, ["GET"], "读取插件配置（敏感项脱敏）"),
            (f"{prefix}/config_save", self.api_config_save, ["POST"], "保存插件配置（JSON body，即时生效）"),
            (f"{prefix}/config_save/<path:payload>", self.api_config_save, ["POST"], "保存插件配置（Base64 载荷兼容）"),
            (f"{prefix}/mood", self.api_mood, ["GET"], "全局心情只读快照"),
            (f"{prefix}/preview", self.api_preview, ["POST"], "本轮注入预览（只读，JSON body）"),
            (f"{prefix}/preview/<path:payload>", self.api_preview, ["POST"], "本轮注入预览（Base64 载荷兼容）"),
        ]
        for route, handler, methods, desc in routes:
            self.context.register_web_api(route, handler, methods, desc)

    @staticmethod
    def _decode_payload(payload: str) -> dict[str, Any]:
        raw = str(payload or "")
        if raw.startswith("%7B") or raw.startswith("%7b"):
            raw = urllib.parse.unquote(raw)
        if not raw.startswith("{"):
            padded = raw + "=" * (-len(raw) % 4)
            raw = base64.urlsafe_b64decode(padded.encode()).decode("utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("载荷必须是 JSON 对象")
        return data

    async def api_stats(self, days: str = "7", **kwargs: Any) -> dict[str, Any]:
        try:
            if self.store is None:
                return self._err("存储未初始化")
            data = self.store.stats(int(days))
            data["mood"] = self._mood_public(self._mood_view())
            return self._ok(data)
        except Exception as e:
            return self._err(str(e))

    _USERS_MAX_LIMIT = 1000

    def _request_query_param(self, name: str, default: str = "") -> str:
        """读取当前插件 Web 请求的 query 参数（无请求上下文时返回 default）。"""
        if _web_request is None:
            return default
        try:
            value = _web_request.query.get(name, None)
        except Exception:
            return default
        return default if value is None else str(value)

    async def api_users(
        self, limit: str = "300", query: str = "", offset: str = "0", **kwargs: Any
    ) -> dict[str, Any]:
        try:
            if self.store is None:
                return self._err("存储未初始化")
            q_req = self._request_query_param("query", "")
            q = (q_req if q_req else str(query or "")).strip()[:100]
            off_req = self._request_query_param("offset", "")
            raw_off = off_req if off_req.strip() else str(offset or "0")
            try:
                off = max(0, int(raw_off))
            except (TypeError, ValueError):
                off = 0
            try:
                lim = int(limit)
            except (TypeError, ValueError):
                lim = 300
            lim = max(1, min(self._USERS_MAX_LIMIT, lim))
            return self._ok(
                {
                    "users": self.store.list_users_filtered(q, lim, offset=off),
                    "total": self.store.count_users_filtered(q),
                    "limit": lim,
                    "offset": off,
                    "query": q,
                    "mood": self._mood_public(self._mood_view()),
                    "stage_order": list(self.settings.stage_names),
                    "im_max_chars": int(self.settings.im_max_chars),
                }
            )
        except Exception as e:
            return self._err(str(e))

    async def api_user(self, user_id: str = "", **kwargs: Any) -> dict[str, Any]:
        try:
            if self.store is None:
                return self._err("存储未初始化")
            uid = parse_user_id(urllib.parse.unquote(str(user_id or "")))
            user = self.store.get_user(uid)
            if user is None:
                return self._err("未找到该用户的档案")
            settings = self.settings
            return self._ok(
                {
                    "user": user,
                    "attitude": anchor_phrase(
                        float(user.get("fav") or 0), settings.attitude_anchors
                    ),
                    "familiarity": anchor_phrase(
                        float(user.get("intim") or 0), settings.familiarity_anchors
                    ),
                    "events": self.store.list_events(uid, limit=30, include_pinned=True),
                    "stage_log": self.store.list_stage_log(uid, limit=30),
                    "judgments": self.store.list_judgments(uid, limit=30),
                    "decays": self.store.list_decay_log(uid, limit=30),
                    "residual": residual_view(user, int(time.time())),
                }
            )
        except Exception as e:
            return self._err(str(e))

    async def api_events(self, limit: str = "100", **kwargs: Any) -> dict[str, Any]:
        try:
            if self.store is None:
                return self._err("存储未初始化")
            return self._ok({"events": self.store.recent_events(limit=int(limit))})
        except Exception as e:
            return self._err(str(e))

    async def api_adjust(self, payload: str = "", **kwargs: Any) -> dict[str, Any]:
        try:
            if self.store is None:
                return self._err("存储未初始化")
            data = self._decode_payload(payload)
            uid = parse_user_id(str(data.get("user_id") or ""))
            fav = (
                parse_float(data.get("fav"))
                if data.get("fav") not in (None, "")
                else None
            )
            intim = (
                parse_float(data.get("intim"))
                if data.get("intim") not in (None, "")
                else None
            )
            if fav is None and intim is None:
                return self._err("至少提供好感或亲密之一")
            res = set_user_values(
                self.store, uid, self.settings, fav=fav, intim=intim
            )
            return self._ok(res)
        except Exception as e:
            return self._err(str(e))

    async def api_update(self, payload: str = "", **kwargs: Any) -> dict[str, Any]:
        """编辑关系定位（≤12 字）与印象（≤im_max_chars）；重置人工刷新计数。"""
        try:
            if self.store is None:
                return self._err("存储未初始化")
            data = self._decode_payload(payload)
            uid = str(data.get("user_id") or "")
            fields: dict[str, Any] = {}
            if data.get("impression") is not None:
                fields["impression"] = data.get("impression")
            if data.get("relation_label") is not None:
                fields["relation_label"] = data.get("relation_label")
            if not fields:
                return self._err("至少提供 impression 或 relation_label 之一")
            res = update_user_profile(
                self.store, uid, settings=self.settings, **fields
            )
            return self._ok(res)
        except Exception as e:
            return self._err(str(e))

    async def api_delete_event(self, payload: str = "", **kwargs: Any) -> dict[str, Any]:
        """删除某用户单条近事；关键近事（重要/置顶）删除后自动置 im_pending，下一轮重写印象。"""
        try:
            if self.store is None:
                return self._err("存储未初始化")
            data = self._decode_payload(payload)
            uid = parse_user_id(str(data.get("user_id") or ""))
            if "event_id" not in data:
                return self._err("缺少事件 ID event_id")
            eid = data.get("event_id")
            if isinstance(eid, bool):
                return self._err("事件 ID 必须是正整数")
            try:
                event_id = int(str(eid).strip())
            except (TypeError, ValueError):
                return self._err("事件 ID 必须是正整数")
            if event_id <= 0:
                return self._err("事件 ID 必须是正整数")
            res = self.store.delete_event_with_info(uid, event_id)
            return self._ok(
                {
                    "deleted": bool(res["deleted"]),
                    "user_id": uid,
                    "event_id": event_id,
                    "key_event": bool(res["key_event"]),
                    "im_pending_set": bool(res["im_pending_set"]),
                }
            )
        except Exception as e:
            return self._err(str(e))

    async def api_pin_event(self, payload: str = "", **kwargs: Any) -> dict[str, Any]:
        """置顶 / 取消置顶某条近事（置顶事件不随滚动消失且优先进入注入）。"""
        try:
            if self.store is None:
                return self._err("存储未初始化")
            data = self._decode_payload(payload)
            uid = parse_user_id(str(data.get("user_id") or ""))
            if "event_id" not in data:
                return self._err("缺少事件 ID event_id")
            pinned = data.get("pinned", True)
            if not isinstance(pinned, bool):
                return self._err("pinned 必须是 true/false")
            ev = self.store.set_event_pinned(uid, data.get("event_id"), pinned)
            if ev is None:
                return self._err("未找到该用户的这条近事")
            return self._ok({"user_id": uid, "event": ev, "pinned": pinned})
        except Exception as e:
            return self._err(str(e))

    async def api_reset(self, payload: str = "", **kwargs: Any) -> dict[str, Any]:
        try:
            if self.store is None:
                return self._err("存储未初始化")
            data = self._decode_payload(payload)
            uid = parse_user_id(str(data.get("user_id") or ""))
            return self._ok({"reset": self.store.delete_user(uid), "user_id": uid})
        except Exception as e:
            return self._err(str(e))

    # ==================== V2-M0：备份面板 API ====================

    async def api_backups(self, limit: str = "50", **kwargs: Any) -> dict[str, Any]:
        try:
            if self.store is None:
                return self._err("存储未初始化")
            return self._ok({"backups": self.store.list_backups(int(limit))})
        except Exception as e:
            return self._err(str(e))

    async def api_backup_create(self, payload: str = "", **kwargs: Any) -> dict[str, Any]:
        try:
            if self.store is None:
                return self._err("存储未初始化")
            if str(payload or "").strip():
                self._decode_payload(payload)
            meta = await self._create_backup_async("bond")
            return self._ok(meta)
        except Exception as e:
            return self._err(str(e))

    async def api_backup_restore(self, payload: str = "", **kwargs: Any) -> dict[str, Any]:
        try:
            if self.store is None:
                return self._err("存储未初始化")
            data = self._decode_payload(payload)
            name = str(data.get("file") or data.get("filename") or "").strip()
            if not name:
                return self._err("缺少备份文件名 file")
            res = await asyncio.to_thread(self.store.restore_backup, name)
            return self._ok(res)
        except Exception as e:
            return self._err(str(e))

    # ==================== 面板：插件配置 / 全局心情（只读） ====================

    @staticmethod
    def _config_schema() -> dict[str, Any]:
        return load_config_schema(SCHEMA_PATH)

    async def _post_json_body(self, payload: str = "") -> dict[str, Any]:
        """读取 POST JSON body；无请求上下文或空 body 时回退到路径段 Base64 载荷。"""
        if _web_request is not None:
            try:
                method = str(getattr(_web_request, "method", "") or "").upper()
                if method == "POST":
                    body = await _web_request.json(None)
                    if isinstance(body, dict) and body:
                        return body
            except Exception:
                pass
        raw = str(payload or "").strip()
        if raw:
            return self._decode_payload(raw)
        return {}

    async def api_config_get(self, **kwargs: Any) -> dict[str, Any]:
        """读取全部配置项：schema 分组 + 当前值（livingmemory_recall_grant 只给是否已设置）。"""
        try:
            return self._ok(build_config_view(self._config_schema(), self.config))
        except Exception as e:
            return self._err(str(e))

    async def api_config_save(self, payload: str = "", **kwargs: Any) -> dict[str, Any]:
        """校验并保存配置（即时生效）；支持 JSON body 或 Base64 路径载荷。"""
        try:
            data = await self._post_json_body(payload)
            if not isinstance(data, dict) or not data:
                return self._err("缺少请求数据（需要含 updates / reset 的 JSON）")
            updates = data.get("updates") if isinstance(data.get("updates"), dict) else {}
            reset = data.get("reset") if isinstance(data.get("reset"), list) else None
            res = apply_config_updates(
                self.config, self._config_schema(), updates=updates, reset_keys=reset
            )
            if not res.get("ok"):
                errors = res.get("errors") or {}
                msg = "；".join(
                    str(v) if k == "updates" else f"{k}：{v}" for k, v in errors.items()
                )
                return self._err(msg or "配置校验失败")
            return self._ok(
                {
                    "saved": res.get("saved", []),
                    "warnings": res.get("warnings", []),
                    "applied": True,
                }
            )
        except Exception as e:
            return self._err(str(e))

    async def api_mood(self, **kwargs: Any) -> dict[str, Any]:
        """全局心情只读快照（不写库、不返回任何消息文本）。"""
        try:
            return self._ok(mood_snapshot(self.store, self.settings))
        except Exception as e:
            return self._err(str(e))

    async def api_preview(self, payload: str = "", **kwargs: Any) -> dict[str, Any]:
        """本轮注入预览（只读）：固定说明 + 本轮动态行 + 格式提醒；不写库、不调用模型。"""
        try:
            if self.store is None:
                return self._err("存储未初始化")
            data = await self._post_json_body(payload)
            if not isinstance(data, dict) or not data:
                return self._err("缺少请求数据（需要含 user_id 的 JSON）")
            uid = parse_user_id(str(data.get("user_id") or ""))
            message = str(data.get("message") or "")[:500]
            scope = str(data.get("scope") or "group").strip().lower()
            is_group = scope != "private"
            settings = self.settings
            now = int(time.time())
            policy = policy_for(settings.mode)
            user = self.store.get_user(uid)
            events = (
                self.store.list_events(
                    uid,
                    limit=max(60, int(settings.events_keep)),
                    include_pinned=True,
                )
                if user is not None
                else []
            )
            # 只读今日状态（peek 不写库；非 active 或心情关闭时为 None）
            mood = peek_mood(self.store, settings, now) if settings.mood_enabled else None
            residual = residual_view(user, now)
            mention_lines: list[str] = []
            mentions_raw = data.get("mentions")
            if (
                is_group
                and settings.mention_context_enabled
                and isinstance(mentions_raw, list)
            ):
                targets: list[MentionTarget] = []
                for item in mentions_raw[:10]:
                    if not isinstance(item, dict):
                        continue
                    qq = str(item.get("qq") or "").strip()
                    nick = str(item.get("nickname") or "").strip()
                    if qq.isdigit() and nick:
                        targets.append(MentionTarget(qq=qq, nickname=nick, source="at"))
                entries = select_mention_entries(targets, self.store.get_user, settings)
                mention_lines = format_mention_lines(entries, settings)
            dynamic = ""
            if policy.inject_dynamic:
                dynamic = build_dynamic_line(
                    user,
                    events,
                    settings,
                    now,
                    is_group=is_group,
                    mood=mood,
                    mentions=mention_lines,
                    residual=residual,
                )
            fixed = settings.fixed_protocol if policy.inject_fixed else ""
            reminder = FORMAT_REMINDER if policy.inject_fixed else ""
            fixed_tokens = estimate_tokens(fixed) if fixed else 0
            dynamic_tokens = estimate_tokens(dynamic) if dynamic else 0
            reminder_tokens = estimate_tokens(reminder) if reminder else 0
            notes: list[str] = []
            if user is None:
                notes.append("该用户尚无档案：按初始阶段/默认数值预览（实际对话中首次判定才会建档）")
            if policy.inject_dynamic:
                notes.append("今日状态按当前已存/当日基线显示，不模拟本轮消息关键词对全局心情的更新")
                if settings.livingmemory_recall_enabled and is_group:
                    notes.append("【旧忆】需在群聊印象更新轮由 livingmemory 服务实时返回，预览不调用该服务")
            if not policy.inject_fixed and not policy.inject_dynamic:
                notes.append("当前 mode=off：本轮不注入固定说明与动态行")
            notes.append("预览只读：不写库、不调用模型、不改动任何状态")
            return self._ok(
                {
                    "user_id": uid,
                    "exists": user is not None,
                    "mode": normalize_mode(settings.mode),
                    "scope": "group" if is_group else "private",
                    "message": message,
                    "inject_fixed": bool(policy.inject_fixed),
                    "inject_dynamic": bool(policy.inject_dynamic),
                    "fixed_protocol": fixed,
                    "reminder": reminder,
                    "dynamic": dynamic,
                    "mood": self._mood_public(mood),
                    "residual": residual,
                    "tokens": {
                        "fixed": fixed_tokens,
                        "dynamic": dynamic_tokens,
                        "reminder": reminder_tokens,
                        "total": fixed_tokens + dynamic_tokens + reminder_tokens,
                    },
                    "tail_budget": int(settings.tail_budget),
                    "notes": notes,
                }
            )
        except Exception as e:
            return self._err(str(e))

    # ==================== 钩子：请求（固定说明 + 动态行） ====================

    @filter.on_llm_request(priority=-10)
    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest):
        try:
            settings = self.settings
            if settings.mode == "off":
                return
            if not self.is_event_allowed(event):
                return

            # J1 身份断言观察：只统计请求上下文中“自称 AI/人工智能/语言模型”类断言
            # （每请求最多计 1 次；不落原文、不改写请求或历史；任何异常不影响注入）
            if self.store is not None:
                try:
                    hit = request_has_identity_assertion(req)
                    self.store.record_identity_scan(hit, now=int(time.time()))
                except Exception as e:
                    logger.warning(f"[bond] 身份断言计数失败，已跳过: {e}")

            policy = policy_for(settings.mode)
            if settings.mode == "active":
                self._sync_thresholds()
            if policy.inject_fixed or policy.inject_dynamic:
                # 在途保护：一旦本轮注入了协议，即便响应到达前模式/范围门发生变化也必须剥离
                self._mark_turn_injected(event)
            if policy.inject_fixed:
                self._inject_fixed_protocol(req, settings.fixed_protocol)
            if policy.inject_dynamic:
                ctx = self._prepare_dynamic(event, settings, int(time.time()))
                self._append_temp_part(req, ctx["text"])
                # C1 livingmemory 只读召回：仅 active 群聊印象更新轮，独立临时 part
                if should_recall(settings, ctx["user"], is_group=ctx["is_group"]):
                    old_memory = None
                    try:
                        old_memory = await recall_old_memories(
                            self.context,
                            settings,
                            event=event,
                            user=ctx["user"],
                            events=ctx["events"],
                            is_group=ctx["is_group"],
                            now=ctx["now"],
                            logger=logger,
                            warn_state=self._lm_warn_state,
                        )
                    except Exception as e:
                        # 不输出异常消息内容，避免任何潜在敏感信息进入日志
                        logger.warning(
                            f"[bond] livingmemory 召回调用异常（{type(e).__name__}），本轮跳过"
                        )
                        old_memory = None
                    if old_memory:
                        self._append_temp_part(req, old_memory)
                        # 成功观测：只记条数/字数（脱敏），不含原文、查询词与凭证
                        try:
                            info = summarize_recalled(old_memory)
                            logger.info(
                                f"[bond] 旧忆注入：{info['items']} 条 / {info['chars']} 字"
                            )
                        except Exception:
                            pass
            if policy.inject_fixed:
                # M4：每轮尾部临时格式提醒（不落盘；抑制多轮历史剥离后的漏标与 im 漏写）
                self._append_temp_part(req, FORMAT_REMINDER)
        except Exception as e:
            logger.warning(f"[bond] on_llm_request 处理异常，已跳过注入: {e}")

    # ==================== 钩子：响应（主剥离点 + 落库判定） ====================

    @filter.on_llm_response(priority=50)
    async def on_llm_response(self, event: AstrMessageEvent, response: Any):
        try:
            settings = self.settings
            injected = self._turn_injected(event)
            allowed = settings.mode != "off" and self.is_event_allowed(event)
            if not allowed and not injected:
                return

            # 只解析、不剥离：让 AstrBot 写入会话历史的 assistant 原文保留标注供模型模仿，
            # 发送前由 on_decorating_result 统一剥离（防泄漏，且标注不进入用户消息）
            parsed = parse_response_tag(response)
            try:
                if tag_residue_detected(response_plain_text(response)):
                    logger.warning(
                        "[bond] 回复中检测到疑似未清理的标注残片（发送前将再次尝试剥离）"
                    )
            except Exception:
                pass
            if not allowed:
                logger.warning(
                    "[bond] 本轮在注入后模式或范围门发生变化：跳过判定（标注将在发送前剥离）"
                )
                return
            if self._turn_processed(event):
                # 同一事件重复触发响应钩子：仍做剥离防泄漏，但只记一次台账
                return
            self._mark_turn_processed(event)

            if settings.mode == "active":
                self._sync_thresholds()

            if self.store is None:
                logger.error("[bond] 数据库未就绪，本轮仅剥离标注，未记台账")
                return

            sender = str(event.get_sender_id() or "")
            if not sender:
                return
            ts = int(time.time())
            res = process_judgment(
                self.store,
                sender,
                umo=str(getattr(event, "unified_msg_origin", "") or ""),
                scope=self._event_scope(event),
                mode=settings.mode,
                parsed=parsed,
                settings=settings,
                now=ts,
            )
            # A1 全局心情：active 判定结果轻度联动（observe/off 不写）
            if settings.mode == "active" and settings.mood_enabled and isinstance(res, dict):
                try:
                    apply_judgment_mood(
                        self.store,
                        settings,
                        now=ts,
                        fav_applied=float(res.get("fav_applied") or 0),
                        int_applied=float(res.get("int_applied") or 0),
                        fav_raw=float(res.get("fav_raw") or 0),
                    )
                except Exception as e:
                    logger.warning(f"[bond] 全局心情判定联动失败，已跳过: {e}")
            # 短期情绪余温：active 判定结果更新（不快 / 和好暖意；不拒回、不改全局心情）
            if settings.mode == "active" and isinstance(res, dict):
                try:
                    apply_judgment_residual(
                        self.store,
                        settings,
                        user_id=sender,
                        now=ts,
                        fav_applied=float(res.get("fav_applied") or 0),
                        fav_raw=float(res.get("fav_raw") or 0),
                    )
                except Exception as e:
                    logger.warning(f"[bond] 短期情绪余温更新失败，已跳过: {e}")
            # 方案 2：主回复漏标时，后台用辅助 LLM 补判（只补当前轮，不阻塞发送）
            judgment_id = res.get("judgment_id") if isinstance(res, dict) else None
            if (
                parsed is None
                and settings.mode == "active"
                and bool(getattr(settings, "fallback_judge_enabled", False))
                and judgment_id
                and self.store is not None
            ):
                prev = self.store.get_user(sender)
                self._schedule_fallback_judge(
                    user_id=sender,
                    user_message=self._event_message_text(event),
                    reply_text=str(getattr(response, "completion_text", "") or ""),
                    umo=str(getattr(event, "unified_msg_origin", "") or ""),
                    scope=self._event_scope(event),
                    judgment_id=int(judgment_id),
                    ts=ts,
                    prev_last_judged=(prev.get("last_judged_at") if prev else None),
                )
        except Exception as e:
            logger.error(f"[bond] on_llm_response 处理异常: {e}")

    # ==================== 方案 2：漏标补判（辅助 LLM 后台） ====================

    def _warn_fallback(self, key: str, message: str) -> None:
        """补判失败告警节流：同一原因 10 分钟最多一次（不含消息/回复原文）。"""
        now = int(time.time())
        last = self._fallback_warn_state.get(key)
        if last is not None and now - int(last) < 600:
            return
        self._fallback_warn_state[key] = float(now)
        logger.warning(message)

    def _schedule_fallback_judge(self, **kwargs: Any) -> None:
        try:
            task = asyncio.create_task(self._run_fallback_judge(**kwargs))
        except Exception:
            return
        self._fallback_tasks.add(task)
        task.add_done_callback(self._fallback_tasks.discard)

    def _fallback_quota_take(self, user_id: str, ts: int) -> bool:
        """补判每日配额（按自然日）：每用户与全局分别封顶；超限返回 False 且不调用模型。"""
        day = time.strftime("%Y-%m-%d", time.localtime(int(ts)))
        if day != self._fallback_day:
            self._fallback_day = day
            self._fallback_day_global = 0
            self._fallback_day_user = {}
        if self._fallback_day_global >= MAX_FALLBACK_GLOBAL_PER_DAY:
            return False
        if self._fallback_day_user.get(user_id, 0) >= MAX_FALLBACK_PER_USER_PER_DAY:
            return False
        self._fallback_day_global += 1
        self._fallback_day_user[user_id] = self._fallback_day_user.get(user_id, 0) + 1
        return True

    async def _run_fallback_judge(
        self,
        *,
        user_id: str,
        user_message: str,
        reply_text: str,
        umo: str,
        scope: str,
        judgment_id: int,
        ts: int,
        prev_last_judged: Any,
    ) -> None:
        lock = self._fallback_locks.setdefault(user_id, asyncio.Lock())
        async with lock:
            try:
                if not str(user_message or "").strip() or not str(reply_text or "").strip():
                    return
                if not self._fallback_quota_take(user_id, ts):
                    self._warn_fallback(
                        "quota", "[bond] 漏标补判已达每日上限，本轮保持漏标"
                    )
                    return
                getter = getattr(self.context, "get_using_provider", None)
                if not callable(getter):
                    self._warn_fallback(
                        "provider", "[bond] 漏标补判无可用 provider，本轮保持漏标"
                    )
                    return
                provider = getter(umo or None)
                if inspect.isawaitable(provider):
                    provider = await provider
                if provider is None:
                    self._warn_fallback(
                        "provider", "[bond] 漏标补判无可用 provider，本轮保持漏标"
                    )
                    return
                if self._fallback_sem is None:
                    self._fallback_sem = asyncio.Semaphore(MAX_CONCURRENT_FALLBACK)
                async with self._fallback_sem:
                    tag = await judge_with_provider(
                        provider, user_message, reply_text, timeout=FALLBACK_TIMEOUT
                    )
                if tag is None:
                    self._warn_fallback(
                        "invalid",
                        "[bond] 漏标补判未得到有效判定（超时/异常/格式非法），本轮保持漏标",
                    )
                    return
                if self.store is None:
                    return
                settings = self.settings
                if settings.mode != "active" or not bool(
                    getattr(settings, "fallback_judge_enabled", False)
                ):
                    return
                cur = self.store.get_user(user_id)
                cur_last = cur.get("last_judged_at") if cur else None
                if cur_last != prev_last_judged:
                    return  # 期间已有新判定，放弃补判避免乱序
                res = process_fallback_judgment(
                    self.store,
                    user_id,
                    judgment_id=judgment_id,
                    umo=umo,
                    scope=scope,
                    parsed=tag,
                    settings=settings,
                    now=ts,
                )
                if not res:
                    return
                if settings.mood_enabled:
                    try:
                        apply_judgment_mood(
                            self.store,
                            settings,
                            now=ts,
                            fav_applied=float(res.get("fav_applied") or 0),
                            int_applied=float(res.get("int_applied") or 0),
                            fav_raw=float(res.get("fav_raw") or 0),
                        )
                    except Exception as e:
                        logger.warning(f"[bond] 漏标补判·心情联动失败，已跳过: {e}")
                try:
                    apply_judgment_residual(
                        self.store,
                        settings,
                        user_id=user_id,
                        now=ts,
                        fav_applied=float(res.get("fav_applied") or 0),
                        fav_raw=float(res.get("fav_raw") or 0),
                    )
                except Exception as e:
                    logger.warning(f"[bond] 漏标补判·余温更新失败，已跳过: {e}")
                logger.info(
                    f"[bond] 漏标补判：fav {tag.fav:+d}/int {tag.intim:+d}"
                    f"（judgment_id={judgment_id}）"
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"[bond] 漏标补判异常（{type(e).__name__}），本轮保持漏标")

    # ==================== 钩子：发送前末行兜底 ====================

    @filter.on_decorating_result(priority=20)
    async def on_decorating_result(self, event: AstrMessageEvent):
        try:
            settings = self.settings
            injected = self._turn_injected(event)
            allowed = settings.mode != "off" and self.is_event_allowed(event)
            if not allowed and not injected:
                return
            result = event.get_result() if hasattr(event, "get_result") else None
            if result is None:
                return
            chain = getattr(result, "chain", None)
            if not isinstance(chain, list) or not chain:
                return
            _tag, changed = strip_chain_tags(chain)
            if changed:
                logger.debug("[bond] 发送前已剥离回复中的标注")
            try:
                remaining = "\n".join(
                    str(getattr(comp, "text", ""))
                    for comp in chain
                    if comp.__class__.__name__ == "Plain"
                )
                if tag_residue_detected(remaining):
                    logger.warning(
                        "[bond] 发送前仍检测到疑似标注残片（已在崩溃保护内，请检查模型输出格式）"
                    )
            except Exception:
                pass
        except Exception as e:
            logger.warning(f"[bond] on_decorating_result 兜底异常: {e}")
