"""领星写入幅度硬闸：基线不可用必须 fail-closed，真写前必须用线上实时值复检。

全程 dry-run / monkeypatch，绝不对真实领星发写请求。
"""
from __future__ import annotations

import pytest


def _lw():
    from cortex_agent import lingxing_write
    return lingxing_write


def _bid_intent(before, new):
    return {"op_type": "keyword_bid", "sid": 1, "target_id": "9",
            "before": {"bid": before}, "change": {"bid": new}}


# ── magnitude_ok：±20% 边界 ──────────────────────────────────────────────────
@pytest.mark.parametrize("new", [1.2, 0.8], ids=["plus-20pct", "minus-20pct"])
def test_exactly_20pct_allowed(cortex_home, new):
    ok, why = _lw().magnitude_ok(_bid_intent(1.0, new))
    assert ok, why


def test_just_over_20pct_rejected(cortex_home):
    ok, why = _lw().magnitude_ok(_bid_intent(1.0, 1.200001))
    assert not ok and "20%" in why


# ── magnitude_ok：基线缺失/不可用 → fail-closed ─────────────────────────────
@pytest.mark.parametrize("intent", [
    {"op_type": "keyword_bid", "before": {}, "change": {"bid": 1.0}},           # 缺 before 值
    {"op_type": "keyword_bid", "change": {"bid": 1.0}},                         # 无 before 字段
    {"op_type": "keyword_bid", "before": {"bid": 0}, "change": {"bid": 1.0}},   # before=0
    {"op_type": "keyword_bid", "before": {"bid": -1.0}, "change": {"bid": 1.0}},  # before<0
    {"op_type": "keyword_bid", "before": {"bid": float("nan")}, "change": {"bid": 1.0}},  # old=NaN
    {"op_type": "keyword_bid", "before": {"bid": 1.0}, "change": {"bid": float("nan")}},  # new=NaN
    {"op_type": "keyword_bid", "before": {"bid": 1.0}, "change": {"bid": float("inf")}},  # new=inf
], ids=["missing-before", "no-before-key", "zero-before", "negative-before",
        "nan-old", "nan-new", "inf-new"])
def test_fail_closed_when_baseline_unusable(cortex_home, intent):
    ok, why = _lw().magnitude_ok(intent)
    assert not ok and why


# ── execute：真写前用线上实时值复检 ─────────────────────────────────────────
def test_execute_rejects_when_live_value_moved(cortex_home, monkeypatch):
    """审批基线 1.0 → 目标 0.85（-15%）看似合规；线上实际已变成 0.5，实际幅度 +70%。

    必须以实时值为基线拒绝写入，且绝不调用真实写接口。
    """
    lw = _lw()
    lw.set_operate(True)
    writes = []
    monkeypatch.setattr(lw, "call",
                        lambda *a, **k: writes.append(a) or {"code": 0, "data": {}})
    monkeypatch.setattr(lw, "_current_value",
                        lambda intent: {"bid": 0.5, "state": "enabled"})
    r = lw.execute(_bid_intent(1.0, 0.85), dry_run=False)
    assert r["ok"] is False
    assert "重新审批" in r["detail"]
    assert writes == []  # 计数为 0：硬闸在写之前


def test_execute_allows_when_live_matches_baseline(cortex_home, monkeypatch):
    """线上值与审批旧值一致时不误伤：正常写入。"""
    lw = _lw()
    lw.set_operate(True)
    writes = []
    monkeypatch.setattr(lw, "call",
                        lambda route, body, **k: writes.append((route, body)) or {"code": 0, "data": {}})
    monkeypatch.setattr(lw, "_current_value",
                        lambda intent: {"bid": 1.0, "state": "enabled"})
    r = lw.execute(_bid_intent(1.0, 0.85), dry_run=False)
    assert r["ok"] and not r["dry_run"]
    assert len(writes) == 1 and writes[0][1]["keywords"][0]["bid"] == 0.85


def test_dry_run_does_not_fetch_live_value(cortex_home, monkeypatch):
    """dry-run 没有线上值，保持原行为：不抓实时值也能返回将发送的 body。"""
    lw = _lw()
    monkeypatch.setattr(lw, "_current_value",
                        lambda intent: pytest.fail("dry-run 不应抓线上实时值"))
    r = lw.execute(_bid_intent(1.0, 0.85), dry_run=True)
    assert r["ok"] and r["dry_run"] and r["body"]["keywords"][0]["bid"] == 0.85


# ── execute：线上值不可得 → fail-closed，绝不调用写接口 ─────────────────────
def test_current_value_returns_none_on_api_error(cortex_home, monkeypatch):
    """接口失败时 _current_value 必须显式返回 None，而不是回退到审批基线。"""
    lw = _lw()

    def boom(*a, **k):
        raise lw.LingXingError("api down")

    monkeypatch.setattr(lw, "fetch_dataset", boom)
    assert lw._current_value(_bid_intent(1.0, 0.85)) is None


def test_execute_refuses_write_when_live_fetch_fails(cortex_home, monkeypatch):
    """线上值取不到（LingXingError）→ 拒绝真实写入，写接口调用 0 次。"""
    lw = _lw()
    lw.set_operate(True)
    writes = []
    monkeypatch.setattr(lw, "call", lambda *a, **k: writes.append(a) or {"code": 0, "data": {}})

    def boom(*a, **k):
        raise lw.LingXingError("api down")

    monkeypatch.setattr(lw, "fetch_dataset", boom)
    r = lw.execute(_bid_intent(1.0, 0.85), dry_run=False)
    assert r["ok"] is False and r["dry_run"] is False
    assert "无法获取线上实时值" in r["detail"] and "拒绝写入" in r["detail"]
    assert writes == []


def test_execute_refuses_write_when_target_row_missing(cortex_home, monkeypatch):
    """翻页找不到目标行 → 同样视为线上值不可得，拒绝写入。"""
    lw = _lw()
    lw.set_operate(True)
    writes = []
    monkeypatch.setattr(lw, "call", lambda *a, **k: writes.append(a) or {"code": 0, "data": {}})
    monkeypatch.setattr(lw, "fetch_dataset",
                        lambda ds, params: [{"keyword_id": "other", "bid": 1.0, "state": "enabled"}])
    r = lw.execute(_bid_intent(1.0, 0.85), dry_run=False)
    assert r["ok"] is False and writes == []


def test_execute_refuses_write_when_current_value_none(cortex_home, monkeypatch):
    """_current_value 返回 None（不可得）→ 拒绝写入，不得退化成空操作。"""
    lw = _lw()
    lw.set_operate(True)
    writes = []
    monkeypatch.setattr(lw, "call", lambda *a, **k: writes.append(a) or {"code": 0, "data": {}})
    monkeypatch.setattr(lw, "_current_value", lambda intent: None)
    r = lw.execute(_bid_intent(1.0, 0.85), dry_run=False)
    assert r["ok"] is False and "拒绝写入" in r["detail"]
    assert writes == []


# ── execute：线上值与审批基线不一致即拒绝（即便重算幅度没超限）────────────────
def test_execute_rejects_live_mismatch_even_within_magnitude_limit(cortex_home, monkeypatch):
    """审批 1.0 → 0.85（-15%）；线上实际是 0.9，按线上重算只降 -5.6%，但审批语义已变。

    goal 要求「与审批时的旧值不一致则拒绝并要求重新审批」，不能只看 ±20%。
    """
    lw = _lw()
    lw.set_operate(True)
    writes = []
    monkeypatch.setattr(lw, "call", lambda *a, **k: writes.append(a) or {"code": 0, "data": {}})
    monkeypatch.setattr(lw, "_current_value",
                        lambda intent: {"bid": 0.9, "state": "enabled"})
    r = lw.execute(_bid_intent(1.0, 0.85), dry_run=False)
    assert r["ok"] is False
    assert "不一致" in r["detail"] and "重新审批" in r["detail"]
    assert writes == []


def test_execute_rejects_empty_change(cortex_home, monkeypatch):
    """既没有数值目标也没有状态变更的空写：magnitude_ok 必须拒绝。"""
    lw = _lw()
    lw.set_operate(True)
    ok, why = lw.magnitude_ok({"op_type": "keyword_bid", "before": {"bid": 1.0}, "change": {}})
    assert not ok and why
    ok2, _ = lw.magnitude_ok({"op_type": "keyword_bid", "before": {"bid": 1.0},
                              "change": {"state": "paused"}})
    assert ok2  # 纯状态变更仍放行


def test_execute_reports_unsettled_when_audit_fails_after_write(cortex_home, monkeypatch):
    """写接口已成功但审计落账失败：必须返回 unsettled（已写事实不丢），绝不报 ok=True。"""
    lw = _lw()
    lw.set_operate(True)
    writes = []
    monkeypatch.setattr(lw, "call", lambda *a, **k: writes.append(a) or {"code": 0, "data": {}})
    monkeypatch.setattr(lw, "_current_value",
                        lambda intent: {"bid": 1.0, "state": "enabled"})

    def boom(entry):
        raise OSError("audit disk full")

    monkeypatch.setattr(lw.audit, "record", boom)
    r = lw.execute(_bid_intent(1.0, 0.85), dry_run=False)
    assert r["ok"] is False and r["reason"] == "unsettled"
    assert "已发出" in r["detail"] and "审计" in r["detail"]
    assert len(writes) == 1  # 写确实发生了
