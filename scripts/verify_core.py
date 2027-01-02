#!/usr/bin/env python3
"""Cortex 门禁：--static 静态/契约检查；默认隔离实跑六条固定真实 CLI。"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FEATURES = os.path.join(ROOT, "features.json")
STATUSES = {"passing", "failing"}
SPEC = {"listing": ("Listing 转化诊断", "python3 -B -m cortex_agent listing audit ", "listing_audit.py"), "review": ("Review / Q&A / Offer 归因", "python3 -B -m cortex_agent review audit ", "review_audit.py"), "offer": ("Offer / 库存 / 利润诊断", "python3 -B -m cortex_agent offer audit ", "offer_audit.py")}
FIX_FEATURES = "修复 features.json：顶层仅 schema_version=1 与 features；每项仅 id/name/status/command/location 非空字符串；status 仅 passing/failing；ID 恰为 listing/review/offer；command 以 python3 -B -m cortex_agent <链路> 开头；location 含 python3 -B scripts/verify_core.py 与对应 *_audit.py"
CASES = (
    (["listing", "audit", "--title", "Travel Mug", "--bullets", "Steel cup", "--search-terms", "travel mug,leakproof", "--rating", "3.8", "--review-count", "12"], 0, ("# Listing 转化诊断", "评分 3.8 偏低", "leakproof: 覆盖 0%")),
    (["review", "audit", "--reviews", "lid broken, leaks", "--rating", "3.7", "--review-count", "12", "--price", "39.99", "--competitor-price", "29.99"], 0, ("# Review / Q&A / Offer 归因", "价格高于竞品约 33%", "quality · 命中 1 次")),
    (["offer", "audit", "--price", "39.99", "--margin-rate", "0.30", "--target-acos", "0.40", "--inventory-days", "9", "--spend", "100", "--sales", "200"], 0, ("# Offer / 库存 / 利润诊断", "当前广告 ACOS：50%", "库存仅约 9 天")),
    (["listing", "audit", "--title", ""], 0, ("# Listing 转化诊断", "未提供标题，无法承接核心搜索意图", "（未提供搜索词）")),
    (["review", "audit", "--rating", "invalid"], 2, ("argument --rating: invalid float value: 'invalid'",)),
    (["offer", "audit", "--spend", "100", "--sales", "0"], 0, ("# Offer / 库存 / 利润诊断", "当前广告 ACOS：-", "未发现明显 Offer/库存/利润风险")),
)
def run(cmd, env=None):
    try:
        return subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(cmd, 124 if isinstance(exc, subprocess.TimeoutExpired) else 127, "", str(exc))
def brief(text, limit=180):
    clean = " / ".join(x.strip() for x in (text or "").replace("\r\n", "\n").splitlines() if x.strip())
    return clean if len(clean) <= limit else clean[:limit] + " …"
def show(name, ok, detail, fix):
    print("%s %s | %s" % ("PASS" if ok else "FAIL", name, detail))
    if not ok:
        print("  修法: " + fix)
    return ok
def check_features():
    keys = ("id", "name", "status", "command", "location")
    try:
        data = json.loads(open(FEATURES, encoding="utf-8").read())
    except (OSError, ValueError) as exc:
        return ["读取/解析失败: %s" % exc]
    if not isinstance(data, dict) or set(data) != {"schema_version", "features"}:
        return ["顶层须恰好含 schema_version 与 features"]
    ver, feats = data["schema_version"], data["features"]
    if isinstance(ver, bool) or not isinstance(ver, int) or ver != 1 or not isinstance(feats, list) or len(feats) != 3:
        return ["schema_version 须为整数 1 且 features 须为恰好 3 项数组"]
    errs, ids = [], []
    for i, it in enumerate(feats):
        if not isinstance(it, dict) or set(it) != set(keys) or not all(isinstance(it[k], str) and it[k].strip() for k in keys):
            errs.append("features[%d] 须恰含五个非空字符串字段 %s" % (i, "/".join(keys)))
            continue
        ids.append(it["id"])
        spec = SPEC.get(it["id"])
        ok = (it["status"] in STATUSES and spec is not None and it["command"].startswith(spec[1])
              and "python3 -B scripts/verify_core.py" in it["location"] and spec[2] in it["location"])
        if not ok:
            errs.append("features[%d] 需 status∈passing/failing、id∈listing/review/offer、command 以 python3 -B -m cortex_agent <链路> 开头、location 含 python3 -B scripts/verify_core.py 与对应 *_audit.py" % i)
    if set(ids) != set(SPEC):
        errs.append("ID 须恰为 listing/review/offer 且不重复")
    return errs
def run_static():
    steps = (
        ("git diff --check", ["git", "diff", "--check"], "删除行尾空白/冲突标记并补齐末尾换行"),
        ("ruff 全仓", [sys.executable, "-B", "-m", "ruff", "check", "--no-cache", "."], "常规 Ruff：F811 去重复定义、F821 先导入或定义、F401 去无用导入；勿改规则或跳过检查"),
        ("ruff 类型/格式", [sys.executable, "-B", "-m", "ruff", "check", "--no-cache", "--select", "ANN001,ANN201,ANN202,PLE0604,PLE1132,PLE1142,PLE1307,F722,F821,F811", "cortex_agent/listing_audit.py", "cortex_agent/review_audit.py", "cortex_agent/offer_audit.py"], "补形参/返回类型注解（ANN001/ANN201/ANN202）；修正调用关键字、格式类型与异常处理（PLE0604/PLE1132/PLE1142/PLE1307/F722）；F811 去重复定义、F821 先导入或定义"),
        ("check_constitution", [sys.executable, "-B", "scripts/check_constitution.py", "--skip-tests"], "按 scripts/check_constitution.py 输出修复宪法与边界违规"),
    )
    failed = False
    for name, cmd, fix in steps:
        proc = run(cmd)
        failed = not show(name, proc.returncode == 0, "rc=%d 输出=%s" % (proc.returncode, brief(proc.stdout + proc.stderr)), fix) or failed
    errs = check_features()
    failed = not show("features.json", not errs, "; ".join(errs) if errs else "3 项齐全，字段/类型/状态/ID 合法", FIX_FEATURES) or failed
    return 1 if failed else 0
def run_cases():
    tmp = tempfile.mkdtemp(prefix="cortex-verify-")
    home, chome = os.path.join(tmp, "home"), os.path.join(tmp, "cortex_home")
    for d in (home, chome):
        os.makedirs(d)
    env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "HOME": home, "CORTEX_HOME": chome, "LANG": os.environ.get("LANG", "en_US.UTF-8"), "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"}
    failed = False
    try:
        for i, (argv, rc, snippets) in enumerate(CASES, 1):
            proc = run([sys.executable, "-B", "-m", "cortex_agent"] + argv, env=env)
            stream = proc.stdout if proc.returncode == 0 else proc.stderr
            hits = [next((ln.strip() for ln in stream.splitlines() if s in ln), None) for s in snippets]
            if proc.returncode == rc and all(hits):
                print("PASS #%d rc=%d 命中=%s" % (i, proc.returncode, " | ".join(hits)))
            else:
                failed = True
                print("FAIL #%d 期望 rc=%d 实际 rc=%d | %s\n  实际: 缺片段=%s；流输出=%s\n  修法: 修复 cortex_agent 对应 audit/render 或参数解析使 rc 与命中行符合预期；禁止 mock 核心、删改断言或放宽检查" % (i, rc, proc.returncode, " ".join(argv), [s for s, h in zip(snippets, hits) if not h], brief(stream)))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return 1 if failed else 0
if __name__ == "__main__":
    args = sys.argv[1:]
    if args == ["--static"]:
        sys.exit(run_static())
    if not args:
        sys.exit(run_cases())
    sys.exit("用法: python3 -B scripts/verify_core.py [--static]")
