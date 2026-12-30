"""T11：``allow`` 判定必须覆盖每个路径的原始与解析后候选，以及全部 ops 路径。

回归的坑：``fnmatch`` 的 ``*`` 会匹配 ``/``，``docs/*`` 曾把 ``docs/../../etc/passwd``
误放行；``code_apply_patch`` 多 op 时只看第一个路径。
"""
import json

from cortex_agent import config, permission_rules


def _rules(**kw):
    config.ensure_dirs()
    permission_rules.rules_file().write_text(json.dumps(kw), encoding="utf-8")
    permission_rules._cache = None


def test_allow_rejects_dotdot_traversal(cortex_home, tmp_path):
    _rules(allow=["write_file(docs/*)"])
    d = permission_rules.decide
    assert d("write_file", {"path": "docs/../../etc/passwd"}, str(tmp_path)) != "allow"
    assert d("write_file", {"path": "docs/../secret/a"}, str(tmp_path)) != "allow"


def test_allow_keeps_normal_path(cortex_home, tmp_path):
    _rules(allow=["write_file(docs/*)"])
    d = permission_rules.decide
    assert d("write_file", {"path": "docs/readme.md"}, str(tmp_path)) == "allow"
    assert d("write_file", {"path": "docs/sub/readme.md"}, str(tmp_path)) == "allow"


def test_allow_checks_every_op_path(cortex_home, tmp_path):
    _rules(allow=["code_apply_patch(src/*)"])
    d = permission_rules.decide
    assert d("code_apply_patch", {"ops": [{"path": "src/a.py"}]}, str(tmp_path)) == "allow"
    mixed = {"ops": [{"path": "src/a.py"}, {"path": "/etc/x"}]}
    assert d("code_apply_patch", mixed, str(tmp_path)) != "allow"


def test_allow_checks_main_path_and_ops_together(cortex_home, tmp_path):
    _rules(allow=["code_apply_patch(src/*)"])
    args = {"path": "src/a.py", "ops": [{"path": "../outside.py"}]}
    assert permission_rules.decide("code_apply_patch", args, str(tmp_path)) != "allow"


def test_deny_still_hits_any_op_path(cortex_home, tmp_path):
    """deny 语义不变：任一候选命中即生效。"""
    _rules(deny=["code_apply_patch(/etc/*)"])
    args = {"ops": [{"path": "src/a.py"}, {"path": "/etc/x"}]}
    assert permission_rules.decide("code_apply_patch", args, str(tmp_path)) == "deny"


def test_nul_path_never_raises_or_allows(cortex_home, tmp_path):
    """含 NUL 的路径 resolve 会抛 ValueError：必须保守返回不 allow，不能穿透 decide。"""
    _rules(allow=["write_file(*)"])
    assert permission_rules.decide("write_file", {"path": "a\x00b"}, str(tmp_path)) == ""
    assert permission_rules.decide(
        "code_apply_patch", {"ops": [{"path": "a\x00b"}]}, str(tmp_path)) == ""
