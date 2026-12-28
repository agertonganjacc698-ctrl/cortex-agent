"""仓库索引和打包入口的离线契约。"""

import json
import re
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.9–3.10
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[1]
KB = ROOT / "cortex_agent" / "knowledge_base"


def test_adr_index():
    directory = ROOT / "docs" / "decisions"
    index = (directory / "README.md").read_text(encoding="utf-8")
    links = re.findall(r"^\|\s*\[(\d+)\]\((?:\./)?([^)]+)\)", index, re.MULTILINE)
    files = [(p.name.split("-")[0], p.name) for p in directory.glob("[0-9]*-*.md") if p.is_file()]
    assert len({number for number, _ in files}) == len(files), "请为每份 ADR 使用唯一编号"
    assert files and sorted(links) == sorted(files), "请按文件编号和文件名逐条同步 ADR 索引，每份只列一次"


def test_knowledge_index():
    entries = json.loads((KB / "index.json").read_text(encoding="utf-8"))
    cards = sorted(p.relative_to(KB).as_posix() for p in KB.rglob("*.md") if p.is_file())
    paths = [entry.get("path") for entry in entries]
    assert all(isinstance(path, str) for path in paths), "请为每条知识索引填写 path"
    assert cards and sorted(paths) == cards, "请在 index.json 中为每张知识卡填写唯一的相对路径"


def test_knowledge_sources():
    for entry in json.loads((KB / "index.json").read_text(encoding="utf-8")):
        source = entry.get("source_url")
        assert isinstance(source, str) and source.strip(), f"请核实并补齐 {entry.get('path')} 的 source_url"


def test_version_source():
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = config["project"]
    dynamic = config.get("tool", {}).get("setuptools", {}).get("dynamic", {})
    assert "version" not in project and "version" in project.get("dynamic", []), "请将版本改为动态读取"
    assert dynamic.get("version") == {"attr": "cortex_agent.__version__"}, "请从 cortex_agent.__version__ 读取版本"


def test_cli_entrypoint():
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert config["project"].get("scripts", {}).get("cortex") == "cortex_agent.cli:main", (
        "请在 [project.scripts] 恢复 cortex = 'cortex_agent.cli:main'"
    )
