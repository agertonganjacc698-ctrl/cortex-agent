"""LLM 客户端：大小模型分层路由、主备降级与成本/耗时熔断。

依据 docs/refactor/02_TARGET_ARCHITECTURE.md 第 5 节补丁 #3/#6；只用官方 openai SDK 与标准库。
"""
from __future__ import annotations

import time
from typing import Any, Callable, Literal, Mapping, Optional

from openai import OpenAI

Tier = Literal["fast", "smart"]
# 每 1K token 的 (输入, 输出) 单价；键可为 tier 或具体模型名：模型名优先，tier 仅作主模型别名。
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
        if client is None:
            # SDK 默认带重试，会和 fallback 叠成多倍调用，必须显式关掉。
            self._client = OpenAI(max_retries=0)
        else:
            self._client = client
            if hasattr(self._client, "max_retries"):
                self._client.max_retries = 0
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
        self.alert_errors: list[Exception] = []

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
            response = self._complete(model, messages, tools, self.timeout_seconds)
        except Exception:
            elapsed = self._clock() - started
            if not self.fallback_model or self.fallback_model == model:
                self._trip_if_timed_out(elapsed)
                raise
            # 总时限不得被 fallback 放大：只把剩余时间交给下一次调用。
            remaining = self.timeout_seconds - elapsed
            if remaining <= 0:
                self._trip("timeout", elapsed, self.timeout_seconds)
            try:
                response = self._complete(self.fallback_model, messages, tools, remaining)
            except Exception:
                self._trip_if_timed_out(self._clock() - started)
                raise
            model = self.fallback_model

        self.last_cost = self._record_usage(response, model, tier)
        self._guard_after_call(self._clock() - started)
        return response

    def reset_run(self) -> None:
        """开始新一轮任务时清零单次运行成本。"""
        self.run_cost = 0.0

    def _complete(self, model: str, messages: list, tools: Optional[list],
                  timeout: float) -> Any:
        kwargs: dict[str, Any] = {"model": model, "messages": messages, "timeout": timeout}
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

    def _record_usage(self, response: Any, model: str, tier: str) -> float:
        usage = getattr(response, "usage", None)
        prompt = self._usage_tokens(usage, "prompt_tokens")
        completion = self._usage_tokens(usage, "completion_tokens")
        price_in, price_out = self._price_for(model, tier)
        cost = prompt / 1000 * price_in + completion / 1000 * price_out
        self.run_cost += cost
        self._daily_cost += cost
        return cost

    @staticmethod
    def _usage_tokens(usage: Any, key: str) -> int:
        """usage 既可能是 SDK 对象，也可能是 OpenAI 兼容服务的 dict。"""
        if usage is None:
            return 0
        value = usage.get(key, 0) if isinstance(usage, Mapping) else getattr(usage, key, 0)
        return int(value or 0)

    def _price_for(self, model: str, tier: str) -> tuple[float, float]:
        """按实际调用的模型定价；查不到就按已知最高价保守计费，绝不少算成本。"""
        if model in self.pricing:
            return self.pricing[model]
        primary = self.smart_model if tier == "smart" else self.fast_model
        if model == primary and tier in self.pricing:
            return self.pricing[tier]
        return max(self.pricing.values())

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

    def _trip_if_timed_out(self, elapsed: float) -> None:
        if elapsed > self.timeout_seconds:
            self._trip("timeout", elapsed, self.timeout_seconds)

    def _trip(self, kind: str, spent: float, limit: float) -> None:
        error = CostCircuitBreakerError(kind, spent, limit)
        if self.on_alert is not None:
            try:
                self.on_alert(str(error))
            except Exception as exc:  # 告警回调失败绝不能顶掉熔断错误本身
                self.alert_errors.append(exc)
        raise error
