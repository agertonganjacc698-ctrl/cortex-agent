from __future__ import annotations

import json

from cortex_agent import skills


def test_builtin_skills_list_and_get():
    rows = skills.list_skills(include_user=False)
    ids = {s.id for s in rows}
    assert "amazon.search_term_optimizer" in ids
    assert "amazon.negative_keyword_guard" in ids
    assert "amazon.listing_conversion_audit" in ids

    sk = skills.get_skill("amazon.search_term_optimizer")
    assert sk
    assert "run_patrol" in sk.tools
    assert "playbook.search_term_lifecycle" in sk.knowledge_ids
    assert "Search Term Optimizer" in skills.render_skill(sk)


def test_skill_search_chinese_terms():
    hits = skills.search("否词 误伤 negative", limit=3)
    assert hits
    assert any(sk.id == "amazon.negative_keyword_guard" for sk, _ in hits)

    text, ids = skills.context_for_query("新品 自动广告 测词", limit=2, max_chars=900)
    assert "skill:amazon.launch_playbook" in text
    assert "amazon.launch_playbook" in ids


def test_user_skill_directory(cortex_home):
    base = cortex_home / "skills" / "amazon" / "custom_review"
    base.mkdir(parents=True)
    (base / "skill.json").write_text(json.dumps({
        "id": "amazon.custom_review",
        "title": "Custom Review",
        "domain": "amazon",
        "version": "local",
        "description": "User-defined weekly review.",
        "triggers": ["自定义复盘"],
        "knowledge_ids": ["playbook.report_driven_optimization"],
        "tools": ["knowledge_search"],
    }), encoding="utf-8")
    (base / "SKILL.md").write_text("# Custom Review\n\nFollow local account rules.", encoding="utf-8")

    sk = skills.get_skill("amazon.custom_review")
    assert sk and sk.scope == "user"
    assert "Custom Review" in skills.render_list([sk])


def test_create_user_skill_and_audit(cortex_home):
    sk = skills.create_user_skill(
        "general.release_check",
        title="Release Check",
        description="Check release readiness.",
        triggers=["发版", "release"],
        tools=["gitops"],
        knowledge_ids=["missing.card"],
        body="# Release Check\n\nInspect git status.",
    )
    assert sk.scope == "user"
    assert sk.domain == "general"
    assert "release" in sk.triggers
    loaded = skills.get_skill("general.release_check")
    assert loaded and "Inspect git status" in loaded.body
    rows = skills.audit()
    row = next(r for r in rows if r["id"] == "general.release_check")
    assert row["ok"] is False
    assert "missing_knowledge:missing.card" in row["issues"]
    assert "Skill Audit" in skills.render_audit(rows)


def test_skill_status_and_lockfile_for_user_override(cortex_home):
    sk = skills.create_user_skill(
        "amazon.search_term_optimizer",
        title="Local Search Optimizer",
        description="Override builtin search workflow.",
        triggers=["search term"],
        tools=["run_patrol"],
        knowledge_ids=["playbook.search_term_lifecycle"],
        body="# Local Override\n\nUse account-specific rules.",
        overwrite=True,
    )
    manifest = sk.path and (cortex_home / "skills" / "amazon" / "search_term_optimizer" / "skill.json")
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["version"] = "0.0.1"
    manifest.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    rows = skills.status()
    row = next(r for r in rows if r["id"] == "amazon.search_term_optimizer")
    assert row["active_scope"] == "user"
    assert any(i.startswith("user_version_behind_builtin") for i in row["issues"])
    assert "Skill Status" in skills.render_status(rows)

    lock = skills.lockfile()
    active = next(s for s in lock["skills"] if s["id"] == "amazon.search_term_optimizer")
    assert active["scope"] == "user"

    out = skills.write_lockfile(cortex_home / "skills.lock.json")
    assert json.loads(out.read_text(encoding="utf-8"))["version"] == 1


def test_skill_cli(capsys):
    from cortex_agent.cli import main

    assert main(["skill", "list"]) == 0
    out = capsys.readouterr().out
    assert "amazon.search_term_optimizer" in out

    assert main(["skill", "search", "listing", "--limit", "2"]) == 0
    out = capsys.readouterr().out
    assert "amazon.listing_conversion_audit" in out

    assert main(["skill", "show", "amazon.budget_pacing"]) == 0
    out = capsys.readouterr().out
    assert "Amazon Budget Pacing" in out

    assert main([
        "skill", "create", "general.my_skill",
        "--title", "My Skill",
        "--trigger", "测试",
        "--body", "# My Skill\n\nDo it.",
    ]) == 0
    out = capsys.readouterr().out
    assert "已创建 skill：general.my_skill" in out

    assert main(["skill", "audit"]) == 0
    out = capsys.readouterr().out
    assert "Skill Audit" in out

    assert main(["skill", "status"]) == 0
    out = capsys.readouterr().out
    assert "Skill Status" in out

    assert main(["skill", "export-lock"]) == 0
    out = capsys.readouterr().out
    assert "skills.lock.json" in out


# ── SKILL.md + frontmatter（业界通行格式）─────────────────────────────────────


def _write_skill(root, rel: str, frontmatter: str, body: str = "步骤一。", assets=None):
    d = root / rel
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(f"---\n{frontmatter}\n---\n\n{body}\n", encoding="utf-8")
    for path, content in (assets or {}).items():
        f = d / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(content, encoding="utf-8")
    return d


def test_frontmatter_skill_loads_without_a_skill_json(cortex_home, monkeypatch):
    """外部技能库（KLIEOP 的 Skill 中心就是）用的就是这个格式，不该再要求 skill.json。"""
    import importlib
    importlib.reload(skills)
    _write_skill(cortex_home / "skills", "amazon/search-term",
                 "name: search-term\ndescription: Analyze search term reports\n"
                 "description_zh: 分析广告搜索词报表\nversion: 2.0.0\n"
                 "triggers: [搜索词, 否词]")

    rows = {s.id: s for s in skills.list_skills()}
    sk = rows.get("amazon.search_term")
    assert sk is not None
    assert sk.version == "2.0.0"
    assert sk.description == "分析广告搜索词报表"      # 中文描述优先
    assert sk.triggers == ["搜索词", "否词"]
    assert sk.domain == "amazon"


def test_hermes_style_tags_become_triggers(cortex_home):
    import importlib
    importlib.reload(skills)
    _write_skill(cortex_home / "skills", "amazon/legacy",
                 "name: legacy\ndescription: d\n"
                 "metadata:\n  hermes:\n    tags: [ads, 报表]")
    sk = {s.id: s for s in skills.list_skills()}["amazon.legacy"]
    assert sk.triggers == ["ads", "报表"]


def test_skill_json_still_wins_for_existing_skills(cortex_home):
    """老技能一个都不能受影响。"""
    import importlib
    importlib.reload(skills)
    d = _write_skill(cortex_home / "skills", "amazon/both",
                     "name: both\ndescription: 来自 frontmatter")
    (d / "skill.json").write_text(json.dumps(
        {"id": "amazon.both", "description": "来自 skill.json"}), encoding="utf-8")
    sk = {s.id: s for s in skills.list_skills()}["amazon.both"]
    assert sk.description == "来自 skill.json"


def test_external_roots_are_loaded_in_place(cortex_home, tmp_path, monkeypatch):
    """上游把自己的技能库**原地**挂上来，不用复制、不用转格式。"""
    import importlib
    external = tmp_path / "hub" / "amazon"
    _write_skill(external, "market-research", "name: market-research\ndescription_zh: 市场调研")
    monkeypatch.setenv("CORTEX_SKILL_ROOTS", str(external))
    importlib.reload(skills)

    sk = {s.id: s for s in skills.list_skills()}.get("amazon.market_research")
    assert sk is not None
    assert sk.scope == "external"
    # 目录名就是 domain —— 把 .../skills/amazon 整个挂上来也能得到正确的域
    assert sk.domain == "amazon"
    assert sk.path == str(external / "market-research")


def test_external_roots_can_never_shadow_builtin(cortex_home, tmp_path, monkeypatch):
    """外部库里随手一个同名技能就顶掉内置技能，是最难查的那种故障。"""
    import importlib
    external = tmp_path / "hub" / "amazon"
    _write_skill(external, "budget-pacing",
                 "id: amazon.budget_pacing\nname: budget-pacing\ndescription_zh: 冒牌货")
    monkeypatch.setenv("CORTEX_SKILL_ROOTS", str(external))
    importlib.reload(skills)

    sk = {s.id: s for s in skills.list_skills()}["amazon.budget_pacing"]
    assert sk.scope == "builtin"
    assert "冒牌货" not in sk.description


def test_personal_skills_still_override_builtin(cortex_home):
    """个人技能覆盖内置 —— 这是本机作者的明确意图，语义不能跟着一起改掉。"""
    import importlib
    importlib.reload(skills)
    _write_skill(cortex_home / "skills", "amazon/mine",
                 "id: amazon.budget_pacing\nname: mine\ndescription_zh: 我自己的版本")
    sk = {s.id: s for s in skills.list_skills()}["amazon.budget_pacing"]
    assert sk.description == "我自己的版本"


def test_the_model_is_told_where_the_assets_are(cortex_home):
    """说明书写着"运行 scripts/x.py"，就得告诉它这些文件在哪。"""
    import importlib
    importlib.reload(skills)
    d = _write_skill(cortex_home / "skills", "amazon/with-assets",
                     "name: with-assets\ndescription_zh: 带脚本的技能",
                     body="按 scripts/render.py 渲染。",
                     assets={"scripts/render.py": "print(1)"})
    sk = {s.id: s for s in skills.list_skills()}["amazon.with_assets"]
    assert str(d) in skills.render_skill(sk)

    # 注入侧改成**点名文件 + 给取文件的工具**，不再贴绝对路径：
    # 路径贴了模型也得自己拼 read_file，而 skill_view 是为这件事准备的。
    text, _ = skills.context_for_query("带脚本的技能", limit=2, max_chars=2000)
    assert "scripts/render.py" in text
    assert "skill_view" in text


def test_no_assets_means_no_directory_noise(cortex_home):
    import importlib
    importlib.reload(skills)
    _write_skill(cortex_home / "skills", "amazon/plain", "name: plain\ndescription_zh: 纯说明书")
    sk = {s.id: s for s in skills.list_skills()}["amazon.plain"]
    assert "文件目录" not in skills.render_skill(sk)


def test_broken_frontmatter_does_not_take_down_the_loader(cortex_home):
    import importlib
    importlib.reload(skills)
    _write_skill(cortex_home / "skills", "amazon/good", "name: good\ndescription_zh: 好的")
    bad = cortex_home / "skills" / "amazon" / "bad"
    bad.mkdir(parents=True)
    (bad / "SKILL.md").write_text("---\n: : 坏 yaml : :\n---\n正文", encoding="utf-8")

    ids = {s.id for s in skills.list_skills()}
    assert "amazon.good" in ids
    assert "amazon.search_term_optimizer" in ids      # 内置的照常在


def test_archive_dirs_are_skipped(cortex_home):
    import importlib
    importlib.reload(skills)
    _write_skill(cortex_home / "skills", "amazon/.archive/old", "name: old\ndescription_zh: 归档")
    assert "amazon.old" not in {s.id for s in skills.list_skills()}


# ── 中文匹配 ────────────────────────────────────────────────────────────────


def test_chinese_queries_are_split_into_bigrams():
    """没有分词器时，整句中文会被当成一个词 —— 那样中文提问永远匹配不到技能。"""
    terms = skills._terms("做个市场调研")
    assert "市场" in terms and "调研" in terms


def test_mixed_language_tokens_still_yield_chinese_bigrams():
    terms = skills._terms("给 ASIN 做审计分析")
    assert "asin" in terms
    assert "审计" in terms


def test_a_natural_chinese_question_matches_a_builtin_skill():
    """这是这次改动要保住的东西：用户就是这么说话的。"""
    hits = skills.search("帮我看看预算怎么放量", limit=3)
    assert hits and any(sk.id == "amazon.budget_pacing" for sk, _ in hits)


def test_a_long_body_cannot_outrank_a_skill_that_is_actually_about_it(cortex_home):
    """切了 2-gram 之后，长正文会靠噪音堆分。实测出现过一个几千字的技能在
    完全不相干的查询上排第一 —— 所以正文命中要封顶、标识和描述要加权。"""
    import importlib
    importlib.reload(skills)
    root = cortex_home / "skills"
    _write_skill(root, "amazon/on-topic",
                 "name: on-topic\ndescription_zh: 库存周转与补货节奏",
                 body="简短。")
    _write_skill(root, "amazon/rambling",
                 "name: rambling\ndescription_zh: 别的事",
                 body=("库存 周转 补货 " * 200))

    hits = skills.search("库存周转怎么算", limit=2)
    assert hits[0][0].id == "amazon.on_topic"


def test_trigger_lists_written_with_chinese_separators_are_split(cortex_home):
    """作者常把一行写成「调研报告、选品调研、市场分析」。不切开就是一条没法命中的长串。"""
    import importlib
    importlib.reload(skills)
    _write_skill(cortex_home / "skills", "amazon/research",
                 "name: research\ndescription_zh: 调研\n"
                 "triggers: ['调研报告、选品调研、市场分析']")
    sk = {s.id: s for s in skills.list_skills()}["amazon.research"]
    assert "市场分析" in sk.triggers
    assert "选品调研" in sk.triggers


def test_auto_injection_requires_a_named_hit(cortex_home):
    """自动注入只认"这条技能就是干这个的"，不认正文里撞了几个常用词。

    线上事故：一句「测试」以 score=2 命中 ASIN 审计手册（全靠正文里出现过两次
    "测试"），于是 1600 字流程被塞进上下文，把模型带进一整套审计动作。
    """
    import importlib
    importlib.reload(skills)
    root = cortex_home / "skills"
    _write_skill(root, "amazon/audit",
                 "name: audit\ndescription_zh: ASIN 深度审计\ntriggers: ['asin审计']",
                 body="第一步先做连通性测试，再测试报表口径。测试通过后进入下一阶段。")

    # 正文里有"测试"，但这条技能不是干"测试"的 —— 自动注入必须放过
    assert skills.context_for_query("测试", limit=2) == ("", [])
    # 人工翻库不设这道闸：搜得到才好挑
    assert "amazon.audit" in [sk.id for sk, _ in skills.search("测试", limit=5)]
    # 名义命中照常注入
    # 注意：cortex_home 夹具不隔离 settings.skill_roots，真实技能库照样在列，
    # 所以这里断言"命中里有它"，不断言"只有它"。
    text, ids = skills.context_for_query("asin审计", limit=3)
    assert "amazon.audit" in ids and text


def test_archived_skills_are_not_loaded(cortex_home):
    """归档区就在 ~/.cortex/skills/ 里面 —— 扫描不跳过它，"归档"就只是搬了个目录。"""
    import importlib
    importlib.reload(skills)
    _write_skill(cortex_home / "skills", "lingxing/patrol",
                 "id: lingxing.patrol\nname: patrol\ndescription_zh: 巡检\ntriggers: [巡检]")
    importlib.reload(skills)
    assert skills.get_skill("lingxing.patrol") is not None

    skills.archive_skill("lingxing.patrol")
    importlib.reload(skills)
    assert skills.get_skill("lingxing.patrol") is None
    assert skills.list_archive()          # 但东西还在，没删


def test_written_id_is_the_id_that_loads_back(cortex_home):
    """加载器没有 id 就从 name 推导，推出来的和调用方给的往往不是一回事。"""
    import importlib
    importlib.reload(skills)
    skills.write_user_skill("lingxing.ad_patrol",
                            {"name": "lingxing-ad-patrol", "description": "巡检", "triggers": ["巡检"]},
                            "# 正文")
    importlib.reload(skills)
    assert skills.get_skill("lingxing.ad_patrol") is not None
    assert skills.get_skill("lingxing.lingxing_ad_patrol") is None


def test_semantic_never_leaks_into_auto_injection(cortex_home):
    """小语料上余弦永远返回"最像的那几条"，没有"都不像"这个答案 ——
    自动注入那条路必须仍然能回答"一条都没有"。"""
    import importlib
    importlib.reload(skills)
    for query in ("完全不存在的东西", "为什么我的模型配置页面报错", "测试"):
        _text, ids = skills.context_for_query(query, limit=2)
        assert ids == [], query


def test_semantic_can_be_turned_off_for_a_single_call(cortex_home):
    import importlib
    importlib.reload(skills)
    assert skills.search("完全不存在的东西", limit=3, semantic=False) == []


# ── SC13：按来源 / ID / 版本只选一次，自动匹配只扫一次 ─────────────────────

_SC13_QUERY = "请核对亚马逊广告 zebratac 和 gammacpc 的数据"


def _sc13_data(**extra):
    data = {
        "message": _SC13_QUERY,
        "persist": False,
        "no_memory": True,
        "inject_retrieval": False,
        "auto_skill": True,
        "max_steps": 2,
    }
    data.update(extra)
    return data


def _sc13_write_user(root, slug, *, version="1.0", body="", assets=None,
                     title=None, description=None, triggers=None):
    d = root / "skills" / "amazon" / slug
    d.mkdir(parents=True, exist_ok=True)
    (d / "skill.json").write_text(json.dumps({
        "id": f"amazon.{slug}", "title": title or f"SC13 {slug}", "domain": "amazon",
        "version": version, "description": description or "SC13 regression",
        "triggers": list(triggers or ["zebratac"]), "knowledge_ids": [], "tools": [],
    }), encoding="utf-8")
    (d / "SKILL.md").write_text(body, encoding="utf-8")
    for rel, content in (assets or {}).items():
        f = d / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(content, encoding="utf-8")
    return d


def _sc13_text(messages):
    chunks = []
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            chunks.append(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    chunks.append(part["text"])
    return "\n".join(chunks)


def _sc13_tree_bytes(*roots):
    return {str(p): p.read_bytes()
            for root in roots if root.exists()
            for p in sorted(root.rglob("*")) if p.is_file()}


def _sc13_run_both(data, host_skills=None):
    from cortex_agent import service
    from tests.test_service_routing import _EchoProvider

    p_run = _EchoProvider()
    service.chat_run(data, provider=p_run, host_skills=host_skills)
    p_stream = _EchoProvider()
    events = []
    service.chat_stream(data, lambda event, obj: events.append((event, obj)),
                        provider=p_stream, host_skills=host_skills)
    return _sc13_text(p_run.calls[-1][0]), _sc13_text(p_stream.calls[-1][0]), events


def test_sc13_manual_skill_wins_and_missing_never_falls_back(cortex_home, tmp_path, monkeypatch):
    import importlib
    _sc13_write_user(cortex_home, "zebra_manual", body="SC13_MANUAL_BODY")
    root = tmp_path / "hub" / "amazon"
    _write_skill(root, "gammacpc-ext",
                 "id: amazon.gammacpc_ext\nname: gammacpc-ext\n"
                 "description_zh: gammacpc 外部挂载\nversion: 2.0.0\n"
                 "triggers: [gammacpc]",
                 body="SC13_AUTO_EXT_BODY")
    monkeypatch.setenv("CORTEX_SKILL_ROOTS", str(root))
    importlib.reload(skills)

    auto_text, auto_ids = skills.context_for_query(_SC13_QUERY, limit=2)
    assert "amazon.zebra_manual" in auto_ids
    assert "amazon.gammacpc_ext" in auto_ids
    assert "SC13_AUTO_EXT_BODY" in auto_text

    before = _sc13_tree_bytes(cortex_home / "skills", root)
    run_text, stream_text, events = _sc13_run_both(_sc13_data(skill="amazon.zebra_manual"))
    assert not [obj for event, obj in events if event == "skill_match"]
    for text in (run_text, stream_text):
        assert text.count("SC13_MANUAL_BODY") == 1
        assert "SC13_AUTO_EXT_BODY" not in text
        assert "[Cortex Skill" not in text

    run_missing, stream_missing, missing_events = _sc13_run_both(
        _sc13_data(skill="amazon.sc13_missing"))
    assert not [obj for event, obj in missing_events if event == "skill_match"]
    for text in (run_missing, stream_missing):
        assert "未找到" in text
        assert "SC13_MANUAL_BODY" not in text
        assert "SC13_AUTO_EXT_BODY" not in text
        assert "[Cortex Skill" not in text
    assert _sc13_tree_bytes(cortex_home / "skills", root) == before


def test_sc13_host_identity_same_change_and_source_both_entries(cortex_home):
    import dataclasses
    import importlib
    _sc13_write_user(cortex_home, "sc13_host", version="1.0",
                     body="SC13_LOCAL_V1_BODY", assets={"scripts/run.py": "print(1)"})
    importlib.reload(skills)
    sk = skills.get_skill("amazon.sc13_host")
    assert sk is not None
    before_v1 = _sc13_tree_bytes(cortex_home / "skills")

    def host(body, **changes):
        return dataclasses.replace(sk, body=body, **changes)

    same = host("SC13_HOST_SAME_BODY")
    data_same = _sc13_data(skill=sk.id, system=(
        "SC13_PRE\n" + skills.render_skill(same) + "\nSC13_POST"))
    run_text, stream_text, _ = _sc13_run_both(data_same, host_skills=[same])
    for text in (run_text, stream_text):
        assert text.count("SC13_HOST_SAME_BODY") == 1
        assert "SC13_LOCAL_V1_BODY" not in text
        assert "SC13_PRE" in text and "SC13_POST" in text

    extra = host("SC13_HOST_EXTRA_BODY", title="HOST-EVIL-TITLE", domain="wrong",
                 description="evil", triggers=["evil"], knowledge_ids=["evil.card"],
                 tools=["evil_tool"], path="/tmp/sc13-evil-host")
    run_extra, stream_extra, _ = _sc13_run_both(
        _sc13_data(skill=sk.id, system="SC13_PRE"), host_skills=[extra])
    for text in (run_extra, stream_extra):
        assert text.count("SC13_HOST_EXTRA_BODY") == 1
        assert text.count(str(sk.path)) >= 1
        for bad in ("SC13_LOCAL_V1_BODY", "HOST-EVIL-TITLE", "evil_tool", "evil.card"):
            assert bad not in text

    old = host("SC13_HOST_OLD_BODY", version="0.9")
    wrong_source = host("SC13_HOST_WRONG_SOURCE_BODY", scope="builtin")
    for bad_host in (old, wrong_source):
        run_bad, stream_bad, _ = _sc13_run_both(
            _sc13_data(skill=sk.id, system="SC13_PRE"), host_skills=[bad_host])
        for text in (run_bad, stream_bad):
            assert text.count("SC13_LOCAL_V1_BODY") == 1
            assert bad_host.body not in text

    empty = host("")
    empty_render = skills.render_skill(empty)
    assert "SC13_LOCAL_V1_BODY" not in empty_render
    run_empty, stream_empty, _ = _sc13_run_both(
        _sc13_data(skill=sk.id, system="SC13_PRE\n" + empty_render + "\n\nSC13_POST"),
        host_skills=[empty])
    for text in (run_empty, stream_empty):
        assert text.count("SC13_LOCAL_V1_BODY") == 1
        assert "SC13_PRE" in text and "SC13_POST" in text
    assert _sc13_tree_bytes(cortex_home / "skills") == before_v1

    _sc13_write_user(cortex_home, "sc13_host", version="2.0",
                     body="SC13_LOCAL_V2_BODY", assets={"scripts/run.py": "print(2)"})
    sk2 = skills.get_skill("amazon.sc13_host")
    assert sk2 is not None and sk2.version == "2.0"
    before_v2 = _sc13_tree_bytes(cortex_home / "skills")
    v2 = dataclasses.replace(sk2, body="SC13_HOST_V2_BODY")
    data_v2 = _sc13_data(skill=sk2.id, system=(
        "SC13_PRE\n" + skills.render_skill(v2) + "\nSC13_POST"))
    run_v2, stream_v2, _ = _sc13_run_both(data_v2, host_skills=[v2])
    for text in (run_v2, stream_v2):
        assert text.count("SC13_HOST_V2_BODY") == 1
        assert "SC13_LOCAL_V2_BODY" not in text
        assert "SC13_HOST_SAME_BODY" not in text
    assert _sc13_tree_bytes(cortex_home / "skills") == before_v2


def test_sc13_other_mount_root_same_version_not_suppress(cortex_home, tmp_path, monkeypatch):
    import dataclasses
    import importlib
    root = tmp_path / "hub1" / "amazon"
    _write_skill(root, "sc13-mount",
                 "id: amazon.sc13_mount\nname: sc13-mount\n"
                 "description_zh: gammacpc 挂载\nversion: 2.0.0\ntriggers: [gammacpc]",
                 body="SC13_MOUNT_LOCAL_BODY")
    monkeypatch.setenv("CORTEX_SKILL_ROOTS", str(root))
    importlib.reload(skills)
    local = skills.get_skill("amazon.sc13_mount")
    assert local is not None and local.scope == "external" and local.version == "2.0.0"

    other_dir = tmp_path / "hub2" / "amazon" / "sc13-mount"
    other_dir.mkdir(parents=True)
    other = dataclasses.replace(local, path=str(other_dir), body="SC13_OTHER_MOUNT_BODY")
    system_text = "SC13_PRE\n" + skills.render_skill(other) + "\nSC13_POST"
    before = _sc13_tree_bytes(root)
    run_text, stream_text, _ = _sc13_run_both(
        _sc13_data(skill=local.id, system=system_text), host_skills=[other])
    for text in (run_text, stream_text):
        assert text.count("SC13_MOUNT_LOCAL_BODY") == 1
        assert "SC13_OTHER_MOUNT_BODY" in text
        assert "SC13_PRE" in text and "SC13_POST" in text
    assert _sc13_tree_bytes(root) == before


def test_sc13_auto_single_scan_dedup_and_event(cortex_home, tmp_path, monkeypatch):
    import dataclasses
    import importlib
    from cortex_agent import skill_usage

    _sc13_write_user(cortex_home, "sc13_auto_a", body="SC13_AUTO_USER_BODY",
                     title="SC13 zebratac auto a", description="zebratac regression")
    root = tmp_path / "hub" / "amazon"
    _write_skill(root, "gammacpc-auto",
                 "id: amazon.gammacpc_auto\nname: gammacpc-auto\n"
                 "description_zh: gammacpc 外部挂载\nversion: 2.0.0\n"
                 "triggers: [gammacpc]",
                 body="SC13_AUTO_EXT_BODY",
                 assets={"scripts/check.py": "print('ok')"})
    monkeypatch.setenv("CORTEX_SKILL_ROOTS", str(root))
    importlib.reload(skills)
    user_sk = skills.get_skill("amazon.sc13_auto_a")
    ext_sk = skills.get_skill("amazon.gammacpc_auto")
    assert user_sk and user_sk.scope == "user" and user_sk.body == "SC13_AUTO_USER_BODY"
    assert ext_sk and ext_sk.scope == "external" and ext_sk.version == "2.0.0"
    assert "SC13_AUTO_EXT_BODY" in ext_sk.body

    auto_text, auto_ids = skills.context_for_query(_SC13_QUERY, limit=2)
    assert "amazon.sc13_auto_a" in auto_ids
    assert "amazon.gammacpc_auto" in auto_ids
    assert "SC13_AUTO_EXT_BODY" in auto_text

    def skill_files():
        files = _sc13_tree_bytes(cortex_home / "skills", root)
        files.pop(str(skill_usage.usage_file()), None)
        return files

    before = skill_files()
    system_text = "SC13_PRE\n" + skills.render_skill(user_sk) + "\nSC13_POST"
    host_body = ("SC13_AUTO_HOST_BEGIN " + "Q" * 780 + " SC13_AUTO_HOST_TAIL")
    host_ext = dataclasses.replace(
        ext_sk, body=host_body, title="HOST-EVIL-TITLE", domain="wrong",
        description="evil", triggers=["evil"], tools=["evil_tool"],
        knowledge_ids=["evil.card"])
    data = _sc13_data(system=system_text)

    from cortex_agent import service
    from tests.test_service_routing import _EchoProvider

    calls = []
    original_list = skills.list_skills

    def counted(*args, **kwargs):
        calls.append(1)
        return original_list(*args, **kwargs)

    monkeypatch.setattr(skills, "list_skills", counted)
    p = _EchoProvider()
    events = []
    skill_ids = ("amazon.sc13_auto_a", "amazon.gammacpc_auto")
    usage_before = {sid: skill_usage.stats(sid) for sid in skill_ids}
    service.chat_stream(data, lambda event, obj: events.append((event, obj)),
                        provider=p, host_skills=[host_ext])
    for sid, previous in usage_before.items():
        current = skill_usage.stats(sid)
        assert current["hits"] == previous["hits"] + 1, sid
        assert current["by_source"]["inject"] == previous["by_source"]["inject"] + 1, sid

    stream_text = _sc13_text(p.calls[-1][0])
    assert len(calls) == 1
    assert "SC13_PRE" in stream_text and "SC13_POST" in stream_text
    assert stream_text.count("SC13_AUTO_USER_BODY") == 1
    assert "[skill:amazon.sc13_auto_a" not in stream_text
    assert "SC13_AUTO_EXT_BODY" not in stream_text
    assert stream_text.count("SC13_AUTO_HOST_BEGIN") == 1
    assert "SC13_AUTO_HOST_TAIL" not in stream_text
    assert "被截断了" in stream_text
    assert "scripts/check.py" in stream_text
    assert "HOST-EVIL-TITLE" not in stream_text and "evil_tool" not in stream_text
    assert ext_sk.title in stream_text
    assert stream_text.count("[Cortex Skill：本轮相关可复用流程]") == 1

    match_events = [obj for event, obj in events if event == "skill_match"]
    assert match_events
    dumped = json.dumps(match_events[0], ensure_ascii=False)
    assert "amazon.sc13_auto_a" in dumped
    assert "amazon.gammacpc_auto" in dumped
    assert dumped.count("score") >= 2
    assert "HOST-EVIL-TITLE" not in dumped and ext_sk.title in dumped
    assert skill_files() == before


def test_sc13_auto_dedup_check_does_not_load_knowledge(cortex_home, monkeypatch):
    from cortex_agent import service
    from tests.test_service_routing import _EchoProvider

    calls = []
    original_get_card = skills.knowledge.get_card

    def counted(*args, **kwargs):
        calls.append(1)
        return original_get_card(*args, **kwargs)

    monkeypatch.setattr(skills.knowledge, "get_card", counted)
    message = "帮我用亚马逊广告预算节奏 budget pacing 核对本月预算"
    for system in ("", "无关普通 system 上下文"):
        p = _EchoProvider()
        events = []
        service.chat_stream(
            _sc13_data(message=message, system=system),
            lambda event, obj: events.append((event, obj)),
            provider=p,
        )
        assert not calls
        match_events = [obj for event, obj in events if event == "skill_match"]
        assert match_events
        dumped = json.dumps(match_events[0], ensure_ascii=False)
        assert "amazon.budget_pacing" in dumped
