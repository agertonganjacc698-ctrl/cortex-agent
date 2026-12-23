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
