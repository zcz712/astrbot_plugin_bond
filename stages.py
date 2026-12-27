"""阶段规则：晋级、7 天滞迟降级、fav<0 冻结、门槛变更重置。

零 astrbot 依赖，全部为纯函数 / 只依赖 Store 的小工具。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any

from .settings import BondSettings, threshold_signature

_META_THRESHOLD_SIG = "threshold_signature"


@dataclass(frozen=True)
class StageChange:
    from_stage: str
    to_stage: str
    reason: str


@dataclass(frozen=True)
class StageDecision:
    stage: str
    below_since: int | None
    change: StageChange | None = None


def stage_index(settings: BondSettings) -> dict[str, int]:
    return {name: i for i, name in enumerate(settings.stage_names)}


def eligible_stage(fav: float, intim: float, settings: BondSettings) -> str:
    """同时满足双门槛的最高阶段；都不满足时为初始阶段。"""
    eligible = settings.base_stage
    for th in settings.thresholds:
        if fav >= th.fav and intim >= th.intim:
            eligible = th.name
    return eligible


def advance_stage(
    current_stage: str,
    fav: float,
    intim: float,
    below_since: int | None,
    now: int,
    settings: BondSettings,
) -> StageDecision:
    """按 PLAN §6 计算本轮之后显示阶段与迟滞计时器。

    - 可升阶段高于当前且 fav>=0：立即晋级；
    - fav<0：不晋级、不降级，也不累计降级计时（回到 fav>=0 后重新起算 7 天）；
    - 当前阶段为初始阶段：不降级；
    - 当前阶段好感低于门槛-buffer 或亲密低于门槛-buffer：开始/继续计时，
      连续满 demotion_delay_days 天后降到当前可升阶段；恢复则清零。
    """
    index = stage_index(settings)
    base = settings.base_stage
    if current_stage not in index:
        current_stage = base
    threshold_map = {th.name: th for th in settings.thresholds}
    eligible = eligible_stage(fav, intim, settings)

    # 晋级（fav<0 期间冻结）
    if fav >= 0 and index[eligible] > index[current_stage]:
        return StageDecision(
            stage=eligible,
            below_since=None,
            change=StageChange(current_stage, eligible, "晋级"),
        )

    # 初始阶段没有更低阶段可降
    if current_stage == base:
        return StageDecision(stage=base, below_since=None)

    th = threshold_map.get(current_stage)
    if th is None:
        # 当前阶段不在当前门槛表里（通常由门槛变更重置处理）；保守回退到可升阶段
        if eligible != current_stage:
            return StageDecision(
                stage=eligible,
                below_since=None,
                change=StageChange(current_stage, eligible, "门槛变更"),
            )
        return StageDecision(stage=current_stage, below_since=None)

    buffer_value = max(0.0, float(settings.stage_buffer))
    unsatisfied = (fav < th.fav - buffer_value) or (
        intim < th.intim - buffer_value
    )

    if not unsatisfied:
        # 条件恢复：迟滞计时清零
        return StageDecision(stage=current_stage, below_since=None)

    # fav < 0：不降级，也不累计降级计时（A2：冷淡只由态度承载；回到非负后重新起算 7 天）
    if fav < 0:
        return StageDecision(stage=current_stage, below_since=None)

    since = below_since if below_since is not None else int(now)
    delay_seconds = max(0.0, float(settings.demotion_delay_days)) * 86400.0
    if now - since >= delay_seconds:
        if index[eligible] < index[current_stage]:
            return StageDecision(
                stage=eligible,
                below_since=None,
                change=StageChange(current_stage, eligible, "降级"),
            )
    return StageDecision(stage=current_stage, below_since=since)


def sync_thresholds(
    store: Any, settings: BondSettings, now: int | None = None
) -> list[tuple[str, str, str]]:
    """检测门槛配置变更；变更时显示阶段重置为当前可升阶段并记 stage_log。

    - fav >= 0 的用户按新门槛重算；
    - fav < 0 的用户冻结原阶段（B2），不因配置变更被降级；
    返回 [(user_id, from_stage, to_stage), ...]（只含实际发生变化的用户）。
    """
    ts = int(time.time() if now is None else now)
    signature = threshold_signature(settings)
    previous = store.get_meta(_META_THRESHOLD_SIG)
    if previous == signature:
        return []
    # 首次运行没有基线时同样执行一次归位（新库无档案，不产生实际变化）
    changes: list[tuple[str, str, str]] = []
    valid_stages = set(settings.stage_names)
    for user in store.list_users():
        old = str(user.get("stage_shown") or settings.base_stage)
        fav = float(user.get("fav") or 0)
        intim = float(user.get("intim") or 0)
        if fav < 0 and old in valid_stages:
            # B2：负好感用户冻结原阶段，不因配置校准而被降级（等 fav>=0 后按正常迟滞走）
            if user.get("below_since") is not None:
                store.update_user(user["user_id"], below_since=None, now=ts)
            continue
        new = eligible_stage(fav, intim, settings)
        if new == old and user.get("below_since") is None:
            continue
        store.update_user(
            user["user_id"],
            stage_shown=new,
            below_since=None,
            now=ts,
        )
        if new != old:
            store.add_stage_log(
                user["user_id"],
                old,
                new,
                fav=fav,
                intim=intim,
                reason="门槛变更",
                created_at=ts,
            )
            changes.append((user["user_id"], old, new))
    store.set_meta(_META_THRESHOLD_SIG, signature)
    return changes


def decode_meta_signature(store: Any) -> dict | None:
    """读取上次门槛签名（调试/测试辅助）。"""
    raw = store.get_meta(_META_THRESHOLD_SIG)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None
