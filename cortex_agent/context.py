"""上下文管理：长对话压缩（对标 Claude Code /compact）。

把除 system 外的历史消息 LLM 摘要成一段，替换原历史 —— 既保住关键事实/决策/数字，
又把 token 压下来。整段替换避免破坏 OpenAI 的 assistant.tool_calls↔tool 配对。
"""
from __future__ import annotations

import json
import re
from typing import Optional

from . import config, transcript

# 默认主动自动压缩（对标 Claude Code）：prompt tokens 越过软阈值即在轮后压缩历史，
# 压缩时给提示。/compact auto off 可关。config set compact_at_tokens 可写死一个数。
#
# 不写死时按模型窗口的比例算（见 compact_threshold）。DEFAULT_COMPACT_AT 是**下限之外的
# 兜底**：查不到窗口时用它，与以前行为一致。
DEFAULT_COMPACT_AT = 96000
#: 占窗口多少就压。上限防的是"窗口 1M、拖到 80 万才压"：那时每一步都要重发几十万
#: token，又慢又贵，而且模型在这么长的上下文里早就开始漏看了。
COMPACT_RATIO = 0.75
COMPACT_MAX = 320_000
#: 占窗口多少就先清旧的工具结果（比整段摘要便宜得多，也不丢结论）。
CLEAR_RATIO = 0.5
CLEAR_MAX = 160_000
#: 最近这么多条工具结果永远不清；比这短的不值得清。
CLEAR_KEEP_RECENT = 12
CLEAR_MIN_CHARS = 1500
CLEARED_MARK = "[旧的工具结果已清理以节省上下文"
DEFAULT_AUTO_COMPACT = True
# 轮内硬上限：无论是否开自动压缩，估算 token 越过它就强制压缩以防请求溢出报错。
# 这是“防崩”而非“省钱”，所以默认开启、阈值取得很高，正常长任务不会触发。
DEFAULT_HARD_CEILING = 200000
# 压缩时保留最近 N 条消息原文（对标 Claude Code）：紧接压缩后的几步最依赖近期细节
# （刚读的文件、刚给的路径），全摘要化会"失忆"重复劳动。config set compact_keep_recent 可调，0=全量摘要。
DEFAULT_KEEP_RECENT = 6
# 一次压缩至少要能吃掉这么多 token 才值得跑。压缩本身是一次真花钱的模型调用，
# 而且把还能直接用的近期原文换成散文摘要 —— 压不动还硬压是净亏。
#
# 这条闸真正防的是"反复空压"：`compact_at_tokens` 一旦被调到比 system 提示词本身
# 还低（小上下文模型、或手滑填了个小数字），用量就**永远**在阈值之上 —— 压缩动不了
# system，于是每一步都判定"该压了"、每一步都压不下去，来回烧钱还把历史反复摘要化。
# 判据必须是"这次能压掉多少"，不是"现在用了多少"。
MIN_COMPACTIBLE_TOKENS = 2000

_SUMMARY_SYS = "你是对话压缩器。把给定的多轮对话压缩成简洁要点，必须保留：用户最初的要求和中途的每一次更正（原话）、关键事实与它的来源、已做的决策及理由、ASIN/店铺SID/具体数字、读过和改过的文件路径、改了什么、踩过的坑和已排除的做法、没做完的事和下一步。数字、路径、编号一律照抄，不要概括。用中文分条，不要寒暄。"


def _head_tail(s: str, n: int) -> str:
    """留头留尾：表头和结论一个在最前一个在最后，只留前 500 字等于丢掉结论。"""
    if len(s) <= n:
        return s
    return s[: n * 2 // 3] + f"\n…（中间略 {len(s) - n} 字）…\n" + s[-n // 3:]


def _render_history(messages: list[dict]) -> str:
    parts = []
    for m in messages:
        role = m.get("role")
        if role == "system":
            continue
        content = m.get("content")
        if role == "assistant" and m.get("tool_calls"):
            names = ", ".join(tc["function"]["name"] for tc in m["tool_calls"])
            parts.append(f"[助手调用工具] {names}")
        if content and role != "tool":
            parts.append(f"[{role}] {content}")
        if role == "tool":
            parts.append(f"[工具结果] {_head_tail(str(content or ''), 1600)}")
    return "\n".join(parts)


def should_compact(last_prompt_tokens: int, threshold: Optional[int] = None) -> bool:
    if not bool(config.get_setting("auto_compact", DEFAULT_AUTO_COMPACT)):
        return False
    th = threshold if threshold is not None else compact_threshold()
    return last_prompt_tokens > th


def _int_setting(key: str) -> int:
    try:
        return int(config.get_setting(key, 0) or 0)
    except (TypeError, ValueError):
        return 0


def current_window() -> int:
    try:
        return window_for(str(config.get_model_config().get("model") or ""))
    except Exception:  # noqa: BLE001 —— 估阈值不能把对话带崩
        return DEFAULT_WINDOW


def compact_threshold() -> int:
    """软阈值。用户写死了就听用户的；否则按窗口比例，且不低于老默认值能容下的范围。"""
    fixed = _int_setting("compact_at_tokens")
    if fixed > 0:
        return fixed
    win = current_window()
    return max(1000, min(int(win * COMPACT_RATIO), COMPACT_MAX))


def hard_ceiling() -> int:
    """防溢出的硬上限：不超过窗口的 88%（留出回答的余地）。"""
    fixed = _int_setting("compact_hard_ceiling_tokens")
    if fixed > 0:
        return fixed
    return max(2000, int(current_window() * 0.88))


def clear_threshold() -> int:
    return max(500, min(int(current_window() * CLEAR_RATIO), CLEAR_MAX, int(compact_threshold() * 0.85)))


def clear_old_tool_results(messages: list[dict], est_tokens: int, tool_tokens: int = 0) -> int:
    """把较早的大块工具结果换成一行占位，返回省下的 token 估算（0 = 没动）。

    **只在越过阈值时做，且一次清到位。** 每步都清一条会让每一步的前缀都变，缓存永远
    命中不了 —— 省下的那点 token 还不够付缓存失效的钱。调用对象（assistant.tool_calls）
    原样保留，模型知道自己查过什么，需要就重查。
    """
    if est_tokens + tool_tokens <= clear_threshold():
        return 0
    idx = [i for i, m in enumerate(messages) if m.get("role") == "tool" and isinstance(m.get("content"), str)]
    saved = 0.0
    for i in idx[:-CLEAR_KEEP_RECENT] if len(idx) > CLEAR_KEEP_RECENT else []:
        body = messages[i]["content"]
        if len(body) < CLEAR_MIN_CHARS or body.startswith(CLEARED_MARK):
            continue
        new = (f"{CLEARED_MARK}，原文 {len(body)} 字。开头：{' '.join(body[:160].split())}…"
               "需要原文请重新调用同一个工具]")
        saved += _est_text(body) - _est_text(new)
        messages[i] = {**messages[i], "content": new}
    return int(saved)


def should_warn_compact(last_prompt_tokens: int, threshold: Optional[int] = None) -> bool:
    """Return True when history is long enough to suggest manual /compact."""
    th = threshold if threshold is not None else compact_threshold()
    return last_prompt_tokens > th


def _est_text(s: str) -> float:
    """按字符类估 token：CJK ≈ 0.75 token/字（chars//3 会低估近一半，防溢出方向不安全），
    其余（英文/代码/空白）≈ 3.8 字/token。"""
    cjk = sum(1 for ch in s if "一" <= ch <= "鿿")
    return cjk * 0.75 + (len(s) - cjk) / 3.8


def estimate_tokens(messages: list[dict]) -> int:
    """轮内粗略 token 估算（无需 provider 用量回报），CJK/其它分开计。"""
    total = 0.0
    for m in messages:
        content = m.get("content")
        if isinstance(content, str):
            total += _est_text(content)
        elif isinstance(content, list):   # 多模态：只计文本块（图片按 base64 长度算会高估几十倍）
            for b in content:
                if isinstance(b, dict) and isinstance(b.get("text"), str):
                    total += _est_text(b["text"])
        for tc in m.get("tool_calls") or []:
            args = (tc.get("function") or {}).get("arguments") or ""
            total += _est_text(args if isinstance(args, str) else json.dumps(args, ensure_ascii=False))
    return int(total)


def should_compact_midturn(est_tokens: int, threshold: Optional[int] = None) -> bool:
    """轮内是否该压缩：越过硬上限一律压（防溢出崩溃）；开了自动压缩则到软阈值也压。"""
    if est_tokens > hard_ceiling():
        return True
    return should_compact(est_tokens, threshold)


def _pair_safe_split(history: list[dict], keep_recent: int) -> int:
    """返回切分下标 idx：history[:idx] 摘要、history[idx:] 原文保留。
    向前回退保证保留区不以 tool 开头——tool 消息必须紧跟它的 assistant.tool_calls，
    撕开配对会让 OpenAI 格式请求直接报错。回退方向是"多保不少保"，安全。"""
    idx = max(0, len(history) - max(0, keep_recent))
    while 0 < idx < len(history) and history[idx].get("role") == "tool":
        idx -= 1        # 回退到该 tool 串前面的 assistant(tool_calls) 上
    return idx


def _keep_recent_setting(keep_recent: Optional[int]) -> int:
    if keep_recent is not None:
        return keep_recent
    try:
        return int(config.get_setting("compact_keep_recent", DEFAULT_KEEP_RECENT))
    except (TypeError, ValueError):
        return DEFAULT_KEEP_RECENT


def _split_for_compaction(messages: list[dict], keep_recent: Optional[int] = None):
    """返回 (system, 待摘要段, 原样保留段)。`compact` 与 `compactible_tokens` 共用同一套
    切分 —— 判定"值不值得压"和"实际压什么"必须是同一段，否则闸门和执行会各说各话。"""
    keep_recent = _keep_recent_setting(keep_recent)
    system = messages[0] if (messages and messages[0].get("role") == "system") else None
    history = messages[1:] if system else messages
    split = _pair_safe_split(history, keep_recent)
    if split < 4 <= len(history):
        split = _pair_safe_split(history, 0)   # 历史短但需要压（如防溢出）：退回全量摘要
    return system, history[:split], history[split:]


def compactible_tokens(messages: list[dict], keep_recent: Optional[int] = None) -> int:
    """这次压缩**能吃掉**多少 token：system 与保留区之外的那一段。

    压缩永远动不了 system（`keep_system=True`），也不动保留区。所以"用量越过阈值"
    从来就不等于"压缩帮得上忙"。太短不值得压的那一段返回 0。
    """
    _system, old, _recent = _split_for_compaction(messages, keep_recent)
    return estimate_tokens(old) if len(old) >= 4 else 0


def worth_compacting(messages: list[dict], keep_recent: Optional[int] = None) -> bool:
    """**自动**压缩该不该跑。手动 `/compact` 不问这一句 —— 用户明确要求就照跑。

    `should_compact*` 回答的是"用量到没到阈值"，这里回答的是另一个问题："压了有用吗"。
    两个都点头才动手，否则阈值被调到 system 提示词以下时会陷入反复空压。
    """
    return compactible_tokens(messages, keep_recent) >= MIN_COMPACTIBLE_TOKENS


def compact(messages: list[dict], provider, *, keep_system: bool = True,
            keep_recent: Optional[int] = None, extra_note: str = "",
            return_usage: bool = False, purpose: Optional[str] = None):
    """把旧历史压成摘要、保留最近 keep_recent 条消息原文（在 tool 配对边界切分）。
    返回 (新消息列表, 摘要文本)。失败则原样返回。
    新列表 = [system?, {user: 摘要}, {assistant: 确认}] + 最近原文。keep_recent=0 即旧行为全量摘要。

    extra_note：**原样**接在摘要后面的结构化状态（当前用于任务计划）。摘要是散文、
    会走样，而"计划到第几步了"是状态，压一次就该原样过一次，不能交给模型复述。

    return_usage=True 时返回 (新消息列表, 摘要, 用量估算) 三元组 —— 压缩是**运行时自己
    发起**的一次模型调用，钱是真花的，成本闸不能把它漏在外面。默认 False，老调用方不变。

    purpose：本次压缩的用途。不传时仍把摘要原样单参交给 reflect_summary_async，
    由后者默认拒绝；显式受限用途在这里直接拦掉，不触碰异步反思。"""

    def _out(msgs, summary, usage=None):
        return (msgs, summary, usage or {}) if return_usage else (msgs, summary)

    system, old, recent = _split_for_compaction(messages, keep_recent)
    if len(old) < 4:
        return _out(messages, "")   # 太短不值得压
    text = _render_history(old)
    try:
        summary = provider.complete(_SUMMARY_SYS, text, temperature=0.2, timeout=120.0)
    except Exception:
        return _out(messages, "")
    if not summary.strip():
        return _out(messages, "")
    new: list[dict] = []
    if system and keep_system:
        new.append(system)
    body = summary.strip()
    if extra_note.strip():
        body += "\n\n" + extra_note.strip()
    new.append({"role": "user",
                "content": transcript.gate_text(transcript.COMPACT_SUMMARY, f"\n{body}")})
    new.append({"role": "assistant", "content": transcript.COMPACT_ACK})
    new.extend(recent)
    # 压缩前把这段对话里值得长期记住的东西捞出来。
    #
    # **不压缩就丢了**：被压掉的那一段往往正是"结论是怎么来的"，而摘要只进这一条
    # 会话的上下文、换个会话就没了。这里复用刚生成的 summary 而不是把 old 消息再
    # 喂一遍模型 —— 同一段对话没必要付两次钱，而且摘要本身已经提炼过。
    try:
        from . import memory_reflect
        # 未标用途时保持原样单参调用，由 reflect_summary_async 默认拒绝；
        # 显式受限用途在压缩处就拦住；只有显式授权用途才把用途传下去。
        if purpose is None:
            memory_reflect.reflect_summary_async(summary.strip())
        elif memory_reflect._is_authorized_purpose(purpose):
            memory_reflect.reflect_summary_async(summary.strip(), purpose=purpose)
    except Exception:  # noqa: BLE001 —— 记忆是锦上添花，压缩绝不能因它失败
        pass
    return _out(new, summary.strip(), {"prompt_tokens": int(_est_text(text)),
                                       "completion_tokens": int(_est_text(summary))})


# ── 上下文用量快照 ─────────────────────────────────────────────────────────
# 给调用方（KLIEOP 任务台的上下文进度条）回答一件事：**这条会话把窗口用掉多少了**。
#
# 为什么不直接用服务商回报的 prompt_tokens：那是"上一次调用花了多少"，会话刚开、
# 或本轮还没发出去时它根本不存在，而进度条要在发第一句话之前就说得出话。所以这里
# 用 estimate_tokens 现算，并且**明说是估算**（estimated=True）——一个标着"估算"的
# 数比一个看起来精确其实来路不明的数诚实得多。
DEFAULT_WINDOW = 128_000

# 模型 → 上下文窗口。按 id 子串匹配，长的先匹配（gpt-4.1 要先于 gpt-4）。
# 查不到就落 DEFAULT_WINDOW —— 宁可把窗口说小（进度条偏保守），也不要凭空说成 1M。
_WINDOW_HINTS: tuple[tuple[str, int], ...] = (
    ("gpt-5.6", 1_050_000),
    ("gpt-4.1", 1_047_576),
    ("gpt-4o", 128_000),
    ("gpt-5", 400_000),
    ("o3", 200_000),
    ("claude-haiku-4", 200_000),
    ("claude-opus-4-5", 200_000),
    ("claude-sonnet-4-5", 200_000),
    ("claude-sonnet-4-2", 200_000),
    ("claude-opus-4-1", 200_000),
    ("claude-3", 200_000),
    ("claude", 1_000_000),
    ("gemini", 1_000_000),
    ("kimi-k3", 1_000_000),
    ("kimi", 256_000),
    ("moonshot", 256_000),
    ("qwen3.8", 1_000_000),
    ("qwen3.7", 1_000_000),
    ("qwen", 128_000),
    ("glm-5.2", 1_000_000),
    ("glm-5.3", 1_000_000),
    ("glm", 128_000),
    ("deepseek-flash", 1_000_000),
    ("deepseek-v4", 1_000_000),
    ("deepseek", 128_000),
    ("llama", 128_000),
)


def window_for(model: str) -> int:
    """这个模型的上下文窗口。config 的 context_window 覆盖一切（换了个窗口不一样的
    自建模型时，用户改一行配置就能让进度条说对）。"""
    try:
        override = int(config.get_setting("context_window", 0) or 0)
    except (TypeError, ValueError):
        override = 0
    if override > 0:
        return override
    # 服务商目录里写着的最准；表只是离线兜底
    try:
        from . import models as models_mod
        live = int(models_mod.catalog_meta(str(model or "")).get("window") or 0)
        if live > 0:
            return live
    except Exception:  # noqa: BLE001 —— 缓存坏了就用表
        pass
    name = str(model or "").lower()
    for key, win in _WINDOW_HINTS:
        if key in name:
            return win
    return DEFAULT_WINDOW


def _tool_tokens(tools: Optional[list]) -> int:
    """工具定义也要占窗口，而且占得不少（全量 54 个工具 ≈ 6.9K token，每一步都重发）。
    tools=None 表示"交给 agent_loop 兜底成全量"，这里跟着按全量算，否则进度条会把
    最大的一块漏掉。"""
    schemas = tools
    if schemas is None:
        try:
            from . import agent_tools
            schemas = agent_tools.TOOL_SCHEMAS
        except Exception:  # noqa: BLE001 — 取不到工具表只是少算一项，不该炸掉整轮
            return 0
    if not schemas:
        return 0
    try:
        return int(_est_text(json.dumps(schemas, ensure_ascii=False)))
    except (TypeError, ValueError):
        return 0


def _msg_text(m):
    if not isinstance(m, dict):
        return m if isinstance(m, str) else ""
    c = m.get("content")
    return (
        "\n".join(str(b.get("text") or "") for b in c if isinstance(b, dict))
        if isinstance(c, list)
        else ("" if c is None else str(c))
    )


def _msg_full(m):
    t = _msg_text(m)
    for tc in (m.get("tool_calls") or []) if isinstance(m, dict) else []:
        fn = tc.get("function") if isinstance(tc, dict) else None
        if isinstance(fn, dict):
            t += "\n%s\n%s" % (fn.get("name") or "", fn.get("arguments") or "")
    return t


def _has_pending(text):
    return bool(text) and (
        bool(re.search(r"""write_state["']?\s*[:=：]\s*["']?(unknown|written_unsettled)\b""", text, re.I))
        or any(
            k in text
            for k in ("intent_id", "idempotency_key", "requires_recheck", "禁止重发", "回查")
        )
        or ("executor" in text and "_pending" in text)
        or "executor._pending" in text
    )


def _pending_pos(text):
    found = []
    mt = re.search(
        r"""write_state["']?\s*[:=：]\s*["']?(?:unknown|written_unsettled)\b""",
        text,
        re.I,
    )
    if mt:
        found.append(mt.start())
    for k in (
        "intent_id",
        "idempotency_key",
        "requires_recheck",
        "禁止重发",
        "回查",
        "_pending",
    ):
        pos = text.find(k)
        if pos >= 0:
            found.append(pos)
    return min(found) if found else 0


def _pending_line_start(text, pos):
    line_start = text.rfind("\n", 0, pos) + 1
    brace = text.rfind("{", line_start, pos)
    cur = line_start
    for _ in range(8):
        if cur <= 0:
            break
        end = cur - 1
        prev = text.rfind("\n", 0, end) + 1
        line = text[prev:end].strip()
        if (
            not line
            or len(line) > 240
            or line.startswith("```")
            or all(ch in "-=_*~—#" for ch in line)
            or not (
                re.match(
                    r"""^\s*(?:[-*]\s*)?(?:\d+\s*[:\t|]\s*)?"""
                    r"""["']?[\w\u4e00-\u9fff.-]+["']?\s*[:=：]""",
                    line,
                )
                or line.startswith(("{", "["))
            )
        ):
            break
        cur = prev
    if cur < line_start:
        return cur
    return brace if brace >= 0 else cur


def _pending_json_starts(text):
    dec = json.JSONDecoder()
    starts = []
    for mt in re.finditer(r"\{", text):
        sub = text[mt.start() :]
        try:
            _, end = dec.raw_decode(sub)
        except ValueError:
            continue
        if _has_pending(sub[:end]):
            starts.append(mt.start())
    return starts


def _pending_tail(text):
    if not _has_pending(text):
        return 0
    first = _pending_pos(text)
    start = _pending_line_start(text, first)
    for js in _pending_json_starts(text):
        if js <= first and first - js <= 4000:
            if js < start:
                start = js
            break
    return max(0, start)


def _tool_name(schema):
    fn = schema.get("function") if isinstance(schema, dict) else None
    return (
        str((fn or {}).get("name") or "")
        if isinstance(fn, dict)
        else (str(schema.get("name") or "") if isinstance(schema, dict) else "")
    )


def _norm_set(v):
    if isinstance(v, str):
        return {v}
    return {str(x) for x in v} if v else set()


def _duty_maps():
    from .agent_tools import STEP_CAPABILITY_SPECS

    t2d, d2t = {}, {}
    for d, s in (STEP_CAPABILITY_SPECS or {}).items():
        if isinstance(s, dict) and s.get("tool"):
            t, d = str(s["tool"]), str(d)
            t2d[d], d2t[t] = t, d
    return t2d, d2t


def hard_request_limit():
    vals = [x for x in (int(hard_ceiling()), max(1, int(current_window() * 0.88))) if x > 0]
    return min(vals) if vals else 2000


def _first_user_index(ctx, messages):
    p = getattr(ctx, "persisted_user_message", None)
    text = _msg_text(p) if isinstance(p, dict) else (p if isinstance(p, str) else "")
    for want in (True, False):
        for i in range(len(messages) - 1, -1, -1):
            m = messages[i]
            if isinstance(m, dict) and m.get("role") == "user" and (not want or (text and text in _msg_text(m))):
                return i
    return len(messages)


def turn_anchor(ctx, messages):
    return (_first_user_index(ctx, messages), len(messages))


def _parse_result(text):
    if not isinstance(text, str):
        return None
    d = {"fields": []}
    for line in text.splitlines():
        mt = re.match(r"^\s*([A-Za-z_]+)\s*:\s*(.*)$", line)
        if not mt:
            continue
        k, v = mt.group(1).lower(), mt.group(2).strip()
        if k == "field":
            d["fields"].append(v)
        elif k in ("source", "window", "version", "ref", "sku", "status"):
            ms = re.match(r"(ok|empty|failed|unqueried)(?:\b|\s|（|\()", v, re.I) if k == "status" else None
            d[k] = ms.group(1).lower() if ms else v
    return d if d.get("status") in ("ok", "empty", "failed", "unqueried") else None


def _result_check(ctx, duty, parsed):
    s = getattr(ctx, "step_sources", None)
    proj = s.get(duty) if isinstance(s, dict) else None
    proj = proj if isinstance(proj, dict) else {}
    sku = str(getattr(ctx, "step_sku", "") or "")
    if not parsed.get("sku") or (sku and str(parsed["sku"]).strip() != sku):
        return "mismatch"
    for k in ("source", "window", "version", "ref"):
        exp, got = proj.get(k), parsed.get(k)
        if exp not in (None, "") and got in (None, ""):
            return "invalid"
        if exp not in (None, "") and str(got).strip() != str(exp).strip():
            return "mismatch"
    return "ok" if parsed.get("version") else "invalid"


def _step_snapshot(ctx):
    from copy import deepcopy

    keys = "step_mode step_authorized step_scope authorized_scope step_marketplace step_sku step_auth_version step_roles step_selected step_needs step_catalog_duties step_mounted allowed_tools step_use_tools step_sources step_max_steps session_id turn_id task_id".split()
    return {k: deepcopy(getattr(ctx, k, None)) for k in keys}


def _identity_ok(ctx):
    from .agent_tools import _step_identity_ok

    return bool(_step_identity_ok(ctx))


def _llm_error(message):
    from .providers import LLMError

    return LLMError(message)


def _prompt_block(ctx, roles, selected, needs, catalog, mounted, sources, use_tools):
    from copy import deepcopy
    from types import SimpleNamespace
    from .service import _step_prompt_block

    c = dict(
        step_authorized=bool(getattr(ctx, "step_authorized", False)),
        step_scope=getattr(ctx, "step_scope", None),
        step_marketplace=getattr(ctx, "step_marketplace", None),
        step_sku=getattr(ctx, "step_sku", None),
        step_auth_version=getattr(ctx, "step_auth_version", None),
        step_roles=set(roles),
        step_selected=set(selected),
        step_needs=set(needs),
        step_catalog_duties=set(catalog),
        step_mounted=set(mounted),
        step_max_steps=getattr(ctx, "step_max_steps", 0),
        step_use_tools=bool(use_tools),
        step_sources=deepcopy(sources),
    )
    block = _step_prompt_block(SimpleNamespace(**c))
    return block if isinstance(block, str) else ""


def _split_user(ctx, message):
    content, marker = _msg_text(message), "[本步状态 / 预算]"
    p = getattr(ctx, "persisted_user_message", None)
    ptext = _msg_text(p) if isinstance(p, dict) else (p if isinstance(p, str) else "")
    if ptext and content.startswith(ptext):
        rest = content[len(ptext) :]
        cut = rest.find(marker)
        return (ptext + rest[:cut].rstrip("\n"), rest[cut:]) if cut >= 0 else (content, "")
    pos = content.find(marker)
    return (content[:pos].rstrip("\n"), content[pos:]) if pos >= 0 else (content, "")


def _old_pending_keep(messages, user_idx):
    keep, tids = set(), {}
    for i in range(min(user_idx, len(messages))):
        m = messages[i]
        if not isinstance(m, dict) or m.get("role") == "system" or not _has_pending(_msg_full(m)):
            continue
        keep.add(i)
        if m.get("role") != "tool":
            continue
        tid = str(m.get("tool_call_id") or "")
        for j in range(i - 1, -1, -1):
            am = messages[j]
            if (
                isinstance(am, dict)
                and am.get("role") == "assistant"
                and any(isinstance(tc, dict) and str(tc.get("id") or "") == tid for tc in am.get("tool_calls") or [])
            ):
                keep.add(j)
                tids.setdefault(j, set()).add(tid)
                break
    return keep, tids


def _old_pending_copy(m, tids):
    from copy import deepcopy

    n, pending = deepcopy(m), _has_pending(_msg_text(m))
    if n.get("role") == "assistant" and n.get("tool_calls"):
        kept = [tc for tc in n.get("tool_calls") or [] if isinstance(tc, dict) and str(tc.get("id") or "") in tids]
        if kept:
            n["tool_calls"] = kept
            n["content"] = None if not pending else n.get("content")
            return n
        if pending:
            n.pop("tool_calls", None)
            return n
        return None
    return n


def _step_clean(ctx, messages, user_idx, feedback_start, effective, info, keep_idx, keep_tids):
    from copy import deepcopy

    t2d, d2t = info["tool_by_duty"], info["duty_by_tool"]
    eff_tools = {t2d[d] for d in effective} & info["mounted"] & info["allowed"]
    calls = {}
    for i, m in enumerate(messages):
        if i < user_idx or not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        for tc in m.get("tool_calls") or []:
            if isinstance(tc, dict):
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                name = str(fn.get("name") or tc.get("name") or "")
                calls[str(tc.get("id") or "")] = (i, name, d2t.get(name))
    valid, completed = set(), set()
    for i, m in enumerate(messages):
        if i < feedback_start or i < user_idx or not isinstance(m, dict) or m.get("role") != "tool":
            continue
        tid = str(m.get("tool_call_id") or "")
        meta = calls.get(tid)
        parsed = _parse_result(_msg_text(m)) if meta and meta[2] and meta[1] in eff_tools else None
        if not parsed:
            continue
        chk = _result_check(ctx, meta[2], parsed)
        if chk == "mismatch":
            raise _llm_error("步骤来源版本或店铺/SKU 已变化，停止。")
        if chk == "ok":
            valid.add(tid)
            completed.add(meta[2]) if parsed["status"] in ("ok", "empty") else None
    out, user_pos = [], None
    for i, m in enumerate(messages):
        if not isinstance(m, dict):
            continue
        role, pending = m.get("role"), _has_pending(_msg_text(m))
        if role == "system" or (role == "user" and i > user_idx):
            out.append(deepcopy(m))
        elif i < user_idx:
            n = _old_pending_copy(m, keep_tids.get(i, set())) if i in keep_idx else None
            if n is not None:
                out.append(n)
        elif i == user_idx and role == "user":
            user_pos = len(out)
            out.append(deepcopy(m))
        elif role == "assistant" and m.get("tool_calls"):
            kept = [
                deepcopy(tc)
                for tc in m.get("tool_calls") or []
                if isinstance(tc, dict) and str(tc.get("id") or "") in valid
            ]
            n = deepcopy(m)
            if kept:
                n["tool_calls"] = kept
                n["content"] = None if not pending else n.get("content")
                out.append(n)
            elif pending:
                n.pop("tool_calls", None)
                out.append(n)
        elif role == "assistant" and pending:
            out.append(deepcopy(m))
        elif role == "tool" and (i in keep_idx or (str(m.get("tool_call_id") or "") in valid and i >= feedback_start)):
            out.append(deepcopy(m))
    return out, completed, user_pos


def _invalid_step_messages(ctx, messages, user_idx, keep_idx, keep_tids):
    from copy import deepcopy

    out = []
    for i, m in enumerate(messages):
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role == "system":
            out.append(deepcopy(m))
        elif i < user_idx:
            n = _old_pending_copy(m, keep_tids.get(i, set())) if i in keep_idx else None
            if n is not None:
                out.append(n)
        elif role == "user":
            n = deepcopy(m)
            if i == user_idx:
                n["content"] = _split_user(ctx, m)[0]
            out.append(n)
    return out


def _step_tool_schemas(names, base_tools):
    if not names:
        return []
    from copy import deepcopy
    from .agent_tools import step_tool_schemas

    schemas = deepcopy(list(step_tool_schemas(set(names))))
    order = {_tool_name(s): i for i, s in enumerate(base_tools)}
    schemas.sort(key=lambda s: order.get(_tool_name(s), len(order)))
    return schemas


def _protected_msg(m, i, user_idx, step_mode):
    if not isinstance(m, dict):
        return True
    role, txt = m.get("role"), _msg_full(m)
    if role == "system" or (role == "user" and (step_mode or i >= user_idx)):
        return True
    return bool(
        _has_pending(txt)
        or any(
            k in txt
            for k in ("±20%", "硬闸", "系统安全", "只读", "审批", "取消", "read_only", "readonly", "approval", "cancel")
        )
        or (re.search(r"(?im)^\s*source\s*:", txt) and re.search(r"(?im)^\s*(status|window|version|ref|sku)\s*:", txt))
    )


def _tool_essential(schema):
    name, text = _tool_name(schema).lower(), json.dumps(schema, ensure_ascii=False).lower()
    return (
        any(k in name for k in ("approval", "approve", "cancel", "read_only", "readonly"))
        or ("取消" in text or "cancel" in text)
        or (
            ("只读" in text or "read_only" in text or "readonly" in text)
            and ("审批" in text or "approval" in text or "approve" in text)
        )
    )


def _trim_budget(ctx, messages, tools, step_mode, user_idx):
    from copy import deepcopy

    msgs, tool_list = deepcopy(messages), deepcopy(tools)
    hard = hard_request_limit()
    total = estimate_tokens(msgs) + _tool_tokens(tool_list)
    target = hard
    if total <= hard and should_compact_midturn(total):
        soft = compact_threshold()
        if 0 < soft < hard and total > soft:
            target = soft
    protected = {i for i, m in enumerate(msgs) if _protected_msg(m, i, user_idx, step_mode)}
    turns, i = [], 0
    while i < len(msgs):
        m, unit, j = msgs[i], [i], i + 1
        if isinstance(m, dict) and m.get("role") == "user":
            while j < len(msgs) and not (
                isinstance(msgs[j], dict) and msgs[j].get("role") in ("user", "system")
            ):
                unit.append(j)
                j += 1
        elif isinstance(m, dict) and m.get("role") == "assistant" and m.get("tool_calls"):
            while j < len(msgs) and isinstance(msgs[j], dict) and msgs[j].get("role") == "tool":
                unit.append(j)
                j += 1
        turns.append(unit)
        i = j
    guarded = {k for unit in turns if any(k in protected for k in unit) for k in unit}
    pieces, i = [], 0
    while i < len(msgs):
        m, unit, j = msgs[i], [i], i + 1
        if isinstance(m, dict) and m.get("role") == "assistant" and m.get("tool_calls"):
            while j < len(msgs) and isinstance(msgs[j], dict) and msgs[j].get("role") == "tool":
                unit.append(j)
                j += 1
        pieces.append(unit)
        i = j
    idx_tok = {k: estimate_tokens([msgs[k]]) for k in range(len(msgs))}
    removed = set()

    def take(unit):
        nonlocal total
        fresh = [k for k in unit if k not in removed]
        if not fresh:
            return
        removed.update(fresh)
        total = max(0, total - sum(idx_tok[k] for k in fresh))

    ex_re = re.compile(r"可选示例|示例(?:数据|回答|对话)?|例如|比如|for example|\bexample\b", re.I)
    for unit in pieces:
        if total <= target:
            break
        if any(k in guarded for k in unit):
            continue
        if any(isinstance(msgs[k], dict) and msgs[k].get("role") == "user" for k in unit):
            continue
        if ex_re.search("\n".join(_msg_full(msgs[k]) for k in unit)):
            take(unit)
    for unit in turns:
        if total <= target:
            break
        if any(k in guarded for k in unit) or not all(k < user_idx for k in unit):
            continue
        take(unit)
    alive = [k for k in range(len(msgs)) if k not in removed]
    total = estimate_tokens([msgs[k] for k in alive]) + _tool_tokens(tool_list)
    suffix = "…[按预算省略]"
    for k in alive:
        if total <= target:
            break
        m = msgs[k]
        if not isinstance(m, dict) or not isinstance(m.get("content"), str):
            continue
        if m.get("role") == "system" or (m.get("role") == "user" and (step_mode or k >= user_idx)):
            continue
        content = m["content"]
        if _has_pending(content):
            tail = _pending_tail(content)
            if tail > 0 and not _protected_msg(
                {"role": "assistant", "content": content[:tail]}, k, user_idx, step_mode
            ):
                before = estimate_tokens([m])
                m["content"] = content[tail:]
                total -= before - estimate_tokens([m])
    for cap in (240, 80):
        if total <= target:
            break
        for k in alive:
            if total <= target:
                break
            if k in protected:
                continue
            m = msgs[k]
            if not isinstance(m, dict) or not isinstance(m.get("content"), str):
                continue
            role, content = m.get("role"), m["content"]
            if role == "system" or (role == "user" and (step_mode or k >= user_idx)):
                continue
            if _has_pending(content) or len(content) <= cap:
                continue
            use_cap = cap if len(content) > cap + len(suffix) else len(content) - len(suffix) - 1
            if use_cap <= 0:
                continue
            new = content[:use_cap] + suffix
            if len(new) >= len(content):
                continue
            before = estimate_tokens([m])
            m["content"] = new
            total -= before - estimate_tokens([m])
    while total > target and tool_list and not step_mode:
        cand = [k for k, s in enumerate(tool_list) if not _tool_essential(s)]
        if not cand:
            break
        idx = max(cand, key=lambda x: len(json.dumps(tool_list[x], ensure_ascii=False)))
        before_tools = _tool_tokens(tool_list)
        tool_list.pop(idx)
        total -= before_tools - _tool_tokens(tool_list)
    out = [msgs[k] for k in alive]
    if estimate_tokens(out) + _tool_tokens(tool_list) > hard:
        raise _llm_error("请求超过上下文硬上限，已在调用模型前停止。")
    return out, tool_list


def compact_unfit_warning(messages, tools=None):
    est = estimate_tokens(messages)
    total = est + (_tool_tokens(tools) if tools else 0)
    if not should_compact_midturn(total) or worth_compacting(messages):
        return None
    soft, hard = compact_threshold(), hard_request_limit()
    if not (0 < soft < hard and soft < total <= hard):
        return None
    return (
        f"上下文约 {est} tok 已越过压缩阈值，但可压缩的历史不足 "
        f"{MIN_COMPACTIBLE_TOKENS} tok —— 占用主要来自 system 提示词与"
        "工具定义，压缩帮不上忙，本轮跳过。若长期如此，请把 compact_at_tokens "
        "调到 system 提示词之上（config set compact_at_tokens <n>）。"
    )


def _permission_keys():
    return ("step_roles", "step_selected", "step_needs", "step_catalog_duties", "step_mounted", "allowed_tools")


def _permissions_expanded(prev_snap, snap):
    for k in _permission_keys():
        if _norm_set(snap.get(k)) - _norm_set(prev_snap.get(k)):
            return True
    if snap.get("step_use_tools") and not prev_snap.get("step_use_tools"):
        return True
    prev_src = prev_snap.get("step_sources") if isinstance(prev_snap.get("step_sources"), dict) else {}
    cur_src = snap.get("step_sources") if isinstance(snap.get("step_sources"), dict) else {}
    return bool(set(cur_src) - set(prev_src))


def _source_changed(prev_snap, snap, duties):
    prev_src = prev_snap.get("step_sources") if isinstance(prev_snap.get("step_sources"), dict) else {}
    cur_src = snap.get("step_sources") if isinstance(snap.get("step_sources"), dict) else {}
    for d in duties:
        a, b = prev_src.get(d), cur_src.get(d)
        if not isinstance(a, dict) or not isinstance(b, dict):
            return True
        for k in ("source", "window", "version", "ref"):
            if a.get(k) != b.get(k):
                return True
    return False


def _effective_ctx(ctx):
    t2d, d2t = _duty_maps()
    known = set(t2d)

    def duties(key):
        return {d for d in _norm_set(getattr(ctx, key, ())) if d in known}

    roles, selected = duties("step_roles"), duties("step_selected")
    needs, catalog = duties("step_needs"), duties("step_catalog_duties")
    mounted, allowed = _norm_set(getattr(ctx, "step_mounted", ())), _norm_set(getattr(ctx, "allowed_tools", ()))
    md = {d2t[n] for n in mounted if n in d2t}
    ad = {d2t[n] for n in allowed if n in d2t}
    src = getattr(ctx, "step_sources", None)
    src_duties = {d for d in src if d in known} if isinstance(src, dict) else set()
    return roles & selected & needs & catalog & md & ad & src_duties, t2d, mounted, allowed


def prepare_request(ctx, messages, tools, step_idx=0, anchor=None, prev_state=None):
    from copy import deepcopy

    base_tools = list(tools or [])
    is_step = bool(getattr(ctx, "step_mode", False))
    if prev_state and bool(prev_state.get("step_mode")) != is_step:
        raise _llm_error("步骤模式在轮内切换，停止。")
    uid, fs = (
        (_first_user_index(ctx, messages), len(messages) if step_idx == 0 else 0)
        if anchor is None
        else (int(anchor[0]), int(anchor[1]))
    )
    if anchor is None and step_idx != 0:
        fs = min(len(messages), uid + 1)
    if not is_step:
        out, out_tools = _trim_budget(ctx, messages, base_tools, False, uid)
        return (
            out,
            out_tools,
            {"step_mode": False, "step_idx": step_idx, "allowed_tool_names": {_tool_name(s) for s in out_tools}},
        )
    t2d, d2t = _duty_maps()
    known = set(t2d)

    def duty_set(key, default=None):
        return _norm_set(getattr(ctx, key, default)) & known

    roles, selected, needs, catalog = [
        duty_set(k, ()) for k in ("step_roles", "step_selected", "step_needs", "step_catalog_duties")
    ]
    mounted, allowed = _norm_set(getattr(ctx, "step_mounted", None)), _norm_set(getattr(ctx, "allowed_tools", None))
    sources = {
        d: deepcopy(v)
        for d, v in (getattr(ctx, "step_sources", None) or {}).items()
        if d in known and isinstance(v, dict)
    }
    md, ad = {d2t[n] for n in mounted if n in d2t}, {d2t[n] for n in allowed if n in d2t}
    effective = roles & selected & needs & catalog & md & ad & set(sources)
    info = {"mounted": mounted, "allowed": allowed, "tool_by_duty": t2d, "duty_by_tool": d2t}
    keep_idx, keep_tids = _old_pending_keep(messages, uid)
    prior = any(isinstance(m, dict) and m.get("role") in ("assistant", "tool") for m in messages[uid:])
    snap = _step_snapshot(ctx)
    if not _identity_ok(ctx):
        if prior or (prev_state and prev_state.get("step_mode")):
            raise _llm_error("步骤身份、店铺、授权或版本已变化，停止。")
        out, out_tools = _trim_budget(
            ctx, _invalid_step_messages(ctx, messages, uid, keep_idx, keep_tids), [], True, uid
        )
        return (
            out,
            out_tools,
            {
                "step_mode": True,
                "step_idx": step_idx,
                "authorized": False,
                "snapshot": snap,
                "allowed_tool_names": set(),
                "effective_duties": (),
                "source_versions": {},
            },
        )
    if prev_state and prev_state.get("step_mode"):
        prev_snap = prev_state.get("snapshot") or {}
        for k in (
            "step_mode",
            "step_authorized",
            "step_scope",
            "authorized_scope",
            "step_marketplace",
            "step_sku",
            "step_auth_version",
            "session_id",
            "turn_id",
            "task_id",
        ):
            if prev_snap.get(k) != snap.get(k):
                raise _llm_error("步骤身份、店铺、授权或版本已变化，停止。")
        if _permissions_expanded(prev_snap, snap):
            raise _llm_error("步骤权限扩大，停止。")
        if "effective_duties" in prev_state:
            effective &= set(prev_state.get("effective_duties") or ())
        if _source_changed(prev_snap, snap, effective):
            raise _llm_error("来源版本已变化，停止。")
    if prior and (not roles or not mounted or not allowed):
        raise _llm_error("步骤授权已撤销，停止。")
    out, completed, user_pos = _step_clean(ctx, messages, uid, fs, effective, info, keep_idx, keep_tids)
    if (
        prev_state
        and prev_state.get("step_mode")
        and prev_state.get("effective_duties")
        and not effective
        and not set(prev_state.get("effective_duties") or ()) <= completed
    ):
        raise _llm_error("步骤授权已撤销，停止。")
    if prior and not effective and not completed:
        raise _llm_error("步骤授权已撤销，停止。")
    available, remaining = {_tool_name(s) for s in base_tools}, effective - completed
    use_tools = bool(getattr(ctx, "step_use_tools", False))
    request_names = (
        set() if not use_tools else ({t2d[d] for d in remaining if d in t2d} & mounted & allowed & available)
    )
    out_tools = _step_tool_schemas(request_names, base_tools)
    if user_pos is not None and isinstance(out[user_pos], dict) and out[user_pos].get("role") == "user":
        base, _ = _split_user(ctx, out[user_pos])
        if not selected or not use_tools:
            block = _prompt_block(ctx, roles, selected, needs, catalog, mounted, sources, use_tools)
        elif remaining:
            block = _prompt_block(
                ctx,
                remaining,
                remaining,
                remaining,
                remaining,
                request_names,
                {d: deepcopy(sources[d]) for d in remaining if d in sources},
                True,
            )
        else:
            block = _prompt_block(
                ctx,
                effective,
                effective,
                effective,
                effective,
                request_names,
                {d: deepcopy(sources[d]) for d in effective if d in sources},
                use_tools,
            )
        out[user_pos]["content"] = base + ("\n\n" + block.lstrip("\n") if block.strip() else "")
    out, out_tools = _trim_budget(ctx, out, out_tools, True, uid)
    return (
        out,
        out_tools,
        {
            "step_mode": True,
            "step_idx": step_idx,
            "authorized": True,
            "snapshot": snap,
            "allowed_tool_names": {_tool_name(s) for s in out_tools},
            "effective_duties": tuple(sorted(effective)),
            "source_versions": {d: deepcopy((sources.get(d) or {}).get("version")) for d in effective},
        },
    )


def guard_step_dispatch(ctx, request_state, tool_calls, defer_unallowed=False):
    if not request_state or not request_state.get("step_mode") or not tool_calls:
        return
    if not getattr(ctx, "step_mode", False):
        raise _llm_error("步骤模式已关闭，停止工具分派。")
    prev_snap, snap = request_state.get("snapshot") or {}, _step_snapshot(ctx)
    for k in (
        "step_mode",
        "step_authorized",
        "step_scope",
        "authorized_scope",
        "step_marketplace",
        "step_sku",
        "step_auth_version",
        "session_id",
        "turn_id",
        "task_id",
    ):
        if prev_snap.get(k) != snap.get(k):
            raise _llm_error("步骤身份、店铺、授权或版本已变化，停止工具分派。")
    if _permissions_expanded(prev_snap, snap):
        raise _llm_error("步骤权限扩大，停止工具分派。")
    prev_eff = set(request_state.get("effective_duties") or ())
    if _identity_ok(ctx):
        cur_eff, t2d, mounted, allowed = _effective_ctx(ctx)
        if cur_eff - prev_eff:
            raise _llm_error("步骤权限扩大，停止工具分派。")
        if _source_changed(prev_snap, snap, cur_eff):
            raise _llm_error("来源版本已变化，停止工具分派。")
        cur_tools = (
            {t2d[d] for d in cur_eff if t2d[d] in mounted and t2d[d] in allowed}
            if snap.get("step_use_tools")
            else set()
        )
    else:
        if request_state.get("authorized", True):
            raise _llm_error("步骤授权已撤销，停止工具分派。")
        cur_tools = set()
    allowed_tools, ctx_allowed = (
        set(request_state.get("allowed_tool_names") or ()),
        _norm_set(getattr(ctx, "allowed_tools", ())),
    )
    for tc in tool_calls:
        fn = tc.get("function") if isinstance(tc, dict) and isinstance(tc.get("function"), dict) else {}
        name = str(fn.get("name") or tc.get("name") or "") if isinstance(tc, dict) else ""
        if name and name in allowed_tools and name in cur_tools:
            continue
        if name and name in allowed_tools:
            raise _llm_error("工具调用已不在本步授权交集内，停止分派。")
        if defer_unallowed and name and name not in ctx_allowed:
            continue
        raise _llm_error("工具调用不在本步授权交集内，停止分派。")


def snapshot(messages: list[dict], tools: Optional[list] = None, model: str = "") -> dict:
    """上下文占用快照：{used, window, percent, breakdown{system,tools,messages}, estimated}。

    分三档是因为"用满了"的成因完全不同：系统提示词大 = 人设/板块桥太长，工具大 =
    挂了全量工具，对话消息大 = 该压缩了。只报一个总数的话，用户只知道满了、不知道
    该动哪里。
    """
    system_msgs = [m for m in messages if m.get("role") == "system"]
    other_msgs = [m for m in messages if m.get("role") != "system"]
    sys_tok = estimate_tokens(system_msgs)
    msg_tok = estimate_tokens(other_msgs)
    tool_tok = _tool_tokens(tools)
    used = sys_tok + msg_tok + tool_tok
    window = window_for(model)
    return {
        "used": used,
        "window": window,
        "percent": round(used * 100.0 / window, 2) if window > 0 else 0.0,
        "breakdown": {"system": sys_tok, "tools": tool_tok, "messages": msg_tok},
        "estimated": True,
        "model": str(model or ""),
    }


# ── A03 本轮材料策略：问候 / 公开概念 / 德国站库存 ─────────────────────────
_PUNCT_RE = re.compile(r"[\s\u3000!！。.~～?？,，、…:：;；\"'“”‘’()（）\[\]【】]+")
_GREETING_RE = re.compile(
    r"^(?:(?:你好|您好|在吗|在不在|在么|在嘛|嗨|哈喽|哈咯|哈啰|早安|早上好|上午好|中午好|"
    r"下午好|晚上好|晚安|谢谢|多谢|hello|hi|hey|hiya|hithere|goodmorning|goodafternoon|"
    r"goodevening|thanks|thankyou)[呀啊哦呢嘛吧啦你]*)+$")
_ALIAS_RE = re.compile(
    r"^(?:(?:请|以后|今后|平时|你|就|可以|都)*叫我|我叫)[\u4e00-\u9fffA-Za-z0-9_\-]{1,8}[吧啊呀哦]?$")
_ASK_RE = re.compile(r"谁|什么|啥|怎么|如何|哪|吗|多少")
_PERSONAL_RE = re.compile(r"我|你|咱们|店铺|账号|账户|诊断|帮我")
_RESTRICTED_KINDS = ("greeting", "concept", "inventory")


def _compact(text: str) -> str:
    return _PUNCT_RE.sub("", str(text or "").lower())


def _is_direct_greeting(text: str) -> bool:
    norm = _compact(text)
    return bool(norm) and len(norm) <= 30 and bool(_GREETING_RE.fullmatch(norm))


def _is_alias(text: str) -> bool:
    norm = _compact(text)
    return (bool(norm) and len(norm) <= 16 and not _ASK_RE.search(norm)
            and bool(_ALIAS_RE.fullmatch(norm)))


def _is_public_concept(text: str) -> bool:
    low = re.sub(r"\s+", " ", str(text or "").strip().lower()).strip("?？。.!！")
    compact = re.sub(r"\s+", "", low)
    if not compact or len(compact) > 40 or _PERSONAL_RE.search(compact):
        return False
    if re.fullmatch(r"(?:请问)?(?:什么是|啥是|何为).{1,20}", compact):
        return True
    if re.fullmatch(
            r"(?:请问)?.{1,20}?(?:是什么意思|是啥意思|什么意思|啥意思|怎么定义|如何定义|"
            r"的定义是什么|定义是什么|的定义|怎么理解|如何理解|怎么解释|是什么|是啥)", compact):
        return True
    if re.fullmatch(r"(?:what\s+(?:is|are)|what's|define)\s+[a-z0-9 _\-/]{2,40}", low):
        return True
    return bool(re.fullmatch(r"[a-z0-9 _\-/]{2,40}\s+meaning", low))


def is_restricted(kind: object) -> bool:
    return kind in _RESTRICTED_KINDS


def classify_turn(message: str) -> str:
    """本轮材料类别：normal / greeting / concept / inventory。"""
    text = str(message or "").strip()
    if not text:
        return "normal"
    if _is_public_concept(text):
        return "concept"
    if "德国" in text and re.search(r"断货|缺货", text):
        return "inventory"
    if _is_direct_greeting(text) or _is_alias(text):
        return "greeting"
    return "normal"


def greeting_history(messages: object, limit: int = 4) -> list[str]:
    """问候轮只留直接问候与确定称呼约定，丢掉旧诊断/工具结果。"""
    if not isinstance(messages, list):
        return []
    kept: list[str] = []
    for row in messages:
        if not isinstance(row, dict) or row.get("role") != "user" or row.get("tool_calls"):
            continue
        content = row.get("content")
        if isinstance(content, str) and (
                _is_direct_greeting(content) or _is_alias(content)):
            kept.append(content.strip())
    return kept[-max(0, int(limit)):]


_INVENTORY_LABELS = (
    ("available", "可用库存(available)"),
    ("sales_window", "销售窗口(sales_window)"),
    ("sales", "窗口销量(sales)"),
    ("inbound_qty", "在途数量(inbound_qty)"),
    ("eta", "到货日期(eta)"),
    ("lead_days", "备货天数(lead_days)"),
    ("source", "来源(source)"),
    ("version", "版本(version)"),
)
_INVENTORY_DENIED = (
    "[本轮授权库存资料]\n"
    "资料不足：未提供与本次授权目标一致的有效库存资料，无法判断德国站该商品是否断货。"
    "不要推断，也不要从其他站点、历史或页面补充。")


def _inventory_scalar(value: object) -> str:
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return ""
        return str(value)
    if isinstance(value, str):
        return value.strip()
    return ""


def inventory_block(authorized_scope: object, inventory_context: object) -> str:
    """校验宿主提供的合成库存单项并渲染成仅本轮材料；失败不泄露任何传入值。"""
    scope = authorized_scope.strip() if isinstance(authorized_scope, str) else ""
    item = inventory_context if isinstance(inventory_context, dict) else None
    if not scope or item is None:
        return _INVENTORY_DENIED
    raw_scope = item.get("scope")
    if not isinstance(raw_scope, str) or raw_scope != scope:
        return _INVENTORY_DENIED
    if item.get("marketplace") != "DE":
        return _INVENTORY_DENIED
    sku = _inventory_scalar(item.get("sku"))
    if not sku:
        return _INVENTORY_DENIED
    lines = ["[本轮授权库存资料 —— 仅限本轮使用，不落盘，不得从其他站点或历史补充]",
             "市场：DE", f"SKU：{sku}"]
    for key, label in _INVENTORY_LABELS:
        value = _inventory_scalar(item.get(key))
        if key == "eta" and not value:
            value = "未知（到货日期未知）"
        lines.append(f"{label}：{value or '未知'}")
    lines.append("规则：只依据以上授权库存资料回答；未知数量或到货日期必须明示未知，"
                 "不得推断，不得从其他站点、历史或页面补全；资料不足时只提示资料不足。")
    return "\n".join(lines)
