"""面板「配置」页后端支撑：schema 分组视图、敏感项脱敏、严格校验与持久化写入。

纯标准库，不依赖 AstrBot 对象；HTTP 路由与异常包装在 main.py。
"""

from __future__ import annotations

import copy
import json
import math
from pathlib import Path
from typing import Any

_MISSING = object()

# 面板配置页的 9 个分组（键顺序即表单顺序；须完整覆盖 _conf_schema.json 的键）
GROUP_ORDER: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "runtime",
        "运行模式与开关",
        (
            "mode",
            "mood_enabled",
            "mood_calendar_enabled",
            "backup_enabled",
            "fav_decay_enabled",
            "mention_context_enabled",
            "livingmemory_recall_enabled",
            "fallback_judge_enabled",
        ),
    ),
    (
        "stages",
        "阶段与阈值",
        (
            "stage_names",
            "thresholds",
            "initial_fav",
            "initial_intim",
            "stage_buffer",
            "demotion_delay_days",
        ),
    ),
    (
        "budgets",
        "单轮与每日预算",
        (
            "fav_change_min",
            "fav_change_max",
            "int_change_min",
            "int_change_max",
            "fav_up_daily",
            "fav_down_daily",
            "intim_daily",
            "intim_down_daily",
            "passive_daily_cap",
            "passive_per_msg",
            "habit_factors",
            "neg_boost",
        ),
    ),
    (
        "impression",
        "印象与近事",
        (
            "im_every",
            "im_max_chars",
            "im_sig_delta",
            "events_inject_recent",
            "events_inject_sig",
            "events_sig_window_days",
            "events_keep",
            "tail_budget",
        ),
    ),
    (
        "decay",
        "衰减与冷落",
        (
            "fav_decay_grace_days",
            "fav_decay_period_days",
            "fav_decay_amount",
            "fav_decay_max_per_return",
            "intim_neglect_days",
        ),
    ),
    ("writing", "措辞与协议", ("attitude_anchors", "familiarity_anchors", "fixed_protocol")),
    ("scope", "范围与名单", ("whitelist_path", "ignore_list")),
    (
        "recall",
        "同场与召回",
        ("mention_context_max", "livingmemory_recall_limit", "livingmemory_recall_grant"),
    ),
    ("backup", "备份与预留", ("backup_interval_hours", "backup_keep")),
)

MODE_VALUES = ("off", "observe", "active")
MAX_PROTOCOL_CHARS = 4000
MAX_GRANT_CHARS = 2048
MAX_STAGE_NAME_CHARS = 12
MAX_STAGE_COUNT = 10
MAX_ANCHOR_NAME_CHARS = 12
MIN_IM_MAX_CHARS = 10
MAX_IM_MAX_CHARS = 500

_INT_RANGES: dict[str, tuple[int, int]] = {
    "stage_buffer": (0, 100),
    "demotion_delay_days": (0, 365),
    "fav_change_min": (-100, 100),
    "fav_change_max": (-100, 100),
    "int_change_min": (-100, 100),
    "int_change_max": (-100, 100),
    "im_every": (1, 1000),
    "im_max_chars": (MIN_IM_MAX_CHARS, MAX_IM_MAX_CHARS),
    "events_inject_recent": (0, 50),
    "events_inject_sig": (0, 50),
    "events_sig_window_days": (1, 3650),
    "events_keep": (1, 5000),
    "tail_budget": (50, 4000),
    "fav_decay_grace_days": (0, 3650),
    "fav_decay_period_days": (1, 365),
    "intim_neglect_days": (1, 3650),
    "backup_interval_hours": (1, 720),
    "backup_keep": (1, 100),
    "mention_context_max": (1, 5),
    "livingmemory_recall_limit": (1, 5),
}

_FLOAT_RANGES: dict[str, tuple[float, float]] = {
    "initial_fav": (0.0, 50.0),
    "initial_intim": (0.0, 50.0),
    "fav_up_daily": (0.0, 100.0),
    "fav_down_daily": (0.0, 100.0),
    "intim_daily": (0.0, 100.0),
    "intim_down_daily": (0.0, 100.0),
    "passive_daily_cap": (0.0, 100.0),
    "passive_per_msg": (0.0, 100.0),
    "neg_boost": (0.0, 5.0),
    "im_sig_delta": (0.0, 100.0),
    "fav_decay_amount": (0.0, 100.0),
    "fav_decay_max_per_return": (0.0, 100.0),
}


def load_schema(path: str | Path) -> dict[str, Any]:
    """读取插件 _conf_schema.json（容忍 UTF-8 BOM）。"""
    with open(path, encoding="utf-8-sig") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("schema 文件必须是 JSON 对象")
    return data


def _is_num(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _check_range(key: str, value: float, limits: dict[str, tuple[float, float]]) -> None:
    rng = limits.get(key)
    if rng is None:
        return
    lo, hi = rng
    if value < lo or value > hi:
        raise ValueError(f"超出允许范围 {lo:g} ~ {hi:g}（当前 {value:g}）")


def _validate_stage_names(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        raise ValueError("必须是字符串列表")
    names: list[str] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw):
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"第 {idx + 1} 项必须是非空字符串")
        name = item.strip()
        if len(name) > MAX_STAGE_NAME_CHARS:
            raise ValueError(f"阶段名「{name}」超过 {MAX_STAGE_NAME_CHARS} 字")
        if name in seen:
            raise ValueError(f"阶段名「{name}」重复")
        seen.add(name)
        names.append(name)
    if not names:
        raise ValueError("至少保留 1 个阶段")
    if len(names) > MAX_STAGE_COUNT:
        raise ValueError(f"阶段最多 {MAX_STAGE_COUNT} 个")
    return names


def _validate_ignore_list(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        raise ValueError("必须是字符串列表")
    items: list[str] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw):
        if not isinstance(item, str):
            raise ValueError(f"第 {idx + 1} 项必须是字符串")
        text = item.strip()
        if not text:
            continue
        if len(text) > 64:
            raise ValueError(f"第 {idx + 1} 项超过 64 字符")
        if text in seen:
            continue
        seen.add(text)
        items.append(text)
    if len(items) > 500:
        raise ValueError("最多 500 项")
    return items


def _validate_habit_factors(raw: Any) -> list[Any]:
    if not isinstance(raw, list) or not raw:
        raise ValueError("需为 1 ~ 10 个数值")
    if len(raw) > 10:
        raise ValueError("需为 1 ~ 10 个数值")
    out: list[Any] = []
    for idx, item in enumerate(raw):
        if not _is_num(item):
            raise ValueError(f"第 {idx + 1} 项必须是数值")
        if float(item) < 0.0 or float(item) > 1.0:
            raise ValueError(f"第 {idx + 1} 项需在 0 ~ 1 之间")
        out.append(item)
    if abs(float(out[0]) - 1.0) > 1e-9:
        raise ValueError("第一项必须为 1（此前连续同向 0 轮的系数）")
    return out


def _validate_thresholds(raw: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, dict) or not raw:
        raise ValueError("必须是非空对象，形如 {阶段: {fav, intim}}")
    out: dict[str, dict[str, Any]] = {}
    for stage, item in raw.items():
        if not isinstance(stage, str) or not stage.strip():
            raise ValueError("阶段名必须是非空字符串")
        name = stage.strip()
        if not isinstance(item, dict) or "fav" not in item or "intim" not in item:
            raise ValueError(f"阶段「{name}」需要 fav 与 intim 两项")
        fav, intim = item.get("fav"), item.get("intim")
        if not _is_num(fav) or not _is_num(intim):
            raise ValueError(f"阶段「{name}」的 fav/intim 必须是数值")
        if not (0 <= float(fav) <= 100 and 0 <= float(intim) <= 100):
            raise ValueError(f"阶段「{name}」的 fav/intim 需在 0 ~ 100 之间")
        out[name] = {"fav": fav, "intim": intim}
    return out


def _validate_anchors(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict) or not raw:
        raise ValueError("必须是非空对象，形如 {描述词: 数值}")
    out: dict[str, Any] = {}
    scores: set[float] = set()
    for name, score in raw.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError("描述词必须是非空字符串")
        label = name.strip()
        if len(label) > MAX_ANCHOR_NAME_CHARS:
            raise ValueError(f"描述词「{label}」超过 {MAX_ANCHOR_NAME_CHARS} 字")
        if not _is_num(score):
            raise ValueError(f"「{label}」的刻度必须是数值")
        if not (-100.0 <= float(score) <= 100.0):
            raise ValueError(f"「{label}」的刻度需在 -100 ~ 100 之间")
        bucket = round(float(score), 6)
        if bucket in scores:
            raise ValueError(f"「{label}」的刻度与其他锚点重复（刻度需互不相同）")
        scores.add(bucket)
        out[label] = score
    return out


def validate_value(key: str, raw: Any, spec: dict[str, Any]) -> Any:
    """按 schema 类型与语义校验单个配置项；失败抛 ValueError（中文原因）。"""
    ftype = str(spec.get("type") or "string")

    if ftype == "bool":
        if not isinstance(raw, bool):
            raise ValueError("必须是布尔值 true/false")
        return raw

    if ftype in ("int", "float"):
        if not _is_num(raw):
            raise ValueError("必须是有限数值")
        if ftype == "int":
            if not isinstance(raw, int):
                raise ValueError("必须是整数")
            _check_range(key, float(raw), _INT_RANGES)
            return raw
        value = float(raw)
        _check_range(key, value, _FLOAT_RANGES)
        return value

    if ftype in ("string", "text"):
        if not isinstance(raw, str):
            raise ValueError("必须是字符串")
        if "\x00" in raw:
            raise ValueError("不能包含空字符")
        if key == "fixed_protocol":
            if not raw.strip():
                raise ValueError("不能为空")
            if len(raw) > MAX_PROTOCOL_CHARS:
                raise ValueError(f"不能超过 {MAX_PROTOCOL_CHARS} 个字符（当前 {len(raw)}）")
            return raw
        if key == "mode":
            if raw not in MODE_VALUES:
                raise ValueError("只能是 off / observe / active")
            return raw
        if key == "whitelist_path":
            text = raw.strip()
            if not text:
                raise ValueError("不能为空")
            if "\n" in text or "\r" in text:
                raise ValueError("不能包含换行")
            if len(text) > 512:
                raise ValueError("不能超过 512 个字符")
            return text
        if key == "livingmemory_recall_grant":
            if len(raw) > MAX_GRANT_CHARS:
                raise ValueError(f"不能超过 {MAX_GRANT_CHARS} 个字符")
            if "\n" in raw or "\r" in raw:
                raise ValueError("不能包含换行")
            return raw
        if len(raw) > 1024:
            raise ValueError("不能超过 1024 个字符")
        return raw

    if ftype == "list":
        if not isinstance(raw, list):
            raise ValueError("必须是列表")
        if key == "stage_names":
            return _validate_stage_names(raw)
        if key == "ignore_list":
            return _validate_ignore_list(raw)
        if key == "habit_factors":
            return _validate_habit_factors(raw)
        raise ValueError("不支持的列表配置项")

    if ftype in ("dict", "object"):
        if key == "thresholds":
            return _validate_thresholds(raw)
        if key in ("attitude_anchors", "familiarity_anchors"):
            return _validate_anchors(raw)
        raise ValueError("不支持的字典配置项")

    raise ValueError(f"不支持的配置类型：{ftype}")


def _schema_default(spec: dict[str, Any]) -> Any:
    """schema 默认值；object 类型缺 default 时用 items 里的默认值拼出。"""
    default = spec.get("default")
    if default is None and str(spec.get("type")) == "object" and isinstance(spec.get("items"), dict):
        out: dict[str, Any] = {}
        for name, item in spec["items"].items():
            if isinstance(item, dict) and "default" in item:
                out[name] = copy.deepcopy(item["default"])
        return out
    return copy.deepcopy(default)


def current_values(schema: dict[str, Any], config: Any) -> dict[str, Any]:
    """合并配置当前值（缺键用 schema 默认值填充，含敏感项；仅内部使用）。"""
    out: dict[str, Any] = {}
    for key, spec in schema.items():
        if not isinstance(spec, dict):
            continue
        raw = config.get(key, _MISSING) if hasattr(config, "get") else _MISSING
        out[key] = _schema_default(spec) if raw is _MISSING else raw
    return out


def _same_value(a: Any, b: Any) -> bool:
    if isinstance(a, bool) != isinstance(b, bool):
        return False
    if isinstance(a, bool):
        return a is b
    return a == b


def _cross_checks(merged: dict[str, Any], clean: dict[str, Any], errors: dict[str, str]) -> None:
    if ("stage_names" in clean or "thresholds" in clean) and "thresholds" not in errors:
        names = merged.get("stage_names")
        table = merged.get("thresholds")
        if not isinstance(names, list) or not isinstance(table, dict):
            errors["thresholds"] = "阶段名与门槛表格式不正确"
        else:
            expect = [str(n) for n in names[1:]]
            missing = [n for n in expect if n not in table]
            extra = [n for n in table if n not in expect]
            if missing or extra:
                parts: list[str] = []
                if missing:
                    parts.append("缺少阶段 " + "、".join(missing))
                if extra:
                    parts.append("多余阶段 " + "、".join(extra))
                errors["thresholds"] = (
                    "门槛表的阶段必须与阶段名列表（去掉第一个初始阶段）完全一致：" + "；".join(parts)
                )
            else:
                prev_fav: float | None = None
                prev_intim: float | None = None
                for name in expect:
                    item = table.get(name) or {}
                    try:
                        fav = float(item.get("fav", 0))
                        intim = float(item.get("intim", 0))
                    except (TypeError, ValueError):
                        errors["thresholds"] = f"阶段「{name}」的 fav/intim 必须是数值"
                        return
                    if prev_fav is not None and prev_intim is not None:
                        if fav < prev_fav or intim < prev_intim:
                            errors["thresholds"] = f"「{name}」的门槛不应低于上一阶段（需随阶段不降）"
                            return
                    prev_fav, prev_intim = fav, intim

    if (
        "stage_names" in clean
        or "thresholds" in clean
        or "initial_fav" in clean
        or "initial_intim" in clean
    ) and "thresholds" not in errors:
        names = merged.get("stage_names")
        table = merged.get("thresholds")
        if isinstance(names, list) and len(names) >= 2 and isinstance(table, dict):
            first = table.get(str(names[1]))
            try:
                first_fav = float((first or {}).get("fav", 0))
                first_intim = float((first or {}).get("intim", 0))
                init_fav = float(merged.get("initial_fav", 0))
                init_intim = float(merged.get("initial_intim", 0))
            except (AttributeError, TypeError, ValueError):
                pass
            else:
                if init_fav >= first_fav and init_intim >= first_intim:
                    target = (
                        "initial_fav"
                        if "initial_fav" in clean
                        else ("initial_intim" if "initial_intim" in clean else "thresholds")
                    )
                    errors[target] = (
                        f"初始好感/亲密（{init_fav:g}/{init_intim:g}）不能同时达到"
                        f"第一档「{names[1]}」门槛（{first_fav:g}/{first_intim:g}）"
                    )

    for lo_key, hi_key in (
        ("fav_change_min", "fav_change_max"),
        ("int_change_min", "int_change_max"),
    ):
        if lo_key in clean or hi_key in clean:
            try:
                lo = float(merged.get(lo_key, 0))
                hi = float(merged.get(hi_key, 0))
            except (TypeError, ValueError):
                continue
            if lo > hi:
                target = hi_key if hi_key in clean else lo_key
                errors[target] = f"{lo_key} 不能大于 {hi_key}（当前 {lo:g} > {hi:g}）"


def validate_updates(
    schema: dict[str, Any], current: dict[str, Any], updates: Any
) -> tuple[dict[str, Any], dict[str, str]]:
    """校验一批更新；返回 (清洗后的值, 逐项错误)。任一项失败则整体不通过。"""
    if not isinstance(updates, dict) or not updates:
        return {}, {"updates": "没有提供要保存的配置项"}
    clean: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for key, raw in updates.items():
        k = str(key)
        spec = schema.get(k)
        if not isinstance(spec, dict):
            errors[k] = "未知配置项"
            continue
        try:
            clean[k] = validate_value(k, raw, spec)
        except ValueError as e:
            errors[k] = str(e)
    merged = copy.deepcopy(current or {})
    merged.update(clean)
    _cross_checks(merged, clean, errors)
    if errors:
        return {}, errors
    return clean, {}


def warnings_for(updates: dict[str, Any]) -> list[str]:
    """保存成功后的提示（不含任何敏感值）。"""
    warnings: list[str] = []
    if "mode" in updates:
        warnings.append(f"运行模式已改为 {updates['mode']}（即时生效）")
    if "mood_enabled" in updates:
        warnings.append(
            "全局心情已开启：下次 active 对话前更新并注入今日状态。"
            if updates.get("mood_enabled")
            else "全局心情已关闭：不再更新、不再注入今日状态（已存数据保留）。"
        )
    if "stage_names" in updates or "thresholds" in updates:
        warnings.append(
            "阶段门槛/阶段名已变更：下次 active 请求时会自动同步阶段门槛，可能改写用户阶段并写入阶段变更日志。"
        )
    if "initial_fav" in updates or "initial_intim" in updates:
        warnings.append("新用户初始好感/亲密已变更：仅影响之后新建的档案，不改已有用户。")
    if "whitelist_path" in updates:
        warnings.append(
            "范围门配置路径已变更：若文件无效，范围门将全禁并告警（按设计不会退化为全放行）。"
        )
    if "fixed_protocol" in updates:
        warnings.append("固定说明已变更：会直接影响模型对关系的表达，建议改动后先观察效果。")
    if "backup_interval_hours" in updates:
        warnings.append("备份间隔变更会在下一轮备份周期起生效（当前等待中的周期不会提前结束）。")
    if "livingmemory_recall_grant" in updates:
        warnings.append(
            "召回凭证已更新（不回显）。"
            if str(updates.get("livingmemory_recall_grant") or "").strip()
            else "召回凭证已清除。"
        )
    return warnings


def apply_updates(
    config: Any,
    schema: dict[str, Any],
    updates: Any = None,
    reset_keys: Any = None,
) -> dict[str, Any]:
    """校验并写入配置对象；成功调用 save_config() 持久化，失败回滚内存。

    返回 {"ok": True, "saved": [...], "warnings": [...]} 或
        {"ok": False, "errors": {key: message}}。
    """
    payload: dict[str, Any] = dict(updates) if isinstance(updates, dict) else {}
    errors: dict[str, str] = {}
    if reset_keys is not None:
        if not isinstance(reset_keys, list):
            return {"ok": False, "errors": {"reset": "reset 必须是键名列表"}}
        for key in reset_keys:
            k = str(key)
            spec = schema.get(k)
            if not isinstance(spec, dict):
                errors[k] = "未知配置项"
                continue
            payload[k] = _schema_default(spec)
    if errors:
        return {"ok": False, "errors": errors}
    if not payload:
        return {"ok": False, "errors": {"updates": "没有提供要保存的配置项"}}

    current = current_values(schema, config)
    clean, errors = validate_updates(schema, current, payload)
    if errors:
        return {"ok": False, "errors": errors}

    to_write = {k: v for k, v in clean.items() if not _same_value(current.get(k), v)}
    if not to_write:
        return {"ok": True, "saved": [], "warnings": ["所选配置项与当前值一致，未写入"]}

    before: dict[str, Any] = {}
    for k, v in to_write.items():
        before[k] = config.get(k, _MISSING) if hasattr(config, "get") else _MISSING
        config[k] = v
    saver = getattr(config, "save_config", None)
    if callable(saver):
        try:
            saver()
        except Exception as e:  # noqa: BLE001 - 持久化失败必须回滚内存
            for k, old in before.items():
                if old is _MISSING:
                    config.pop(k, None)
                else:
                    config[k] = old
            return {"ok": False, "errors": {"save": f"写入配置文件失败：{e}"}}

    return {
        "ok": True,
        "saved": list(to_write),
        "warnings": warnings_for({k: clean[k] for k in to_write}),
    }


def build_config_view(schema: dict[str, Any], config: Any) -> dict[str, Any]:
    """面板配置页视图：分组、字段元信息、当前值（敏感项只给是否已设置）。"""
    known: set[str] = set()
    groups: list[dict[str, Any]] = []
    for gid, title, keys in GROUP_ORDER:
        groups.append({"id": gid, "title": title, "keys": [k for k in keys if k in schema]})
        known.update(keys)
    remaining = [k for k in schema if k not in known]
    if remaining:
        groups.append({"id": "other", "title": "其他", "keys": remaining})

    fields: list[dict[str, Any]] = []
    values: dict[str, Any] = {}
    secrets: dict[str, dict[str, bool]] = {}
    for group in groups:
        for key in group["keys"]:
            spec = schema.get(key)
            if not isinstance(spec, dict):
                continue
            default = _schema_default(spec)
            secret = bool(spec.get("secret"))
            if secret:
                raw = config.get(key, default) if hasattr(config, "get") else default
                secrets[key] = {"is_set": bool(str(raw or "").strip())}
            else:
                raw = config.get(key, _MISSING) if hasattr(config, "get") else _MISSING
                values[key] = copy.deepcopy(default) if raw is _MISSING else raw
            fields.append(
                {
                    "key": key,
                    "group": group["id"],
                    "type": str(spec.get("type") or "string"),
                    "description": str(spec.get("description") or key),
                    "hint": str(spec.get("hint") or ""),
                    "default": default,
                    "secret": secret,
                }
            )
    return {
        "groups": groups,
        "fields": fields,
        "values": values,
        "secrets": secrets,
        "total": len(fields),
    }
