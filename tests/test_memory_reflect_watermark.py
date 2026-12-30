"""反思水位线的收尾语义：失败也要记账，落盘成功才推进经历水位线。

两条都对应真实损失：
- 模型返回非 JSON 时若不推进节流水位线（_LAST_RUN_KEY），serve 每一轮都会把同一批
  经历再问一次模型——结果不会更好，只会更贵；
- 经历水位线（_LAST_TS_KEY）若在 _apply_ops 之前推进，落盘一失败，这批经历就被
  永久跳过（丢批），再也不会被反思。
"""
from __future__ import annotations

import json
import time


class _ScriptedProvider:
    """按脚本返回，并记下被调了几次的假模型。"""

    def __init__(self, payload: str):
        self.payload = payload
        self.calls = 0

    def complete(self, *a, **k):
        self.calls += 1
        return self.payload


def _seed_episodes(n: int) -> None:
    from cortex_agent import memory
    conn = memory._conn()
    now = time.time()
    for i in range(n):
        memory._index(conn, f"[对话:user] 第{i}条经历：广告花费又超了", "", now + i)
    conn.commit()
    conn.close()


def _op():
    return {"operation": "add", "name": "宽泛词打法", "category": "domain",
            "description": "这个账号对宽泛批发类词一贯保守",
            "keywords": "否词,宽泛词", "content": "连续否掉宽泛批发类词，建议默认否。",
            "evidence_count": 3}


_NON_JSON = "这批经历没什么值得记的，我就不输出 JSON 了。"


# ── 1. 模型返回非 JSON：节流水位线要前进，经历水位线不动 ─────────────────────
def test_non_json_advances_throttle_watermark(cortex_home):
    """解析失败也是"跑过一轮"：不记墙钟时间，下一轮又会重问模型。"""
    from cortex_agent import memory_reflect
    _seed_episodes(20)
    p = _ScriptedProvider(_NON_JSON)
    res = memory_reflect.reflect(p)
    assert res["ok"] is False and "JSON" in res["message"]
    assert memory_reflect.last_run_ts() > 0
    assert memory_reflect.should_reflect() is False


def test_non_json_does_not_advance_episode_watermark(cortex_home):
    """解析失败 ≠ 这批经历处理过了：经历水位线不动，节流过后还能重试同一批。"""
    from cortex_agent import memory_reflect
    _seed_episodes(20)
    memory_reflect.reflect(_ScriptedProvider(_NON_JSON))
    assert memory_reflect.last_reflect_ts() == 0.0
    assert len(memory_reflect.pending()) == 20


def test_two_rounds_after_non_json_call_model_once(cortex_home, monkeypatch):
    """连续两轮只调一次模型。

    一轮 = serve / KLIEOP 每轮真实做的事：maybe_reflect_async → should_reflect 的
    节流闸 → reflect。第一轮非 JSON 失败后节流水位线已推进，第二轮不该再问模型。
    """
    from cortex_agent import memory_reflect
    _seed_episodes(20)
    p = _ScriptedProvider(_NON_JSON)
    monkeypatch.setattr(memory_reflect, "_default_provider", lambda: p)
    assert memory_reflect.maybe_reflect_async() is True
    assert memory_reflect.wait_for_idle(10.0) is True
    assert memory_reflect.maybe_reflect_async() is False      # 第二轮被节流挡住
    assert p.calls == 1


# ── 2. 落盘失败：经历水位线不得前进 ──────────────────────────────────────────
def test_apply_failure_does_not_advance_episode_watermark(cortex_home, monkeypatch):
    from cortex_agent import memory_reflect
    _seed_episodes(20)
    p = _ScriptedProvider(json.dumps({"operations": [_op()]}, ensure_ascii=False))
    real = memory_reflect._apply_ops
    state = {"boom": True}

    def flaky(ops, rows):
        if state["boom"]:
            raise RuntimeError("落盘炸了")
        return real(ops, rows)

    monkeypatch.setattr(memory_reflect, "_apply_ops", flaky)
    res = memory_reflect.reflect(p)
    assert res["ok"] is False and "失败" in res["message"]
    assert memory_reflect.last_reflect_ts() == 0.0        # 没有越过这批经历
    assert len(memory_reflect.pending()) == 20             # 同一批还在
    assert memory_reflect.should_reflect() is True         # 下一轮仍能重试

    state["boom"] = False                                 # 下一轮重试同一批
    res2 = memory_reflect.reflect(p)
    assert res2["ok"] is True and res2["pending"]
