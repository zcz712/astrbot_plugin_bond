"""运行模式：关 / 观察 / 生效。

零 astrbot 依赖，便于独立单测。模式三态对应的能力开关集中放在这里，
后续钩子只读 ModePolicy，避免各处散落 ``mode == ...`` 判断。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

MODE_OFF = "off"
MODE_OBSERVE = "observe"
MODE_ACTIVE = "active"

DEFAULT_MODE = MODE_OBSERVE

# 配置项允许写中文或英文；未知值回退默认（观察），绝不静默切到生效
_MODE_ALIASES = {
    "off": MODE_OFF,
    "disable": MODE_OFF,
    "disabled": MODE_OFF,
    "关": MODE_OFF,
    "关闭": MODE_OFF,
    "observe": MODE_OBSERVE,
    "observation": MODE_OBSERVE,
    "观察": MODE_OBSERVE,
    "观察模式": MODE_OBSERVE,
    "active": MODE_ACTIVE,
    "on": MODE_ACTIVE,
    "生效": MODE_ACTIVE,
    "生效模式": MODE_ACTIVE,
    "启用": MODE_ACTIVE,
}


@dataclass(frozen=True)
class ModePolicy:
    """某一模式下各能力的开关（PLAN §9 表）。"""

    inject_fixed: bool
    strip_and_record: bool
    inject_dynamic: bool
    modify_state: bool


_MODE_POLICIES = {
    MODE_OFF: ModePolicy(
        inject_fixed=False,
        strip_and_record=False,
        inject_dynamic=False,
        modify_state=False,
    ),
    MODE_OBSERVE: ModePolicy(
        inject_fixed=True,
        strip_and_record=True,
        inject_dynamic=False,
        modify_state=False,
    ),
    MODE_ACTIVE: ModePolicy(
        inject_fixed=True,
        strip_and_record=True,
        inject_dynamic=True,
        modify_state=True,
    ),
}


def normalize_mode(raw: Any, default: str = DEFAULT_MODE) -> str:
    """把配置值归一化为三态之一；无法识别时回退到 default。"""
    text = str(raw or "").strip().lower()
    if text in _MODE_ALIASES:
        return _MODE_ALIASES[text]
    return default if default in _MODE_POLICIES else DEFAULT_MODE


def policy_for(raw: Any) -> ModePolicy:
    """返回配置值对应的模式能力表。"""
    return _MODE_POLICIES[normalize_mode(raw)]
