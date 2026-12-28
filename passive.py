"""在场累积：白名单范围内、未触发 bot 的群消息带来的亲密缓慢累积。

PLAN §7：
- 范围内会话与用户、发送者不是 bot 自身、不是触发轮；
- 更新 last_seen_at；亲密每条 +0.25，受「在场每天最多 1」与「亲密每天最多 4」约束；
- 不产生事件、不调模型、不注入。
- 只在生效模式（active）下改动状态（§9：关/观察不改状态）。

纯逻辑函数 `accumulate_passive` 零 astrbot 依赖，过滤器外壳在 main.py。
"""

from __future__ import annotations

import time
from typing import Any

from .settings import BondSettings
from .stages import advance_stage

INTIM_LIMIT = 100.0


def accumulate_passive(
    store: Any,
    user_id: str,
    settings: BondSettings,
    *,
    umo: str = "",
    now: int | float | None = None,
) -> dict[str, Any]:
    """给一条在场消息记账，返回摘要（不改动 fav、不写事件、不写判定台账）。

    跨日先清零当日预算；同一用户在同一秒多条消息由调用方串行触发（同步 DB）。
    """
    with store.write_tx():
        ts = int(time.time() if now is None else now)
        day_key = time.strftime("%Y-%m-%d", time.localtime(ts))
        user = store.get_user(user_id)
        created = False
        if user is None:
            user = store.ensure_user(
                user_id,
                now=ts,
                stage=settings.base_stage,
                fav=settings.initial_fav,
                intim=settings.initial_intim,
            )
            created = True

        updates: dict[str, Any] = {}
        if user.get("day_key") != day_key:
            updates.update(
                day_key=day_key,
                fav_up_today=0.0,
                fav_down_today=0.0,
                intim_today=0.0,
                passive_today=0.0,
                intim_down_today=0.0,
            )
            user = {**user, **updates}

        fav_now = float(user.get("fav") or 0)
        intim_now = float(user.get("intim") or 0)
        passive_today = float(user.get("passive_today") or 0)
        intim_today = float(user.get("intim_today") or 0)

        per_msg = max(0.0, float(settings.passive_per_msg))
        passive_cap = max(0.0, float(settings.passive_daily_cap))
        allowance = max(
            0.0,
            min(
                passive_cap - passive_today,
                float(settings.intim_daily) - intim_today,
                INTIM_LIMIT - intim_now,
            ),
        )
        applied = min(per_msg, allowance) if per_msg > 0 else 0.0
        new_intim = intim_now + applied
        stage_before = str(user.get("stage_shown") or settings.base_stage)
        decision = advance_stage(
            stage_before,
            fav_now,
            new_intim,
            user.get("below_since"),
            ts,
            settings,
        )
        updates.update(
            intim=new_intim,
            intim_today=intim_today + applied,
            passive_today=passive_today + applied,
            last_seen_at=ts,
            stage_shown=decision.stage,
            below_since=decision.below_since,
            now=ts,
        )
        # 新用户首次出现时确保 first_seen_at 已有值（ensure_user 已写，无需覆盖）
        store.update_user(user_id, **updates)
        if decision.change is not None:
            store.add_stage_log(
                user_id,
                decision.change.from_stage,
                decision.change.to_stage,
                fav=fav_now,
                intim=new_intim,
                reason=decision.change.reason,
                created_at=ts,
            )
        try:
            store.record_daily_stat(
                day_key, passive_msgs=1, passive_intim=float(applied)
            )
        except Exception:
            pass
        return {
            "user_id": user_id,
            "created": created,
            "applied": applied,
            "intim": new_intim,
            "stage_before": stage_before,
            "stage_after": decision.stage,
            "stage_changed": decision.change is not None,
            "capped": applied <= 0,
            "umo": umo,
        }
