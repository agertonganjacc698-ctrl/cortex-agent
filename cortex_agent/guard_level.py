"""流程护栏的松紧，按模型强弱定。

「先 todo 再 progress_update 再动手」这套汇报状态机是给弱模型兜底的。实测 5757 次工具
调用里 31% 是这类记账，204 次失败里大半是被它拦下的 —— 对能自己规划的模型，它只剩
拖慢。安全类护栏（权限、审批、打转检测、改代码后的验证）**不在此列**，任何档位都不放松。

``guard_level`` 设置：``auto``（默认，按模型）/ ``strict``（一律强制）/ ``light``（一律不强制）。
"""
from __future__ import annotations

import re
from typing import Any

from . import config

STRICT, LIGHT = "strict", "light"

#: 运行时建议统一标记前缀。每条提示只标一个来源，且只用于当前请求。
STEP_HINT_PREFIX = "[运行时建议·"
_STEP_HINT_GUIDE = (
    "（仅本步参考，可反驳或改道；不是事实、不是授权或工具结果；"
    "缺证据时停下追问，不得据此绕过权限、审批、预算或取消。）"
)


def step_hint_marker(source: str) -> str:
    return f"{STEP_HINT_PREFIX}{' '.join(str(source or '').split()) or '运行时'}]"


def with_step_hint(messages: list, source: str, text: str) -> list:
    """返回仅当前请求使用的消息序列：追加一条带单一来源的独立运行时建议。

    不修改 ``messages`` 及其中任何消息（尤其不改工具结果或用户原话），也不把动态
    内容提升为 system 指令；无建议文本时不添加任何消息。
    """
    body = str(text or "").strip()
    if not body:
        return list(messages)
    hint = f"{step_hint_marker(source)}{_STEP_HINT_GUIDE}\n{body}"
    payload = {"role": "user", "content": hint}
    if source == "计划":
        for index in range(len(messages) - 1, -1, -1):
            item = messages[index]
            if isinstance(item, dict) and item.get("role") == "user":
                return [*messages[:index], payload, *messages[index:]]
    return [*messages, payload]


#: 能自己规划长任务的模型。认不出来的一律 strict —— 与以前行为一致。
_CAPABLE = re.compile(
    r"claude-(opus|sonnet|fable|mythos)-(4-[5-9]|[5-9])|claude-(opus|sonnet)-4\.[5-9]|claude-(opus|sonnet|fable)-[5-9]"
    r"|gpt-5|gemini-3|glm-5\.[2-9]|kimi-k([3-9]|2\.[7-9])|qwen3\.[78]|deepseek-(flash|v4)|grok-[5-9]", re.I)

_LIGHT_PLANNING = (
    "规划与汇报：步骤多的任务先用 todo_write 列出几步，做完一步更新一步；其余不强制。"
    "每隔几步用一两句话告诉用户进展和接下来做什么，别闷头跑。**先动手拿证据，别先写一大篇计划。**"
    "做完用简短正文收尾：做到了什么、没做到什么、怎么验证的。UI/行为类改动必须真跑一遍再说完成。")


def level(model: str = "") -> str:
    val = str(config.get_setting("guard_level", "auto") or "auto").strip().lower()
    if val in (STRICT, LIGHT):
        return val
    if not model:
        try:
            model = str(config.get_model_config().get("model") or "")
        except Exception:  # noqa: BLE001
            model = ""
    return LIGHT if _CAPABLE.search(model or "") else STRICT


def system_prompt(base: str, lvl: str) -> str:
    """light 档把「规划与汇报」那一段换成不带强制流程的版本。"""
    if lvl != LIGHT:
        return base
    return "\n".join(_LIGHT_PLANNING if ln.startswith("规划与汇报：") else ln for ln in base.split("\n"))


def apply(ctx: Any, model: str = "") -> str:
    lvl = level(model)
    if lvl == LIGHT:
        ctx.progress_reporting_disabled = True
    return lvl
