"""Card 03：core/llm.py 的 TDD 回归测试。

覆盖四件事：
- 分层路由：fast / smart 各走各的模型，tools 与单次超时原样透传给 SDK；
- 主备降级：主模型抛错时自动落到 1 层 fallback_model，没有 fallback 时原样抛出；
- E17 成本熔断：单日累计费用超过 max_daily_cost 时立即停机、触发告警回调，
  且熔断之后不再发起下一次模型调用；
- 单次运行上限、单次耗时上限与跨日额度重置。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from cortex_agent.core.llm import CostCircuitBreakerError, LLMClient

FAST, SMART, FALLBACK = "fast-model", "smart-model", "fallback-model"
DAY = 86400
# 每 1K token 的单价：fast 一次 1K+1K 调用 = 2.0，smart = 4.0，便于手算断言。
PRICING = {"fast": (1.0, 1.0), "smart": (2.0, 2.0)}


class FakeCompletions:
    def __init__(self, responder):
        self.responder = responder
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return self.responder(kwargs)


class FakeOpenAI:
    """最小 openai 客户端替身：只实现 chat.completions.create。"""

    def __init__(self, responder):
        self.chat = SimpleNamespace(completions=FakeCompletions(responder))


def reply(prompt_tokens: int = 1000, completion_tokens: int = 1000, content: str = "ok"):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=None))],
        usage=SimpleNamespace(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens),
    )


def make_client(responder, **overrides):
    fake = FakeOpenAI(responder)
    options = {
        "client": fake,
        "fast_model": FAST,
        "smart_model": SMART,
        "fallback_model": FALLBACK,
        "pricing": PRICING,
        "max_cost_per_run": 100.0,
        "max_daily_cost": 100.0,
        "timeout_seconds": 90.0,
    }
    options.update(overrides)
    return LLMClient(**options), fake


def test_tier_routing_and_request_passthrough():
    client, fake = make_client(lambda kwargs: reply())
    tools = [{"type": "function", "function": {"name": "rules_ads"}}]
    messages = [{"role": "user", "content": "hi"}]

    client.chat(messages)
    client.chat(messages, tools=tools, tier="smart")

    first, second = fake.chat.completions.calls
    assert first["model"] == FAST
    assert first["messages"] == messages
    assert "tools" not in first  # 没工具就不传空列表
    assert first["timeout"] == 90.0
    assert second["model"] == SMART
    assert second["tools"] == tools


def test_unknown_tier_rejected_before_any_call():
    client, fake = make_client(lambda kwargs: reply())
    with pytest.raises(ValueError):
        client.chat([], tier="turbo")  # type: ignore[arg-type]
    assert fake.chat.completions.calls == []


def test_primary_failure_falls_back_to_fallback_model():
    def responder(kwargs):
        if kwargs["model"] == FAST:
            raise RuntimeError("primary down")
        return reply(content="from fallback")

    client, fake = make_client(responder)
    response = client.chat([])

    assert response.choices[0].message.content == "from fallback"
    assert [c["model"] for c in fake.chat.completions.calls] == [FAST, FALLBACK]


def test_without_fallback_primary_error_propagates():
    def responder(kwargs):
        raise RuntimeError("primary down")

    client, fake = make_client(responder, fallback_model=None)
    with pytest.raises(RuntimeError, match="primary down"):
        client.chat([])
    assert len(fake.chat.completions.calls) == 1


def test_e17_daily_cost_breaker_stops_and_alerts():
    alerts: list[str] = []
    client, fake = make_client(lambda kwargs: reply(), max_daily_cost=5.0, on_alert=alerts.append)

    client.chat([])  # 当日 2.0
    client.chat([])  # 当日 4.0
    with pytest.raises(CostCircuitBreakerError) as excinfo:
        client.chat([])  # 当日 6.0 > 5.0：立即熔断
    assert excinfo.value.kind == "daily"
    assert client.daily_cost == pytest.approx(6.0)
    assert len(alerts) == 1

    calls_at_breaker = len(fake.chat.completions.calls)
    with pytest.raises(CostCircuitBreakerError):
        client.chat([])  # 熔断后：连模型都不碰
    assert len(fake.chat.completions.calls) == calls_at_breaker
    assert len(alerts) == 2


def test_per_run_cost_breaker_and_reset():
    client, fake = make_client(lambda kwargs: reply(), max_cost_per_run=3.0)

    client.chat([])  # 本轮 2.0
    with pytest.raises(CostCircuitBreakerError) as excinfo:
        client.chat([])  # 本轮 4.0 > 3.0
    assert excinfo.value.kind == "run"

    client.reset_run()
    client.chat([])  # 清零后放行
    assert len(fake.chat.completions.calls) == 3


def test_single_call_timeout_breaker():
    now = [1000.0]
    alerts: list[str] = []

    def slow(kwargs):
        now[0] += 120.0
        return reply()

    client, _ = make_client(
        slow, clock=lambda: now[0], timeout_seconds=90.0, on_alert=alerts.append
    )
    with pytest.raises(CostCircuitBreakerError) as excinfo:
        client.chat([])
    assert excinfo.value.kind == "timeout"
    assert len(alerts) == 1


def test_daily_cost_resets_on_new_day():
    now = [0.0]
    client, _ = make_client(lambda kwargs: reply(), clock=lambda: now[0])

    client.chat([])
    assert client.daily_cost == pytest.approx(2.0)

    now[0] += DAY
    assert client.daily_cost == 0.0
    client.chat([])
    assert client.daily_cost == pytest.approx(2.0)


def test_missing_usage_counts_as_zero_cost():
    client, _ = make_client(lambda kwargs: SimpleNamespace(choices=[], usage=None))
    client.chat([])
    assert client.last_cost == 0.0
    assert client.daily_cost == 0.0


# ---- 审核修复补强：计价、usage 形态、告警隔离与时限 -------------------------

def test_smart_tier_is_priced_with_smart_rates():
    client, _ = make_client(lambda kwargs: reply())
    client.chat([], tier="smart")
    # 1K 输入 * 2.0 + 1K 输出 * 2.0（不是 fast 的 1.0/1.0）
    assert client.last_cost == pytest.approx(4.0)


def test_fallback_is_priced_by_the_model_actually_used():
    def responder(kwargs):
        if kwargs["model"] == FAST:
            raise RuntimeError("primary down")
        return reply()

    pricing = {**PRICING, FALLBACK: (3.0, 3.0)}
    client, fake = make_client(responder, pricing=pricing)
    client.chat([])

    assert [c["model"] for c in fake.chat.completions.calls] == [FAST, FALLBACK]
    # 按真正干活的 fallback 单价计费（3.0 + 3.0），绝不按请求的 fast 原模型算
    assert client.last_cost == pytest.approx(6.0)


def test_unknown_fallback_model_uses_highest_known_price():
    def responder(kwargs):
        if kwargs["model"] == FAST:
            raise RuntimeError("primary down")
        return reply()

    client, _ = make_client(responder)  # PRICING 里没有 FALLBACK
    client.chat([])
    # 明确默认策略：定价表查不到该模型时，按已知最高单价保守计费，绝不少算成本
    assert client.last_cost == pytest.approx(4.0)


def test_usage_as_mapping_is_counted():
    usage = {"prompt_tokens": 1000, "completion_tokens": 1000}
    client, _ = make_client(lambda kwargs: SimpleNamespace(choices=[], usage=usage))
    client.chat([])
    assert client.last_cost == pytest.approx(2.0)
    assert client.daily_cost == pytest.approx(2.0)


def test_alert_callback_error_never_masks_the_breaker():
    def boom(_message: str) -> None:
        raise RuntimeError("feishu down")

    client, _ = make_client(lambda kwargs: reply(), max_daily_cost=1.0, on_alert=boom)
    with pytest.raises(CostCircuitBreakerError) as excinfo:
        client.chat([])  # 当日 2.0 > 1.0：必须熔断

    assert excinfo.value.kind == "daily"
    # 回调异常被隔离记录，熔断错误本身照常抛出
    assert len(client.alert_errors) == 1
    assert isinstance(client.alert_errors[0], RuntimeError)


def test_fallback_receives_only_the_remaining_time_budget():
    now = [1000.0]

    def responder(kwargs):
        if kwargs["model"] == FAST:
            now[0] += 30.0
            raise RuntimeError("primary slow failure")
        return reply()

    client, fake = make_client(responder, clock=lambda: now[0], timeout_seconds=90.0)
    client.chat([])

    assert [c["model"] for c in fake.chat.completions.calls] == [FAST, FALLBACK]
    assert fake.chat.completions.calls[0]["timeout"] == 90.0
    # 总时限不被放大：fallback 只拿到 90 - 30 = 60 秒
    assert fake.chat.completions.calls[1]["timeout"] == pytest.approx(60.0)


def test_timeout_before_fallback_trips_breaker_with_alert():
    now = [1000.0]
    alerts: list[str] = []

    def responder(kwargs):
        now[0] += 120.0
        raise RuntimeError("primary timed out")

    client, fake = make_client(
        responder, clock=lambda: now[0], timeout_seconds=90.0, on_alert=alerts.append
    )
    with pytest.raises(CostCircuitBreakerError) as excinfo:
        client.chat([])

    assert excinfo.value.kind == "timeout"
    assert len(alerts) == 1
    # 剩余时限已为负：绝不再发起 fallback 调用
    assert [c["model"] for c in fake.chat.completions.calls] == [FAST]


def test_created_openai_client_disables_sdk_retries(monkeypatch):
    captured: dict = {}

    def fake_openai(**kwargs):
        captured.update(kwargs)
        return FakeOpenAI(lambda kwargs: reply())

    monkeypatch.setattr("cortex_agent.core.llm.OpenAI", fake_openai)
    LLMClient(fast_model=FAST, smart_model=SMART)
    # SDK 默认重试会叠加 fallback，必须显式关掉
    assert captured["max_retries"] == 0


def test_injected_client_retries_are_disabled_too():
    fake = FakeOpenAI(lambda kwargs: reply())
    fake.max_retries = 5
    LLMClient(client=fake, fast_model=FAST, smart_model=SMART)
    assert fake.max_retries == 0
