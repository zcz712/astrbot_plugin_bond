"""判定落库：A3 好感自然衰减、A2 亲密回落、夹限、负向放大、同向递减、日预算、事件与印象更新。

零 astrbot 依赖；输入为解析后的标注（TagValues|None）、模式与配置快照。
v2 起一次 ``mode=active`` 判定（含衰减/回落/本轮判定/台账）在同一个 SQLite 写事务内原子提交。
"""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any

from .settings import BondSettings
from .stages import advance_stage
from .tags import TagValues

FAV_LIMIT = 100.0
INTIM_LIMIT = 100.0

# A2 明确伤害：按夹限前、未乘 neg_boost 的 fav_raw 判定
HARM_SEVERE_PENALTY = 2.0   # fav_raw <= -5
HARM_MODERATE_PENALTY = 1.0  # fav_raw ∈ {-4, -3}
# A2 长期冷落（PLAN 常量）：每周期 −1，单次最多 −2
NEGLECT_PER_PERIOD = 1.0
NEGLECT_MAX_PER_RETURN = 2.0


def _clamp(value: float, low: float, high: float) -> float:
    if low > high:
        low, high = high, low
    return max(low, min(high, value))


def day_key_for(now: int | float) -> str:
    """本地日期键（跨日预算清零依据）。"""
    return datetime.fromtimestamp(int(now)).strftime("%Y-%m-%d")


def _stage_floors(stage: str, settings: BondSettings) -> tuple[float, float]:
    """当前显示阶段对应的 (fav, intim) 门槛；初始阶段/未知阶段底线为 0。"""
    for th in settings.thresholds:
        if th.name == stage:
            return float(th.fav), float(th.intim)
    return 0.0, 0.0


def _empty_result(mode: str, missed: bool = False) -> dict[str, Any]:
    return {
        "mode": mode,
        "missed": missed,
        "fav_raw": 0.0,
        "int_raw": 0.0,
        "fav_applied": 0.0,
        "int_applied": 0.0,
        "ev": "",
        "im_updated": False,
        "stage_before": None,
        "stage_after": None,
        "stage_changed": False,
        "skipped": False,
        "judgment_id": None,
    }


def process_judgment(
    store: Any,
    user_id: str,
    *,
    umo: str = "",
    scope: str = "group",
    mode: str = "observe",
    parsed: TagValues | None = None,
    settings: BondSettings,
    now: int | float | None = None,
    day_key: str | None = None,
) -> dict[str, Any]:
    """处理一轮判定并落库，返回本轮结果摘要。

    - 漏标：只记 judgments.missed=1，不改任何状态；
    - 观察模式：只记台账（原始值，applied=0），不改状态、不衰减；
    - 生效模式：同一事务内先结算 A3 好感自然衰减 → A2 长期冷落 → 本轮判定
      （含明确伤害扣亲密、夹限/递减/预算/阶段/事件/印象），任一步失败整轮回滚。
    """
    ts = int(time.time() if now is None else now)
    if mode not in ("observe", "active"):
        result = _empty_result(mode, missed=parsed is None)
        result["skipped"] = True
        return result

    if parsed is None:
        jid = store.add_judgment(
            user_id,
            umo=umo,
            mode=mode,
            missed=1,
            created_at=ts,
            source="missed",
        )
        result = _empty_result(mode, missed=True)
        result["judgment_id"] = jid
        return result

    fav_raw = parsed.fav
    int_raw = parsed.intim
    ev = (parsed.ev or "").strip()[:20]

    # 观察模式：记原始分数与事件文本，不改任何用户状态
    if mode == "observe":
        jid = store.add_judgment(
            user_id,
            umo=umo,
            mode=mode,
            missed=0,
            fav_raw=fav_raw,
            int_raw=int_raw,
            fav_applied=0,
            int_applied=0,
            ev=ev,
            im_updated=0,
            created_at=ts,
            source="main",
        )
        result = _empty_result(mode, missed=False)
        result.update(
            fav_raw=float(fav_raw),
            int_raw=float(int_raw),
            ev=ev,
            judgment_id=jid,
        )
        return result

    # ---------- 生效模式（整轮单事务：衰减/回落/判定/台账原子提交） ----------
    return _process_active(
        store,
        user_id,
        umo=umo,
        scope=scope,
        mode=mode,
        fav_raw=fav_raw,
        int_raw=int_raw,
        ev=ev,
        parsed=parsed,
        settings=settings,
        ts=ts,
        day_key=day_key,
    )


def _process_active(
    store: Any,
    user_id: str,
    *,
    umo: str,
    scope: str,
    mode: str,
    fav_raw: int,
    int_raw: int,
    ev: str,
    parsed: TagValues,
    settings: BondSettings,
    ts: int,
    day_key: str | None,
    judgment_id: int | None = None,
    source: str = "main",
) -> dict[str, Any]:
    def _run() -> dict[str, Any]:
        user = store.get_user(user_id)
        if user is None:
            # 首次建档：阶段 = 初始阶段
            user = store.ensure_user(
                user_id,
                now=ts,
                stage=settings.base_stage,
                fav=settings.initial_fav,
                intim=settings.initial_intim,
            )

        stage_before = user.get("stage_shown") or settings.base_stage
        current_day = day_key or day_key_for(ts)

        # 跨日清零日预算（含新增的亲密下行已用量）
        if user.get("day_key") != current_day:
            user = store.update_user(
                user_id,
                day_key=current_day,
                fav_up_today=0,
                fav_down_today=0,
                intim_today=0,
                passive_today=0,
                intim_down_today=0,
                now=ts,
            )
        if user is None:
            # 极旧异常数据：重新建档
            user = store.ensure_user(
                user_id,
                now=ts,
                stage=settings.base_stage,
                fav=settings.initial_fav,
                intim=settings.initial_intim,
            )

        fav_now = float(user.get("fav") or 0)
        intim_now = float(user.get("intim") or 0)
        fav_up_today = float(user.get("fav_up_today") or 0)
        fav_down_today = float(user.get("fav_down_today") or 0)
        intim_today = float(user.get("intim_today") or 0)
        intim_down_today = float(user.get("intim_down_today") or 0)
        passive_today = float(user.get("passive_today") or 0)

        floor_fav, floor_intim = _stage_floors(stage_before, settings)

        last_seen_raw = user.get("last_seen_at")
        if last_seen_raw:
            gap = ts - int(last_seen_raw)
        else:
            gap = 0

        # ---- A3：正向好感自然衰减（惰性结算，先于 A2 与本轮） ----
        if settings.fav_decay_enabled and gap > 0 and fav_now > 0:
            grace_seconds = max(0.0, float(settings.fav_decay_grace_days)) * 86400.0
            period_seconds = max(1.0, float(settings.fav_decay_period_days)) * 86400.0
            if gap > grace_seconds:
                periods = int((gap - grace_seconds) // period_seconds)
                raw_drop = min(
                    max(0.0, float(settings.fav_decay_max_per_return)),
                    periods * max(0.0, float(settings.fav_decay_amount)),
                )
                if raw_drop > 0:
                    actual = min(raw_drop, max(0.0, fav_now - floor_fav))
                    if actual > 0:
                        before = fav_now
                        fav_now = max(-FAV_LIMIT, fav_now - actual)
                        store.add_decay_log(
                            user_id,
                            "fav_inactive",
                            -actual,
                            before_value=before,
                            after_value=fav_now,
                            reason="长期未互动",
                            created_at=ts,
                        )

        # ---- A2：长期冷落亲密回落（底线：当前显示阶段 intim 门槛） ----
        if gap > 0:
            neglect_seconds = max(1, int(settings.intim_neglect_days)) * 86400.0
            if gap > neglect_seconds:
                periods = int(gap // neglect_seconds)
                raw_drop = min(
                    NEGLECT_MAX_PER_RETURN, periods * NEGLECT_PER_PERIOD
                )
                if raw_drop > 0:
                    actual = min(raw_drop, max(0.0, intim_now - floor_intim))
                    if actual > 0:
                        before = intim_now
                        intim_now = max(0.0, min(INTIM_LIMIT, intim_now - actual))
                        store.add_decay_log(
                            user_id,
                            "intim_neglect",
                            -actual,
                            before_value=before,
                            after_value=intim_now,
                            reason="长期冷落",
                            created_at=ts,
                        )

        # ---- 本轮判定 ----
        # 1) 夹限
        fav = _clamp(float(fav_raw), settings.fav_change_min, settings.fav_change_max)
        # 2) 负向放大（夹限之后乘系数）
        if fav < 0:
            fav *= float(settings.neg_boost)

        # A2 明确伤害：使用夹限前、未乘 neg_boost 的 fav_raw；
        # 触发时忽略本轮 int 的正向加分，改按 intim_down_daily 结算下行额度。
        harm_penalty = 0.0
        if fav_raw <= -5:
            harm_penalty = HARM_SEVERE_PENALTY
        elif fav_raw <= -3:
            harm_penalty = HARM_MODERATE_PENALTY

        if harm_penalty > 0:
            intim_delta = 0.0
        else:
            intim_delta = max(
                0.0,
                _clamp(
                    float(int_raw), settings.int_change_min, settings.int_change_max
                ),
            )

        # 3) 同向递减（按此前连续同向非零轮数；仅好感方向，单一 streak 状态）
        old_dir = int(user.get("streak_dir") or 0)
        old_len = max(0, int(user.get("streak_len") or 0))
        if fav == 0:
            factor = 1.0
            new_dir, new_len = 0, 0
        else:
            direction = 1 if fav > 0 else -1
            if old_dir == direction:
                factors = settings.habit_factors or (1.0,)
                factor = float(factors[min(old_len, len(factors) - 1)])
                new_dir, new_len = direction, old_len + 1
            else:
                factor = 1.0
                new_dir, new_len = direction, 1
        fav = fav * factor

        # 4) 日预算 + 余额边界（超出的变化量丢弃；台账记实际生效值）
        budget_hit = False
        if fav > 0:
            allowance = max(0.0, settings.fav_up_daily - fav_up_today)
            room = max(0.0, FAV_LIMIT - fav_now)
            if fav > allowance + 1e-9:
                budget_hit = True
            fav_applied = min(fav, allowance, room)
            fav_up_today += fav_applied
        elif fav < 0:
            want = -fav
            allowance = max(0.0, settings.fav_down_daily - fav_down_today)
            room = max(0.0, fav_now + FAV_LIMIT)
            if want > allowance + 1e-9:
                budget_hit = True
            applied_mag = min(want, allowance, room)
            fav_applied = -applied_mag
            fav_down_today += applied_mag
        else:
            fav_applied = 0.0

        new_fav = _clamp(fav_now + fav_applied, -FAV_LIMIT, FAV_LIMIT)

        # 亲密：明确伤害走下行额度；否则维持 v1 只涨规则
        if harm_penalty > 0:
            allowance_down = max(
                0.0, float(settings.intim_down_daily) - intim_down_today
            )
            want = min(harm_penalty, allowance_down)
            if harm_penalty > allowance_down + 1e-9:
                budget_hit = True
            actual = min(want, max(0.0, intim_now))
            int_applied = -actual
            intim_down_today += actual
            new_intim = _clamp(intim_now - actual, 0.0, INTIM_LIMIT)
            if actual > 0:
                store.add_decay_log(
                    user_id,
                    "intim_penalty",
                    -actual,
                    before_value=intim_now,
                    after_value=new_intim,
                    reason="严重冒犯",
                    created_at=ts,
                )
        elif intim_delta > 0:
            allowance = max(0.0, settings.intim_daily - intim_today)
            room = max(0.0, INTIM_LIMIT - intim_now)
            if intim_delta > allowance + 1e-9:
                budget_hit = True
            int_applied = min(intim_delta, allowance, room)
            intim_today += int_applied
            new_intim = _clamp(intim_now + int_applied, 0.0, INTIM_LIMIT)
        else:
            int_applied = 0.0
            new_intim = _clamp(intim_now, 0.0, INTIM_LIMIT)

        # 5) 印象轮数与待更新标记
        im_turns = int(user.get("im_turns") or 0) + 1
        im_pending = int(user.get("im_pending") or 0)
        if abs(fav_applied) >= float(settings.im_sig_delta):
            im_pending = 1
        impression = str(user.get("impression") or "")
        relation_label = str(user.get("relation_label") or "")
        im_updated = False
        if parsed.im is not None:
            impression = str(parsed.im).strip()[: settings.im_max_chars]
            # v2 B1：rel 与 im 同轮成对更新；缺 rel/空 rel 保留旧定位，缺 im 即使有 rel 也不更新
            rel_value = getattr(parsed, "rel", None)
            if rel_value:
                relation_label = str(rel_value).strip()[:12]
            im_turns = 0
            im_pending = 0
            im_updated = True

        # 6) 阶段
        decision = advance_stage(
            stage_before,
            new_fav,
            new_intim,
            user.get("below_since"),
            ts,
            settings,
        )

        last_drop = user.get("last_fav_drop_at")
        if fav_applied < 0:
            last_drop = ts

        store.update_user(
            user_id,
            fav=new_fav,
            intim=new_intim,
            impression=impression,
            relation_label=relation_label,
            im_turns=im_turns,
            im_pending=im_pending,
            stage_shown=decision.stage,
            below_since=decision.below_since,
            last_seen_at=ts,
            last_judged_at=ts,
            last_fav_drop_at=last_drop,
            day_key=current_day,
            fav_up_today=fav_up_today,
            fav_down_today=fav_down_today,
            intim_today=intim_today,
            intim_down_today=intim_down_today,
            passive_today=passive_today,
            streak_dir=new_dir,
            streak_len=new_len,
            now=ts,
        )

        if decision.change is not None:
            store.add_stage_log(
                user_id,
                decision.change.from_stage,
                decision.change.to_stage,
                fav=new_fav,
                intim=new_intim,
                reason=decision.change.reason,
                created_at=ts,
            )

        if ev:
            store.add_event(
                user_id,
                ev,
                fav_delta=fav_applied,
                int_delta=int_applied,
                scope=scope if scope in ("private", "group") else "group",
                umo=umo,
                created_at=ts,
                keep=settings.events_keep,
            )

        if judgment_id is not None:
            # 补判：回填原漏标台账（条件更新；若已被其他流程处理/不再 missed 则整轮回滚）
            ok = store.complete_judgment(
                judgment_id,
                fav_raw=fav_raw,
                int_raw=int_raw,
                fav_applied=fav_applied,
                int_applied=int_applied,
                ev=ev,
                im_updated=1 if im_updated else 0,
                source=source,
            )
            if not ok:
                raise _FallbackConflict()
            new_judgment_id = int(judgment_id)
        else:
            new_judgment_id = store.add_judgment(
                user_id,
                umo=umo,
                mode=mode,
                missed=0,
                fav_raw=fav_raw,
                int_raw=int_raw,
                fav_applied=fav_applied,
                int_applied=int_applied,
                ev=ev,
                im_updated=1 if im_updated else 0,
                created_at=ts,
                source=source,
            )
        if budget_hit:
            try:
                store.record_daily_stat(current_day, budget_hits=1)
            except Exception:
                pass

        return {
            "mode": mode,
            "missed": False,
            "fav_raw": float(fav_raw),
            "int_raw": float(int_raw),
            "fav_applied": float(fav_applied),
            "int_applied": float(int_applied),
            "ev": ev,
            "im_updated": im_updated,
            "stage_before": stage_before,
            "stage_after": decision.stage,
            "stage_changed": decision.change is not None,
            "skipped": False,
            "judgment_id": new_judgment_id,
            "source": source,
        }

    with store.write_tx():
        return _run()

class _FallbackConflict(Exception):
    """补判回填时原漏标台账已不处于待补判状态（竞态保护）。"""


def process_fallback_judgment(
    store: Any,
    user_id: str,
    *,
    judgment_id: int,
    umo: str = "",
    scope: str = "group",
    parsed: TagValues | None,
    settings: BondSettings,
    now: int | float | None = None,
    day_key: str | None = None,
) -> dict[str, Any] | None:
    """用补判结果回填原漏标台账并应用同一套 active 判定规则。

    仅 active 模式调用；parsed 为空或回填冲突返回 None（保持原漏标）。
    """
    if parsed is None:
        return None
    ts = int(time.time() if now is None else now)
    ev = (parsed.ev or "").strip()[:20]
    try:
        return _process_active(
            store,
            user_id,
            umo=umo,
            scope=scope,
            mode="active",
            fav_raw=parsed.fav,
            int_raw=parsed.intim,
            ev=ev,
            parsed=parsed,
            settings=settings,
            ts=ts,
            day_key=day_key,
            judgment_id=judgment_id,
            source="fallback",
        )
    except _FallbackConflict:
        return None
