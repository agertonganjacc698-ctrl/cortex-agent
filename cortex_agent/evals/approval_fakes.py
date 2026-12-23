"""Card 05 审批测试共用样例与替身，供 test_approval / test_approval_safety 复用。"""
from __future__ import annotations

from cortex_agent.core.approval import ApprovalManager
from cortex_agent.core.policy import PolicyConfig

POLICY = PolicyConfig(max_change_pct=0.20)
PROTECTED = ["neck fan", "portable neck fan"]
T0 = 1_700_000_000  # 固定在 UTC 一天中间，避免测试跨日界
DEFAULT_READ = {"current_value": 1.35}
_DEFAULT = object()


def proposal_data(**overrides):
    """一份完全合法的提案 JSON；用例只覆盖自己关心的字段。"""
    data = {
        "proposal_id": "PROP-20261222-001",
        "sid": "shop_us_01",
        "asin": "B09X7K2M1P",
        "campaign_id": "CAMP-8821",
        "action_type": "adjust_bid",
        "target": "portable air conditioner",
        "current_value": 1.20,
        "proposed_value": 1.00,
        "change_pct": -16.67,
        "evidence": {
            "window": "30d",
            "clicks": 24,
            "spend": 38.40,
            "orders": 0,
            "currency": "USD",
        },
        "reason": "非核心泛词，0 转化且花费超过动态红线（$13.50）。",
    }
    data.update(overrides)
    return data


class FakeWriter:
    """可编程的外部写接口；记录调用次数，用来证明超时绝不重试。"""

    def __init__(self, outcome="ok", target_ids=None):
        self.outcome = outcome
        self.target_ids = target_ids
        self.calls = []

    def __call__(self, proposal):
        self.calls.append(proposal)
        if self.outcome == "timeout":
            raise TimeoutError("lingxing write timed out after 5s")
        if self.outcome == "500":
            return {"ok": False, "status": 500, "detail": "HTTP 500 from lingxing"}
        if isinstance(self.outcome, Exception):
            raise self.outcome
        result = {"ok": True, "audit_id": "AUD-20261223-001", "detail": "bid updated"}
        if self.target_ids is not None:
            result["target_ids"] = self.target_ids
        return result


class FakeRollback:
    """记录回滚收到的快照；测试据此校验一键回滚真的拿着写前值。"""

    def __init__(self, ok=True):
        self.ok = ok
        self.snapshots = []

    def __call__(self, snapshot):
        self.snapshots.append(snapshot)
        return {"ok": self.ok, "detail": "restored original bid"}


class FakeReader:
    """线上当前值读取替身：默认故意与提案 current_value 不同，证明快照不是提案字段。"""

    def __init__(self, value=None, error=None):
        self.value = DEFAULT_READ if value is None else value
        self.error = error
        self.calls = []

    def __call__(self, proposal):
        self.calls.append(proposal)
        if self.error is not None:
            raise self.error
        return self.value


def make_manager(store, clock, writer=None, rollback_fn=None, reader=_DEFAULT,
                 policy=POLICY, protected=PROTECTED):
    return ApprovalManager(
        store,
        policy=policy,
        protected_terms=protected,
        execute_fn=writer or FakeWriter(),
        rollback_fn=rollback_fn,
        read_current_fn=FakeReader() if reader is _DEFAULT else reader,
        clock=lambda: clock["now"],
    )


def ready_manager(store, clock, writer=None, rollback_fn=None, reader=_DEFAULT):
    """入单 + 审批 + 打开写开关，返回可直接 execute 的 manager。"""
    m = make_manager(store, clock, writer, rollback_fn, reader=reader)
    m.operate_on()
    m.enqueue(proposal_data(), approval_id="APR-1")
    m.approve("APR-1")
    return m
