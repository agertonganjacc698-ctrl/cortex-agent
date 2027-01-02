"""`_source_repo()` 只认 **cortex 自己的** 源码仓，不认"碰巧套在某个 git 仓里"。

回归背景：cortex 被 pip 装进用户项目的 venv 时，`git rev-parse --show-toplevel`
会返回用户自己的仓，`cortex update` 就会在别人的仓里跑 `git pull --ff-only`。
"""
from __future__ import annotations

import subprocess

import pytest

from cortex_agent import updater


def _git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True,
                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _fake_install(monkeypatch, root):
    """把 updater.__file__ 指到 root/cortex_agent/updater.py，模拟"包装在这个仓里"。"""
    pkg = root / "cortex_agent"
    pkg.mkdir(exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "updater.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(updater, "__file__", str(pkg / "updater.py"))


def _user_repo(tmp_path, origin: str | None = None):
    """用户的 git 仓：恰好也有 cortex_agent/__init__.py 与 pyproject.toml。"""
    root = tmp_path / "user-project"
    root.mkdir()
    _git(root, "init")
    (root / "cortex_agent").mkdir()
    (root / "cortex_agent" / "__init__.py").write_text("", encoding="utf-8")
    (root / "pyproject.toml").write_text('[project]\nname = "user-app"\n', encoding="utf-8")
    if origin:
        _git(root, "remote", "add", "origin", origin)
    return root


def test_user_git_repo_is_not_a_source_repo(tmp_path, monkeypatch):
    """结构像源码仓、但 origin 是用户自己的仓 → 不认，更不许给出 git pull。"""
    root = _user_repo(tmp_path, origin="https://github.com/some-user/my-shop.git")
    _fake_install(monkeypatch, root)

    assert updater._source_repo() is None
    cmds = updater.update_commands("v9.9.9")
    assert all("pull" not in cmd for cmd in cmds), cmds
    assert all(cmd[0] != "git" for cmd in cmds), cmds


def test_repo_without_origin_is_not_a_source_repo(tmp_path, monkeypatch):
    root = _user_repo(tmp_path)
    _fake_install(monkeypatch, root)

    assert updater._source_repo() is None
    assert all("pull" not in cmd for cmd in updater.update_commands("v9.9.9"))


@pytest.mark.parametrize("url", [
    "https://github.com/agertonganjacc698-ctrl/cortex-agent.git",
    "git@github.com:agertonganjacc698-ctrl/cortex-agent.git",
    "ssh://git@github.com/agertonganjacc698-ctrl/cortex-agent",
])
def test_remote_repo_accepts_all_official_url_forms(url):
    assert updater._remote_repo(url) == "github.com/agertonganjacc698-ctrl/cortex-agent"


@pytest.mark.parametrize("url", [
    "https://gitlab.com/agertonganjacc698-ctrl/cortex-agent.git",
    "git@evil.example:agertonganjacc698-ctrl/cortex-agent.git",
    "/home/x/agertonganjacc698-ctrl/cortex-agent",
    "file:///tmp/agertonganjacc698-ctrl/cortex-agent",
])
def test_remote_repo_rejects_non_official_hosts_and_paths(url):
    assert updater._remote_repo(url) != "github.com/agertonganjacc698-ctrl/cortex-agent"


def test_non_github_host_with_same_path_is_not_a_source_repo(tmp_path, monkeypatch):
    root = _user_repo(
        tmp_path, origin="https://gitlab.com/agertonganjacc698-ctrl/cortex-agent.git")
    _fake_install(monkeypatch, root)

    assert updater._source_repo() is None
    assert all(cmd[0] != "git" for cmd in updater.update_commands("v9.9.9"))


def test_real_checkout_is_still_a_source_repo():
    """本仓库真实环境必须仍被识别为源码仓（否则开发机更新会走 pip 装 tag）。

    fork / 无 remote 的源码拷贝上 origin 不是官方仓库，按条件跳过而不是误红。
    """
    from pathlib import Path

    repo = Path(__file__).resolve().parents[1]
    code, origin = updater._git(repo, "remote", "get-url", "origin")
    if code != 0 or updater._remote_repo(origin) != f"github.com/{updater._REPO}".lower():
        pytest.skip("当前克隆的 origin 不是官方仓库，跳过真实环境断言")

    root = updater._source_repo()
    assert root is not None
    assert (root / "cortex_agent" / "__init__.py").is_file()
    assert (root / "pyproject.toml").is_file()

    cmds = updater.update_commands("v9.9.9")
    assert cmds and cmds[0] == ["git", "-C", str(root), "pull", "--ff-only"]
