"""配置读取层：从 _conf_schema.json 取默认值，合并插件配置并转成强类型视图。

零 astrbot 依赖，便于独立单测。配置每次调用都重新读取（WebUI 改动热生效）。
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .modes import normalize_mode

_SCHEMA_PATH = Path(__file__).with_name("_conf_schema.json")
with open(_SCHEMA_PATH, encoding="utf-8") as _f:
    _SCHEMA = json.load(_f)

_DEFAULTS: dict[str, Any] = {
    key: item["default"] for key, item in _SCHEMA.items() if "default" in item
}


@dataclass(frozen=True)
class Threshold:
    """一个非初始阶段的双门槛。"""

    name: str
    fav: float
    intim: float


@dataclass(frozen=True)
class BondSettings:
    """某一时刻的配置快照。"""

    mode: str
    stage_names: tuple[str, ...]
    thresholds: tuple[Threshold, ...]
    initial_fav: float
    initial_intim: float
    stage_buffer: float
    demotion_delay_days: float
    fav_change_min: float
    fav_change_max: float
    int_change_min: float
    int_change_max: float
    fav_up_daily: float
    fav_down_daily: float
    intim_daily: float
    passive_daily_cap: float
    passive_per_msg: float
    habit_factors: tuple[float, ...]
    neg_boost: float
    attitude_anchors: tuple[tuple[str, float], ...]
    familiarity_anchors: tuple[tuple[str, float], ...]
    fixed_protocol: str
    im_every: int
    im_max_chars: int
    im_sig_delta: float
    events_inject_recent: int
    events_inject_sig: int
    events_sig_window_days: float
    events_keep: int
    tail_budget: int
    whitelist_path: str
    ignore_list: tuple[str, ...]
    backup_enabled: bool
    backup_interval_hours: int
    backup_keep: int
    mood_enabled: bool
    mood_calendar_enabled: bool
    intim_down_daily: float
    intim_neglect_days: int
    fav_decay_enabled: bool
    fav_decay_grace_days: int
    fav_decay_period_days: int
    fav_decay_amount: float
    fav_decay_max_per_return: float
    mention_context_enabled: bool
    mention_context_max: int
    livingmemory_recall_enabled: bool
    livingmemory_recall_grant: str
    livingmemory_recall_limit: int
    fallback_judge_enabled: bool

    @property
    def base_stage(self) -> str:
        return self.stage_names[0] if self.stage_names else "听众"

    @classmethod
    def from_mapping(cls, raw: Any = None) -> "BondSettings":
        def get(key: str) -> Any:
            default = _DEFAULTS.get(key)
            if raw is None:
                return copy.deepcopy(default)
            try:
                value = raw.get(key, None)
            except Exception:
                value = None
            return copy.deepcopy(default) if value is None else value

        def as_float(key: str) -> float:
            try:
                return float(get(key))
            except (TypeError, ValueError):
                return float(_DEFAULTS.get(key, 0))

        def as_int(key: str) -> int:
            try:
                return int(get(key))
            except (TypeError, ValueError):
                return int(_DEFAULTS.get(key, 0))

        def as_str(key: str) -> str:
            value = get(key)
            return str(_DEFAULTS.get(key, "")) if value is None else str(value)

        def as_bool(key: str) -> bool:
            value = get(key)
            if isinstance(value, bool):
                return value
            if isinstance(value, (int, float)):
                return bool(value)
            text = str(value).strip().lower()
            if text in ("1", "true", "yes", "on", "开", "启用"):
                return True
            if text in ("0", "false", "no", "off", "关", "关闭"):
                return False
            default = _DEFAULTS.get(key, False)
            return bool(default)

        raw_names = get("stage_names")
        if isinstance(raw_names, (list, tuple)):
            names = [str(x).strip() for x in raw_names if str(x).strip()]
        else:
            names = []
        if not names:
            names = [str(x) for x in _DEFAULTS["stage_names"]]
        # 阶段名去重并保序
        seen: set[str] = set()
        stage_names = tuple(x for x in names if not (x in seen or seen.add(x)))

        raw_thresholds = get("thresholds")
        if not isinstance(raw_thresholds, dict):
            raw_thresholds = _DEFAULTS["thresholds"]
        thresholds: list[Threshold] = []
        for name in stage_names[1:]:
            item = raw_thresholds.get(name)
            if isinstance(item, dict):
                try:
                    fav = float(item.get("fav", 0))
                    intim = float(item.get("intim", 0))
                except (TypeError, ValueError):
                    continue
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                try:
                    fav, intim = float(item[0]), float(item[1])
                except (TypeError, ValueError):
                    continue
            else:
                continue
            thresholds.append(Threshold(name=name, fav=fav, intim=intim))

        def anchors(key: str) -> tuple[tuple[str, float], ...]:
            value = get(key)
            if not isinstance(value, dict):
                value = _DEFAULTS[key]
            pairs: list[tuple[str, float]] = []
            for name, score in value.items():
                try:
                    pairs.append((str(name), float(score)))
                except (TypeError, ValueError):
                    continue
            pairs.sort(key=lambda item: item[1])
            return tuple(pairs)

        factors_raw = get("habit_factors")
        factors: list[float] = []
        if isinstance(factors_raw, (list, tuple)):
            for x in factors_raw:
                try:
                    factors.append(float(x))
                except (TypeError, ValueError):
                    continue
        if not factors:
            factors = [float(x) for x in _DEFAULTS["habit_factors"]]

        ignore_raw = get("ignore_list")
        ignore_list = (
            tuple(str(x).strip() for x in ignore_raw if str(x).strip())
            if isinstance(ignore_raw, (list, tuple))
            else ()
        )

        return cls(
            mode=normalize_mode(get("mode")),
            stage_names=stage_names,
            thresholds=tuple(thresholds),
            initial_fav=as_float("initial_fav"),
            initial_intim=as_float("initial_intim"),
            stage_buffer=as_float("stage_buffer"),
            demotion_delay_days=as_float("demotion_delay_days"),
            fav_change_min=as_float("fav_change_min"),
            fav_change_max=as_float("fav_change_max"),
            int_change_min=as_float("int_change_min"),
            int_change_max=as_float("int_change_max"),
            fav_up_daily=as_float("fav_up_daily"),
            fav_down_daily=as_float("fav_down_daily"),
            intim_daily=as_float("intim_daily"),
            passive_daily_cap=as_float("passive_daily_cap"),
            passive_per_msg=as_float("passive_per_msg"),
            habit_factors=tuple(factors),
            neg_boost=as_float("neg_boost"),
            attitude_anchors=anchors("attitude_anchors"),
            familiarity_anchors=anchors("familiarity_anchors"),
            fixed_protocol=as_str("fixed_protocol"),
            im_every=as_int("im_every"),
            im_max_chars=max(1, as_int("im_max_chars")),
            im_sig_delta=as_float("im_sig_delta"),
            events_inject_recent=max(0, as_int("events_inject_recent")),
            events_inject_sig=max(0, as_int("events_inject_sig")),
            events_sig_window_days=as_float("events_sig_window_days"),
            events_keep=max(1, as_int("events_keep")),
            tail_budget=max(1, as_int("tail_budget")),
            whitelist_path=as_str("whitelist_path"),
            ignore_list=ignore_list,
            backup_enabled=as_bool("backup_enabled"),
            backup_interval_hours=max(1, as_int("backup_interval_hours")),
            backup_keep=max(1, as_int("backup_keep")),
            mood_enabled=as_bool("mood_enabled"),
            mood_calendar_enabled=as_bool("mood_calendar_enabled"),
            intim_down_daily=max(0.0, as_float("intim_down_daily")),
            intim_neglect_days=max(1, as_int("intim_neglect_days")),
            fav_decay_enabled=as_bool("fav_decay_enabled"),
            fav_decay_grace_days=max(0, as_int("fav_decay_grace_days")),
            fav_decay_period_days=max(1, as_int("fav_decay_period_days")),
            fav_decay_amount=max(0.0, as_float("fav_decay_amount")),
            fav_decay_max_per_return=max(0.0, as_float("fav_decay_max_per_return")),
            mention_context_enabled=as_bool("mention_context_enabled"),
            mention_context_max=max(1, min(5, as_int("mention_context_max"))),
            livingmemory_recall_enabled=as_bool("livingmemory_recall_enabled"),
            livingmemory_recall_grant=as_str("livingmemory_recall_grant"),
            livingmemory_recall_limit=max(
                1, min(5, as_int("livingmemory_recall_limit"))
            ),
            fallback_judge_enabled=as_bool("fallback_judge_enabled"),
        )


def threshold_signature(settings: BondSettings) -> str:
    """门槛与阶段名的稳定签名，用于检测配置是否变更。"""
    payload = {
        "stage_names": list(settings.stage_names),
        "thresholds": [
            {"name": t.name, "fav": t.fav, "intim": t.intim}
            for t in settings.thresholds
        ],
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
