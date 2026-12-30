"""schedule.json 落盘安全：原子写 + 坏文件先保留再降级。

背景：旧实现直接 ``write_text`` 整个文件；写到一半被 Ctrl-C / systemd 超时杀掉
就剩半个 JSON。下一次 ``load()`` 把「坏了」压成空表，``save()`` 再把空表写回
——全部计划任务就此静默消失。这里钉住两条约定：

  · ``save`` 走同目录临时文件 + ``os.replace``，读者永远看不到半个文件；
  · ``load`` 读到坏文件先改名成 ``schedule.corrupt-<ts>.json`` 保留（绝不删除、
    绝不覆盖已有备份），之后的 ``save`` 也一个字都碰不到它。
"""
from __future__ import annotations

import json
import os

import pytest


def _write(text: str):
    from cortex_agent import schedule

    schedule.SCHEDULE_FILE.parent.mkdir(parents=True, exist_ok=True)
    schedule.SCHEDULE_FILE.write_text(text, encoding="utf-8")


def _backups() -> list:
    from cortex_agent import schedule

    return sorted(schedule.SCHEDULE_FILE.parent.glob("schedule.corrupt-*.json"))


def test_corrupt_schedule_is_kept_and_never_overwritten(cortex_home):
    from cortex_agent import schedule

    broken = '{"jobs": [{"name": "l1", "task": "store_l1", "args": {"sid": 18'
    _write(broken)

    with pytest.warns(RuntimeWarning, match="已保留"):
        assert schedule.load() == {"jobs": []}

    kept = _backups()
    assert len(kept) == 1
    assert kept[0].read_text(encoding="utf-8") == broken

    # 后续保存只写新的 schedule.json，备份一个字都不能变
    schedule.set_job("l1", "store_l1", args={"sid": 1863})
    assert kept[0].read_text(encoding="utf-8") == broken
    assert {j["name"] for j in schedule.load()["jobs"]} == {"l1"}


def test_a_second_corruption_never_clobbers_the_first_backup(cortex_home):
    """同一秒内两次隔离会撞名；裸 rename 在 POSIX 上会直接覆盖上一份备份。"""
    from cortex_agent import schedule

    first, second = '{"jobs": [1', '{"jobs": [2'
    _write(first)
    with pytest.warns(RuntimeWarning):
        schedule.load()
    _write(second)
    with pytest.warns(RuntimeWarning):
        schedule.load()

    assert sorted(p.read_text(encoding="utf-8") for p in _backups()) == sorted([first, second])


def test_json_that_is_not_a_schedule_object_is_also_preserved(cortex_home):
    """合法 JSON 但形状不对（[]、jobs 不是数组）：以前要么 AttributeError，
    要么空表写回；现在同样先保留原文件。"""
    from cortex_agent import schedule

    for bad in ("[]", '{"jobs": null}'):
        _write(bad)
        with pytest.warns(RuntimeWarning):
            assert schedule.load() == {"jobs": []}

    assert sorted(p.read_text(encoding="utf-8") for p in _backups()) == sorted(
        ["[]", '{"jobs": null}'])


def test_save_is_atomic_and_leaves_no_temp_files(cortex_home):
    from cortex_agent import schedule

    data = {"jobs": [{"name": "a", "task": "alert", "every_hours": 1.0}], "extra": "保留"}
    schedule.save(data)

    assert json.loads(schedule.SCHEDULE_FILE.read_text(encoding="utf-8")) == data
    # 落盘后目录里只有正式文件，没有半截临时文件
    assert sorted(p.name for p in schedule.SCHEDULE_FILE.parent.iterdir()) == ["schedule.json"]


def test_a_failed_save_never_destroys_the_previous_file(cortex_home, monkeypatch):
    """写新内容失败（磁盘满 / replace 被拒）时，旧文件必须原样还在。"""
    from cortex_agent import schedule

    schedule.save({"jobs": [{"name": "old"}]})

    def _boom(src, dst):
        raise OSError("磁盘满了")

    monkeypatch.setattr(schedule.os, "replace", _boom)
    with pytest.raises(OSError):
        schedule.save({"jobs": []})

    saved = json.loads(schedule.SCHEDULE_FILE.read_text(encoding="utf-8"))
    assert saved["jobs"][0]["name"] == "old"
    assert [p.name for p in schedule.SCHEDULE_FILE.parent.iterdir()] == ["schedule.json"]


def test_truncated_utf8_is_preserved_like_broken_json(cortex_home):
    """写到一半被杀会把中文截成半个 UTF-8 字符。

    ``save`` 用 ``ensure_ascii=False``，中文就是原始 UTF-8，于是 ``read_text`` 抛
    ``UnicodeDecodeError``（``ValueError`` 子类，不是 ``OSError``）。它必须和 JSON
    解析失败走同一条路：改名保留 + 告警 + 空表降级，绝不能穿透 load 把调用方打崩。
    """
    from cortex_agent import schedule

    # 「早报」只写完整了「早」，第二个字符缺最后 1 个字节
    broken = b'{"jobs": [{"name": "\xe6\x97\xa9\xe6\x8a'
    schedule.SCHEDULE_FILE.parent.mkdir(parents=True, exist_ok=True)
    schedule.SCHEDULE_FILE.write_bytes(broken)

    with pytest.warns(RuntimeWarning, match="已保留"):
        assert schedule.load() == {"jobs": []}

    kept = _backups()
    assert len(kept) == 1
    assert kept[0].read_bytes() == broken

    # 降级之后照常可用，不会因为「坏过一次」就拒绝保存
    schedule.set_job("l1", "store_l1", args={"sid": 1863})
    assert [j["name"] for j in schedule.load()["jobs"]] == ["l1"]


def test_truncated_utf8_that_cannot_be_quarantined_locks_save(cortex_home, monkeypatch):
    """截断 UTF-8 且隔离失败：同样宁可拒绝保存，也不让空表覆盖原文件。"""
    from cortex_agent import schedule

    broken = b'{"jobs": [{"name": "\xe6\x97\xa9\xe6\x8a'
    schedule.SCHEDULE_FILE.parent.mkdir(parents=True, exist_ok=True)
    schedule.SCHEDULE_FILE.write_bytes(broken)

    def _boom(src, dst):
        raise OSError("只读目录")

    monkeypatch.setattr(schedule.os, "replace", _boom)
    with pytest.warns(RuntimeWarning):
        assert schedule.load() == {"jobs": []}

    with pytest.raises(RuntimeError):
        schedule.save({"jobs": []})
    assert schedule.SCHEDULE_FILE.read_bytes() == broken


def test_quarantine_lock_is_released_once_the_bad_file_is_gone(cortex_home, monkeypatch):
    """隔离失败后用户按报错提示把文件移走：load 应解除锁，而不是让 save 拒绝到重启。"""
    from cortex_agent import schedule

    _write('{"jobs": [')

    def _boom(src, dst):
        raise OSError("只读目录")

    with monkeypatch.context() as m:
        m.setattr(schedule.os, "replace", _boom)
        with pytest.warns(RuntimeWarning):
            assert schedule.load() == {"jobs": []}
        with pytest.raises(RuntimeError):
            schedule.save({"jobs": []})

    # 用户把坏文件移走（这里直接删掉）后，下一次 load 必须解除锁
    schedule.SCHEDULE_FILE.unlink()
    assert schedule.load() == {"jobs": []}

    schedule.save({"jobs": [{"name": "ok", "task": "alert"}]})
    assert [j["name"] for j in schedule.load()["jobs"]] == ["ok"]


def test_when_the_bad_file_cannot_be_quarantined_save_is_refused(cortex_home, monkeypatch):
    """隔离失败时宁可拒绝保存，也绝不能用空表覆盖还留在原地的坏文件。"""
    from cortex_agent import schedule

    broken = '{"jobs": ['
    _write(broken)

    def _boom(src, dst):
        raise OSError("只读目录")

    monkeypatch.setattr(schedule.os, "replace", _boom)
    with pytest.warns(RuntimeWarning):
        assert schedule.load() == {"jobs": []}

    with pytest.raises(RuntimeError):
        schedule.save({"jobs": []})
    # 原文件一个字都没变
    assert schedule.SCHEDULE_FILE.read_text(encoding="utf-8") == broken


def test_save_unlocks_itself_once_the_bad_file_is_moved_without_a_load(cortex_home, monkeypatch):
    """隔离失败后，用户把坏文件移走——中间不调 load，直接 save 也必须成功
    （锁只在文件已不在时自动解除）。用假 os 模拟只读目录，不依赖 chmod/root。"""
    from cortex_agent import schedule

    broken = '{"jobs": ['
    _write(broken)

    class _ReadOnlyOS:
        def __getattr__(self, name):
            return getattr(os, name)

        def open(self, *args, **kwargs):
            raise OSError("只读目录")

    monkeypatch.setattr(schedule, "os", _ReadOnlyOS())
    with pytest.warns(RuntimeWarning):
        assert schedule.load() == {"jobs": []}

    # 坏文件还在原地：save 仍必须拒绝覆盖
    with pytest.raises(RuntimeError):
        schedule.save({"jobs": []})
    assert schedule.SCHEDULE_FILE.read_text(encoding="utf-8") == broken

    # 用户把坏文件移走（不调 load），下一次 save 应核实文件不存在并解除锁
    rescued = schedule.SCHEDULE_FILE.parent / "rescued-corrupt.json"
    os.replace(schedule.SCHEDULE_FILE, rescued)

    schedule.save({"jobs": []})
    assert json.loads(schedule.SCHEDULE_FILE.read_text(encoding="utf-8")) == {"jobs": []}
    assert rescued.read_text(encoding="utf-8") == broken


def test_transient_read_error_does_not_quarantine_a_good_file(cortex_home, monkeypatch):
    """权限/占用等 IO 失败不是内容损坏：不得把完好的 schedule.json 改名隔离，
    但必须锁住 save，防止空表覆盖原内容。"""
    from cortex_agent import schedule

    good = '{"jobs": [{"name": "keep", "task": "alert"}]}'
    _write(good)
    path_cls = type(schedule.SCHEDULE_FILE)
    real_read = path_cls.read_text

    def locked(self, *a, **k):
        if self == schedule.SCHEDULE_FILE:
            raise PermissionError(13, "被占用")
        return real_read(self, *a, **k)

    monkeypatch.setattr(path_cls, "read_text", locked)
    with pytest.warns(RuntimeWarning):
        assert schedule.load() == {"jobs": []}
    assert _backups() == []                     # 好文件没被改名隔离

    with pytest.raises(RuntimeError):
        schedule.save({"jobs": []})
    assert real_read(schedule.SCHEDULE_FILE, encoding="utf-8") == good


def test_non_object_jobs_are_treated_as_corrupt_and_never_crash_readers(cortex_home):
    """jobs 元素不是对象（[null] / ["x"]）时以前能通过 load，随后 due_jobs /
    render_jobs / set_job 直接 AttributeError；现在按坏文件改名保留 + 空表降级。"""
    from cortex_agent import schedule

    for bad in ('{"jobs": [null]}', '{"jobs": ["x"]}'):
        _write(bad)
        with pytest.warns(RuntimeWarning, match="已保留"):
            assert schedule.load() == {"jobs": []}
        # 降级后的空表上读方不得再崩
        assert schedule.due_jobs() == []
        assert schedule.render_jobs() == "（暂无计划任务）"

    assert sorted(p.read_text(encoding="utf-8") for p in _backups()) == sorted(
        ['{"jobs": [null]}', '{"jobs": ["x"]}'])
