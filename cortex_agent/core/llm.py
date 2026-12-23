"""LLM 客户端：大小模型分层路由、主备降级与成本/耗时熔断。

依据 docs/refactor/02_TARGET_ARCHITECTURE.md 第 5 节补丁 #3（Token 费用与耗时熔断）
与 #6（大小模型分层路由）。只依赖官方 openai SDK 与标准库；不 import amazon/ 或 adapters/。
"""
from __future__ import annotations

import time
from typing import Any, Callable, Literal, Mapping, Optional

from openai import OpenAI

Tier = Literal["fast", "smart"]

# 每 1K token 的 (输入, 输出) 单价，币种与 max_cost_* 门槛保持一致；调用方可覆盖。
DEFAULT_PRICING: dict[str, tuple[float, float]] = {
    "fast": (0.00015, 0.0006),
    "smart": (0.0025, 0.01),
}


class CostCircuitBreakerError(RuntimeError):
    """成本或耗时越过上限：立即停机，绝不再发起模型调用。"""

    def __init__(self, kind: str, spent: float, limit: float) -> None:
        self.kind = kind
        self.spent = spent
        self.limit = limit
        super().__init__(
            f"熔断[{kind}]：已累计 {spent:.4f}，上限 {limit:.4f}；立即停机，不再调用模型"
        )


class LLMClient:
    """官方 OpenAI SDK 的薄封装：按 tier 选模型，主模型失败只降级一层。"""

    def __init__(
        self,
        client: Optional[OpenAI] = None,
        *,
        fast_model: str,
        smart_model: str,
        fallback_model: Optional[str] = None,
        pricing: Optional[Mapping[str, tuple[float, float]]] = None,
        max_cost_per_run: float = 2.0,
        max_daily_cost: float = 50.0,
        timeout_seconds: float = 90.0,
        on_alert: Optional[Callable[[str], None]] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._client = client if client is not None else OpenAI()
        self.fast_model = fast_model
        self.smart_model = smart_model
        self.fallback_model = fallback_model
        self.pricing = {**DEFAULT_PRICING, **dict(pricing or {})}
        self.max_cost_per_run = float(max_cost_per_run)
        self.max_daily_cost = float(max_daily_cost)
        self.timeout_seconds = float(timeout_seconds)
        self.on_alert = on_alert
        self._clock = clock
        self._daily_key = self._today()
        self._daily_cost = 0.0
        self.run_cost = 0.0
        self.last_cost = 0.0

    @property
    def daily_cost(self) -> float:
        """当日累计成本；跨日时读取即自动归零。"""
        self._refresh_day()
        return self._daily_cost

    # ---- 对外接口 ---------------------------------------------------------
    def chat(self, messages: list, tools: Optional[list] = None,
             tier: Tier = "fast") -> Any:
        """调一次模型：按 tier 路由，主模型失败降级到 fallback，全程记账熔断。"""
        if tier not in ("fast", "smart"):
            raise ValueError(f"未知 tier: {tier!r}，只允许 'fast' 或 'smart'")
        self._refresh_day()
        self._guard_before_call()

        model = self.smart_model if tier == "smart" else self.fast_model
        started = self._clock()
        try:
            response = self._complete(model, messages, tools)
        except Exception:
            if not self.fallback_model or self.fallback_model == model:
                raise
            response = self._complete(self.fallback_model, messages, tools)

        self.last_cost = self._record_usage(response, tier)
        self._guard_after_call(self._clock() - started)
        return response

    def reset_run(self) -> None:
        """开始新一轮任务时清零单次运行成本。"""
        self.run_cost = 0.0

    # ---- 内部实现 ---------------------------------------------------------
    def _complete(self, model: str, messages: list, tools: Optional[list]) -> Any:
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "timeout": self.timeout_seconds,
        }
        if tools:
            kwargs["tools"] = tools
        return self._client.chat.completions.create(**kwargs)

    def _today(self) -> str:
        return time.strftime("%Y-%m-%d", time.localtime(self._clock()))

    def _refresh_day(self) -> None:
        today = self._today()
        if today != self._daily_key:
            self._daily_key = today
            self._daily_cost = 0.0

    def _record_usage(self, response: Any, tier: str) -> float:
        usage = getattr(response, "usage", None)
        prompt = int(getattr(usage, "prompt_tokens", 0) or 0)
        completion = int(getattr(usage, "completion_tokens", 0) or 0)
        price_in, price_out = self.pricing[tier]
        cost = prompt / 1000 * price_in + completion / 1000 * price_out
        self.run_cost += cost
        self._daily_cost += cost
        return cost

    def _guard_before_call(self) -> None:
        daily = self.daily_cost
        if daily > self.max_daily_cost:
            self._trip("daily", daily, self.max_daily_cost)
        if self.run_cost > self.max_cost_per_run:
            self._trip("run", self.run_cost, self.max_cost_per_run)

    def _guard_after_call(self, elapsed: float) -> None:
        if elapsed > self.timeout_seconds:
            self._trip("timeout", elapsed, self.timeout_seconds)
        self._guard_before_call()

    def _trip(self, kind: str, spent: float, limit: float) -> None:
        error = CostCircuitBreakerError(kind, spent, limit)
        if self.on_alert is not None:
            self.on_alert(str(error))
        raise error
