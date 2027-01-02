"""通用工具层 —— 让 agent 不止会广告巡检，能干真实运营活。

读类（read_file/list_dir/web_fetch/web_search）自动放行；写/执行类
（write_file/edit_file/run_python/run_command）经人工审批门控（复用 permission），
且在计划模式下一律拒绝。执行类带沙箱：限工作目录、超时、输出截断。

设计取自 Claude API agent-design：读广、写/执行经门控（可审计、可拦截）。
"""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import math
import os
import re
import secrets
import shlex
import shutil
import signal
import stat
import sys
import tempfile
import time
import subprocess
import threading
from pathlib import Path

from . import config, panels, permission, policy, progress_reporting, security

#: 单次工具结果上限（字符）。原来是 4000 —— 读一个稍长的文件、拉一份市场数据，
#: 模型看到的只是开头一小截，还以为那就是全部。24000 字符约合 6~12K token。
_MAX_OUT = 24000
_EXEC_TIMEOUT = 30       # 执行类默认超时（秒）
DEADEND_MARK = "⚠"       # 死胡同信号前缀（0 文件/无文件/路径错）：供 ui.tool_result 高亮 + 提示模型换策略
_MUTATING = {"write_file", "edit_file", "run_python", "run_command"}
_DANGEROUS_COMMANDS = [
    r"\brm\s+-rf\s+/(?:\s|$)",
    r"\bgit\s+reset\s+--hard\b",
    r"\bmkfs(?:\.[\w-]+)?\b",
    r"\bshutdown\b",
    r"\breboot\b",
    r"\bdd\s+if=.*\s+of=/dev/",
]


def _truncate(s: str, n: int = _MAX_OUT) -> str:
    s = security.redact_text(s)
    return s if len(s) <= n else s[:n] + f"\n…（已截断，共 {len(s)} 字）"


def _dangerous_command(command: str) -> str:
    for pattern in _DANGEROUS_COMMANDS:
        if re.search(pattern, command, re.I):
            return pattern
    return ""


def _with_line_numbers(text: str, start: int = 1) -> str:
    """cat -n 式给每行加行号（仅供模型定位/引用；edit 的 old 不要带行号）。"""
    lines = text.split("\n")
    width = max(4, len(str(start + len(lines) - 1)))
    return "\n".join(f"{start + i:>{width}}\t{ln}" for i, ln in enumerate(lines))


_LINE_NO_RE = re.compile(r"^\s*\d+\t", re.M)


def _strip_line_no(text: str) -> str:
    """去掉每行前导的 `行号\\t`（兜底模型误把 read_file 的行号粘进 old）。"""
    return _LINE_NO_RE.sub("", text)


def _disp(p) -> str:
    """审批预览用的友好路径：在 cwd 下显示相对路径，否则原样。仅展示用，写入仍用绝对路径。"""
    try:
        rel = os.path.relpath(p, os.getcwd())
        return rel if not rel.startswith("..") else str(p)
    except Exception:
        return str(p)


def _require_read(ctx, paths) -> str:
    """改前必读硬护栏（对标 Claude Code）：本会话未 read_file 过的已存在目标文件，
    直接挡回让模型先读。返回空串=放行；非空=应直接 return 的错误信息。"""
    read = getattr(ctx, "read_paths", None) or set()
    unread = [p for p in paths if str(p) not in read and Path(p).exists()]
    if not unread:
        return ""
    names = "、".join(_disp(p) for p in unread)
    return (f"已拦截：本会话还没 read_file 过 {names}，不能盲改。"
            f"请先 read_file 看真实内容、确认 old 唯一匹配，再重试本次编辑。")


#: 能把数据送出这台机器的命令。
_EGRESS = re.compile(r"\b(curl|wget|nc|ncat|netcat|scp|sftp|rsync|ssh|ftp|telnet|socat|git\s+push|"
                     r"npm\s+publish|twine|gh\s|aws\s|lark-cli)\b|/dev/tcp/|https?://", re.I)


def _outside_write_root(ctx, detail: dict | None) -> str:
    """可写子 agent 只能写自己的克隆。返回越界的路径，没有越界返回空串。"""
    root = str(getattr(ctx, "write_root", "") or "")
    if not root:
        return ""
    base = Path(root).resolve()
    d = detail or {}
    for raw in [d.get("path"), *(d.get("paths") or [])]:
        if not raw:
            continue
        p = Path(str(raw)).expanduser().resolve()
        if base not in p.parents or ".git" in p.relative_to(base).parts:
            return str(raw)
    return ""


def _gate(ctx, kind: str, preview: str, detail: dict | None = None) -> tuple[bool, str]:
    """写/执行前门控：计划模式拒绝；否则人工审批。返回 (放行?, 拒绝消息)。
    detail：给 policy 档无人值守判定用的结构化信息（command/path），并入 intent。"""
    bad = _outside_write_root(ctx, detail)
    if bad:
        return False, f"已拦截：只能写自己的克隆，不能写 {bad}。"
    if getattr(ctx, "plan_mode", False):
        # 记一笔：这一轮有多少个写操作是被"只读"挡下的。
        # 界面上必须说得出这件事 —— 用户看到的是模型转述的"被拦截"，然后跑去
        # 「待审批」页找，而只读档**根本不会产生审批请求**，那一页永远是空的。
        # 真实反馈："经常跑一半跟我说被拦截，待审批那一页也从来没看到任何审批项"。
        setattr(ctx, "readonly_blocks", int(getattr(ctx, "readonly_blocks", 0) or 0) + 1)
        return False, (f"计划模式（只读）：不执行 {kind}。这是**档位**限制，不是出错，"
                       f"也不会产生待审批项；要真做就让用户把审批档位切到「审批放行」"
                       f"或「完全放行」。现在请先把方案给出来。")
    intent = {"op_type": kind, **(detail or {})}
    always = intent.pop("ask_always", "")
    if always:
        intent["force_ask"] = always
    # 这一轮读过外部内容（网页、邮件、第三方数据）之后，放行档也不许无声地往外送东西：
    # 外部内容里夹带的指令最想做的就是这一步。
    if (getattr(ctx, "tainted", "") and kind in ("run_command", "run_python")
            and _EGRESS.search(str((detail or {}).get("command") or preview))):
        intent["force_ask"] = f"本轮读过外部内容（{ctx.tainted}），这条命令会联网，需要你确认"
    # 没有沙箱的脚本是任意 Python，靠正则认"会不会联网"拦不住，读过外部内容就一律问
    if getattr(ctx, "tainted", "") and kind == "run_script":
        intent["force_ask"] = f"本轮读过外部内容（{ctx.tainted}），这段脚本没有沙箱，需要你确认"
    d = detail or {}
    if (getattr(ctx, "ops_bridge", None) and not intent.get("force_ask")
            and policy.touches_workbench(
                str(d.get("command") or (preview if kind in ("run_python", "run_script") else "")),
                [str(d.get("path") or ""), *[str(x) for x in d.get("paths") or []]])):
        intent["force_ask"] = "这一步会碰到工作台自己的配置、凭据或服务，需要你确认"
    decision = permission.request_intent(intent, preview, ctx.perm)
    if decision == permission.APPROVE:
        return True, ""
    if decision == permission.ABORT:
        return False, "用户终止。"
    return False, f"已跳过：{preview}"


# ── 读类（自动放行）──────────────────────────────────────────────────────────
def t_read_file(args: dict, ctx) -> str:
    p = _ws_path(ctx, args.get("path", ""))
    ok, msg = policy.check_path(p, "read")
    if not ok:
        return msg
    if not p.exists():
        return f"文件不存在：{p}"
    if p.is_dir():
        return f"{p} 是目录，请用 list_dir。"
    try:
        from . import doc_reader
        if p.suffix.lower() in doc_reader.SUFFIXES:
            text = doc_reader.extract(p)
        else:
            text = p.read_text(encoding="utf-8", errors="replace")
    except Exception as e:  # noqa: BLE001
        return f"读取失败：{e}"
    try:
        ctx.read_paths.add(str(p))   # 记录已读，供 edit_file/code_apply_patch 的改前必读软护栏
    except AttributeError:
        pass
    offset = args.get("offset")
    limit = args.get("limit")
    if offset is None and limit is None:
        return _fit_lines(text.splitlines(), 1, p.name)
    # 行区间读取：offset 从 1 开始；大文件只取一段，避免被迫用 run_command 分段读。
    lines = text.splitlines()
    total = len(lines)
    start = max(1, int(offset or 1))
    if start > total:
        return f"（{p.name} 共 {total} 行，offset={start} 超出范围）"
    end = total if limit is None else min(total, start + max(1, int(limit)) - 1)
    return (f"（{p.name} 第 {start}–{end} 行，共 {total} 行）\n"
            + _fit_lines(lines[start - 1:end], start, p.name, total))


def _fit_lines(lines: list[str], start: int, name: str, total: int | None = None) -> str:
    """按整行给，放不下就停在行边界并说清从哪接着读 —— 不在一行中间切断。"""
    out: list[str] = []
    used = 0
    for ln in lines:
        piece = security.redact_text(ln)
        if len(piece) > _MAX_OUT // 2:
            piece = piece[: _MAX_OUT // 2] + f"…（本行共 {len(piece)} 字，已截短）"
        if used + len(piece) + 8 > _MAX_OUT and out:
            break
        out.append(piece)
        used += len(piece) + 8
    body = _with_line_numbers("\n".join(out), start) if out else ""
    if len(out) < len(lines):
        nxt = start + len(out)
        body += (f"\n…（已截断：{name} 共 {total or len(lines)} 行，以上到第 {nxt - 1} 行；"
                 f"接着读用 offset={nxt}）")
    return body


def t_list_dir(args: dict, ctx) -> str:
    p = _ws_path(ctx, args.get("path", "."), ".")
    ok, msg = policy.check_path(p, "read")
    if not ok:
        return msg
    if not p.exists():
        return f"目录不存在：{p}"
    if p.is_file():
        return f"{p.name}\t{p.stat().st_size} bytes"
    try:
        rows = []
        for c in sorted(p.iterdir()):
            kind = "d" if c.is_dir() else "f"
            size = c.stat().st_size if c.is_file() else ""
            rows.append(f"  [{kind}] {c.name}\t{size}")
        return f"{p}（{len(rows)} 项）：\n" + _truncate("\n".join(rows))
    except Exception as e:  # noqa: BLE001
        return f"列目录失败：{e}"


#: 代理软件的 fake-ip 模式把域名解析成 198.18.0.0/15，那不是内网。逐个地址判：
#: 同一个域名再混进一个 10.x，照样要拦
_FAKE_IP = ("198.18.", "198.19.")


def _refuse_internal_url(url: str, ctx) -> str:
    """拒绝抓云主机元数据地址；嵌在 KLIEOP 里时连本机服务也拒绝。返回拒绝文案或空串。

    抓网页是自动放行的。本机上跑着好几个不带鉴权的内部服务（agent 自己的 8765 就是），
    对话里读到的任何内容都可能诱导它去读。命令行里由本人直接使用，抓 localhost 调试
    是正常需求，不拦。
    """
    import ipaddress
    import socket
    from urllib.parse import urlsplit
    host = urlsplit(url).hostname or ""
    if not host:
        return "url 缺少主机名。"
    try:
        addrs = {ai[4][0].split("%")[0] for ai in socket.getaddrinfo(host, None)}
    except (OSError, UnicodeError):
        return ""                         # 解析不了就交给后面去报连接失败
    embedded = bool(getattr(ctx, "ops_bridge", None))
    private = ""
    for a in addrs:
        try:
            ip = ipaddress.ip_address(a)
        except ValueError:
            continue
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if ip.is_link_local or a in ("169.254.0.23", "100.100.100.200", "fd00:ec2::254"):
            return "已拒绝：这是云主机的元数据地址。"
        if embedded and (ip.is_loopback or ip.is_unspecified):
            return "已拒绝：不能从对话里访问本机内部服务。要用工作台功能请走板块能力。"
        if embedded and not ip.is_global and not a.startswith(_FAKE_IP):
            private = a
    if private:
        # 局域网里可能真有用户要看的页面，所以不是一律拒绝，而是让人点头
        ok, msg = _gate(ctx, "web_fetch", f"访问内网地址 {host}（{private}）：\n{url[:300]}",
                        {"url": url, "ask_always": "这是内网地址，对话里读到的内容可能诱导它去读内部服务，需要你确认"})
        if not ok:
            return f"没有访问：{host} 是内网地址（{private}）。{msg}"
    return ""


def t_web_fetch(args: dict, ctx) -> str:
    url = args.get("url", "")
    if not url.startswith(("http://", "https://")):
        return "url 必须以 http(s):// 开头。"
    try:
        import httpx
        from urllib.parse import urljoin
        # 重定向逐跳自己走：只查第一跳的话，一个公网地址 302 到本机服务就绕过去了
        for _ in range(8):
            refused = _refuse_internal_url(url, ctx)
            if refused:
                return refused
            r = httpx.get(url, timeout=30, follow_redirects=False,
                          headers={"User-Agent": "cortex-agent/0.2"})
            loc = r.headers.get("location") if r.status_code in (301, 302, 303, 307, 308) else ""
            if not loc:
                break
            url = urljoin(url, loc)
            if not url.startswith(("http://", "https://")):
                return "抓取失败：重定向到了不支持的地址。"
        else:
            return "抓取失败：重定向次数过多。"
    except Exception as e:  # noqa: BLE001
        return f"抓取失败：{e}"
    if r.status_code >= 400:
        return f"HTTP {r.status_code}"
    text = r.text
    ct = r.headers.get("content-type", "")
    if "html" in ct:
        import re
        text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", "", text)
        text = re.sub(r"(?s)<[^>]+>", " ", text)
        text = re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n", text)).strip()
    # 末尾把**这一页的地址**再交给模型一次，并说清楚引用它的写法。
    # 起因：用户看完一份网页调研的回答说"末尾的引用来源还是不能直接点击跳转"——
    # 那份来源清单长这样：「ccaf101.com《FDE 薪资：分档与数据》（2026）」，八条里
    # 一个 URL 都没有。地址一直在模型手上（就在它自己那次 web_fetch 的入参里），
    # 它只是没写进回答。所以把地址放到**结果这一侧**、紧挨着内容，并直说要 markdown
    # 链接 —— 屏幕上的来源能不能点，取决于回答里有没有这个链接。
    return _truncate(text) + (
        f"\n\n[来源] {url}\n"
        "（回答里引用这一页时，把来源写成可点击的 markdown 链接 "
        f"`[网站或文章名]({url})`，不要只写站名。）")


def _search_results(q: str, limit: int = 8) -> list[tuple[str, str]]:
    """搜索 → [(标题, URL)]。尽力而为：DuckDuckGo lite（无 key，可能受限）。

    抽成独立函数是因为 web_search 和 web_images 要的是同一批结果：前者只把它排版
    成文本，后者还要顺着这些 URL 去摸配图。
    """
    import httpx
    r = httpx.post("https://lite.duckduckgo.com/lite/", data={"q": q}, timeout=30,
                   headers={"User-Agent": "Mozilla/5.0"})
    rows = re.findall(r'<a[^>]+class="result-link"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', r.text, re.S)
    if not rows:
        rows = re.findall(r'<a[^>]+href="(https?://[^"]+)"[^>]*>(.*?)</a>', r.text, re.S)
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for href, title in rows:
        title = re.sub(r"<[^>]+>", "", title).strip()
        if not title or not href.startswith("http") or href in seen:
            continue
        seen.add(href)
        out.append((title, href))
        if len(out) >= limit:
            break
    return out


def t_web_search(args: dict, ctx) -> str:
    """尽力而为：DuckDuckGo lite（无 key，可能受限）。"""
    q = args.get("query", "")
    if not q:
        return "query 为空。"
    from . import web_search_providers
    try:
        rows, used, note = web_search_providers.search(q, 8)
    except Exception as e:  # noqa: BLE001
        return f"搜索失败（尽力而为）：{e}"
    if not rows:
        return "（无结果，或搜索源受限）" + (f"\n{note}" if note else "")
    out = [f"  · {x['title']}" + (f"（{x['date']}）" if x.get("date") else "") + f"\n    {x['url']}"
           + (f"\n    {x['snippet']}" if x.get("snippet") else "") for x in rows]
    if note:
        out.append(f"（{note}）")
    # 同 web_fetch 末尾那句：来源要能点。搜索结果本来就带 URL，缺的只是"写进回答"。
    out.append("（引用其中任何一条时，在回答里写成可点击的 markdown 链接 `[标题](URL)`。）")
    return "\n".join(out)


# ── 配图（og:image）─────────────────────────────────────────────────────────
#
# 找图不是画图：一个公司/产品/地点长什么样，网上早就有权威的照片（官网首图、
# 新闻配图），比生成一张更快也更真。绝大多数正经网页都会给自己声明一张分享用的
# 预览图（og:image / twitter:image），这就是现成的配图源，不需要任何图片搜索 key。

_IMG_META = re.compile(
    r'<meta[^>]+(?:property|name)=["\']?(og:image(?::secure_url|:url)?|twitter:image(?::src)?)["\']?'
    r'[^>]+content=["\']([^"\']+)["\']', re.I)
_IMG_META_REV = re.compile(          # content 写在 property 前面的写法也不少
    r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']?'
    r'(og:image(?::secure_url|:url)?|twitter:image(?::src)?)["\']?', re.I)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_DESC_META = re.compile(
    r'<meta[^>]+(?:property|name)=["\']?(?:og:description|description)["\']?'
    r'[^>]+content=["\']([^"\']{20,})["\']', re.I)
_DESC_META_REV = re.compile(
    r'<meta[^>]+content=["\']([^"\']{20,})["\'][^>]+(?:property|name)=["\']?'
    r'(?:og:description|description)["\']?', re.I)
# 图标/头像/占位图不是配图，长得再对也别要
_IMG_JUNK = re.compile(
    r"(logo|icon|favicon|sprite|avatar|placeholder|blank|spacer|1x1|pixel|图标|logo图)", re.I)
# 分阶段超时：慢站要么连不上要么读不动，卡在哪一段都不该拖住整个配图。
_NET_TIMEOUT = {"connect": 3.0, "read": 4.0, "write": 3.0, "pool": 3.0}
_BUDGET_S = 20.0        # 配图总预算：超了就用手上已有的图交差，不等齐


def _abs_url(base: str, u: str) -> str:
    from urllib.parse import urljoin
    return urljoin(base, (u or "").strip())


def _public_only(request) -> None:
    """配图的请求钩子（每一跳重定向都会过）：只许去公网。

    这些地址来自搜索结果和网页自己的声明，没有任何一个是用户给的，所以不弹卡、直接放弃。
    """
    import ipaddress
    import socket

    import httpx
    addrs = {ai[4][0].split("%")[0] for ai in socket.getaddrinfo(request.url.host, None)}
    for a in addrs:
        ip = ipaddress.ip_address(a)
        if not a.startswith(_FAKE_IP) and not (getattr(ip, "ipv4_mapped", None) or ip).is_global:
            raise httpx.RequestError(f"不抓内网地址：{a}", request=request)


def _image_client():
    import httpx
    return httpx.Client(timeout=httpx.Timeout(**_NET_TIMEOUT), follow_redirects=True,
                        event_hooks={"request": [_public_only]})


def _stream_text(url: str, max_bytes: int = 200_000) -> tuple[str, str]:
    """读一个页面的开头，返回 (content-type, 文本)。抓不到就 ("", "")。

    只读开头：og:* 全在 `<head>` 里，为了一行 meta 把整篇文章拉下来纯属浪费。
    单独抽出来是为了可测 —— 上层的挑图逻辑不该为了测试去 mock httpx 的流。
    """
    try:
        with _image_client() as c, c.stream(
                "GET", url, headers={"User-Agent": "Mozilla/5.0 (compatible; cortex-agent/0.2)"}) as r:
            if r.status_code >= 400:
                return "", ""
            ctype = r.headers.get("content-type", "")
            head = b""
            for chunk in r.iter_bytes():
                head += chunk
                if len(head) > max_bytes:
                    break
            return ctype, head.decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return "", ""


def _page_hero_image(url: str) -> tuple[str, str, str] | None:
    """抓一个页面，返回 (配图URL, 页面标题, 页面摘要)。抓不到配图就 None。

    摘要是顺手捡的：HTML 已经在手上了，`og:description` 就在旁边那一行。带上它，
    模型问"某某公司是做什么的"时**一次调用**就同时拿到图和资料，不必先 web_search
    再 web_images —— 实测那一轮为此多走了两步，每步都是一次完整的模型往返。
    """
    ctype, html = _stream_text(url)
    if "html" not in ctype or not html:
        return None
    src = ""
    m = _IMG_META.search(html)
    if m:
        src = m.group(2)
    else:
        m2 = _IMG_META_REV.search(html)
        if m2:
            src = m2.group(1)
    if not src:
        return None
    src = _abs_url(url, src)
    if not src.startswith(("http://", "https://")) or _IMG_JUNK.search(src):
        return None
    t = _TITLE_RE.search(html)
    title = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", t.group(1))).strip()[:60] if t else ""
    dm = _DESC_META.search(html) or _DESC_META_REV.search(html)
    desc = re.sub(r"\s+", " ", dm.group(1)).strip()[:220] if dm else ""
    return src, title, desc


def _image_dims(url: str) -> tuple[int, int] | None:
    """图真的在、真是图、并量出它的像素尺寸。抓不到或不是图就 None。

    量尺寸而不是量字节数：字节数分不清"一张压得很狠的大图"和"一枚 PNG 图标"，
    实测站点 logo 有 40KB 的、正经配图有 12KB 的。Pillow 的增量 Parser 拿到文件头
    就能报 size，所以只需要读开头几十 KB，不用整张下载。
    """
    from PIL import ImageFile
    try:
        with _image_client() as c, c.stream("GET", url, headers={"User-Agent": "Mozilla/5.0"}) as r:
            if r.status_code >= 400:
                return None
            if not r.headers.get("content-type", "").lower().startswith("image/"):
                return None
            parser = ImageFile.Parser()
            read = 0
            for chunk in r.iter_bytes(8192):
                parser.feed(chunk)
                read += len(chunk)
                if parser.image is not None:
                    return parser.image.size
                if read > 96_000:          # 头都读不出尺寸，不折腾了
                    break
    except Exception:  # noqa: BLE001
        return None
    return None


def _good_picture(dims: tuple[int, int] | None) -> bool:
    """够不够格当配图。挡掉图标/头像/细长的装饰条。"""
    if not dims:
        return False
    w, h = dims
    if w < 320 or h < 200:
        return False
    ratio = w / h if h else 99
    return 0.25 <= ratio <= 4.0


def _map_within(fn, items: list, deadline: float, workers: int = 8) -> list:
    """并发跑 fn，但只等到 deadline 为止 —— 没跑完的按"没结果"处理。

    配图是锦上添花：慢站拖到天荒地老也不能让整轮回答跟着卡住。ThreadPoolExecutor
    的 map(timeout=) 会抛异常丢掉全部结果，所以自己按 future 收，收到几个算几个。
    """
    from concurrent.futures import ThreadPoolExecutor, wait
    out: list = [None] * len(items)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(fn, it): i for i, it in enumerate(items)}
        wait(list(futs), timeout=max(deadline - time.monotonic(), 0.1))
        for fut, i in futs.items():
            if fut.done() and not fut.cancelled():
                try:
                    out[i] = fut.result()
                except Exception:  # noqa: BLE001
                    out[i] = None
            else:
                fut.cancel()
    return out


def t_web_images(args: dict, ctx) -> str:
    """搜一批相关网页，把它们各自声明的配图收上来。"""
    q = (args.get("query") or "").strip()
    if not q:
        return "query 为空。"
    try:
        limit = max(1, min(int(args.get("limit") or 4), 8))
    except (TypeError, ValueError):
        limit = 4

    try:
        # 候选要开得比 limit 大得多：一半页面没声明配图，声明了的还有一批是 logo。
        results = _search_results(q, max(limit * 4, 12))
    except Exception as e:  # noqa: BLE001
        return f"配图搜索失败（尽力而为）：{e}"
    if not results:
        return "（没搜到相关网页，配不出图）"

    deadline = time.monotonic() + _BUDGET_S
    heroes = _map_within(lambda row: _page_hero_image(row[1]), results, deadline)

    candidates: list[tuple[str, str, str, str]] = []   # (图片URL, 说明, 来源页, 摘要)
    seen_img: set[str] = set()
    for (title, page), hero in zip(results, heroes):
        if not hero or hero[0] in seen_img:
            continue
        seen_img.add(hero[0])
        candidates.append((hero[0], hero[1] or title, page, hero[2]))
    if not candidates:
        return "（这些页面都没有声明配图，配不出图）"

    dims = _map_within(lambda c: _image_dims(c[0]), candidates, deadline)
    picked = [c for c, d in zip(candidates, dims) if _good_picture(d)][:limit]

    if not picked:
        return "（找到的图都取不回来，配不出图）"
    lines = ["配到 %d 张图，来源页的摘要一起给你了 —— 要介绍这个主题的话，"
             "**这一次调用拿到的信息就够了，不用再 web_search**。"
             "用图就把 markdown **原样**抄进回答正文，一张图配一句说明，别只贴链接：" % len(picked)]
    for img, cap, page, desc in picked:
        lines.append(f"![{cap}]({img})")
        lines.append(f"  ↑ 来源：{page}")
        if desc:
            lines.append(f"  摘要：{desc}")
    return "\n".join(lines)


# ── 代码导航（只读，自动放行）────────────────────────────────────────────────
_GREP_BINARY = re.compile(rb"\x00")


def _ws_root(ctx):
    from . import workspace
    return workspace.resolve_root(getattr(ctx, "workspace", "") or None)


def _ws_path(ctx, raw: str, default: str = "") -> Path:
    """把工具参数里的路径解析成绝对路径：**相对路径按 ctx.workspace 解，不按进程 cwd。**

    ``ToolContext.workspace`` 一直被文档描述为"通用工具的工作目录"，但只有
    grep/glob/code_* 这几个走 `_ws_root` 的工具真的照做；read_file / list_dir /
    write_file / edit_file 都是直接 `Path(...).resolve()`，也就是按**进程**的 cwd。

    CLI 下两者恰好一致（`ctx.workspace = os.getcwd()`），所以一直没暴露。但嵌进
    KLIEOP 跑时，进程 cwd 是 ops 的安装目录，工作区却可能指向别处 —— 实测
    `list_dir(".")` 列出来的是 /root/klieop，而不是用户绑定的工作区目录。

    绝对路径不受影响；`~` 照常展开。
    """
    raw = str(raw or default or "")
    expanded = os.path.expanduser(raw)
    p = Path(expanded)
    if not p.is_absolute():
        p = _ws_root(ctx) / p
    return p.resolve()


def _expand_braces(pattern: str) -> list[str]:
    """把单层花括号 glob 展开成多个模式：**/*.{ts,tsx,js} → [**/*.ts, **/*.tsx, **/*.js]。
    fnmatch/PurePath.match 都不认花括号，缺这一步会静默扫 0 文件。不支持嵌套（够用即可）。"""
    m = re.search(r"\{([^{}]*)\}", pattern)
    if not m:
        return [pattern]
    head, tail = pattern[:m.start()], pattern[m.end():]
    out: list[str] = []
    for opt in m.group(1).split(","):
        out.extend(_expand_braces(head + opt + tail))   # 递归展开可能存在的第二组花括号
    return out


def _normalize_glob_pattern(pattern: str, root: Path) -> str:
    """Make common model-produced absolute/repo-prefixed globs root-relative.

    Once task scope has locked ``root=/x/cortex-agent``, models still sometimes
    emit ``/x/cortex-agent/**/*.py`` or ``cortex-agent/**/*.py``. Path matching
    expects a root-relative pattern; normalize only prefixes that provably
    identify the active root and leave outside paths untouched for policy/error
    handling.
    """
    raw = (pattern or "").strip().replace("\\", "/")
    if raw.startswith("./"):
        raw = raw[2:]
    root_text = root.resolve().as_posix().rstrip("/")
    if raw == root_text:
        return "*"
    if raw.startswith(root_text + "/"):
        return raw[len(root_text) + 1:]
    prefix = root.name + "/"
    if root.name and raw.startswith(prefix):
        return raw[len(prefix):]
    return raw


def t_grep(args: dict, ctx) -> str:
    """内容正则搜索（ripgrep 风格），返回 file:line 命中行。只读，自动放行。"""
    pattern = args.get("pattern", "")
    if not pattern:
        return "pattern 为空。"
    try:
        rx = re.compile(pattern)
    except re.error as e:
        return f"正则无效：{e}"
    from . import workspace
    root = _ws_root(ctx)
    ok, msg = policy.check_path(root, "read")
    if not ok:
        return msg
    glob = (args.get("glob") or "").strip()
    normalized_glob = _normalize_glob_pattern(glob, root) if glob else ""
    globs = _expand_braces(normalized_glob) if normalized_glob else []  # 花括号 + 根相对容错
    max_hits = min(int(args.get("max_results") or 80), 300)
    hits: list[str] = []
    scanned = 0
    for path in workspace.iter_files(root):
        if globs and not any(path.match(g) for g in globs):
            continue
        if policy.is_secret_path(path):
            continue
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        if _GREP_BINARY.search(raw[:4096]):
            continue  # 跳过二进制
        scanned += 1
        text = raw.decode("utf-8", errors="replace")
        try:
            rel = path.relative_to(root).as_posix()   # 统一正斜杠（与 t_glob 一致，跨平台稳定；修 Windows 反斜杠）
        except ValueError:
            rel = path.as_posix()
        for i, line in enumerate(text.splitlines(), 1):
            if rx.search(line):
                hits.append(f"{rel}:{i}: {line.strip()[:200]}")
                if len(hits) >= max_hits:
                    break
        if len(hits) >= max_hits:
            break
    if not hits:
        if scanned == 0:   # 死胡同：根/glob 写错，不是"真没匹配"——报红旗、逼换策略而非换关键词重搜
            return (f"{DEADEND_MARK} 扫描了 0 个文件（根 {root}"
                    f"{('，glob=' + glob) if glob else ''}）——多半是搜索根或 glob 写错。"
                    "先用 list_dir 核对根目录，别换关键词重搜。")
        return f"无匹配（扫描 {scanned} 文件）：{pattern}"
    return f"命中 {len(hits)} 处（扫描 {scanned} 文件）：\n" + _truncate("\n".join(hits))


def t_glob(args: dict, ctx) -> str:
    """按文件名 glob 模式找文件（如 **/*.py）。只读、ignore-aware（复用 workspace.iter_files）。"""
    import fnmatch
    from . import workspace
    pattern = (args.get("pattern") or "").strip()
    if not pattern:
        return "pattern 为空。"
    base = args.get("path")
    root = Path(os.path.expanduser(base)).resolve() if base else Path(_ws_root(ctx))
    ok, msg = policy.check_path(root, "read")
    if not ok:
        return msg
    max_n = min(int(args.get("max_results") or 100), 500)
    # fnmatch 的 * 本就跨 /，把 **/ 归一为空、** 归一为 * 即可正确支持 **/*.py 这类（含根目录）；
    # 并展开 {a,b} 花括号（fnmatch 不认），避免 **/*.{ts,tsx} 静默 0 匹配。
    pats = _expand_braces(_normalize_glob_pattern(pattern, root))
    norms = [p.replace("**/", "").replace("**", "*") for p in pats]
    hits: list[str] = []
    scanned = 0
    for path in workspace.iter_files(root):
        scanned += 1
        try:
            rel = path.relative_to(root).as_posix()
        except ValueError:
            rel = path.name
        if any(fnmatch.fnmatch(rel, n) for n in norms) or any(fnmatch.fnmatch(path.name, p) for p in pats):
            hits.append(rel)
            if len(hits) >= max_n:
                break
    if not hits:
        if scanned == 0:   # 死胡同：根目录下压根没文件 → path 参数多半写错
            return f"{DEADEND_MARK} 根目录 {root} 下没有文件——检查 path 参数是否写错。"
        return (f"{DEADEND_MARK} 没有匹配 {pattern} 的文件（扫描 {scanned} 文件）"
                "——确认 glob 与路径是否正确，别换关键词反复重搜。")
    return f"匹配 {len(hits)} 个文件：\n" + _truncate("\n".join(sorted(hits)))


def t_code_search(args: dict, ctx) -> str:
    """按符号/路径/预览检索代码库相关文件（索引搜索）。只读。"""
    from . import workspace
    q = args.get("query", "")
    if not q:
        return "query 为空。"
    rows = workspace.search(q, root=_ws_root(ctx), limit=min(int(args.get("limit") or 10), 30))
    return _truncate(workspace.render_search(rows, q))


def t_code_symbols(args: dict, ctx) -> str:
    """列出/搜索代码库里的函数/类等符号定义位置。只读。"""
    from . import workspace
    data = workspace.symbol_index(root=_ws_root(ctx), query=args.get("query", "") or "",
                                  limit=min(int(args.get("limit") or 40), 120))
    return _truncate(workspace.render_symbols(data))


def t_code_impact(args: dict, ctx) -> str:
    """查某个符号/文件的调用方、导入方与受影响测试。只读。"""
    from . import workspace
    target = args.get("target", "")
    if not target:
        return "target 为空。"
    data = workspace.impact_analysis(target, root=_ws_root(ctx), limit=min(int(args.get("limit") or 60), 120))
    return _truncate(workspace.render_impact(data))


# ── 代码闭环（结构化补丁 / 测试 / 修复计划）──────────────────────────────────
def t_code_apply_patch(args: dict, ctx) -> str:
    """一次性应用结构化补丁并跑测试（多文件/多处关联改动优先用它）。
    内部固定流程：先校验(不写)→失败直接返回；通过则给彩色 diff 预览→一次人工审批→落盘+跑测试。
    补丁 ops=[{path, old, new}]，old 必须在文件中唯一出现。"""
    from . import code_agent, patcher
    ops = args.get("ops")
    if not isinstance(ops, list) or not ops:
        return "ops 为空：需要 [{path, old, new}, ...]，old 必须在文件中唯一出现。"
    spec = {"ops": ops}
    root = _ws_root(ctx)
    # 1) 先校验，不写。校验失败不弹审批，直接把问题回给模型。
    validation = patcher.validate_spec(spec, root=root)
    if not validation.get("ok"):
        return _truncate(patcher.render_validation(validation))
    # 2) 改前必读硬护栏 + 构造彩色 diff 预览
    abs_paths = [str((Path(root) / o.get("path", "")).resolve()) for o in ops if isinstance(o, dict) and o.get("path")]
    blocked = _require_read(ctx, abs_paths)
    if blocked:
        return blocked
    n = len([o for o in ops if isinstance(o, dict)])
    lines = [f"应用结构化补丁（{n} 处）并跑测试："]
    for o in ops:
        if not isinstance(o, dict):
            continue
        lines.append(f"  · {_disp((Path(root) / o.get('path', '')).resolve())}")
        try:
            lines.append(panels.render_diff(o.get("old", ""), o.get("new", ""), str(o.get("path", ""))))
        except Exception:
            pass
    preview = "\n".join(lines)
    # 3) 一次审批
    _paths = [str((Path(root) / o.get("path", "")).resolve()) for o in ops if isinstance(o, dict)]
    ok, msg = _gate(ctx, "code_apply_patch", preview, detail={"paths": _paths})
    if not ok:
        return msg
    # 4) 落盘 + 跑测试
    from . import checkpoints
    for _p in _paths:
        checkpoints.capture(ctx, _p)
    try:
        result = code_agent.patch_apply_loop(
            spec, root=root,
            test_command=args.get("test_command", "") or "", execute=True)
    except Exception as e:  # noqa: BLE001
        return f"补丁执行出错：{e}"
    finally:
        for _p in _paths:
            checkpoints.committed(ctx, _p)
    return _truncate(code_agent.render_run(result))


def t_run_tests(args: dict, ctx) -> str:
    """在工作目录跑测试命令并返回结果（执行，会弹审批）。默认 `python -m pytest`。"""
    command = (args.get("command") or "python -m pytest").strip()
    from . import sandbox
    box = sandbox.mode_for(ctx)
    if box and sandbox.available() and sandbox.workspace_ok(getattr(ctx, "workspace", "") or os.getcwd()):
        # 只读档也能跑测试：在只读、无网络的沙箱里
        return _run(["bash", "-lc", command], {"timeout": args.get("timeout") or 120}, ctx, "run_command",
                    "运行测试：" + command, detail={"command": command})
    ok, msg = _gate(ctx, "run_tests", "运行测试：" + command)
    if not ok:
        return msg
    from . import code_agent
    res = code_agent.run_tests(command, root=_ws_root(ctx), timeout=int(args.get("timeout") or 120))
    head = "✓ 测试通过" if res.get("ok") else f"✗ 测试失败（exit {res.get('returncode')}）"
    return _truncate(head + "\n" + (res.get("output") or ""))


def t_code_repair(args: dict, ctx) -> str:
    """解析失败的测试输出，生成下一轮修复计划（可疑文件/失败摘要/重跑命令）。只读。"""
    output = args.get("test_output", "") or ""
    if not output.strip():
        return "test_output 为空：把失败的测试输出贴进来。"
    from . import code_agent
    return _truncate(code_agent.render_repair(code_agent.repair_plan(output, root=_ws_root(ctx))))


# ── MCP（连任意已配置的 MCP 服务器：工具/资源/prompt）─────────────────────────
def _mcp_servers() -> dict:
    return config.load_mcp().get("mcpServers", {})


def _mcp_run(server: str, fn, *, retry: bool = True):
    """借连接池里的连接跑 fn(client)。返回 (result, err_str)；任一为 None。"""
    from . import mcp_pool
    from .mcp_client import MCPClient, MCPError
    spec = _mcp_servers().get(server)
    if not spec:
        return None, f"未配置 MCP 服务器：{server}（cortex mcp list 查看 / cortex mcp add 添加）"
    try:
        return mcp_pool.run(server, spec, fn, MCPClient, retry=retry), None
    except MCPError as e:
        return None, f"MCP 错误（{server}）：{e}"
    except Exception as e:  # noqa: BLE001
        return None, f"MCP 调用出错（{server}）：{e}"


def _mcp_tools(server: str):
    from . import mcp_pool
    from .mcp_client import MCPClient, MCPError
    spec = _mcp_servers().get(server)
    if not spec:
        return None, f"未配置 MCP 服务器：{server}（cortex mcp list 查看 / cortex mcp add 添加）"
    try:
        return mcp_pool.tools(server, spec, MCPClient), None
    except MCPError as e:
        return None, f"MCP 错误（{server}）：{e}"
    except Exception as e:  # noqa: BLE001
        return None, f"MCP 调用出错（{server}）：{e}"


def _mcp_targets(server: str):
    servers = _mcp_servers()
    if not servers:
        return None, "未配置任何 MCP 服务器（cortex mcp add 添加）。"
    return ([server] if server else list(servers)), None


def _render_mcp_content(res) -> str:
    if not isinstance(res, dict):
        return json.dumps(res, ensure_ascii=False) if res else "（空结果）"
    parts = []
    for block in res.get("content") or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            parts.append(block.get("text") or "")
        else:
            parts.append(json.dumps(block, ensure_ascii=False))
    text = "\n".join(p for p in parts if p) or json.dumps(res, ensure_ascii=False)
    return ("[工具返回错误]\n" + text) if res.get("isError") else text


def t_mcp_list_tools(args: dict, ctx) -> str:
    """列出已配置 MCP 服务器的可用工具（只读），**带参数结构**。server 省略=全部。

    以前只给名字和 80 字描述，模型只能猜参数名 —— 而有的服务器对不认识的参数是静默
    丢弃的，猜错了拿回来的是一份"看着正常"的错数据。
    """
    from . import mcp_pool, ops_bridge
    targets, err = _mcp_targets((args.get("server") or "").strip())
    if err:
        return err
    query = str(args.get("query") or "").strip().lower()
    words = [w for w in re.split(r"[\s,，、]+", query) if w]
    out = []
    for s in targets:
        res, e = _mcp_tools(s)
        if e:
            out.append(f"[{s}] {e}")
            continue
        spec = _mcp_servers().get(s) or {}
        rows = res
        if words:
            rows = [t for t in res if any(
                w in f"{t.get('name')} {t.get('description') or ''}".lower() for w in words)]
        # 指定了服务器或搜索词就给完整参数；看全部服务器时工具可能上百个，先给名字
        full = bool(words) or len(targets) == 1 or len(rows) <= 15
        lines = [f"[{s}] {len(res)} 个工具" + (f"，匹配 {len(rows)} 个：" if words else "：")]
        for t in rows:
            ro = "·只读" if mcp_pool.is_readonly(spec, t) else ""
            desc = " ".join(str(t.get("description") or "").split())
            lines.append(f"  · {t.get('name')}{ro} — {desc[:200 if full else 80]}")
            if full:
                lines.append(f"    参数：{ops_bridge.render_params(t.get('inputSchema')) or '无'}")
        if not full:
            lines.append("  （要看参数：传 server 或 query 再列一次）")
        out.append("\n".join(lines))
    return _truncate("\n".join(out))


def _unknown_params(arguments: dict, schema: dict) -> list:
    """参数名对不上 schema 的，在调用前拦下来。

    2026-12-03 实跑：模型照着同一服务器别的工具把 `site` 写成了 `amz_site`，Sorftime 静默丢掉它、
    按默认站点照查照扣（那一次约 25 点），回来的是空数据，模型只好换对参数再调一次。
    只拦两种，免得误伤只声明了部分参数的服务器：和某个声明过的参数名很像（多半是写错名）；
    或者 schema 明说 `additionalProperties: false`。
    """
    import difflib
    props = list((schema.get("properties") or {}).keys())
    if not props or not isinstance(arguments, dict):
        return []
    strict = schema.get("additionalProperties") is False
    out = []
    for k in arguments:
        if k in props:
            continue
        near = difflib.get_close_matches(str(k), props, n=1, cutoff=0.6)
        if near:
            out.append(f"{k}（应为 {near[0]}）")
        elif strict:
            out.append(str(k))
    return out


def t_mcp_call_tool(args: dict, ctx) -> str:
    """调用某个 MCP 服务器的工具。计划模式拒绝；trusted 服务器免审，否则人工审批。"""
    server = (args.get("server") or "").strip()
    tool = (args.get("tool") or "").strip()
    if not server or not tool:
        return "需要 server 和 tool。先用 mcp_list_tools 查看可用工具。"
    spec = _mcp_servers().get(server)
    if not spec:
        return f"未配置 MCP 服务器：{server}（cortex mcp list / add）"
    arguments = args.get("arguments") or {}
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments or "{}")
        except ValueError:
            return "arguments 不是合法的 JSON 对象。"
    from . import mcp_pool
    rows, _ = _mcp_tools(server)
    meta = next((t for t in rows or [] if t.get("name") == tool), None)
    if rows and meta is None:
        import difflib
        near = difflib.get_close_matches(tool, [str(t.get("name")) for t in rows], n=3, cutoff=0.4)
        return f"{server} 没有工具 {tool}。" + (f"你要的可能是：{'、'.join(near)}。" if near else "")
    # 必填参数先在本地查：不少服务器缺参也回 200，数据却是空的或错的
    need = [k for k in ((meta or {}).get("inputSchema") or {}).get("required") or []
            if k not in arguments]
    if need:
        from . import ops_bridge
        return (f"{server}.{tool} 缺必填参数：{'、'.join(need)}。参数："
                f"{ops_bridge.render_params((meta or {}).get('inputSchema'))}")
    wrong = _unknown_params(arguments, (meta or {}).get("inputSchema") or {})
    if wrong:
        from . import ops_bridge
        return (f"{server}.{tool} 不认识参数 {'；'.join(wrong)}，没有调用（不少服务器对不认识的参数静默丢弃、"
                f"照样扣费，回来的却是错的数据）。参数：{ops_bridge.render_params((meta or {}).get('inputSchema'))}")
    readonly = mcp_pool.is_readonly(spec, meta)
    if getattr(ctx, "ops_readonly", False) and not readonly:
        return f"已拦截：这里只能调声明只读的 MCP 工具，{server}.{tool} 不是。"
    if getattr(ctx, "plan_mode", False) and not readonly:
        return f"计划模式（只读）：不调用 MCP 工具 {server}.{tool}（它没有声明只读）。/approve 后再做。"
    if not spec.get("trusted") and not readonly:
        preview = f"调用 MCP 工具 {server}.{tool}　参数：{json.dumps(arguments, ensure_ascii=False)[:300]}"
        decision = permission.request_intent({"op_type": f"mcp_call_tool:{server}.{tool}"}, preview, ctx.perm)
        if decision == permission.ABORT:
            return "用户终止。"
        if decision != permission.APPROVE:
            return f"已跳过：{preview}"
    res, e = _mcp_run(server, lambda c: c.call_tool(tool, arguments), retry=readonly)
    return e if e else _truncate(_render_mcp_content(res))


def t_mcp_list_resources(args: dict, ctx) -> str:
    """列出 MCP 服务器的资源（只读）。server 省略=全部。"""
    targets, err = _mcp_targets((args.get("server") or "").strip())
    if err:
        return err
    out = []
    for s in targets:
        res, e = _mcp_run(s, lambda c: c.list_resources())
        if e:
            out.append(f"[{s}] {e}")
            continue
        lines = [f"[{s}] {len(res)} 个资源："]
        lines += [f"  · {r.get('uri')} — {(r.get('name') or r.get('description') or '')[:80]}" for r in res]
        out.append("\n".join(lines))
    return _truncate("\n".join(out))


def t_mcp_read_resource(args: dict, ctx) -> str:
    """读取 MCP 服务器某个资源的内容（只读）。"""
    server = (args.get("server") or "").strip()
    uri = (args.get("uri") or "").strip()
    if not server or not uri:
        return "需要 server 和 uri。先用 mcp_list_resources 查看。"
    res, e = _mcp_run(server, lambda c: c.read_resource(uri))
    if e:
        return e
    parts = [(c.get("text") or c.get("blob") or json.dumps(c, ensure_ascii=False))
             for c in (res or []) if isinstance(c, dict)]
    return _truncate("\n".join(p for p in parts if p) or "（空）")


def t_mcp_list_prompts(args: dict, ctx) -> str:
    """列出 MCP 服务器提供的 prompt 模板（只读）。server 省略=全部。"""
    targets, err = _mcp_targets((args.get("server") or "").strip())
    if err:
        return err
    out = []
    for s in targets:
        res, e = _mcp_run(s, lambda c: c.list_prompts())
        if e:
            out.append(f"[{s}] {e}")
            continue
        lines = [f"[{s}] {len(res)} 个 prompt："]
        lines += [f"  · {p.get('name')} — {(p.get('description') or '')[:80]}" for p in res]
        out.append("\n".join(lines))
    return _truncate("\n".join(out))


def t_mcp_get_prompt(args: dict, ctx) -> str:
    """获取 MCP 服务器某个 prompt 模板的内容（只读）。"""
    server = (args.get("server") or "").strip()
    name = (args.get("name") or "").strip()
    if not server or not name:
        return "需要 server 和 name。先用 mcp_list_prompts 查看。"
    res, e = _mcp_run(server, lambda c: c.get_prompt(name, args.get("arguments") or {}))
    if e:
        return e
    parts = []
    if isinstance(res, dict):
        if res.get("description"):
            parts.append(str(res["description"]))
        for m in res.get("messages") or []:
            content = m.get("content") if isinstance(m, dict) else None
            txt = content.get("text") if isinstance(content, dict) else (content if isinstance(content, str) else "")
            parts.append(f"[{m.get('role', '?')}] {txt}")
    return _truncate("\n".join(p for p in parts if p) or json.dumps(res, ensure_ascii=False))


# ── 写/执行类（门控）─────────────────────────────────────────────────────────
# 一轮里最多记多少条文件变更。写循环跑飞时不至于把事件流灌爆。
_MAX_FILE_CHANGES = 40


def _record_change(ctx, path, action: str, old: str, new: str, scope: str = "file") -> None:
    """把一次文件改动记到 ctx 上，交给 agent_loop 发成 file_change 事件。

    **只在真的写成功之后调**：写之前记的话，被审批拒掉、或写盘失败的改动也会
    出现在界面的 diff 里 —— 那比不显示更糟，用户会以为改已经落地了。

    diff 复用审批卡那套 `panels.render_diff`，但要 color=False：这份是给网页看的，
    带 ANSI 转义只会变成一串乱码。
    """
    try:
        changes = getattr(ctx, "file_changes", None)
        if changes is None or len(changes) >= _MAX_FILE_CHANGES:
            return
        changes.append({
            "path": str(path), "action": action, "scope": scope,
            "diff": panels.render_diff(old, new, getattr(path, "name", ""), color=False),
        })
    except Exception:  # noqa: BLE001 — 记录失败绝不能影响这次写入本身
        return


def _preview_old_text(p: Path) -> str | None:
    """给 diff 预览用的旧内容；凭据文件返回 None（绝不读原文）。

    check_path 已经把凭据路径挡在门外，这里是第二道闸：预览会原样进对话和
    file_change 事件流，就算以后有人放宽 policy，密钥也不能从这条路出去。
    """
    if policy.is_secret_path(p):
        return None
    try:
        return p.read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001
        return None


def t_write_file(args: dict, ctx) -> str:
    path = str(args.get("path", "") or "")
    content = args.get("content", "")
    if not path:
        return "path 为空。"
    p = _ws_path(ctx, path)
    ok, msg = policy.check_path(p, "write")
    if not ok:
        return msg
    exists = p.exists()
    preview = f"写文件 {_disp(p)}（{'覆盖' if exists else '新建'}，{len(content)} 字）"
    if exists:
        old = _preview_old_text(p)
        if old is not None:
            preview += "\n" + panels.render_diff(old, content, p.name)
    ok, msg = _gate(ctx, "write_file", preview, detail={"path": str(p)})
    if not ok:
        return msg
    from . import checkpoints
    checkpoints.capture(ctx, p)
    try:
        # 凭据文件不读旧内容：file_change 事件里的 diff 也是预览，同样不能带出密钥原文。
        before = (_preview_old_text(p) or "") if exists else ""
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        checkpoints.committed(ctx, p)
        _record_change(ctx, p, "overwrite" if exists else "create", before, content)
        return f"已写入 {p}（{len(content)} 字）"
    except Exception as e:  # noqa: BLE001
        return f"写入失败：{e}"


def t_edit_file(args: dict, ctx) -> str:
    p = _ws_path(ctx, args.get("path", ""))
    # 凭据路径在这里就被拒绝（与读同一个判定），一定发生在下面 read_text 之前。
    ok, msg = policy.check_path(p, "write")
    if not ok:
        return msg
    old, new = args.get("old", ""), args.get("new", "")
    if not p.exists():
        return f"文件不存在：{p}"
    if not old:
        return "old 为空（要替换的原文）。"
    try:
        text = p.read_text(encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        return f"读取失败：{e}"
    cnt = text.count(old)
    if cnt == 0 and _LINE_NO_RE.search(old):
        old = _strip_line_no(old)   # 容错：模型把 read_file 的行号粘进了 old
        cnt = text.count(old)
    if cnt == 0:
        return "未找到要替换的原文（old 不匹配）。注意 old 用文件真实内容，不要带 read_file 的行号。"
    if cnt > 1:
        return f"原文出现 {cnt} 次，不唯一；请提供更长的 old 以唯一定位。"
    blocked = _require_read(ctx, [str(p)])
    if blocked:
        return blocked
    preview = f"编辑 {_disp(p)}：替换 1 处\n" + panels.render_diff(old, new, p.name)
    ok, msg = _gate(ctx, "edit_file", preview, detail={"path": str(p)})
    if not ok:
        return msg
    from . import checkpoints
    checkpoints.capture(ctx, p)
    try:
        p.write_text(text.replace(old, new, 1), encoding="utf-8")
        checkpoints.committed(ctx, p)
        # scope=fragment：这里的 diff 只是被替换的那一段，不是整文件。
        # 行号是片段内的相对行号，界面上要标明，否则会被当成文件行号去对。
        _record_change(ctx, p, "edit", old, new, scope="fragment")
        return f"已编辑 {p}（替换 1 处）"
    except Exception as e:  # noqa: BLE001
        return f"编辑失败：{e}"


def _make_preexec(timeout: int):
    """POSIX 资源限额（在子进程 fork 后、exec 前生效）：内存(地址空间)、CPU 时间、
    单文件大小、禁 core dump。Windows / 无 resource 模块时返回 None（优雅降级）。"""
    if os.name == "nt":
        return None
    try:
        import resource
    except ImportError:
        return None
    mem_mb = int(config.get_setting("exec_memory_limit_mb", 2048))
    fsize_mb = int(config.get_setting("exec_file_limit_mb", 512))
    cpu_s = max(1, int(timeout)) + 5

    def _apply():
        limits = [(resource.RLIMIT_CPU, cpu_s, cpu_s + 5), (resource.RLIMIT_CORE, 0, 0)]
        if mem_mb > 0:
            b = mem_mb * 1024 * 1024
            limits.append((resource.RLIMIT_AS, b, b))  # 内存上限：Linux 强制；macOS 忽略 RLIMIT_AS
        if fsize_mb > 0:
            b = fsize_mb * 1024 * 1024
            limits.append((resource.RLIMIT_FSIZE, b, b))
        for res, soft, hard in limits:
            try:
                resource.setrlimit(res, (soft, hard))
            except (ValueError, OSError):
                pass

    return _apply


_SPILL_SEQ = [0]


def _spill_output(ctx, out: str) -> str:
    """超长命令输出全量落盘（先脱敏），返回路径；失败返回空串。
    按会话分目录存 ~/.cortex/outputs/<session>/，暂无自动清理（体量小，后续可入 doctor）。"""
    try:
        import time as _t
        sess = getattr(ctx, "session_id", "") or "nosession"
        d = config.CORTEX_DIR / "outputs" / sess
        d.mkdir(parents=True, exist_ok=True)
        _SPILL_SEQ[0] += 1
        p = d / f"{_t.strftime('%Y%m%d-%H%M%S')}-{_SPILL_SEQ[0]:03d}.txt"
        p.write_text(security.redact_text(out), encoding="utf-8")
        return str(p)
    except Exception:  # noqa: BLE001
        return ""


# 扫描命令产物时跳过的目录。不跳的话，一次 `npm install` 就能把事件流灌爆，
# 而那几万个文件里没有一个是用户要的"任务产物"。
_SCAN_SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", "dist", "build", ".next",
    "target", ".cache", ".idea", ".vscode", "site-packages", ".tox", "coverage",
}

# 扫描的硬上限。工作区可能是个几十万文件的仓库，扫穿它比命令本身还慢。
_SCAN_MAX_FILES = 4000
_SCAN_MAX_DEPTH = 5


def _scan_command_outputs(ctx, workdir: str, since: float) -> None:
    """把命令**写出来的文件**记成文件变更。

    存在的理由：``file_change`` 事件原本只有 write_file / edit_file 会发。可是真实
    任务里，报表和图表大多是 `run_python` 跑脚本、`run_command` 跑命令写出来的 ——
    那些产物一条都没被记上，界面上的「文件」那格于是永远是空的，功能等于不存在。

    判据是 mtime 晚于命令开始的时间。没有 diff（拿不到改之前的内容），所以 action
    记 ``write``：不知道是新建还是覆盖就别猜，UI 上照实说"写出"。
    """
    changes = getattr(ctx, "file_changes", None)
    if changes is None or len(changes) >= _MAX_FILE_CHANGES:
        return
    root = Path(workdir)
    if not root.is_dir():
        return
    seen = 0
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            rel_depth = len(Path(dirpath).relative_to(root).parts)
            if rel_depth >= _SCAN_MAX_DEPTH:
                dirnames[:] = []
            # 原地改 dirnames 才能真的不下钻（os.walk 的约定）
            dirnames[:] = [d for d in dirnames
                           if d not in _SCAN_SKIP_DIRS and not d.startswith(".")]
            for fname in filenames:
                seen += 1
                if seen > _SCAN_MAX_FILES:
                    return
                fpath = Path(dirpath) / fname
                try:
                    if fpath.stat().st_mtime < since:
                        continue
                except OSError:
                    continue
                changes.append({"path": str(fpath), "action": "write",
                                "scope": "file", "diff": ""})
                if len(changes) >= _MAX_FILE_CHANGES:
                    return
    except Exception:  # noqa: BLE001 — 扫描失败绝不能影响命令本身的结果
        return


def _run(cmd, args, ctx, kind: str, preview: str, *, auto_ok: bool = False,
         detail: dict | None = None) -> str:
    from . import sandbox
    workdir = getattr(ctx, "workspace", "") or os.getcwd()
    box = ""
    if kind in ("run_command", "run_python"):
        box = sandbox.mode_for(ctx)
        # 明确只读的命令在只读档直接跑，不进沙箱（它要能看工作目录以外的东西）
        if box == "readonly" and auto_ok:
            box = ""
        if box and not sandbox.available():
            if getattr(ctx, "sandbox", ""):
                return "这台机器没有可用的命令沙箱，这里不能跑命令。"
            box = ""
        if box == "readonly" and not sandbox.workspace_ok(workdir):
            box = ""
    if box == "readonly":
        # 只读文件系统 + 无网络 + 看不到别处：跑什么都改不了东西，所以不用审批。
        # 用户写了 ask 规则的除外。
        if getattr(ctx, "rule_ask", False):
            return f"计划模式（只读）：按你的权限规则，{kind} 需要确认，只读档不执行。"
    elif not auto_ok:   # 只读命令(auto_ok)免审批，也可在计划模式下跑（本就只读）
        ok, msg = _gate(ctx, kind, preview, detail=detail)
        if not ok:
            return msg
    if box:
        cmd = [*sandbox.prefix_for(box, workdir), *cmd]
    timeout = int(args.get("timeout") or _EXEC_TIMEOUT)
    # 减 1 秒：文件系统的 mtime 粒度和这里取的时间可能差一点，卡太紧会漏掉
    # 命令一开始就写出来的那个文件。宁可多扫一个也别漏。
    started = time.time() - 1.0
    try:
        proc = subprocess.run(cmd, cwd=workdir, timeout=timeout,
                              # 沙箱里的 1 号进程就是 bwrap 自己，--clearenv 管不到它，
                              # `cat /proc/1/environ` 读得到 —— 所以连它的环境也得是空的
                              env=sandbox.CLEAN_ENV if box else config.child_env(),
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, encoding="utf-8", errors="replace",
                              preexec_fn=_make_preexec(timeout))
    except subprocess.TimeoutExpired:
        return f"超时（>{timeout}s）已终止。"
    except Exception as e:  # noqa: BLE001
        return f"执行失败：{e}"
    if box != "readonly":
        _scan_command_outputs(ctx, workdir, started)
    out = proc.stdout or ""
    head = (sandbox.NOTE[box] + "\n" if box else "") + f"[退出码 {proc.returncode}]\n"
    if box and proc.returncode != 0 and re.search(
            r"Read-only file system|Network is unreachable|Could not resolve|Temporary failure in name resolution|"
            r"No such file or directory|Permission denied|只读文件系统", out):
        head += ("（失败可能是沙箱限制造成的：" + (
            "这里不能写文件、没有网络、看不到工作目录以外的东西。要真执行，请用户切到「审批放行」。"
            if box == "readonly" else "只能写工作目录、看不到别处。") + "）\n")
    if not out:
        # **别只说"（无输出）"**。用户实测里，一段成功写了文件的 Python 脚本因为
        # 自己没 print，模型看到这三个字就断定"沙箱不通、复制根本没执行"，放弃了
        # 一条本来可行的路，改去和 PowerShell 的引号转义死磕，白烧掉好几轮。
        # 退出码 0 就是成功，把这件事说清楚，别让模型自己脑补失败。
        if proc.returncode == 0:
            return (head + "（执行成功，但没有任何标准输出 —— 通常是脚本本身没有 print/echo，"
                           "不是执行失败。要确认结果就再读一次文件或目录。）")
        return head + "（无输出）"
    body = _truncate(out)
    if len(out) > _MAX_OUT:   # 被截断：全量落盘，模型可 read_file 续读剩余部分
        saved = _spill_output(ctx, out)
        if saved:
            body += f"\n（完整输出已保存：{saved}，需要剩余部分时用 read_file 带 offset/limit 读该文件）"
    return head + body


# ── 后台/长任务 bash：非阻塞 Popen + 输出轮询（对标 Claude Code 的后台 bash）──
_BG_PROCS: dict = {}   # bash_id -> {proc, logpath, cmd, read_pos, started}
_BG_SEQ = [0]


def finished_background(ctx) -> list[str]:
    """刚结束、还没通知过主线的后台命令。有了它模型不用反复 bash_output 空轮询。"""
    out = []
    for bid, rec in list(_BG_PROCS.items()):
        if rec.get("notified") or rec.get("session") != (getattr(ctx, "session_id", "") or ""):
            continue
        code = rec["proc"].poll()
        if code is None:
            continue
        rec["notified"] = True
        out.append(f"后台命令 {bid} 已结束（退出码 {code}）：{str(rec.get('cmd'))[:160]}。用 bash_output 看输出。")
    return out


def _run_background(cmd, args, ctx, preview: str, *, auto_ok: bool,
                    detail: dict | None = None) -> str:
    """在后台起进程，立即返回 bash_id；输出写临时日志，供 bash_output 轮询。"""
    from . import sandbox
    if getattr(ctx, "sandbox", ""):
        return "沙箱里不支持后台命令，直接前台跑（可以把 timeout 调大）。"
    _box = sandbox.mode_for(ctx)
    if _box in ("strict", "workspace") and sandbox.available():
        cmd = [*sandbox.prefix_for(_box, getattr(ctx, "workspace", "") or os.getcwd()), *cmd]
    if not auto_ok:
        ok, msg = _gate(ctx, "run_command", preview, detail=detail)
        if not ok:
            return msg
    workdir = getattr(ctx, "workspace", "") or os.getcwd()
    import tempfile
    _BG_SEQ[0] += 1
    bash_id = f"bg-{_BG_SEQ[0]}"
    logf = tempfile.NamedTemporaryFile(prefix=f"cortex-{bash_id}-", suffix=".log", delete=False)
    try:
        proc = subprocess.Popen(cmd, cwd=workdir, stdout=logf, stderr=subprocess.STDOUT, env=(sandbox.CLEAN_ENV if cmd and cmd[0] == "bwrap" else config.child_env()),
                                text=True, encoding="utf-8", errors="replace",
                                preexec_fn=_make_preexec(0) if os.name != "nt" else None)
    except Exception as e:  # noqa: BLE001
        logf.close()
        return f"后台启动失败：{e}"
    logf.close()
    _BG_PROCS[bash_id] = {"proc": proc, "logpath": logf.name,
                          "cmd": (args.get("command") or "")[:200], "read_pos": 0, "session": getattr(ctx, "session_id", "") or ""}
    return (f"已在后台启动：bash_id={bash_id}（pid {proc.pid}）。"
            f"用 bash_output(bash_id=\"{bash_id}\") 查看输出/状态，kill_bash 终止。")


def t_bash_output(args: dict, ctx) -> str:
    """读取某后台 bash 自上次以来的新增输出 + 运行状态（只读，自动放行）。"""
    bash_id = str(args.get("bash_id") or "").strip()
    rec = _BG_PROCS.get(bash_id)
    if not rec:
        running = ", ".join(k for k, v in _BG_PROCS.items() if v["proc"].poll() is None)
        return f"没有该后台任务：{bash_id}。" + (f"运行中的：{running}" if running else "当前无运行中的后台任务。")
    proc = rec["proc"]
    try:
        with open(rec["logpath"], "r", encoding="utf-8", errors="replace") as fh:
            fh.seek(rec["read_pos"])
            chunk = fh.read()
            rec["read_pos"] = fh.tell()
    except Exception as e:  # noqa: BLE001
        chunk = f"(读日志失败：{e})"
    code = proc.poll()
    status = "运行中" if code is None else f"已结束（退出码 {code}）"
    body = _truncate(chunk) if chunk else "（无新增输出）"
    return f"[{bash_id} · {status}]\n{body}"


def t_kill_bash(args: dict, ctx) -> str:
    """终止某后台 bash（写操作，需审批）。"""
    bash_id = str(args.get("bash_id") or "").strip()
    rec = _BG_PROCS.get(bash_id)
    if not rec:
        return f"没有该后台任务：{bash_id}。"
    ok, msg = _gate(ctx, "run_command", f"终止后台任务 {bash_id}：{rec['cmd']}")
    if not ok:
        return msg
    proc = rec["proc"]
    if proc.poll() is not None:
        return f"{bash_id} 已经结束（退出码 {proc.poll()}）。"
    try:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
    except Exception as e:  # noqa: BLE001
        return f"终止失败：{e}"
    return f"已终止 {bash_id}。"


def t_run_python(args: dict, ctx) -> str:
    import sys
    code = args.get("code", "")
    if not code:
        return "code 为空。"
    return _run([sys.executable, "-c", code], args, ctx, "run_python",
                "运行 Python：\n" + _truncate(code, 600))


def t_run_command(args: dict, ctx) -> str:
    command = args.get("command", "")
    if not command:
        return "command 为空。"
    ok, msg = policy.check_command(command)
    if not ok:
        return msg
    blocked = _dangerous_command(command)
    if blocked:
        return f"安全策略拒绝高风险命令：{blocked}"
    import os as _os
    shell = ["cmd", "/c", command] if _os.name == "nt" else ["bash", "-lc", command]
    auto_ok = policy.is_readonly_command(command, str(_ws_root(ctx)))   # 只读命令自动放行，省去逐次审批
    if auto_ok and getattr(ctx, "rule_ask", False):
        auto_ok = False                      # 用户用规则写明了"这条要问我"
    preview = "运行命令：" + _truncate(command, 400)
    if args.get("run_in_background"):   # 长任务(dev server/watch/构建)：后台非阻塞，返回 bash_id
        return _run_background(shell, args, ctx, preview, auto_ok=auto_ok, detail={"command": command})
    return _run(shell, args, ctx, "run_command", preview, auto_ok=auto_ok, detail={"command": command})


def t_todo_write(args: dict, ctx) -> str:
    """更新任务计划（供长任务可视化）。todos:[{content,status}]。"""
    todos = args.get("todos") or []
    clean = []
    for t in todos:
        if isinstance(t, dict) and t.get("content"):
            st = t.get("status", "pending")
            clean.append({"content": str(t["content"]),
                          "status": st if st in progress_reporting.TODO_STATUSES else "pending"})
    if len(clean) > 1 and not getattr(ctx, "progress_reporting_disabled", False):
        ctx.progress_required = True
    problem = progress_reporting.validate_todo_update(ctx, clean)
    if problem:
        return "⚠ Todo 更新已拒绝：" + problem
    if clean != list(getattr(ctx, "todos", []) or []):
        ctx.progress_final = {}
    ctx.todos = clean
    # 计划同时落台账：ctx.todos 只是缓存，掉电即失，而计划要能扛住压缩、重启和续跑。
    # 没有 session_id（只读子 agent、裸 ToolContext）时 plan_store 整个空转，行为不变。
    try:
        from . import plan_store
        plan_store.sync_todos(
            getattr(ctx, "session_id", "") or "", clean,
            task_id=getattr(ctx, "task_id", "") or "",
            query=getattr(ctx, "progress_query", "") or "",
            plan_mode=bool(getattr(ctx, "plan_mode", False)),
        )
    except Exception:  # noqa: BLE001 —— 台账写不进去不该让计划更新失败
        pass
    if not clean:
        return "计划已清空。"
    done = sum(1 for t in clean if t["status"] == "completed")
    running = sum(1 for t in clean if t["status"] == "in_progress")
    msg = f"已更新计划：{done}/{len(clean)} 完成。"
    if running > 1:   # 纪律提醒：同一时间应恰好一个进行中
        msg += f"（注意：有 {running} 个 in_progress，建议同一时间只保留一个进行中）"
    elif running == 0 and done < len(clean):
        msg += "（还有未完成步骤，记得把下一步标 in_progress）"
    return msg


def t_progress_update(args: dict, ctx) -> str:
    """记录并展示复杂任务的开始、阶段和最终汇报。"""
    ctx.progress_last_event = {}
    result = progress_reporting.apply_update(args, ctx)
    event = result.get("event") or {}
    if event:
        ctx.progress_last_event = event
    return str(result.get("text") or "")


def _task_id(args: dict, ctx) -> str:
    return str(args.get("task_id") or getattr(ctx, "task_id", "") or "").strip()


def _plan_owns_steps_hint(ctx) -> str:
    """会话已有计划时，提醒模型步骤的真相在计划台账那边。

    ADR-0026 之后任务文件的 `steps` 是计划的**投影**：下一次 `todo_write` 会把整张表
    按计划重写一遍，`task_step` 单独改的状态到那时就没了。这里只出一句提示、不拦下
    调用 —— 没绑会话（纯 CLI `cortex task step`）的老用法必须一字不差地照旧能用。
    """
    try:
        from . import plan_store
        plan = plan_store.load(getattr(ctx, "session_id", "") or "")
    except Exception:  # noqa: BLE001
        return ""
    if not plan or not (plan.get("steps") or []):
        return ""
    return ("\n\n提示：本会话的步骤真相是计划台账，任务文件里的 steps 是它的投影。"
            "请用 todo_write 推进步骤 —— 下一次 todo_write 会按计划重写这张表，"
            "这次 task_step 的改动到那时会被覆盖。")


def t_task_read(args: dict, ctx) -> str:
    task_id = _task_id(args, ctx)
    if not task_id:
        return "未绑定 task_id。请用 cortex chat --task-id <id>，或在工具参数传 task_id。"
    try:
        from . import task_runner
        return _truncate(task_runner.render(task_runner.load(task_id)))
    except Exception as e:  # noqa: BLE001
        return f"读取任务失败：{e}"


def t_task_step(args: dict, ctx) -> str:
    task_id = _task_id(args, ctx)
    if not task_id:
        return "未绑定 task_id，无法更新任务步骤。"
    try:
        from . import task_runner
        task = task_runner.update_step(
            task_id,
            int(args.get("index") or 1),
            str(args.get("status") or ""),
            note=str(args.get("notes") or args.get("note") or ""),
        )
        return _truncate(task_runner.render(task) + _plan_owns_steps_hint(ctx))
    except Exception as e:  # noqa: BLE001
        return f"更新任务步骤失败：{e}"


def t_task_log(args: dict, ctx) -> str:
    task_id = _task_id(args, ctx)
    if not task_id:
        return "未绑定 task_id，无法写入任务日志。"
    try:
        from . import task_runner
        task = task_runner.append_log(
            task_id,
            str(args.get("text") or args.get("notes") or ""),
            kind=str(args.get("kind") or "agent"),
        )
        return _truncate(task_runner.render(task))
    except Exception as e:  # noqa: BLE001
        return f"写入任务日志失败：{e}"


def t_task_resume(args: dict, ctx) -> str:
    task_id = _task_id(args, ctx)
    if not task_id:
        return "未绑定 task_id，无法读取续跑提示。"
    try:
        from . import task_runner
        data = task_runner.resume_payload(task_id)
        resume = data.get("resume") or {}
        return _truncate(str(resume.get("prompt") or task_runner.render_resume(data["task"])))
    except Exception as e:  # noqa: BLE001
        return f"读取续跑提示失败：{e}"


def t_self_critique(args: dict, ctx) -> str:
    """收尾前对自己的草稿答案做一次 rubric 自查（只读，不写）。用当前主脑复核。"""
    from . import critique as _crit
    draft = (args.get("draft") or "").strip()
    if not draft:
        return "draft 为空：把你准备交付的最终答案放进 draft 再自查。"
    provider = getattr(ctx, "provider", None)
    res = _crit.critique(args.get("task") or "", draft, provider, kind=str(args.get("kind") or ""))
    if not res.get("ok"):
        return res.get("note") or "自我批判不可用。"
    return _truncate(res["markdown"] or "未见明显问题。")


def t_skill_view(args: dict, ctx) -> str:
    """读技能全文，或读技能目录下的附属文件（只读，自动放行）。

    这个工具补的是一个硬伤：自动注入只给正文开头一段，而剩下的部分此前**根本够不着**。
    """
    from . import skills as _skills
    skill_id = str(args.get("skill_id") or "").strip()
    if not skill_id:
        return "skill_id 为空。先用 skill_search 找到技能 id。"
    sk = _skills.get_skill(skill_id)
    if sk is None:
        near = _skills.render_search(skill_id, limit=5)
        return f"未找到 skill：{skill_id}\n相近的：\n{near}"
    rel = str(args.get("file_path") or "").strip()
    try:
        from . import skill_usage
        skill_usage.record(sk.id, query=rel or "全文", source="view")
    except Exception:  # noqa: BLE001
        pass
    if rel:
        try:
            return _truncate(_skills.read_asset(sk, rel))
        except (ValueError, FileNotFoundError, OSError) as e:
            assets = _skills.list_assets(sk)
            listing = "、".join(assets[:20]) if assets else "（这个技能没有附属文件）"
            return f"{e}\n可读的附属文件：{listing}"
    text = _skills.render_skill(sk, include_knowledge=True)
    assets = _skills.list_assets(sk)
    if assets:
        text += ("\n\n附属文件（用 file_path 参数按需读）：\n"
                 + "\n".join(f"- {a}" for a in assets[:30]))
    return _truncate(text, 24000)


def _skill_write_meta(args: dict) -> dict:
    return {
        "name": str(args.get("name") or "").strip(),
        "description": str(args.get("description") or "").strip(),
        "triggers": [str(t).strip() for t in (args.get("triggers") or []) if str(t).strip()],
        "tools": [str(t).strip() for t in (args.get("tools") or []) if str(t).strip()],
        "knowledge_ids": [str(k).strip() for k in (args.get("knowledge_ids") or []) if str(k).strip()],
        "version": str(args.get("version") or "").strip() or "0.1.0",
    }


def t_skill_write(args: dict, ctx) -> str:
    """新建/改写技能、写附属文件、归档（写操作，走审批）。

    落盘前先过 `skill_authoring.validate`：**校验不过直接拒绝**，不写半成品。
    规范写成代码而不是写进 prompt —— 只要不可执行，规范就一定会慢慢烂掉。
    """
    from . import skill_authoring, skills as _skills
    action = str(args.get("action") or "write").strip().lower()
    skill_id = str(args.get("skill_id") or "").strip()
    if not skill_id:
        return "skill_id 为空。用 domain.name 的形式，如 lingxing.ad_patrol。"

    if action == "archive":
        preview = f"归档技能 {skill_id}（移进 _archive/，可恢复，不删除）"
        ok, msg = _gate(ctx, "skill_write", preview, detail={"skill_id": skill_id})
        if not ok:
            return msg
        try:
            dest = _skills.archive_skill(skill_id)
        except (FileNotFoundError, ValueError, OSError) as e:
            return f"归档失败：{e}"
        return f"已归档 {skill_id} → {dest}（`cortex skill restore {dest.name}` 可恢复）"

    if action == "write_file":
        rel = str(args.get("file_path") or "").strip()
        content = args.get("content") or ""
        if not rel:
            return "file_path 为空：附属文件要给相对路径，如 references/ch01.md 或 scripts/run.py。"
        preview = f"写技能附属文件 {skill_id}/{rel}（{len(content)} 字）"
        ok, msg = _gate(ctx, "skill_write", preview, detail={"skill_id": skill_id, "path": rel})
        if not ok:
            return msg
        try:
            path = _skills.write_skill_asset(skill_id, rel, content)
        except (ValueError, OSError) as e:
            return f"写入失败：{e}"
        return f"已写入 {path}"

    # write / create：正文 + 元信息，落 SKILL.md
    meta = _skill_write_meta(args)
    if not meta["name"]:
        meta["name"] = skill_id.rpartition(".")[2] or skill_id
    body = args.get("body") or ""
    result = skill_authoring.validate(meta, body)
    report = skill_authoring.render_report(result)
    if not result["ok"]:
        return ("技能未写入 —— 校验没过：\n" + report +
                "\n\n改完再调一次 skill_write。这些是硬规则，不是建议：不满足的技能"
                "要么检索不到、要么读的人会被带偏。")
    exists = _skills.get_skill(skill_id) is not None
    preview = (f"{'改写' if exists else '新建'}技能 {skill_id}：{meta['description']}\n"
               f"触发词：{'、'.join(meta['triggers'])}\n正文 {len(body)} 字")
    if report:
        preview += "\n校验提醒：\n" + report
    ok, msg = _gate(ctx, "skill_write", preview, detail={"skill_id": skill_id})
    if not ok:
        return msg
    try:
        path = _skills.write_user_skill(skill_id, meta, body)
    except (ValueError, FileExistsError, OSError) as e:
        return f"写入失败：{e}"
    out = f"已{'改写' if exists else '新建'}技能 {skill_id} → {path}"
    if report:
        out += "\n（还有几点建议，不影响使用）\n" + report
    return out


# ── schema + dispatch ────────────────────────────────────────────────────────
def _fn(name, desc, props, required=()):
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "properties": props, "required": list(required)}}}


GENERAL_TOOL_SCHEMAS = [
    _fn("read_file", "读取本地文件内容（只读，自动放行），docx/xlsx/pptx/pdf 会自动转成文本。返回带行号（行号\\t内容，仅供定位/引用，"
        "edit_file 的 old 用真实内容不要带行号）。大文件用 offset/limit 读行区间，别用 run_command 分段读。",
        {"path": {"type": "string", "description": "文件路径，支持 ~"},
         "offset": {"type": "integer", "description": "起始行号（从 1 开始）；读大文件某段时填"},
         "limit": {"type": "integer", "description": "最多读多少行；配合 offset 读区间"}}, ["path"]),
    _fn("list_dir", "列出目录内容（只读）。",
        {"path": {"type": "string", "description": "目录路径，默认当前目录"}}),
    _fn("write_file", "新建或整体重写文件（写操作，一次调用即审批落盘）。改已有文件的某一处别用它，用 edit_file。",
        {"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]),
    _fn("edit_file", "改单个文件的某一处：唯一字符串替换 old→new（写操作，一次调用即审批落盘）。"
        "old 用文件真实内容（不要带 read_file 的行号前缀）且必须唯一出现。"
        "单处改动首选它；跨多文件/多处或要顺带跑测试用 code_apply_patch。",
        {"path": {"type": "string"}, "old": {"type": "string"}, "new": {"type": "string"}},
        ["path", "old", "new"]),
    _fn("run_python", "在沙箱(限工作目录/超时)运行 Python 代码取 stdout（执行，会弹审批）。可用 pandas/openpyxl 等。",
        {"code": {"type": "string"}, "timeout": {"type": "integer", "description": "秒，默认30"}}, ["code"]),
    _fn("run_command", "在沙箱运行 shell 命令取输出（执行，会弹审批）。长任务（dev server/watch/"
        "长构建等不会很快结束的命令）设 run_in_background=true 后台运行，立即返回 bash_id，再用 "
        "bash_output 轮询输出，别在前台阻塞等待。",
        {"command": {"type": "string"}, "timeout": {"type": "integer"},
         "run_in_background": {"type": "boolean", "description": "true=后台非阻塞运行，返回 bash_id"}},
        ["command"]),
    _fn("bash_output", "读取某后台 bash 自上次以来的新增输出与运行状态（只读，自动放行）。配合 "
        "run_command(run_in_background=true) 轮询长任务进展。",
        {"bash_id": {"type": "string", "description": "run_command 后台返回的 bash_id"}}, ["bash_id"]),
    _fn("kill_bash", "终止某个后台 bash 任务（写操作，会弹审批）。",
        {"bash_id": {"type": "string"}}, ["bash_id"]),
    _fn("web_fetch", "抓取一个 URL 的文本内容（GET，只读，自动放行）。",
        {"url": {"type": "string"}}, ["url"]),
    _fn("web_search", "网页搜索关键词（尽力而为，无 key）。",
        {"query": {"type": "string"}}, ["query"]),
    _fn("web_images", "给回答配图：搜一批相关网页，把它们各自声明的配图（og:image）取回来，"
        "返回可直接写进正文的 markdown。只读，自动放行，无需任何 key。"
        "**什么时候用**：回答里出现具体的公司、产品、地点、实物、界面、人物时，"
        "一张真实的图比三段描述有用 —— 先调它拿图，再把返回的 `![说明](地址)` 原样写进正文。"
        "抽象概念、纯数字结论、代码问题不要配图。作图请用 image_generate，这个工具只负责**找**已有的图。",
        {"query": {"type": "string", "description": "配图主题，用具体名字，如「51WORLD 五一视界 数字孪生」"},
         "limit": {"type": "integer", "description": "要几张，默认 4，最多 8"}}, ["query"]),
    _fn("grep", "在代码库里做内容正则搜索（ripgrep 风格），返回 file:line 命中行。只读，自动放行。找代码先用它，别瞎猜路径。",
        {"pattern": {"type": "string", "description": "正则表达式"},
         "glob": {"type": "string", "description": "可选：只搜匹配此 glob 的文件，如 *.py"},
         "max_results": {"type": "integer", "description": "最多命中条数，默认 80"}}, ["pattern"]),
    _fn("glob", "按文件名 glob 模式找文件（如 **/*.py、src/**/*.ts）。只读，自动放行。"
        "想按文件名/路径定位文件用它；想按内容搜用 grep。",
        {"pattern": {"type": "string", "description": "glob 模式，如 **/*.py"},
         "path": {"type": "string", "description": "起始目录，默认工作目录"},
         "max_results": {"type": "integer", "description": "最多返回条数，默认 100"}}, ["pattern"]),
    _fn("code_search", "按符号/路径/预览检索代码库里最相关的文件（索引搜索）。只读。适合“这功能在哪实现的”。",
        {"query": {"type": "string"}, "limit": {"type": "integer"}}, ["query"]),
    _fn("code_symbols", "列出/搜索代码库里的函数/类等符号定义位置。只读。",
        {"query": {"type": "string", "description": "可选，过滤符号名"}, "limit": {"type": "integer"}}),
    _fn("code_impact", "查某个符号或文件的调用方、导入方与受影响测试（改动影响面）。只读。改代码前先看它。",
        {"target": {"type": "string", "description": "符号名或文件路径"}, "limit": {"type": "integer"}}, ["target"]),
    _fn("code_apply_patch", "一次性应用一组结构化补丁并跑测试（跨多文件/多处关联改动，或要顺带跑测试时用它）。"
        "内部先校验→给彩色 diff 预览→一次人工审批→落盘+跑测试，不需要分 dry-run/execute 两步。"
        "ops=[{path,old,new}]，old 必须在文件中唯一出现。单文件单处改动用 edit_file 即可。",
        {"ops": {"type": "array", "items": {"type": "object", "properties": {
            "path": {"type": "string"}, "old": {"type": "string"}, "new": {"type": "string"}}}},
         "test_command": {"type": "string", "description": "可选：落盘后跑的测试命令，默认自动挑选"}}, ["ops"]),
    _fn("run_tests", "在工作目录跑测试命令并返回结果（执行，会弹审批）。默认 python -m pytest。",
        {"command": {"type": "string"}, "timeout": {"type": "integer"}}),
    _fn("code_repair", "解析失败测试输出，生成下一轮修复计划（可疑文件/失败摘要/重跑命令）。只读。",
        {"test_output": {"type": "string"}}, ["test_output"]),
    _fn("mcp_list_tools", "列出已配置 MCP 服务器的可用工具（只读）。server 省略=全部。先用它发现工具，再 mcp_call_tool。",
        {"server": {"type": "string", "description": "MCP 服务器名（mcp.json 配置）；省略=全部"},
         "query": {"type": "string", "description": "按名称/描述筛选，多个词任一命中；给了就返回完整参数"}}),
    _fn("mcp_call_tool", "调用某个 MCP 服务器的工具。先看清参数再调。会弹人工审批（trusted 或声明只读的免审）；计划模式下只能调声明只读的。",
        {"server": {"type": "string"}, "tool": {"type": "string"},
         "arguments": {"type": "object", "description": "传给工具的 JSON 参数"}}, ["server", "tool"]),
    _fn("mcp_list_resources", "列出 MCP 服务器的资源（只读）。server 省略=全部。",
        {"server": {"type": "string"}}),
    _fn("mcp_read_resource", "读取 MCP 服务器某个资源的内容（只读）。",
        {"server": {"type": "string"}, "uri": {"type": "string"}}, ["server", "uri"]),
    _fn("mcp_list_prompts", "列出 MCP 服务器提供的 prompt 模板（只读）。server 省略=全部。",
        {"server": {"type": "string"}}),
    _fn("mcp_get_prompt", "获取 MCP 服务器某个 prompt 模板的内容（只读）。",
        {"server": {"type": "string"}, "name": {"type": "string"},
         "arguments": {"type": "object", "description": "模板参数（可选）"}}, ["server", "name"]),
    _fn("todo_write", "维护多步任务计划(让长任务可视化)。每步 {content, status: pending|in_progress|completed|blocked|skipped}。多步任务动手前先列计划；执行时同一时间恰好一个 in_progress。阶段变为 completed/blocked/skipped 前必须先用 progress_update(phase_end) 汇报结果和证据。单步小任务不必用。",
        {"todos": {"type": "array", "items": {"type": "object", "properties": {
            "content": {"type": "string"},
            "status": {"type": "string", "enum": ["pending", "in_progress", "completed", "blocked", "skipped"]}}}}},
        ["todos"]),
    _fn("progress_update", "复杂/多步任务的结构化汇报工具。执行前：先 todo_write，再 kind=start，说明目标、范围、完成标准并同时开始第一个阶段。阶段切换：kind=phase_end 汇报做了什么、状态、证据、未完成和注意事项，再更新 Todo；新阶段用 kind=phase_start 介绍准备做什么。全部执行结束后必须 kind=final，系统会把真实 Todo、阶段报告和工具证据合并为最终汇总。简单单步任务不必调用。",
        {
            "kind": {"type": "string", "enum": ["start", "phase_start", "phase_end", "final"]},
            "phase_index": {"type": "integer", "description": "对应 Todo 的阶段序号，从 1 开始；默认当前 in_progress"},
            "status": {"type": "string", "enum": ["completed", "partial", "blocked", "skipped"],
                       "description": "仅 phase_end 使用"},
            "summary": {"type": "string", "description": "start=整体目标；phase_start=本阶段准备做什么；phase_end=本阶段做了什么；final=整体结果"},
            "scope": {"type": "array", "items": {"type": "string"}, "description": "start 可选：任务范围；项目根会自动加入"},
            "success_criteria": {"type": "array", "items": {"type": "string"}, "description": "start 必填：可验证的完成标准"},
            "completed": {"type": "array", "items": {"type": "string"}, "description": "本阶段或整体已做到的事项"},
            "incomplete": {"type": "array", "items": {"type": "string"}, "description": "未做到或部分完成事项"},
            "evidence": {"type": "array", "items": {"type": "string"}, "description": "测试、命令、文件或数据证据"},
            "attention": {"type": "array", "items": {"type": "string"}, "description": "风险、阻塞原因和注意事项"},
            "next": {"type": "string", "description": "下一阶段或下一步"},
        }, ["kind", "summary"]),
    _fn("self_critique", "收尾前自查：把你准备交付的最终答案放进 draft，用当前主脑按 rubric 复核"
        "(需求吻合/事实可靠/关键遗漏/验证到位)，返回简短批判。高风险或复杂任务交付前建议先自调一次。只读。",
        {"draft": {"type": "string", "description": "准备交付给用户的最终答案全文"},
         "task": {"type": "string", "description": "可选：本次任务/需求，帮助判断是否答非所问"},
         "kind": {"type": "string", "enum": ["code", "ads", "knowledge", "general"],
                  "description": "可选：交付类型，决定用哪套复核维度；不填按通用"}},
        ["draft"]),
    _fn("skill_view", "读某个技能的**全文**，或读它目录下的附属文件（references/ scripts/ "
        "templates/）。只读，自动放行。自动注入只给正文开头一段——要照着技能真正动手前，"
        "先用它读全文，别凭那一小段就开干。",
        {"skill_id": {"type": "string", "description": "技能 id，先用 skill_search 找"},
         "file_path": {"type": "string",
                       "description": "可选：技能目录下的相对路径，如 references/ch01.md；"
                                      "不填=读技能正文全文"}},
        ["skill_id"]),
    _fn("skill_write", "新建/改写技能、写技能附属文件、归档技能（写操作，会弹审批）。"
        "刚走完一套值得复用的流程时用它沉淀下来。落盘前会校验：name 要小写连字符、"
        "description 必填且是一句话、**triggers 必填**（检索不分词，中文全靠触发词命中）、"
        "正文非空。校验不过会直接拒绝并告诉你差什么。",
        {"action": {"type": "string", "enum": ["write", "write_file", "archive"],
                    "description": "write=写技能正文(SKILL.md)；write_file=写附属文件；archive=归档(可恢复)"},
         "skill_id": {"type": "string", "description": "domain.name 形式，如 lingxing.ad_patrol"},
         "name": {"type": "string", "description": "技能名，小写连字符，如 lingxing-ad-patrol"},
         "description": {"type": "string", "description": "一句话说清它做什么（进检索范围，别写营销词）"},
         "triggers": {"type": "array", "items": {"type": "string"},
                      "description": "3-8 个用户真会打出来的**短词**（2-6 字）"},
         "tools": {"type": "array", "items": {"type": "string"}, "description": "可选：这技能会用到的工具名"},
         "knowledge_ids": {"type": "array", "items": {"type": "string"},
                           "description": "可选：关联的知识卡 id，必须真实存在"},
         "version": {"type": "string", "description": "可选，默认 0.1.0"},
         "body": {"type": "string",
                  "description": "action=write 时的正文 Markdown。建议小节：何时使用/前置条件/"
                                 "怎么跑/速查/步骤/坑/验证"},
         "file_path": {"type": "string", "description": "action=write_file 时的相对路径"},
         "content": {"type": "string", "description": "action=write_file 时的文件内容"}},
        ["action", "skill_id"]),
    _fn("task_read", "读取当前绑定的 Cortex 长任务状态、步骤和最近事件。续跑任务时应先调用。",
        {"task_id": {"type": "string", "description": "可选；不传则使用当前对话绑定的 task_id"}}),
    _fn("task_step", "更新当前绑定的 Cortex 长任务步骤状态。用于执行过程中标记 in_progress/completed/blocked。",
        {
            "task_id": {"type": "string", "description": "可选；不传则使用当前对话绑定的 task_id"},
            "index": {"type": "integer", "description": "步骤序号，从 1 开始"},
            "status": {"type": "string", "enum": ["pending", "in_progress", "blocked", "completed", "skipped"]},
            "notes": {"type": "string", "description": "步骤备注"},
        },
        ["index", "status"]),
    _fn("task_log", "向当前绑定的 Cortex 长任务追加执行日志或结论。",
        {
            "task_id": {"type": "string", "description": "可选；不传则使用当前对话绑定的 task_id"},
            "text": {"type": "string"},
            "kind": {"type": "string", "description": "日志类型，默认 agent"},
        },
        ["text"]),
    _fn("task_resume", "读取当前绑定的 Cortex 长任务结构化续跑提示。",
        {"task_id": {"type": "string", "description": "可选；不传则使用当前对话绑定的 task_id"}}),
]

GENERAL_DISPATCH = {
    "read_file": t_read_file, "list_dir": t_list_dir,
    "write_file": t_write_file, "edit_file": t_edit_file,
    "run_python": t_run_python, "run_command": t_run_command,
    "bash_output": t_bash_output, "kill_bash": t_kill_bash,
    "web_fetch": t_web_fetch, "web_search": t_web_search, "web_images": t_web_images,
    "grep": t_grep, "glob": t_glob, "code_search": t_code_search,
    "code_symbols": t_code_symbols, "code_impact": t_code_impact,
    "code_apply_patch": t_code_apply_patch, "run_tests": t_run_tests, "code_repair": t_code_repair,
    "mcp_list_tools": t_mcp_list_tools, "mcp_call_tool": t_mcp_call_tool,
    "mcp_list_resources": t_mcp_list_resources, "mcp_read_resource": t_mcp_read_resource,
    "mcp_list_prompts": t_mcp_list_prompts, "mcp_get_prompt": t_mcp_get_prompt,
    "todo_write": t_todo_write,
    "progress_update": t_progress_update,
    "self_critique": t_self_critique,
    "skill_view": t_skill_view,
    "skill_write": t_skill_write,
    "task_read": t_task_read,
    "task_step": t_task_step,
    "task_log": t_task_log,
    "task_resume": t_task_resume,
}


# ── A01-自验执行（E）：仅可信宿主的私有受限测试执行 ─────────────────────────────
#
# 这里不注册任何模型工具，也不改显式 t_run_tests / run_command。唯一入口是
# host_execute_verified_tests()：由可信宿主在当前上下文里放入一次性私有作用域
# ContextVar，再调用 agent_tools.dispatch_result("run_tests", ...)，让现有守卫、
# 规则、pre/post hook 走同一收口；私有执行在批准并复核后才启动固定 argv 的
# bwrap 只读断网子进程。回执只证明可核实的命令与退出，不宣称测试通过。
_HOST_VERIFY_POLICY = "readonly-netless-v1"
_HOST_VERIFY_SCHEMA = "cortex.host_verify_receipt.v1"
_HOST_VERIFY_OUTPUT_LIMIT = 24000
_HOST_VERIFY_TREE_MAX_FILES = 300000
_HOST_VERIFY_CONTENT_LIMIT = 64 * 1024 * 1024
_HOST_VERIFY_BINARY_LIMIT = 256 * 1024 * 1024
_HOST_VERIFY_REPORT_LIMIT = 512 * 1024
_HOST_VERIFY_REPORT_MAX_NODES = 1024
_HOST_VERIFY_SEATBELT_PATH = "/usr/bin/sandbox-exec"
_HOST_SEATBELT_PROBE_CACHE = {"checked": False, "ok": False}
_HOST_SEATBELT_SYS_RO = (
    "/System", "/usr", "/bin", "/sbin", "/Library",
    "/private/etc/localtime", "/private/etc/ssl", "/private/etc/paths",
    "/private/etc/paths.d", "/private/etc/passwd", "/private/etc/group",
    "/private/var/db/timezone", "/private/var/select",
)
_HOST_VERIFY_SCOPE = contextvars.ContextVar("cortex_host_verify_scope", default=None)
_HOST_VERIFY_ACTIVE_GUARD = threading.Lock()
_HOST_VERIFY_ACTIVE = set()
_HOST_VERIFY_PYTEST_PREFIX = ("-B", "-m", "pytest")
_HOST_VERIFY_PYTEST_FLAGS = ("-q", "-v", "-s")
_HOST_VERIFY_NODE_SEGMENT_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_HOST_VERIFY_NODE_SELECTOR_RE = re.compile(
    r"[A-Za-z_][A-Za-z0-9_]*(?:::[A-Za-z_][A-Za-z0-9_]*)*")


def _host_redact_text(value) -> str:
    text = str(value)
    try:
        return security.redact_text(text)
    except Exception:  # noqa: BLE001 — 脱敏失败时不能把原值带出去
        return "[redacted]"


def _host_redact_obj(value):
    if isinstance(value, str):
        return _host_redact_text(value)
    if isinstance(value, dict):
        return {k: _host_redact_obj(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_host_redact_obj(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_host_redact_obj(v) for v in value)
    return value


def _host_escape_controls(value) -> str:
    out = []
    for ch in str(value):
        if ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ord(ch) < 32 or ord(ch) == 127:
            out.append(f"\\x{ord(ch):02x}")
        else:
            out.append(ch)
    return "".join(out)


def _host_has_control(value) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in str(value))


class _HostVerifyScope:
    """一次性宿主角色的内存凭证；不进模型参数，不接受 HTTP/工具字段伪造。"""

    def __init__(self, *, ctx, request_id: str, root: str, interpreter: str, argv: tuple,
                 timeout: float, deadline: float, deadline_mono: float, prompt_fn,
                 cancel_check, disconnect_check, budget_check, budget_reserve, audit_sink):
        self.request_id = request_id
        self.ctx = ctx
        self.perm_obj = getattr(ctx, "perm", None)
        self.root = root
        self.interpreter = interpreter
        self.argv = tuple(argv)
        self.command_text = shlex.join([interpreter, *self.argv])
        self.timeout = float(timeout)
        self.deadline = float(deadline)
        self.deadline_mono = float(deadline_mono)
        self.policy = _HOST_VERIFY_POLICY
        self.prompt_fn = prompt_fn
        self.cancel_check = cancel_check
        self.disconnect_check = disconnect_check
        self.budget_check = budget_check
        self.budget_reserve = budget_reserve
        self.budget_reservation = None
        self.audit_sink = audit_sink
        self.owner_thread = threading.get_ident()
        try:
            self.owner_task = asyncio.current_task()
        except RuntimeError:
            self.owner_task = None
        self.owner_task_context = None
        self.owner_task_context_error = ""
        if self.owner_task is not None:
            try:
                getter = getattr(self.owner_task, "get_context", None)
                if not callable(getter):
                    raise AttributeError("task.get_context missing")
                self.owner_task_context = getter()
                if self.owner_task_context is None:
                    raise ValueError("task context is None")
            except (AttributeError, RuntimeError, ValueError) as exc:
                self.owner_task_context = None
                self.owner_task_context_error = f"{type(exc).__name__}: {exc}"
        self.state = "armed"
        self.closed = False
        self.spawned = False
        self.spawn_attempted = False
        self.pid = None
        self.returncode = None
        self.budget_charged = False
        self.cleanup = None
        self.output = ""
        self.output_truncated = False
        self.read_error = ""
        self.audit = []
        self.audit_sink_error = ""
        self.root_snapshot = None
        self.root_fd = None
        self.mount_spec = None
        self.mount_digest = ""
        self.sandbox_backend = ""
        self.interp_info = None
        self.bwrap_info = None
        self.seatbelt_info = None
        self.node_report = None
        self.scratch_dir = ""
        self.rule_decision = None
        self.command_launched = None
        self.tool_args = {"command": self.command_text, "timeout": self.timeout}
        self.tool_args_expected = dict(self.tool_args)
        self.binding = {
            "session_id": str(getattr(ctx, "session_id", "") or ""),
            "task_id": str(getattr(ctx, "task_id", "") or ""),
            "turn_id": str(getattr(ctx, "turn_id", "") or ""),
            "root": root,
            "root_version": "",
            "root_dev": "",
            "root_ino": "",
            "mount_digest": "",
            "bwrap": "",
            "interpreter": interpreter,
            "argv": list(self.argv),
            "timeout": self.timeout,
            "deadline": self.deadline,
            "policy": self.policy,
        }
        self._lock = threading.Lock()

    def claim(self, ctx):
        """单次原子消费；校验真实 ctx、线程、异步任务与上下文版本。"""
        with self._lock:
            if self.closed or self.state != "armed":
                return False, "scope_consumed_or_closed"
            if ctx is not self.ctx:
                return False, "scope_context_mismatch"
            if threading.get_ident() != self.owner_thread:
                return False, "scope_thread_mismatch"
            try:
                current_task = asyncio.current_task()
            except RuntimeError:
                current_task = None
            if current_task is not self.owner_task:
                return False, "scope_task_mismatch"
            if self.owner_task is not None:
                if self.owner_task_context is None:
                    return False, "scope_context_version_unavailable"
                try:
                    if current_task.get_context() is not self.owner_task_context:
                        return False, "scope_context_version_mismatch"
                except (AttributeError, RuntimeError):
                    return False, "scope_context_version_unavailable"
            self.state = "claimed"
            return True, ""

    def invalidate(self):
        """退出显式失效并清掉回调引用；复制上下文里留下的旧引用也只剩 closed。"""
        with self._lock:
            self.closed = True
            self.state = "closed"
            self.ctx = None
            self.perm_obj = None
            self.prompt_fn = None
            self.cancel_check = None
            self.disconnect_check = None
            self.budget_check = None
            self.budget_reserve = None
            self.budget_reservation = None
            self.audit_sink = None
            self.tool_args = None
            self.tool_args_expected = None
            fd = self.root_fd
            self.root_fd = None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def emit(self, event: str, **fields):
        rec = {"event": event, **_host_redact_obj(fields)}
        self.audit.append(rec)
        if self.audit_sink is not None:
            try:
                self.audit_sink(dict(rec))
            except Exception as exc:  # noqa: BLE001 — 审计槽失败只留证，不替它掩盖
                self.audit_sink_error = _host_redact_text(f"{type(exc).__name__}: {exc}")

    def sandbox_executable(self) -> str:
        if self.sandbox_backend == "seatbelt":
            return (self.seatbelt_info or {}).get("path", "")
        return (self.bwrap_info or {}).get("path", "")

    def public_binding(self):
        out = dict(self.binding)
        out["argv"] = list(self.binding.get("argv") or [])
        out["root_version"] = self.binding.get("root_version", "")
        out["mount_digest"] = self.mount_digest or self.binding.get("mount_digest", "")
        out["root_dev"] = self.binding.get("root_dev", "")
        out["root_ino"] = self.binding.get("root_ino", "")
        out["bwrap"] = self.binding.get("bwrap", "")
        if self.sandbox_backend == "seatbelt":
            out["sandbox_backend"] = "seatbelt"
            out["seatbelt"] = self.binding.get("seatbelt", "")
        return out

    def receipt(self, status: str, reason: str, stage: str, **extra):
        launched = list(self.command_launched) if self.command_launched is not None else None
        rec = {
            "schema": _HOST_VERIFY_SCHEMA,
            "request_id": self.request_id,
            "status": status,
            "stage": stage,
            "reason": reason,
            "spawned": bool(self.spawned),
            "wrapper_spawned": bool(self.spawned),
            "test_start_verified": False,
            "trusted_test_runs": 0,
            "pid": self.pid,
            "returncode": self.returncode,
            "exit_observed": self.returncode is not None,
            "command": launched if (self.spawned and launched is not None) else (
                [self.interp_info["path"], *self.argv] if (self.spawned and self.interp_info) else None),
            "executable": self.sandbox_executable() if self.spawned else "",
            "requested": {"interpreter": self.interpreter, "argv": list(self.argv)},
            "policy": self.policy,
            "binding": self.public_binding(),
            "budget_charged": bool(self.budget_charged),
            "budget_reserved": bool(self.budget_reservation is not None or self.budget_charged),
            "cleanup": dict(self.cleanup) if self.cleanup is not None else None,
            "node_report": self.node_report,
            "output": self.output,
            "output_truncated": bool(self.output_truncated),
            "read_error": self.read_error,
            "tests_verified": False,
            "test_outcome": "unverified",
            "audit": [dict(x) for x in self.audit],
            "audit_error": self.audit_sink_error,
        }
        rec.update(extra)
        return _host_redact_obj(rec)


def _host_render_text(rec: dict) -> str:
    status = rec.get("status")
    reason = rec.get("reason") or ""
    rc = rec.get("returncode")
    if status == "rejected":
        head = f"私有自验执行已拒绝（未启动测试进程）：{reason}。"
    elif status == "cancelled":
        if rec.get("spawned"):
            verified = bool((rec.get("cleanup") or {}).get("verified"))
            head = f"私有自验包装进程已取消并尝试清理（清理{'已核实' if verified else '未核实'}，原因：{reason}）；测试结果未验证。"
        else:
            head = f"私有自验执行已取消（未启动测试进程）：{reason}。"
    elif status == "timeout":
        if rec.get("spawned"):
            verified = bool((rec.get("cleanup") or {}).get("verified"))
            head = f"私有自验包装进程超时（清理{'已核实' if verified else '未核实'}，原因：{reason}）；测试结果未验证。"
        else:
            head = f"私有自验执行超时（未启动测试进程）：{reason}。"
    elif status == "error":
        head = f"私有自验执行异常：{reason}；测试结果未验证。"
    elif status == "unverified":
        head = f"私有自验执行状态或清理未完全核实：{reason}；测试结果未验证。"
    elif status == "exited":
        if rc == 0:
            head = "私有自验包装进程已退出（退出码 0）；只证明命令与退出，未验证测试是否实际启动或通过。"
        else:
            head = f"私有自验包装进程已退出（退出码 {rc}）；命令非零退出，未验证测试是否实际启动或通过。"
    else:
        head = f"私有自验执行返回状态 {status}：{reason}；测试结果未验证。"
    out = str(rec.get("output") or "")
    if rec.get("output_truncated"):
        out = (out + "\n…（输出超过上限，已截断）") if out else "…（输出超过上限，已截断）"
    if out:
        return head + "\n" + out
    return head


def _host_early_audit(events: list, sink, event: str, **fields):
    rec = {"event": event, **_host_redact_obj(fields)}
    events.append(rec)
    err = ""
    if sink is not None:
        try:
            sink(dict(rec))
        except Exception as exc:  # noqa: BLE001
            err = _host_redact_text(f"{type(exc).__name__}: {exc}")
    return err


def _host_early_result(ToolResult, request_id: str, status: str, reason: str, stage: str,
                       *, ctx=None, root: str = "", interpreter: str = "", argv=(),
                       timeout=None, deadline=None, audit_events=None, audit_sink=None,
                       extra=None):
    events = list(audit_events or [])
    err = _host_early_audit(events, audit_sink, "rejected" if status == "rejected" else status,
                            request_id=request_id, stage=stage, reason=reason,
                            spawned=False, returncode=None)
    binding = {
        "session_id": str(getattr(ctx, "session_id", "") or ""),
        "task_id": str(getattr(ctx, "task_id", "") or ""),
        "turn_id": str(getattr(ctx, "turn_id", "") or ""),
        "root": root,
        "root_version": "",
        "root_dev": "",
        "root_ino": "",
        "mount_digest": "",
        "bwrap": "",
        "interpreter": interpreter,
        "argv": list(argv or ()),
        "timeout": timeout,
        "deadline": deadline,
        "policy": _HOST_VERIFY_POLICY,
    }
    rec = {
        "schema": _HOST_VERIFY_SCHEMA,
        "request_id": request_id,
        "status": status,
        "stage": stage,
        "reason": reason,
        "spawned": False,
        "wrapper_spawned": False,
        "test_start_verified": False,
        "trusted_test_runs": 0,
        "pid": None,
        "returncode": None,
        "exit_observed": False,
        "command": None,
        "executable": "",
        "requested": {"interpreter": interpreter, "argv": list(argv or ())},
        "policy": _HOST_VERIFY_POLICY,
        "binding": binding,
        "budget_charged": False,
        "budget_reserved": False,
        "cleanup": None,
        "node_report": None,
        "output": "",
        "output_truncated": False,
        "read_error": "",
        "tests_verified": False,
        "test_outcome": "unverified",
        "audit": [dict(x) for x in events],
        "audit_error": err,
    }
    if extra:
        rec.update(extra)
    rec = _host_redact_obj(rec)
    return ToolResult(False, _host_render_text(rec), data=rec)


def _host_is_coder_ctx(ctx) -> bool:
    # 只认子 agent 的显式角色标记；不能把 write_root/accept_edits/strict 这些
    # 可配置的沙箱参数当成身份依据（普通用户也可能开 strict 沙箱）。
    return bool(getattr(ctx, "ops_readonly", False))


def _host_effective_tools(ctx):
    """返回 (live_tools ∩ allowed_tools 的有效集合, 错误码)。None 不附加限制，空集拒绝。"""
    live = getattr(ctx, "live_tools", None)
    if not isinstance(live, (list, tuple)):
        return None, "live_tools_missing"
    live_names = []
    for item in live:
        if not isinstance(item, dict):
            return None, "live_tools_malformed"
        fn = item.get("function")
        name = fn.get("name") if isinstance(fn, dict) else ""
        if not isinstance(name, str) or not name:
            return None, "live_tools_malformed"
        live_names.append(name)
    if "run_tests" not in live_names:
        return None, "run_tests_not_mounted"
    allowed = getattr(ctx, "allowed_tools", None)
    if allowed is None:
        return set(live_names), ""
    if isinstance(allowed, (str, bytes, dict)):
        return None, "allowed_tools_malformed"
    try:
        allowed_set = set(allowed)
    except TypeError:
        return None, "allowed_tools_malformed"
    if not allowed_set:
        return None, "allowed_tools_empty"
    effective = set(live_names) & allowed_set
    if "run_tests" not in effective:
        return None, "run_tests_not_allowed"
    return effective, ""


def _host_context_guard(scope, ctx) -> str:
    if scope.closed:
        return "scope_closed"
    if ctx is not scope.ctx:
        return "context_mismatch"
    if _host_is_coder_ctx(ctx):
        return "coder_forbidden"
    if bool(getattr(ctx, "ops_unattended", False)):
        return "unattended_forbidden"
    if getattr(ctx, "plan_mode", False):
        return "plan_mode"
    if not bool(getattr(ctx, "execute", False)):
        return "execute_required"
    for field in ("session_id", "task_id", "turn_id"):
        val = str(getattr(ctx, field, "") or "")
        if not val.strip():
            return f"{field}_missing"
        if val != scope.binding.get(field):
            return f"{field}_changed"
    ws = str(getattr(ctx, "workspace", "") or "")
    wsd = str(getattr(ctx, "workspace_declared", "") or "")
    if not ws or not wsd:
        return "workspace_not_explicit"
    try:
        if str(Path(ws).resolve()) != scope.root:
            return "workspace_root_mismatch"
        if str(Path(wsd).resolve()) != scope.root:
            return "workspace_declared_mismatch"
    except (OSError, RuntimeError):
        return "workspace_resolve_error"
    from . import sandbox
    if not sandbox.workspace_ok(scope.root):
        return "workspace_unsafe"
    write_root = str(getattr(ctx, "write_root", "") or "")
    if write_root:
        try:
            if str(Path(write_root).resolve()) != scope.root:
                return "write_root_mismatch"
        except (OSError, RuntimeError):
            return "write_root_resolve_error"
    _effective, tool_err = _host_effective_tools(ctx)
    if tool_err:
        return tool_err
    perm = getattr(ctx, "perm", None)
    if perm is not scope.perm_obj:
        return "permission_state_replaced"
    if getattr(perm, "policy_auto", False):
        return "policy_auto_forbidden"
    if getattr(perm, "aborted", False):
        return "aborted"
    if getattr(perm, "prompt_fn", None) is not scope.prompt_fn:
        return "prompt_callback_changed"
    if getattr(ctx, "cancel_check", None) is not scope.cancel_check:
        return "cancel_callback_changed"
    return ""


def _host_rule_decision(scope, ctx) -> str:
    from . import permission_rules
    try:
        tool_rule = permission_rules.decide("run_tests", {"command": scope.command_text}, scope.root)
        cmd_rule = permission_rules.decide("run_command", {"command": scope.command_text}, scope.root)
    except Exception:  # noqa: BLE001
        return "__error__"
    if tool_rule == "deny" or cmd_rule == "deny":
        return "deny"
    if tool_rule == "ask" or cmd_rule == "ask":
        return "ask"
    if tool_rule == "allow" or cmd_rule == "allow":
        return "allow"
    return ""


def _host_validate_pytest_argv(argv) -> tuple[bool, str]:
    """只接受受审的固定 pytest 模板与安全测试节点路径。"""
    if not isinstance(argv, (tuple, list)):
        return False, "argv_malformed"
    vals = tuple(argv)
    if len(vals) < len(_HOST_VERIFY_PYTEST_PREFIX) + 1:
        return False, "argv_not_reviewed_template"
    if any(not isinstance(x, str) or _host_has_control(x) for x in vals):
        return False, "argv_control_char"
    if vals[:len(_HOST_VERIFY_PYTEST_PREFIX)] != _HOST_VERIFY_PYTEST_PREFIX:
        return False, "argv_not_reviewed_template"
    i = len(_HOST_VERIFY_PYTEST_PREFIX)
    seen = set()
    while i < len(vals):
        tok = vals[i]
        if tok in _HOST_VERIFY_PYTEST_FLAGS:
            if tok in seen:
                return False, "argv_template_duplicate_flag"
            seen.add(tok)
            i += 1
            continue
        if tok == "-p":
            if "plugin" in seen or i + 1 >= len(vals) or vals[i + 1] != "no:cacheprovider":
                return False, "argv_template_flag_invalid"
            seen.add("plugin")
            i += 2
            continue
        if tok.startswith("-"):
            return False, "argv_template_flag_invalid"
        break
    if i >= len(vals):
        return False, "argv_template_nodes_missing"
    nodes = vals[i:]
    if len(nodes) > 8:
        return False, "argv_template_too_many_nodes"
    for node in nodes:
        if len(node) > 240 or not node or node.startswith("/") or "\\" in node:
            return False, "test_node_invalid"
        rel, sep, selector = node.partition("::")
        if not rel.endswith(".py"):
            return False, "test_node_invalid"
        parts = rel.split("/")
        if any(part in ("", ".", "..") or not _HOST_VERIFY_NODE_SEGMENT_RE.fullmatch(part)
               for part in parts):
            return False, "test_node_invalid"
        if sep and not _HOST_VERIFY_NODE_SELECTOR_RE.fullmatch(selector):
            return False, "test_node_invalid"
    return True, ""


def _host_channel_owner(prompt_fn):
    return getattr(prompt_fn, "__self__", None)


def _host_channel_timeout(prompt_fn):
    owner = _host_channel_owner(prompt_fn)
    if owner is None:
        return None
    for attr in ("_timeout", "timeout"):
        try:
            value = getattr(owner, attr, None)
        except Exception:  # noqa: BLE001
            continue
        if (isinstance(value, (int, float)) and not isinstance(value, bool)
                and math.isfinite(float(value)) and float(value) > 0):
            return float(value)
    return None


def _host_channel_gone_check(prompt_fn):
    owner = _host_channel_owner(prompt_fn)
    if owner is None:
        return None
    try:
        event = getattr(owner, "client_gone", None)
        if event is None:
            event = getattr(owner, "_client_gone", None)
    except Exception:  # noqa: BLE001
        event = None
    if event is None:
        return None
    is_set = getattr(event, "is_set", None)
    if callable(is_set):
        def _check():
            return bool(event.is_set())
        return _check
    if callable(event):
        def _check_callable():
            return bool(event())
        return _check_callable

    def _check_plain():
        return bool(event)
    return _check_plain


def _host_combine_disconnect(explicit, channel_check):
    if explicit is None and channel_check is None:
        return None

    def _check():
        if explicit is not None and explicit():
            return True
        if channel_check is not None and channel_check():
            return True
        return False
    return _check


def _host_time_exceeded(scope) -> bool:
    if time.monotonic() >= scope.deadline_mono:
        return True
    if time.time() >= scope.deadline:
        return True
    return False


def _host_wait_stop_problem(scope):
    try:
        if bool(scope.cancel_check()):
            return "cancelled", "cancelled"
    except Exception:  # noqa: BLE001
        return "rejected", "cancel_check_error"
    try:
        if bool(scope.disconnect_check()):
            return "rejected", "disconnected"
    except Exception:  # noqa: BLE001
        return "rejected", "disconnect_check_error"
    if _host_time_exceeded(scope):
        return "timeout", "deadline_expired"
    return None


def _host_stat_stable(a, b) -> bool:
    """同一对象、同一元数据（含纳秒 mtime/ctime），用于识别读前读后内容/元数据变化。"""
    return (os.path.samestat(a, b) and a.st_mode == b.st_mode and a.st_size == b.st_size
            and a.st_mtime_ns == b.st_mtime_ns and a.st_ctime_ns == b.st_ctime_ns)


def _host_hash_regular_file(path: str, limit: int, label: str):
    """有界、稳定地读取常规文件内容摘要；不接受链接或特殊文件。"""
    try:
        lst = os.lstat(path)
    except OSError:
        return None, f"{label}_stat_error"
    if stat.S_ISLNK(lst.st_mode):
        return None, f"{label}_symlink_forbidden"
    if not stat.S_ISREG(lst.st_mode):
        return None, f"{label}_not_regular"
    if lst.st_size > limit:
        return None, f"{label}_too_large"
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except OSError:
        return None, f"{label}_open_error"
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or not _host_stat_stable(lst, fst):
            return None, f"{label}_identity_changed"
        h = hashlib.sha256()
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                return None, f"{label}_too_large"
            h.update(chunk)
        fst2 = os.fstat(fd)
        try:
            lst2 = os.lstat(path)
        except OSError:
            return None, f"{label}_unstable"
        if total != lst.st_size or not _host_stat_stable(lst, fst2) or not _host_stat_stable(lst, lst2):
            return None, f"{label}_unstable"
        return {"sha256": h.hexdigest(), "size": total, "stat": fst}, ""
    except OSError:
        return None, f"{label}_read_error"
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _host_interpreter_info(raw):
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        return None, "interpreter_invalid"
    if _host_has_control(raw):
        return None, "interpreter_control_char"
    if not os.path.isabs(raw):
        return None, "interpreter_not_absolute"
    original = os.path.abspath(raw)
    try:
        real = str(Path(original).resolve())
    except (OSError, RuntimeError):
        return None, "interpreter_resolve_error"
    if not os.path.isfile(real):
        return None, "interpreter_missing"
    if not os.access(real, os.X_OK):
        return None, "interpreter_not_executable"
    hashed, err = _host_hash_regular_file(real, _HOST_VERIFY_BINARY_LIMIT, "interpreter")
    if err:
        return None, err
    st = hashed["stat"]
    return {"path": original, "real": real, "dev": st.st_dev, "ino": st.st_ino,
            "mtime_ns": st.st_mtime_ns, "ctime_ns": st.st_ctime_ns, "mode": st.st_mode,
            "size": st.st_size, "sha256": hashed["sha256"]}, ""


def _host_bwrap_info(root: str, base):
    """从固定可信系统路径解析绝对 bwrap 并固定内容/身份；不做 PATH 裸跑回退。"""
    if os.name != "posix":
        return None, "bwrap_unavailable_platform"
    candidates = []
    for directory in ("/usr/local/bin", "/usr/bin", "/bin"):
        cand = os.path.join(directory, "bwrap")
        try:
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                candidates.append(cand)
                break
        except OSError:
            continue
    if not candidates:
        return None, "bwrap_missing"
    try:
        real = str(Path(candidates[0]).resolve())
    except (OSError, RuntimeError):
        return None, "bwrap_resolve_error"
    if not os.path.isabs(real) or _host_has_control(real):
        return None, "bwrap_path_invalid"
    if _host_path_inside(real, root) or _host_path_inside(candidates[0], root):
        return None, "bwrap_inside_root"
    if not os.path.isfile(real) or not os.access(real, os.X_OK):
        return None, "bwrap_missing"
    hashed, err = _host_hash_regular_file(real, _HOST_VERIFY_BINARY_LIMIT, "bwrap")
    if err:
        return None, err
    st = hashed["stat"]
    info = {"path": real, "real": real, "dev": st.st_dev, "ino": st.st_ino,
            "mtime_ns": st.st_mtime_ns, "ctime_ns": st.st_ctime_ns, "mode": st.st_mode,
            "size": st.st_size, "sha256": hashed["sha256"]}
    if not _host_path_mounted(info, base):
        return None, "bwrap_not_mounted"
    return info, ""


def _host_path_inside(path: str, root: str) -> bool:
    try:
        rp = os.path.realpath(path)
        rr = os.path.realpath(root)
    except OSError:
        return True
    if rp == rr:
        return True
    return rp.startswith(rr.rstrip("/") + "/")


def _host_path_mounted(info: dict, base) -> bool:
    def _ro_covered(target: str) -> bool:
        for i, token in enumerate(base):
            if token == "--ro-bind" and i + 2 < len(base):
                src, dst = base[i + 1], base[i + 2]
                if src == "/dev/null":
                    continue
                if src == dst and (target == src or target.startswith(src.rstrip("/") + "/")):
                    return True
        return False

    def _mounted(target: str) -> bool:
        if not target.startswith("/"):
            return False
        if _ro_covered(target):
            return True
        for i, token in enumerate(base):
            if token == "--symlink" and i + 2 < len(base):
                link_target, link_path = base[i + 1], base[i + 2]
                if link_path.startswith("/") and (target == link_path or target.startswith(link_path.rstrip("/") + "/")):
                    rest = target[len(link_path.rstrip("/")):].lstrip("/")
                    mapped = link_target if link_target.startswith("/") else "/" + link_target
                    mapped = mapped.rstrip("/") + ("/" + rest if rest else "")
                    if _ro_covered(mapped):
                        return True
        return False

    return _mounted(str(info.get("path") or "")) and _mounted(str(info.get("real") or ""))


def _host_is_orig_sandbox_available(sandbox_mod) -> bool:
    avail = getattr(sandbox_mod, "available", None)
    return (
        callable(avail)
        and getattr(avail, "__module__", "") == "cortex_agent.sandbox"
        and getattr(avail, "__name__", "") == "available"
    )


def _host_select_backend(sandbox_mod) -> tuple[str, str]:
    try:
        if sandbox_mod.available():
            return "bwrap", ""
    except Exception:  # noqa: BLE001
        return "", "isolation_check_error"
    if not _host_is_orig_sandbox_available(sandbox_mod):
        return "", "isolation_unavailable"
    if sys.platform == "darwin":
        return "seatbelt", ""
    return "", "isolation_unavailable"


def _host_seatbelt_available() -> bool:
    """静态可用性预检（零进程）：预检与拒绝路径只查固定路径可执行与已知失败缓存。"""
    if sys.platform != "darwin":
        return False
    sb = _HOST_VERIFY_SEATBELT_PATH
    if not (os.path.isfile(sb) and os.access(sb, os.X_OK)):
        return False
    if _HOST_SEATBELT_PROBE_CACHE["checked"] and not _HOST_SEATBELT_PROBE_CACHE["ok"]:
        return False
    return True


def _host_seatbelt_probe() -> bool:
    """仅在批准后的启动路径真跑一次最小 Seatbelt 探针，确认内核允许 sandbox_apply；绝不降级裸跑。"""
    if sys.platform != "darwin":
        return False
    if _HOST_SEATBELT_PROBE_CACHE["checked"]:
        return bool(_HOST_SEATBELT_PROBE_CACHE["ok"])
    sb = _HOST_VERIFY_SEATBELT_PATH
    if not (os.path.isfile(sb) and os.access(sb, os.X_OK)):
        _HOST_SEATBELT_PROBE_CACHE.update({"checked": True, "ok": False})
        return False
    probe_sbpl = (
        "(version 1)\n(deny default)\n(deny network*)\n(deny process-fork)\n"
        "(allow signal (target self))\n(allow process-info* (target self))\n"
        "(allow sysctl-read)\n(allow process-exec (literal \"/usr/bin/true\"))\n"
        "(allow file-read-metadata)\n"
        "(allow file-read* (literal \"/\") (subpath \"/usr\") (subpath \"/System\") "
        "(subpath \"/Library\") (subpath \"/private/var/db\"))\n"
    )
    ok = False
    try:
        proc = subprocess.run(
            [sb, "-p", probe_sbpl, "--", "/usr/bin/true"],
            executable=sb,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10,
            env={"PATH": "/usr/bin:/bin"},
            check=False,
        )
        ok = proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        ok = False
    _HOST_SEATBELT_PROBE_CACHE.update({"checked": True, "ok": ok})
    return ok


def _host_seatbelt_info(root: str):
    """仅认固定绝对路径 /usr/bin/sandbox-exec 并固定内容/身份；不做 PATH 查找。"""
    if sys.platform != "darwin":
        return None, "seatbelt_unavailable_platform"
    cand = _HOST_VERIFY_SEATBELT_PATH
    if not os.path.isabs(cand) or _host_has_control(cand):
        return None, "seatbelt_path_invalid"
    try:
        if not (os.path.isfile(cand) and os.access(cand, os.X_OK)):
            return None, "seatbelt_missing"
        real = str(Path(cand).resolve())
    except (OSError, RuntimeError):
        return None, "seatbelt_resolve_error"
    if not os.path.isabs(real) or _host_has_control(real):
        return None, "seatbelt_path_invalid"
    if _host_path_inside(real, root) or _host_path_inside(cand, root):
        return None, "seatbelt_inside_root"
    hashed, err = _host_hash_regular_file(real, _HOST_VERIFY_BINARY_LIMIT, "seatbelt")
    if err:
        return None, err
    st = hashed["stat"]
    return {"path": real, "real": real, "dev": st.st_dev, "ino": st.st_ino,
            "mtime_ns": st.st_mtime_ns, "ctime_ns": st.st_ctime_ns, "mode": st.st_mode,
            "size": st.st_size, "sha256": hashed["sha256"]}, ""


def _host_seatbelt_root_safe(cand: str, root: str, home: str, cortex_dir: str) -> bool:
    """拒绝把根目录、家目录、临时父目录、项目祖先或项目内部加入只读/可执行白名单。"""
    if not cand or not os.path.isabs(cand) or _host_has_control(cand):
        return False
    try:
        rp = os.path.realpath(cand)
        rr = os.path.realpath(root)
    except OSError:
        return False
    forbidden_exact = {
        "/", "/Users", "/private", "/private/tmp", "/tmp",
        "/private/var", "/var", "/private/var/folders", "/var/folders",
        home, cortex_dir, rr,
    }
    if cand in forbidden_exact or rp in forbidden_exact:
        return False
    if _host_path_inside(rp, rr) or _host_path_inside(cand, rr):
        return False
    for protected in (rr, home, cortex_dir):
        if protected and _host_path_inside(protected, rp):
            return False
    return True


def _host_seatbelt_interp_roots(interp_info: dict, root: str):
    """推导 macOS Seatbelt 仅必需的系统只读路径与已批准解释器运行树。"""
    home = str(Path.home().resolve())
    cortex_dir = str(config.CORTEX_DIR.resolve())
    orig = str(interp_info.get("path") or "")
    real = str(interp_info.get("real") or "")
    if not orig or not real:
        return None, None, None, "interpreter_invalid"

    read_cands = list(_HOST_SEATBELT_SYS_RO)
    exec_sub_cands = []
    exec_lit_cands = [orig, real]
    broad_exec_bins = {"/bin", "/sbin", "/usr/bin", "/usr/sbin", "/usr/local/bin", "/opt/homebrew/bin"}

    def _add_prefix(prefix: str, *, allow_exec: bool):
        if not prefix or not os.path.exists(prefix):
            return
        for p in (prefix, os.path.realpath(prefix)):
            if _host_seatbelt_root_safe(p, root, home, cortex_dir):
                read_cands.append(p)
                if allow_exec and p not in broad_exec_bins:
                    exec_sub_cands.append(p)

    for p in (orig, real):
        parent = os.path.dirname(p)
        if os.path.basename(parent) == "bin":
            prefix = os.path.dirname(parent)
            if prefix not in ("/", "/usr", "/usr/local", "/opt/homebrew"):
                _add_prefix(prefix, allow_exec=True)
            else:
                _add_prefix(parent, allow_exec=False)
        elif parent:
            _add_prefix(parent, allow_exec=False)

    # Apple CLT / Xcode 的 /usr/bin/python3 shim 需要跳转到对应开发者 Python 框架。
    if orig == "/usr/bin/python3":
        for dev_py in (
            "/Library/Developer/CommandLineTools/usr/bin/python3",
            "/Library/Developer/CommandLineTools/Library/Frameworks/Python3.framework",
            "/Applications/Xcode.app/Contents/Developer/usr/bin/python3",
            "/Applications/Xcode.app/Contents/Developer/Library/Frameworks/Python3.framework",
        ):
            if os.path.isfile(dev_py):
                exec_lit_cands.extend([dev_py, os.path.realpath(dev_py)])
            elif os.path.isdir(dev_py):
                _add_prefix(dev_py, allow_exec=True)

    # 虚拟环境 pyvenv.cfg 指向的基础解释器树（有界只读解析，不跟随外部写路径）。
    venv_dir = os.path.dirname(os.path.dirname(orig))
    pyvenv = os.path.join(venv_dir, "pyvenv.cfg")
    if _host_seatbelt_root_safe(venv_dir, root, home, cortex_dir) and os.path.isfile(pyvenv):
        try:
            st = os.lstat(pyvenv)
            if stat.S_ISREG(st.st_mode) and st.st_size <= 16384:
                with open(pyvenv, encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        if "=" not in line:
                            continue
                        key, val = line.split("=", 1)
                        k = key.strip().lower()
                        v = val.strip()
                        if not v or not os.path.isabs(v) or _host_has_control(v):
                            continue
                        if k == "executable" and os.path.isfile(v):
                            exec_lit_cands.extend([v, os.path.realpath(v)])
                            v = os.path.dirname(v)
                        if k in ("home", "base-prefix", "base-exec-prefix", "executable") and os.path.isdir(v):
                            if os.path.basename(v) == "bin":
                                base_dir = os.path.dirname(v)
                                if base_dir not in ("/", "/usr", "/usr/local", "/opt/homebrew"):
                                    _add_prefix(base_dir, allow_exec=True)
                                else:
                                    _add_prefix(v, allow_exec=False)
                            else:
                                _add_prefix(v, allow_exec=True)
        except OSError:
            return None, None, None, "interpreter_venv_read_error"

    # Homebrew 框架构建会动态链接同 prefix Cellar 下的 openssl/sqlite 等共享库（仅只读），
    # 但 process-exec 只允许对应 python 公式目录本身。
    if "/Cellar/" in real:
        brew_prefix, rest = real.split("/Cellar/", 1)
        pkg = rest.split("/", 1)[0]
        if pkg:
            _add_prefix(os.path.join(brew_prefix, "Cellar", pkg), allow_exec=True)
        for sub in ("Cellar", "opt", "lib", "Frameworks"):
            _add_prefix(os.path.join(brew_prefix, sub), allow_exec=False)

    def _dedup(paths, *, require_safe: bool):
        out = []
        for raw in paths:
            if not raw or not os.path.exists(raw) or _host_has_control(raw):
                continue
            for item in (os.path.abspath(raw), os.path.realpath(raw)):
                if require_safe and not _host_seatbelt_root_safe(item, root, home, cortex_dir):
                    continue
                if item not in out:
                    out.append(item)
        return tuple(out)

    ro_roots = _dedup(read_cands, require_safe=False)
    exec_subs = _dedup(exec_sub_cands, require_safe=True)
    exec_lits = []
    for raw in exec_lit_cands:
        if not raw or not os.path.isfile(raw) or _host_has_control(raw):
            continue
        if _host_path_inside(raw, root) or _host_path_inside(os.path.realpath(raw), root):
            return None, None, None, "interpreter_inside_root"
        for item in (os.path.abspath(raw), os.path.realpath(raw)):
            if item not in exec_lits:
                exec_lits.append(item)
    if not exec_lits:
        return None, None, None, "interpreter_missing"
    return ro_roots, exec_subs, tuple(exec_lits), ""


def _host_seatbelt_policy(root: str, ro_roots: tuple, exec_subs: tuple,
                          exec_lits: tuple, secret_paths: tuple):
    """构造参数化 macOS Seatbelt SBPL 策略；所有路径经 -D param 注入，零字符串拼接。

    设计参考 openai/codex rust-v0.104.0 (Apache-2.0) seatbelt.rs / seatbelt_base_policy.sbpl，
    并按本项目 E 契约收紧：禁网、禁 fork、限 process-exec 至已批准解释器、工作区只读、
    仅每轮专用 SCRATCH_DIR 可写、显式禁读敏感文件。
    """
    lines = [
        "(version 1)",
        "(deny default)",
        "(deny network*)",
        "(deny process-fork)",
        "(allow signal (target self))",
        "(allow process-info* (target self))",
        "(allow sysctl-read)",
        "(allow ipc-posix-sem)",
        "(allow mach-lookup (global-name \"com.apple.system.opendirectoryd.libinfo\"))",
        "(allow file-read-metadata)",
        "(allow file-read* (literal \"/\") (literal \"/dev/null\") "
        "(literal \"/dev/urandom\") (literal \"/dev/random\") "
        "(literal \"/dev/zero\") (literal \"/dev/dtracehelper\"))",
        "(allow file-write-data (require-all (literal \"/dev/null\") (vnode-type CHARACTER-DEVICE)))",
        "(allow file-write* (subpath (param \"SCRATCH_DIR\")))",
        "(allow file-read* (subpath (param \"SCRATCH_DIR\")) (subpath (param \"ROOT_DIR\")))",
    ]
    d_args = [f"-DROOT_DIR={root}"]
    for i, path in enumerate(exec_lits):
        key = f"EXEC_LIT_{i}"
        lines.append(f"(allow process-exec (literal (param \"{key}\")))")
        d_args.append(f"-D{key}={path}")
    for i, path in enumerate(exec_subs):
        key = f"EXEC_SUB_{i}"
        lines.append(f"(allow process-exec (subpath (param \"{key}\")))")
        d_args.append(f"-D{key}={path}")
    for i, path in enumerate(ro_roots):
        key = f"RO_ROOT_{i}"
        lines.append(f"(allow file-read* (subpath (param \"{key}\")))")
        d_args.append(f"-D{key}={path}")
    for i, path in enumerate(secret_paths):
        key = f"SECRET_{i}"
        lines.append(f"(deny file-read* (literal (param \"{key}\")) (subpath (param \"{key}\")))")
        lines.append(f"(deny file-write* (literal (param \"{key}\")) (subpath (param \"{key}\")))")
        d_args.append(f"-D{key}={path}")
    return "\n".join(lines) + "\n", tuple(d_args)


def _host_validate_masks(root: str, snap: dict):
    from . import sandbox
    try:
        masks = sandbox.masks(Path(root))
    except Exception:  # noqa: BLE001
        return None, None, "mask_scan_error"
    if masks is None:
        return None, None, "mask_scan_failed"
    masks = list(masks)
    if len(masks) % 3 != 0:
        return None, None, "mask_args_invalid"
    mask_targets = set()
    root_prefix = root.rstrip("/") + "/"
    for i in range(0, len(masks), 3):
        if masks[i] != "--ro-bind" or masks[i + 1] != "/dev/null":
            return None, None, "mask_args_invalid"
        target = masks[i + 2]
        if not isinstance(target, str) or not os.path.isabs(target) or any(part in (".", "..") for part in target.split("/")):
            return None, None, "mask_target_invalid"
        norm = os.path.normpath(target)
        if not norm.startswith(root_prefix) or _host_has_control(norm):
            return None, None, "mask_target_outside_root"
        mask_targets.add(norm)
    expected_secrets = {os.path.normpath(p) for p in (snap.get("secrets") or [])}
    if mask_targets != expected_secrets:
        return None, None, "mask_coverage_mismatch"
    for target in mask_targets:
        try:
            lst = os.lstat(target)
        except OSError:
            return None, None, "mask_target_missing"
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
            return None, None, "mask_target_unsafe"
    return masks, tuple(sorted(mask_targets)), ""


def _host_seatbelt_plan(scope, snap, interp_info):
    from . import sandbox
    try:
        if not sandbox.workspace_ok(scope.root):
            return None, "workspace_unsafe", None
    except Exception:  # noqa: BLE001
        return None, "isolation_check_error", None
    if not _host_seatbelt_available():
        return None, "isolation_unavailable", None
    sb_info, sb_err = _host_seatbelt_info(scope.root)
    if sb_err:
        return None, sb_err, None
    _masks, secret_paths, mask_err = _host_validate_masks(scope.root, snap)
    if mask_err:
        return None, mask_err, None
    ro_roots, exec_subs, exec_lits, root_err = _host_seatbelt_interp_roots(interp_info, scope.root)
    if root_err:
        return None, root_err, None
    policy_str, d_args = _host_seatbelt_policy(scope.root, ro_roots, exec_subs, exec_lits, secret_paths)
    if "(deny default)" not in policy_str or "(deny network*)" not in policy_str or "(deny process-fork)" not in policy_str:
        return None, "seatbelt_policy_incomplete", None
    return (policy_str, d_args), "", sb_info


def _host_mount_plan(scope, snap):
    from . import sandbox
    try:
        if not sandbox.available():
            return None, "isolation_unavailable", None, None
        if not sandbox.workspace_ok(scope.root):
            return None, "workspace_unsafe", None, None
        base = list(sandbox.base_args(network=False))
    except Exception:  # noqa: BLE001
        return None, "isolation_check_error", None, None
    if not base or base[0] != "bwrap":
        return None, "base_args_invalid", None, None
    required = ("--unshare-all", "--die-with-parent", "--new-session", "--clearenv")
    for token in required:
        if token not in base:
            return None, "isolation_base_incomplete", None, None
    forbidden = {"--share-net", "--bind", "--dev-bind", "--not-a-security-boundary"}
    if any(t in forbidden or t.endswith("-try") for t in base):
        return None, "unsafe_base_args", None, None
    bwrap_info, bwrap_err = _host_bwrap_info(scope.root, base)
    if bwrap_err:
        return None, bwrap_err, None, None
    if not _host_path_mounted(bwrap_info, base):
        return None, "bwrap_not_mounted", None, None
    masks, _secret_paths, mask_err = _host_validate_masks(scope.root, snap)
    if mask_err:
        return None, mask_err, None, None
    mount = [*base, "--ro-bind", scope.root, scope.root, *masks, "--chdir", scope.root]
    if any(t in forbidden or t.endswith("-try") for t in mount):
        return None, "unsafe_mount_spec", None, None
    if "--ro-bind" not in mount or scope.root not in mount:
        return None, "root_mount_missing", None, None
    return tuple(mount), "", tuple(base), bwrap_info


def _host_open_root_fd(root: str, snap: dict):
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(root, flags)
    except OSError:
        return None, "root_fd_open_error"
    try:
        st = os.fstat(fd)
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        return None, "root_fd_stat_error"
    if (not stat.S_ISDIR(st.st_mode) or st.st_dev != snap.get("dev")
            or st.st_ino != snap.get("ino")):
        try:
            os.close(fd)
        except OSError:
            pass
        return None, "root_identity_mismatch"
    return fd, ""


def _host_root_identity_ok(scope) -> str:
    if scope.root_fd is None or scope.root_snapshot is None:
        return "root_identity_unavailable"
    try:
        fst = os.fstat(scope.root_fd)
        lst = os.lstat(scope.root)
    except OSError:
        return "root_identity_unavailable"
    if not stat.S_ISDIR(fst.st_mode):
        return "root_identity_changed"
    if fst.st_dev != scope.root_snapshot.get("dev") or fst.st_ino != scope.root_snapshot.get("ino"):
        return "root_identity_changed"
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
        return "root_path_replaced"
    if lst.st_dev != scope.root_snapshot.get("dev") or lst.st_ino != scope.root_snapshot.get("ino"):
        return "root_path_replaced"
    return ""


def _host_tree_snapshot(root: str):
    """完整、稳定、有界的根快照；超限或遇到链接/特殊文件直接拒绝，绝不截断冒充完整。"""
    try:
        st = os.lstat(root)
    except OSError:
        return None, "root_snapshot_failed"
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return None, "root_snapshot_unsafe_entry"
    h = hashlib.sha256()
    h.update(f"root\0{st.st_dev}\0{st.st_ino}\0{st.st_mode}\0{st.st_mtime_ns}\0{st.st_ctime_ns}\0".encode(
        "utf-8", "surrogateescape"))
    count = 0
    total_bytes = 0
    secrets = []
    errors = []
    dir_states = {root: st}
    try:
        for cur, dirs, files in os.walk(root, topdown=True, followlinks=False, onerror=errors.append):
            if errors:
                return None, "root_snapshot_failed"
            dirs.sort()
            files.sort()
            rel_cur = os.path.relpath(cur, root)
            h.update(b"D\0" + rel_cur.encode("utf-8", "surrogateescape") + b"\0")
            for name in dirs + files:
                p = os.path.join(cur, name)
                rel = os.path.relpath(p, root)
                try:
                    lst = os.lstat(p)
                except OSError:
                    return None, "root_snapshot_failed"
                mode = lst.st_mode
                if stat.S_ISLNK(mode) or not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                    return None, "root_snapshot_unsafe_entry"
                if lst.st_dev != st.st_dev:
                    return None, "root_snapshot_unsafe_entry"
                meta = (f"{rel}\0{mode}\0{lst.st_dev}\0{lst.st_ino}\0"
                        f"{lst.st_size}\0{lst.st_mtime_ns}\0{lst.st_ctime_ns}\0").encode(
                            "utf-8", "surrogateescape")
                h.update(b"E\0" + meta)
                count += 1
                if count > _HOST_VERIFY_TREE_MAX_FILES:
                    return None, "root_snapshot_limit"
                if stat.S_ISDIR(mode):
                    dir_states[p] = lst
                    continue
                if lst.st_size > _HOST_VERIFY_CONTENT_LIMIT - total_bytes:
                    return None, "root_snapshot_limit"
                try:
                    secret = policy.is_secret_path(p)
                except Exception:  # noqa: BLE001
                    return None, "root_snapshot_failed"
                if secret:
                    secrets.append(os.path.abspath(p))
                flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
                if hasattr(os, "O_NOFOLLOW"):
                    flags |= os.O_NOFOLLOW
                try:
                    fd = os.open(p, flags)
                except OSError:
                    return None, "root_snapshot_failed"
                try:
                    fst = os.fstat(fd)
                    if not stat.S_ISREG(fst.st_mode) or not _host_stat_stable(lst, fst):
                        return None, "root_snapshot_unstable"
                    h.update(b"F\0" + rel.encode("utf-8", "surrogateescape") + b"\0")
                    file_bytes = 0
                    while True:
                        chunk = os.read(fd, 65536)
                        if not chunk:
                            break
                        file_bytes += len(chunk)
                        total_bytes += len(chunk)
                        if total_bytes > _HOST_VERIFY_CONTENT_LIMIT:
                            return None, "root_snapshot_limit"
                        h.update(chunk)
                    fst2 = os.fstat(fd)
                    try:
                        lst2 = os.lstat(p)
                    except OSError:
                        return None, "root_snapshot_unstable"
                    if file_bytes != lst.st_size or not _host_stat_stable(lst, fst2) or not _host_stat_stable(lst, lst2):
                        return None, "root_snapshot_unstable"
                finally:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
    except OSError:
        return None, "root_snapshot_failed"
    except Exception:  # noqa: BLE001
        return None, "root_snapshot_failed"
    if errors:
        return None, "root_snapshot_failed"
    try:
        for dir_path, expected in dir_states.items():
            now_st = os.lstat(dir_path)
            if stat.S_ISLNK(now_st.st_mode) or not stat.S_ISDIR(now_st.st_mode):
                return None, "root_snapshot_unstable"
            if not _host_stat_stable(expected, now_st):
                return None, "root_snapshot_unstable"
        st_after = os.lstat(root)
    except OSError:
        return None, "root_snapshot_unstable"
    if not _host_stat_stable(st, st_after):
        return None, "root_snapshot_unstable"
    return {"version": h.hexdigest(), "dev": st.st_dev, "ino": st.st_ino,
            "mtime_ns": st.st_mtime_ns, "ctime_ns": st.st_ctime_ns,
            "count": count, "bytes": total_bytes, "secrets": sorted(secrets)}, ""


def _host_runtime_problem(scope, ctx, args, *, stage: str, initial: bool,
                          check_budget: bool = True):
    guard_err = _host_context_guard(scope, ctx)
    if guard_err:
        return "rejected", guard_err
    if not isinstance(args, dict) or args != scope.tool_args_expected:
        return "rejected", "dispatch_args_changed"
    early_stop = _host_wait_stop_problem(scope)
    if early_stop is not None:
        return early_stop
    snap, snap_err = _host_tree_snapshot(scope.root)
    if snap_err or snap is None:
        return "rejected", snap_err or "root_snapshot_failed"
    from . import sandbox
    backend, backend_err = _host_select_backend(sandbox)
    if backend_err:
        return "rejected", backend_err
    interp_info, interp_err = _host_interpreter_info(scope.interpreter)
    if interp_err:
        return "rejected", interp_err
    if _host_path_inside(interp_info["path"], scope.root) or _host_path_inside(interp_info["real"], scope.root):
        return "rejected", "interpreter_inside_root"
    bwrap_info = None
    seatbelt_info = None
    if backend == "bwrap":
        mount, mount_err, base, bwrap_info = _host_mount_plan(scope, snap)
        if mount_err:
            return "rejected", mount_err
        if not _host_path_mounted(interp_info, list(base)):
            return "rejected", "interpreter_not_mounted"
        if not _host_path_mounted(bwrap_info, list(base)):
            return "rejected", "bwrap_not_mounted"
        digest_parts = list(mount)
    else:
        mount, mount_err, seatbelt_info = _host_seatbelt_plan(scope, snap, interp_info)
        if mount_err:
            return "rejected", mount_err
        digest_parts = [mount[0], *mount[1]]
    rule = _host_rule_decision(scope, ctx)
    if rule == "__error__":
        return "rejected", "rule_error"
    if rule == "deny":
        return "rejected", "rule_deny"
    if initial:
        scope.rule_decision = rule
        scope.root_snapshot = snap
        scope.sandbox_backend = backend
        scope.mount_spec = mount
        scope.interp_info = interp_info
        scope.bwrap_info = bwrap_info
        scope.seatbelt_info = seatbelt_info
        scope.binding["root_version"] = snap["version"]
        scope.binding["root_dev"] = snap["dev"]
        scope.binding["root_ino"] = snap["ino"]
        if backend == "bwrap":
            scope.binding["bwrap"] = bwrap_info.get("path", "")
        else:
            scope.binding["bwrap"] = ""
            scope.binding["sandbox_backend"] = "seatbelt"
            scope.binding["seatbelt"] = seatbelt_info.get("path", "")
        scope.mount_digest = hashlib.sha256("\0".join(digest_parts).encode("utf-8", "surrogateescape")).hexdigest()
        scope.binding["mount_digest"] = scope.mount_digest
        if scope.root_fd is not None:
            try:
                os.close(scope.root_fd)
            except OSError:
                pass
            scope.root_fd = None
        fd, fd_err = _host_open_root_fd(scope.root, snap)
        if fd_err:
            return "rejected", fd_err
        scope.root_fd = fd
    else:
        if rule != scope.rule_decision:
            return "rejected", "rule_changed"
        if backend != scope.sandbox_backend:
            return "rejected", "sandbox_backend_changed"
        if snap != scope.root_snapshot:
            return "rejected", "root_changed"
        if mount != scope.mount_spec:
            return "rejected", "mount_changed"
        if interp_info != scope.interp_info:
            return "rejected", "interpreter_changed"
        if backend == "bwrap" and bwrap_info != scope.bwrap_info:
            return "rejected", "bwrap_changed"
        if backend == "seatbelt" and seatbelt_info != scope.seatbelt_info:
            return "rejected", "seatbelt_changed"
        root_err = _host_root_identity_ok(scope)
        if root_err:
            return "rejected", root_err
    try:
        if bool(scope.cancel_check()):
            return "cancelled", "cancelled"
    except Exception:  # noqa: BLE001
        return "rejected", "cancel_check_error"
    try:
        if bool(scope.disconnect_check()):
            return "rejected", "disconnected"
    except Exception:  # noqa: BLE001
        return "rejected", "disconnect_check_error"
    if _host_time_exceeded(scope):
        return "timeout", "deadline_expired"
    if check_budget:
        try:
            if not bool(scope.budget_check()):
                return "rejected", "budget_exhausted"
        except Exception:  # noqa: BLE001
            return "rejected", "budget_check_error"
    return None


def _host_scope_reject_result(scope, reason: str, stage: str = "preflight",
                              mutate: bool = True):
    from . import agent_tools
    if mutate and not scope.closed:
        scope.emit("rejected", stage=stage, reason=reason,
                   spawned=bool(scope.spawned), returncode=scope.returncode)
    rec = scope.receipt("rejected", reason, stage)
    if not mutate:
        # 旧引用、拷贝上下文或嵌套调用被拒时，这是本次拒绝，不带入旧请求的
        # 进程/输出/审计痕迹，避免把历史执行误认成本次已启动。
        rec.update({
            "spawned": False,
            "wrapper_spawned": False,
            "test_start_verified": False,
            "trusted_test_runs": 0,
            "pid": None,
            "returncode": None,
            "exit_observed": False,
            "command": None,
            "executable": "",
            "budget_charged": False,
            "budget_reserved": False,
            "cleanup": None,
            "node_report": None,
            "output": "",
            "output_truncated": False,
            "read_error": "",
            "tests_verified": False,
            "test_outcome": "unverified",
            "audit": [{
                "event": "rejected", "stage": stage, "reason": reason,
                "spawned": False, "returncode": None,
            }],
            "audit_error": "",
        })
    rec = _host_redact_obj(rec)
    return agent_tools.ToolResult(False, _host_render_text(rec), data=rec)


def _host_finish_scope(scope, status: str, reason: str, stage: str, **extra):
    from . import agent_tools
    event = "rejected" if status == "rejected" else status
    scope.emit(event, stage=stage, reason=reason,
               spawned=bool(scope.spawned), returncode=scope.returncode)
    if scope.audit_sink_error and status not in ("rejected", "unverified"):
        extra = dict(extra)
        extra["underlying_status"] = status
        extra["underlying_reason"] = reason
        status = "unverified"
        reason = "audit_error"
    rec = scope.receipt(status, reason, stage, **extra)
    cleanup_ok = bool((scope.cleanup or {}).get("verified"))
    ok = bool(status == "exited" and scope.returncode == 0 and cleanup_ok and not scope.read_error)
    return agent_tools.ToolResult(ok, _host_render_text(rec), data=rec)


def _host_verify_preflight(scope, ctx, args):
    problem = _host_runtime_problem(scope, ctx, args, stage="preflight", initial=True)
    if problem is None:
        return None
    status, reason = problem
    if status == "rejected":
        return _host_scope_reject_result(scope, reason, "preflight")
    return _host_finish_scope(scope, status, reason, "preflight")


def _host_build_preview(scope, ctx) -> tuple:
    b = scope.public_binding()
    argv_text = shlex.join([_host_escape_controls(x) for x in b["argv"]])
    deadline_text = time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime(b["deadline"]))
    if scope.sandbox_backend == "seatbelt":
        sandbox_line = (
            f"沙箱：{_host_escape_controls(b.get('seatbelt', ''))}"
            "（macOS Seatbelt：只读同根、仅专用临时区可写、断网、禁 fork/受限子进程、净环境、敏感文件禁读）\n"
        )
    else:
        sandbox_line = (
            f"沙箱：{_host_escape_controls(b.get('bwrap', ''))}"
            "（只读同根、无网络、净环境、敏感文件遮蔽）\n"
        )
    preview = (
        "私有自验测试执行（本卡只批测试，不含编辑）\n"
        f"请求 ID：{scope.request_id}\n"
        f"宿主会话：{_host_escape_controls(b['session_id'])} 任务：{_host_escape_controls(b['task_id'])} 轮次：{_host_escape_controls(b['turn_id'])}\n"
        f"根目录：{_host_escape_controls(b['root'])}\n"
        f"根版本：{b['root_version']}\n"
        f"{sandbox_line}"
        f"解释器：{_host_escape_controls(b['interpreter'])}\n"
        f"参数：{argv_text}\n"
        f"期限：{deadline_text}（{scope.timeout:g}s 执行上限；单调期限已复核）\n"
        f"策略：{b['policy']}\n"
        f"挂载摘要：{b['mount_digest']}"
    )
    intent = {
        "op_type": "run_tests",
        "force_ask": "私有自验执行必须本次人工原始确认，不适用会话免批/自动档",
        "command": scope.command_text,
        "request_id": scope.request_id,
        "host_session_id": b["session_id"],
        "task_id": b["task_id"],
        "turn_id": b["turn_id"],
        "root": b["root"],
        "root_version": b["root_version"],
        "interpreter": b["interpreter"],
        "argv": list(b["argv"]),
        "timeout": scope.timeout,
        "deadline": scope.deadline,
        "policy": scope.policy,
        "mount_digest": b["mount_digest"],
    }
    return preview, intent


def _host_resource_bootstrap(timeout: float):
    """生成固定、无用户数据的子进程内资源限额引导；取代多线程不安全的 preexec_fn。"""
    if os.name == "nt":
        return None, "resource_limit_unavailable"
    try:
        import resource  # noqa: F401 — 确认当前宿主具备 POSIX 资源限额接口
    except ImportError:
        return None, "resource_limit_unavailable"
    try:
        mem_mb = int(config.get_setting("exec_memory_limit_mb", 2048))
        fsize_mb = int(config.get_setting("exec_file_limit_mb", 512))
    except Exception:  # noqa: BLE001
        return None, "resource_limit_config_error"
    cpu_s = max(1, int(timeout)) + 5
    limits = [f"(resource.RLIMIT_CPU,{cpu_s},{cpu_s + 5})", "(resource.RLIMIT_CORE,0,0)"]
    # macOS arm64 上 dyld 共享缓存超过虚拟地址下限，setrlimit(RLIMIT_AS) 会抛 ValueError；
    # Linux 保持强制 RLIMIT_AS，macOS 强制 RLIMIT_CPU / RLIMIT_CORE / RLIMIT_FSIZE。
    if mem_mb > 0 and sys.platform != "darwin":
        b = mem_mb * 1024 * 1024
        limits.append(f"(resource.RLIMIT_AS,{b},{b})")
    if fsize_mb > 0:
        b = fsize_mb * 1024 * 1024
        limits.append(f"(resource.RLIMIT_FSIZE,{b},{b})")
    code = (
        "import os, resource, sys\n"
        f"for _r,_s,_h in ({','.join(limits)},):\n"
        "    try:\n"
        "        _cs,_ch = resource.getrlimit(_r)\n"
        "        if _ch != resource.RLIM_INFINITY:\n"
        "            _s = min(_s,_ch)\n"
        "            _h = min(_h,_ch)\n"
        "        resource.setrlimit(_r,(_s,_h))\n"
        "    except (ValueError,OSError):\n"
        "        raise SystemExit(126)\n"
        "os.execv(sys.argv[1], sys.argv[1:])\n"
    )
    return code, ""


def _host_turn_budget_reserve(budget):
    lock = getattr(budget, "_lock", None)
    steps = getattr(budget, "steps_used", None)
    max_steps = getattr(budget, "max_steps", None)
    if lock is None or not callable(getattr(lock, "__enter__", None)):
        return None
    if not isinstance(steps, int) or not isinstance(max_steps, int):
        return None

    def _reserve():
        with lock:
            if int(getattr(budget, "steps_used", 0)) >= int(getattr(budget, "max_steps", 0)):
                return None
            cost_exhausted = getattr(budget, "cost_exhausted", None)
            if callable(cost_exhausted) and cost_exhausted():
                return None
            budget.steps_used = int(budget.steps_used) + 1
        state = {"released": False}

        def _release():
            with lock:
                if not state["released"]:
                    budget.steps_used = max(0, int(budget.steps_used) - 1)
                    state["released"] = True
        return {"release": _release, "kind": "turn_budget"}
    return _reserve


def _host_custom_budget_reserve(charge_fn):
    def _reserve():
        result = charge_fn()
        if result is not None and not result:
            return None
        release = None
        for attr in ("release", "cancel", "rollback"):
            fn = getattr(result, attr, None)
            if callable(fn):
                release = fn
                break
        return {"release": release, "kind": "host_callback", "result": result}
    return _reserve


def _host_release_budget_reservation(scope) -> tuple[bool, str]:
    reservation = scope.budget_reservation
    if reservation is None:
        return True, ""
    release = reservation.get("release") if isinstance(reservation, dict) else None
    if not callable(release):
        # 宿主回调未提供可撤销句柄：已在启动前被调用，不能谎称没扣；保留事实。
        scope.budget_charged = True
        return False, "budget_release_unavailable"
    try:
        release()
    except Exception as exc:  # noqa: BLE001
        scope.budget_charged = True
        return False, _host_redact_text(f"{type(exc).__name__}: {exc}")
    scope.budget_reservation = None
    scope.budget_charged = False
    return True, ""


def _host_terminate_process_group(proc):
    out = {"verified": False, "signal_sent": False, "returncode": None, "error": "",
           "target": "wrapper_process_group"}
    try:
        code = proc.poll()
    except Exception as exc:  # noqa: BLE001
        code = None
        out["error"] = _host_redact_text(f"poll:{type(exc).__name__}: {exc}")
    group_proven = code is not None
    if code is None:
        pid = getattr(proc, "pid", None)
        killed = False
        if isinstance(pid, int) and pid > 0:
            try:
                os.killpg(pid, signal.SIGKILL)
                out["signal_sent"] = True
                group_proven = True
                killed = True
            except ProcessLookupError:
                out["signal_sent"] = True
                group_proven = True
                killed = True
            except OSError as exc:
                out["error"] += _host_redact_text(f" killpg:{type(exc).__name__}: {exc}")
        if not killed:
            try:
                proc.kill()
                out["signal_sent"] = True
                out["target"] = "direct_child_fallback"
            except Exception as exc:  # noqa: BLE001
                out["error"] += _host_redact_text(f" kill:{type(exc).__name__}: {exc}")
    try:
        code2 = proc.wait(timeout=1.0)
        out["returncode"] = code2
        out["verified"] = group_proven
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
        try:
            code2 = proc.wait(timeout=1.0)
            out["returncode"] = code2
            out["verified"] = group_proven
        except Exception as exc:  # noqa: BLE001
            out["error"] += _host_redact_text(f" wait:{type(exc).__name__}: {exc}")
    except Exception as exc:  # noqa: BLE001
        if code is not None:
            out["returncode"] = code
            out["verified"] = group_proven
        else:
            out["error"] += _host_redact_text(f" wait:{type(exc).__name__}: {exc}")
    if not group_proven:
        out["verified"] = False
        out["error"] += " process_group_unverified"
    out["error"] = _host_redact_text(out.get("error", ""))
    return out


def _host_start_output_reader(proc, sink: dict):
    stream = getattr(proc, "stdout", None)
    if stream is None:
        raise RuntimeError("stdout_missing")

    def _read():
        chunks = []
        total = 0
        truncated = False
        error = ""
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    break
                if isinstance(chunk, str):
                    chunk = chunk.encode("utf-8", "replace")
                chunk = bytes(chunk)
                if total < _HOST_VERIFY_OUTPUT_LIMIT:
                    keep = chunk[: max(0, _HOST_VERIFY_OUTPUT_LIMIT - total)]
                    if keep:
                        chunks.append(keep)
                        total += len(keep)
                    if len(chunk) > len(keep):
                        truncated = True
                else:
                    truncated = True
        except BaseException as exc:  # noqa: BLE001 — 线程异常不会自动回传，必须落证
            error = _host_redact_text(f"{type(exc).__name__}: {exc}")
        sink.update({"chunks": chunks, "truncated": truncated, "error": error})

    th = threading.Thread(target=_read, name="cortex-host-verify-output", daemon=True)
    th.start()
    return th


def _host_pytest_node_runner() -> str:
    """固定、无用户数据的 pytest 节点/阶段记录引导；同权限产物仅作可核证据，不升格为已验证通过。"""
    return (
        "import json, sys\n"
        "_rpath = sys.argv[1]\n"
        "_pargs = list(sys.argv[2:])\n"
        "sys.argv = [sys.executable, '-m', 'pytest', *_pargs]\n"
        "import pytest\n"
        "class _Rec:\n"
        "    def __init__(self):\n"
        "        self.collected = []\n"
        "        self.nodes = {}\n"
        "        self.collection_errors = []\n"
        "        self.exitstatus = None\n"
        "        self.finished = False\n"
        "    def pytest_collection_finish(self, session):\n"
        "        self.collected = [str(item.nodeid) for item in getattr(session, 'items', ())]\n"
        "    def pytest_collectreport(self, report):\n"
        "        if getattr(report, 'failed', False):\n"
        "            self.collection_errors.append(str(getattr(report, 'nodeid', '')))\n"
        "    def pytest_runtest_logreport(self, report):\n"
        "        nid = str(getattr(report, 'nodeid', '') or '')\n"
        "        when = str(getattr(report, 'when', '') or '')\n"
        "        outcome = str(getattr(report, 'outcome', '') or '')\n"
        "        if nid and when in ('setup', 'call', 'teardown'):\n"
        "            rec = self.nodes.setdefault(nid, {'nodeid': nid, 'phases': {}, 'wasxfail': False})\n"
        "            rec['phases'][when] = outcome\n"
        "            if getattr(report, 'wasxfail', None):\n"
        "                rec['wasxfail'] = True\n"
        "    def pytest_sessionfinish(self, session, exitstatus):\n"
        "        self.exitstatus = int(exitstatus)\n"
        "        self.finished = True\n"
        "_rec = _Rec()\n"
        "_rc = int(pytest.main(_pargs, plugins=[_rec]))\n"
        "with open(_rpath, 'w', encoding='utf-8') as _fh:\n"
        "    json.dump({'collected': _rec.collected, 'nodes': list(_rec.nodes.values()), "
        "'collection_errors': _rec.collection_errors, "
        "'exitstatus': _rec.exitstatus if _rec.exitstatus is not None else _rc, "
        "'session_finished': _rec.finished}, _fh, ensure_ascii=False)\n"
        "raise SystemExit(_rc)\n"
    )


def _host_create_scratch(root: str):
    """创建仅限本次运行的 0700 专用临时区（与项目根完全分离）。"""
    try:
        base = tempfile.mkdtemp(prefix="cortex-host-verify-")
        os.chmod(base, 0o700)
        base_real = os.path.realpath(base)
    except OSError:
        return None, "scratch_create_failed"
    if (not os.path.isabs(base_real) or _host_has_control(base_real)
            or _host_path_inside(base_real, root) or _host_path_inside(root, base_real)):
        shutil.rmtree(base_real, ignore_errors=True)
        return None, "scratch_path_unsafe"
    tmp_dir = os.path.join(base_real, "tmp")
    home_dir = os.path.join(base_real, "home")
    meta_dir = os.path.join(base_real, "meta")
    try:
        for sub in (tmp_dir, home_dir, meta_dir):
            os.mkdir(sub, 0o700)
    except OSError:
        shutil.rmtree(base_real, ignore_errors=True)
        return None, "scratch_create_failed"
    report_path = os.path.join(meta_dir, f"report-{secrets.token_hex(8)}.json")
    return {"base": base_real, "tmp": tmp_dir, "home": home_dir, "meta": meta_dir, "report": report_path}, ""


def _host_remove_scratch(scratch_base: str) -> tuple[bool, str]:
    if not scratch_base:
        return True, ""
    try:
        if os.path.exists(scratch_base):
            shutil.rmtree(scratch_base)
        if os.path.exists(scratch_base):
            return False, "scratch_still_exists"
        return True, ""
    except Exception as exc:  # noqa: BLE001
        return False, _host_redact_text(f"{type(exc).__name__}: {exc}")


def _host_read_node_report(report_path: str, returncode) -> dict:
    """有界、无链接跟随地读取 pytest 节点/阶段报告，并识别空收集/全跳/伪零。"""
    def _empty(err: str) -> dict:
        return {
            "available": False,
            "trust": "untrusted_same_privilege",
            "complete": False,
            "session_finished": False,
            "exitstatus": None,
            "collected": 0,
            "executed": 0,
            "passed": 0,
            "failed": 0,
            "skipped": 0,
            "errors": 0,
            "collection_errors": [],
            "nodes": [],
            "empty_collection": False,
            "all_skipped": False,
            "pseudo_zero": bool(returncode == 0),
            "error": err,
        }

    if not report_path or not os.path.exists(report_path):
        return _empty("node_report_missing")
    try:
        lst = os.lstat(report_path)
    except OSError:
        return _empty("node_report_stat_error")
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        return _empty("node_report_unsafe_file")
    if lst.st_size > _HOST_VERIFY_REPORT_LIMIT:
        return _empty("node_report_too_large")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(report_path, flags)
    except OSError:
        return _empty("node_report_open_error")
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            return _empty("node_report_unsafe_file")
        chunks = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > _HOST_VERIFY_REPORT_LIMIT:
                return _empty("node_report_too_large")
            chunks.append(chunk)
    except OSError:
        return _empty("node_report_read_error")
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    try:
        raw = json.loads(b"".join(chunks).decode("utf-8", "strict"))
    except Exception:  # noqa: BLE001
        return _empty("node_report_json_invalid")
    if not isinstance(raw, dict):
        return _empty("node_report_malformed")
    collected_raw = raw.get("collected")
    nodes_raw = raw.get("nodes")
    coll_errs_raw = raw.get("collection_errors")
    exitstatus = raw.get("exitstatus")
    session_finished = raw.get("session_finished")
    if (not isinstance(collected_raw, list) or not isinstance(nodes_raw, list)
            or not isinstance(coll_errs_raw, list) or not isinstance(session_finished, bool)
            or isinstance(exitstatus, bool) or not isinstance(exitstatus, int)):
        return _empty("node_report_malformed")
    if len(collected_raw) > _HOST_VERIFY_REPORT_MAX_NODES or len(nodes_raw) > _HOST_VERIFY_REPORT_MAX_NODES:
        return _empty("node_report_node_limit")
    if any(not isinstance(x, str) or not x for x in collected_raw):
        return _empty("node_report_malformed")

    by_id = {}
    for item in nodes_raw:
        if not isinstance(item, dict):
            return _empty("node_report_malformed")
        nid = item.get("nodeid")
        phases_in = item.get("phases")
        if not isinstance(nid, str) or not nid or not isinstance(phases_in, dict):
            return _empty("node_report_malformed")
        phases = {}
        for phase in ("setup", "call", "teardown"):
            val = phases_in.get(phase)
            if val is not None:
                if val not in ("passed", "failed", "skipped"):
                    return _empty("node_report_malformed")
                phases[phase] = val
        by_id[nid] = {"nodeid": nid, "phases": phases, "wasxfail": bool(item.get("wasxfail", False))}

    ordered_ids = list(dict.fromkeys([*collected_raw, *by_id.keys()]))
    parsed_nodes = []
    executed = 0
    passed = 0
    failed = 0
    skipped = 0
    errors = 0
    for nid in ordered_ids:
        entry = by_id.get(nid, {"nodeid": nid, "phases": {}, "wasxfail": False})
        phases = entry["phases"]
        if phases:
            executed += 1
        setup, call, teardown = phases.get("setup"), phases.get("call"), phases.get("teardown")
        if setup == "failed" or teardown == "failed":
            outcome = "error"
            errors += 1
        elif call == "failed":
            outcome = "failed"
            failed += 1
        elif setup == "skipped" or call == "skipped":
            outcome = "skipped"
            skipped += 1
        elif setup == "passed" and call == "passed" and teardown == "passed":
            outcome = "passed"
            passed += 1
        else:
            outcome = "incomplete"
        parsed_nodes.append({
            "nodeid": _host_redact_text(nid),
            "phases": dict(phases),
            "outcome": outcome,
            "wasxfail": bool(entry.get("wasxfail", False)),
        })

    collected_count = len(collected_raw)
    empty_collection = bool(collected_count == 0 or exitstatus == 5)
    all_skipped = bool(collected_count > 0 and skipped == collected_count and passed == 0 and failed == 0 and errors == 0)
    complete = bool(
        session_finished
        and exitstatus == returncode
        and collected_count > 0
        and executed == collected_count
        and not coll_errs_raw
        and all(n["outcome"] != "incomplete" for n in parsed_nodes)
    )
    pseudo_zero = bool(
        returncode == 0
        and (
            not complete
            or exitstatus != 0
            or passed == 0
            or failed > 0
            or errors > 0
            or all_skipped
        )
    )
    return _host_redact_obj({
        "available": True,
        "trust": "untrusted_same_privilege",
        "complete": complete,
        "session_finished": session_finished,
        "exitstatus": exitstatus,
        "collected": collected_count,
        "executed": executed,
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "errors": errors,
        "collection_errors": [_host_redact_text(x) for x in coll_errs_raw[:32]],
        "nodes": parsed_nodes,
        "empty_collection": empty_collection,
        "all_skipped": all_skipped,
        "pseudo_zero": pseudo_zero,
        "error": "",
    })


def _host_verify_spawn(scope, ctx, args):
    from . import sandbox
    problem = _host_runtime_problem(scope, ctx, args, stage="launch", initial=False)
    if problem is not None:
        status, reason = problem
        if status == "rejected":
            return _host_scope_reject_result(scope, reason, "launch")
        return _host_finish_scope(scope, status, reason, "launch")
    remaining = min(scope.timeout, scope.deadline_mono - time.monotonic(),
                    scope.deadline - time.time())
    if remaining <= 0:
        return _host_finish_scope(scope, "timeout", "deadline_expired", "launch")
    bootstrap, boot_err = _host_resource_bootstrap(scope.timeout)
    if boot_err or not bootstrap:
        return _host_scope_reject_result(scope, boot_err or "resource_limit_unavailable", "launch")
    if scope.sandbox_backend == "seatbelt" and not _host_seatbelt_probe():
        return _host_scope_reject_result(scope, "isolation_unavailable", "launch")
    problem = _host_runtime_problem(scope, ctx, args, stage="launch", initial=False)
    if problem is not None:
        status, reason = problem
        if status == "rejected":
            return _host_scope_reject_result(scope, reason, "launch")
        return _host_finish_scope(scope, status, reason, "launch")
    try:
        reservation = scope.budget_reserve()
    except Exception as exc:  # noqa: BLE001
        err = _host_redact_text(f"{type(exc).__name__}: {exc}")
        scope.emit("budget_reserve_error", error=err)
        return _host_finish_scope(scope, "error", "budget_reserve_error", "launch", error=err)
    if reservation is None:
        return _host_scope_reject_result(scope, "budget_reserve_denied", "launch")
    scope.budget_reservation = reservation
    problem = _host_runtime_problem(scope, ctx, args, stage="launch", initial=False, check_budget=False)
    if problem is not None:
        rel_ok, rel_err = _host_release_budget_reservation(scope)
        status, reason = problem
        if not rel_ok:
            scope.emit("budget_release_error", error=rel_err)
            return _host_finish_scope(scope, "error", "budget_release_error", "launch",
                                      error=rel_err, budget_release_error=rel_err)
        if status == "rejected":
            return _host_scope_reject_result(scope, reason, "launch")
        return _host_finish_scope(scope, status, reason, "launch")
    if _host_time_exceeded(scope):
        rel_ok, rel_err = _host_release_budget_reservation(scope)
        if not rel_ok:
            scope.emit("budget_release_error", error=rel_err)
            return _host_finish_scope(scope, "error", "budget_release_error", "launch",
                                      error=rel_err, budget_release_error=rel_err)
        return _host_finish_scope(scope, "timeout", "deadline_expired", "launch")

    interp_info = scope.interp_info or {}
    interp = interp_info.get("path")
    scratch = None
    if scope.sandbox_backend == "seatbelt":
        mount = scope.mount_spec
        sb_info = scope.seatbelt_info or {}
        exec_path = sb_info.get("path")
        if (not isinstance(mount, tuple) or len(mount) != 2 or not interp
                or not isinstance(exec_path, str) or not os.path.isabs(exec_path)):
            _host_release_budget_reservation(scope)
            return _host_scope_reject_result(scope, "mount_or_interpreter_missing", "launch")
        scratch, scratch_err = _host_create_scratch(scope.root)
        if scratch_err or not scratch:
            _host_release_budget_reservation(scope)
            return _host_scope_reject_result(scope, scratch_err or "scratch_create_failed", "launch")
        scope.scratch_dir = scratch["base"]
        policy_str, d_args = mount
        pytest_runner = _host_pytest_node_runner()
        cmd = [
            exec_path, "-p", policy_str, *d_args,
            f"-DSCRATCH_DIR={scratch['base']}", "--",
            interp, "-I", "-S", "-B", "-c", bootstrap,
            interp, "-B", "-c", pytest_runner, scratch["report"],
            *scope.argv[len(_HOST_VERIFY_PYTEST_PREFIX):],
        ]
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": scratch["home"],
            "TMPDIR": scratch["tmp"],
            "LANG": "C.UTF-8",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    else:
        mount = list(scope.mount_spec or ())
        bwrap_info = scope.bwrap_info or {}
        exec_path = bwrap_info.get("path")
        if not mount or not interp or not isinstance(exec_path, str) or not os.path.isabs(exec_path):
            _host_release_budget_reservation(scope)
            return _host_scope_reject_result(scope, "mount_or_interpreter_missing", "launch")
        cmd = ["bwrap", *mount[1:], interp, "-I", "-S", "-B", "-c", bootstrap, interp, *scope.argv]
        env = dict(sandbox.CLEAN_ENV)

    scope.command_launched = list(cmd)
    scope.spawn_attempted = True
    try:
        proc = subprocess.Popen(
            cmd,
            executable=exec_path,
            cwd=scope.root,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            shell=False,
            text=False,
            bufsize=0,
            close_fds=True,
            start_new_session=True,
        )
    except Exception as exc:  # noqa: BLE001
        if scratch is not None:
            _host_remove_scratch(scratch["base"])
            scope.scratch_dir = ""
        rel_ok, rel_err = _host_release_budget_reservation(scope)
        err = _host_redact_text(f"{type(exc).__name__}: {exc}")
        scope.emit("launch_error", error=err, budget_release_error=rel_err)
        status = "error" if rel_ok else "unverified"
        extra = {"error": err}
        if rel_err:
            extra["budget_release_error"] = rel_err
        return _host_finish_scope(scope, status, f"launch_error:{type(exc).__name__}", "launch", **extra)
    scope.spawned = True
    scope.pid = getattr(proc, "pid", None)
    scope.budget_charged = True
    cleanup_done = False
    scratch_cleaned = False
    reader = None
    sink = {}

    def _finalize_scratch():
        nonlocal scratch_cleaned
        if scratch is None or scratch_cleaned:
            return
        scratch_cleaned = True
        if scope.node_report is None:
            scope.node_report = _host_read_node_report(scratch["report"], scope.returncode)
        removed, rem_err = _host_remove_scratch(scratch["base"])
        scope.scratch_dir = ""
        if scope.cleanup is None:
            scope.cleanup = {"verified": False, "signal_sent": False, "returncode": scope.returncode,
                             "error": "", "target": "wrapper_process_group"}
        scope.cleanup["scratch_removed"] = bool(removed)
        if rem_err:
            scope.cleanup["scratch_error"] = rem_err
            scope.cleanup["error"] = _host_redact_text(
                (scope.cleanup.get("error", "") + f" scratch:{rem_err}").strip())
        if not removed:
            scope.cleanup["verified"] = False

    def _ensure_cleanup():
        nonlocal cleanup_done
        if not cleanup_done:
            cleanup_done = True
            if scope.cleanup is None:
                try:
                    scope.cleanup = _host_terminate_process_group(proc)
                except BaseException as exc:  # noqa: BLE001 — 清理异常只标未验，不重试
                    scope.cleanup = {"verified": False, "signal_sent": False, "returncode": None,
                                     "target": "wrapper_process_group",
                                     "error": _host_redact_text(f"{type(exc).__name__}: {exc}")}
                if scope.cleanup.get("returncode") is not None and scope.returncode is None:
                    scope.returncode = scope.cleanup["returncode"]
        _finalize_scratch()

    try:
        scope.emit("started", pid=scope.pid)
        try:
            reader = _host_start_output_reader(proc, sink)
            if reader is None:
                raise RuntimeError("output_reader_unavailable")
        except BaseException as exc:  # noqa: BLE001
            err = _host_redact_text(f"{type(exc).__name__}: {exc}")
            scope.read_error = _host_redact_text(f"output_reader_start:{type(exc).__name__}")
            scope.emit("reader_error", error=err, stage="started")
            _ensure_cleanup()
            status = "error" if (scope.cleanup or {}).get("verified") else "unverified"
            if not isinstance(exc, Exception):
                raise
            return _host_finish_scope(scope, status, "output_reader_error", "started",
                                      error=err, cleanup=scope.cleanup)
        end_mono = min(time.monotonic() + max(0.0, min(scope.timeout, remaining)),
                       scope.deadline_mono)
        outcome = "exited"
        reason = ""
        check_error = ""
        while True:
            try:
                code = proc.poll()
            except Exception as exc:  # noqa: BLE001
                outcome, reason, check_error = "error", "poll_error", _host_redact_text(str(exc))
                break
            if code is not None:
                scope.returncode = code
                break
            try:
                if bool(scope.cancel_check()):
                    outcome, reason = "cancelled", "cancelled"
                    break
            except Exception as exc:  # noqa: BLE001
                outcome, reason, check_error = "error", "cancel_check_error", _host_redact_text(str(exc))
                break
            try:
                if bool(scope.disconnect_check()):
                    outcome, reason = "cancelled", "disconnected"
                    break
            except Exception as exc:  # noqa: BLE001
                outcome, reason, check_error = "error", "disconnect_check_error", _host_redact_text(str(exc))
                break
            if _host_time_exceeded(scope) or time.monotonic() >= end_mono:
                outcome, reason = "timeout", "deadline_expired"
                break
            sleep_s = min(0.02, max(0.0, end_mono - time.monotonic()))
            if sleep_s > 0:
                time.sleep(sleep_s)
            else:
                time.sleep(0)
        if outcome == "exited":
            scope.cleanup = {"verified": True, "signal_sent": False, "returncode": scope.returncode,
                             "error": "", "target": "wrapper_process_direct_exit"}
            cleanup_done = True
            _finalize_scratch()
        else:
            _ensure_cleanup()
        if reader is not None:
            reader.join(timeout=1.5)
            if reader.is_alive():
                scope.read_error = "output_reader_alive"
        raw = b"".join(sink.get("chunks") or [])
        text = _host_redact_text(raw.decode("utf-8", "replace"))
        scope.output = text
        scope.output_truncated = bool(sink.get("truncated"))
        if sink.get("error"):
            scope.read_error = _host_redact_text(sink["error"])
        cleanup_ok = bool((scope.cleanup or {}).get("verified")) and not scope.read_error
        if outcome == "exited":
            if not cleanup_ok:
                return _host_finish_scope(scope, "unverified", scope.read_error or "cleanup_not_verified",
                                          "exit", cleanup=scope.cleanup)
            if scope.sandbox_backend == "seatbelt" and scope.returncode == 0:
                rep = scope.node_report or {}
                if rep.get("all_skipped"):
                    return _host_finish_scope(scope, "unverified", "all_skipped",
                                              "exit", cleanup=scope.cleanup)
                if rep.get("pseudo_zero") or not rep.get("complete"):
                    rep_reason = str(rep.get("error") or "pseudo_zero_or_incomplete_report")
                    return _host_finish_scope(scope, "unverified", rep_reason,
                                              "exit", cleanup=scope.cleanup)
            return _host_finish_scope(scope, "exited", "", "exit", cleanup=scope.cleanup)
        if outcome == "cancelled":
            if cleanup_ok:
                return _host_finish_scope(scope, "cancelled", reason, "running", cleanup=scope.cleanup)
            return _host_finish_scope(scope, "unverified", reason, "running", cleanup=scope.cleanup)
        if outcome == "timeout":
            if cleanup_ok:
                return _host_finish_scope(scope, "timeout", reason, "running", cleanup=scope.cleanup)
            return _host_finish_scope(scope, "unverified", reason, "running", cleanup=scope.cleanup)
        if cleanup_ok:
            return _host_finish_scope(scope, "error", reason, "running", error=check_error, cleanup=scope.cleanup)
        return _host_finish_scope(scope, "unverified", reason, "running", error=check_error, cleanup=scope.cleanup)
    except BaseException as exc:  # noqa: BLE001
        if not cleanup_done or not scratch_cleaned:
            try:
                _ensure_cleanup()
            except Exception as cexc:  # noqa: BLE001
                scope.cleanup = {"verified": False, "signal_sent": False, "returncode": None,
                                 "target": "wrapper_process_group",
                                 "error": _host_redact_text(f"{type(cexc).__name__}: {cexc}")}
        if reader is not None:
            try:
                reader.join(timeout=1.5)
                if reader.is_alive():
                    scope.read_error = "output_reader_alive"
            except Exception as jexc:  # noqa: BLE001
                scope.read_error = _host_redact_text(f"join:{type(jexc).__name__}: {jexc}")
        if not isinstance(exc, Exception):
            raise
        err = _host_redact_text(f"{type(exc).__name__}: {exc}")
        scope.emit("host_runtime_exception", error=err)
        status = "error" if (scope.cleanup or {}).get("verified") else "unverified"
        return _host_finish_scope(scope, status, "host_runtime_exception", "running",
                                  error=err, cleanup=scope.cleanup)


def _host_verify_execute(scope, ctx, args):
    from . import agent_tools
    ToolResult = agent_tools.ToolResult
    problem = _host_runtime_problem(scope, ctx, args, stage="approval", initial=False)
    if problem is not None:
        status, reason = problem
        if status == "rejected":
            return _host_scope_reject_result(scope, reason, "approval")
        return _host_finish_scope(scope, status, reason, "approval")

    preview, intent = _host_build_preview(scope, ctx)
    raw_box = {"value": None, "error": "", "calls": 0, "stop": None, "repeated": False}

    def wrapped_prompt(title, body, options, meta):
        # 只保留本次原始确认：去掉 session/edit 选项；meta 绑定附带完整请求资料。
        if raw_box["calls"] > 0:
            raw_box["repeated"] = True
            raw_box["error"] = "approval_callback_repeated"
            return "deny"
        stop = _host_wait_stop_problem(scope)
        if stop is not None:
            raw_box["stop"] = stop
            raw_box["error"] = stop[1]
            return "deny"
        safe_options = []
        for opt in options or []:
            if isinstance(opt, (tuple, list)) and len(opt) >= 2 and opt[0] not in ("session", "edit"):
                safe_options.append(opt)
        enriched_meta = dict(meta or {})
        enriched_meta.update({
            "op_type": "run_tests",
            "private_verify": True,
            "request_id": scope.request_id,
            "verify_request_id": scope.request_id,
            "binding": scope.public_binding(),
            "host_session_id": scope.binding.get("session_id", ""),
            "task_id": scope.binding.get("task_id", ""),
            "turn_id": scope.binding.get("turn_id", ""),
        })
        raw_box["calls"] += 1
        try:
            choice = scope.prompt_fn("私有自验执行确认", body, safe_options, enriched_meta)
        except BaseException as exc:  # noqa: BLE001 — 问询通道异常必须转为拒绝
            raw_box["error"] = _host_redact_text(f"{type(exc).__name__}: {exc}")
            return "deny"
        raw_box["value"] = choice
        return choice

    scope.emit("approval_requested", stage="approval")
    fresh = permission.PermissionState(
        session_allow=set(), aborted=False, accept_edits=False, policy_auto=False,
        rule="", prompt_fn=wrapped_prompt,
    )
    try:
        decision = permission.request_intent(intent, preview, fresh)
    except BaseException as exc:  # noqa: BLE001
        decision = permission.DENY
        raw_box["error"] = _host_redact_text(f"{type(exc).__name__}: {exc}")
    raw = raw_box["value"]
    if decision == permission.ABORT or raw == "abort":
        try:
            ctx.perm.aborted = True
        except Exception:  # noqa: BLE001
            pass
        scope.emit("rejected", stage="approval", reason="user_abort", spawned=False, returncode=None)
        rec = scope.receipt("rejected", "user_abort", "approval",
                            raw_approval=raw, approval_decision=str(decision),
                            approval_error=raw_box["error"], user_aborted=True)
        return ToolResult(False, _host_render_text(rec), data=rec)
    stop = raw_box.get("stop") or _host_wait_stop_problem(scope)
    if stop is not None:
        status, reason = stop
        if status == "rejected":
            return _host_scope_reject_result(scope, reason, "approval")
        return _host_finish_scope(scope, status, reason, "approval")
    if raw_box["error"] or raw_box["repeated"] or raw_box["calls"] != 1:
        if raw_box["repeated"] or "repeated" in str(raw_box.get("error", "")):
            reason = "approval_callback_repeated"
        else:
            reason = "approval_callback_error"
        scope.emit("rejected", stage="approval", reason=reason, spawned=False, returncode=None)
        rec = scope.receipt("rejected", reason, "approval",
                            raw_approval=raw, approval_decision=str(decision),
                            approval_error=raw_box["error"])
        return ToolResult(False, _host_render_text(rec), data=rec)
    if decision != permission.APPROVE or raw != "approve":
        if raw is None:
            reason = "approval_callback_not_invoked"
        elif raw == "session":
            reason = "session_approval_not_accepted"
        elif raw == "edit":
            reason = "edit_approval_not_accepted"
        elif raw != "approve" and str(raw).upper() == "APPROVE":
            reason = "approval_case_not_accepted"
        else:
            reason = "approval_not_original_approve"
        scope.emit("rejected", stage="approval", reason=reason, spawned=False, returncode=None)
        rec = scope.receipt("rejected", reason, "approval",
                            raw_approval=raw, approval_decision=str(decision),
                            approval_error=raw_box["error"])
        return ToolResult(False, _host_render_text(rec), data=rec)

    scope.emit("approved", stage="approval")
    problem = _host_runtime_problem(scope, ctx, args, stage="prelaunch", initial=False)
    if problem is not None:
        status, reason = problem
        if status == "rejected":
            return _host_scope_reject_result(scope, reason, "prelaunch")
        return _host_finish_scope(scope, status, reason, "prelaunch")
    return _host_verify_spawn(scope, ctx, args)


def _host_receipt_problem(scope, res, data: dict) -> str:
    if data.get("schema") != _HOST_VERIFY_SCHEMA:
        return "schema_mismatch"
    if data.get("request_id") != scope.request_id:
        return "request_id_mismatch"
    if data.get("policy") != scope.policy:
        return "policy_mismatch"
    expected_binding = _host_redact_obj(scope.public_binding())
    if data.get("binding") != expected_binding:
        return "binding_mismatch"
    status = data.get("status")
    if status not in ("rejected", "cancelled", "timeout", "error", "unverified", "exited"):
        return "status_invalid"
    if data.get("tests_verified") is not False or data.get("test_outcome") != "unverified":
        return "verification_claim_invalid"
    if data.get("test_start_verified") is not False or data.get("trusted_test_runs") != 0:
        return "verification_claim_invalid"
    expected_requested = {
        "interpreter": _host_redact_text(scope.interpreter),
        "argv": [_host_redact_text(x) for x in scope.argv],
    }
    if data.get("requested") != expected_requested:
        return "requested_mismatch"
    if "spawned" not in data or "wrapper_spawned" not in data:
        return "spawn_binding_invalid"
    if data.get("spawned") is not bool(scope.spawned):
        return "spawned_mismatch"
    if data.get("wrapper_spawned") is not bool(scope.spawned):
        return "spawn_binding_invalid"
    spawned = bool(data.get("spawned"))
    if spawned and data.get("pid") != scope.pid:
        return "pid_mismatch"
    if not spawned and (data.get("pid") is not None or data.get("returncode") is not None):
        return "spawn_binding_invalid"
    if spawned and scope.command_launched is None:
        return "command_unproven"
    expected_command = (_host_redact_obj(list(scope.command_launched)) if spawned else None)
    if data.get("command") != expected_command:
        return "command_mismatch"
    expected_executable = _host_redact_text(scope.sandbox_executable()) if spawned else ""
    if data.get("executable") != expected_executable:
        return "executable_mismatch"
    if data.get("returncode") != scope.returncode:
        return "returncode_mismatch"
    if data.get("exit_observed") is not (scope.returncode is not None):
        return "exit_observed_mismatch"
    if data.get("cleanup") != _host_redact_obj(scope.cleanup):
        return "cleanup_mismatch"
    if data.get("node_report") != _host_redact_obj(scope.node_report):
        return "node_report_mismatch"
    if data.get("output") != _host_redact_text(scope.output):
        return "output_mismatch"
    if data.get("output_truncated") is not bool(scope.output_truncated):
        return "output_mismatch"
    if data.get("read_error") != _host_redact_text(scope.read_error):
        return "read_error_mismatch"
    expected_audit = _host_redact_obj([dict(x) for x in scope.audit])
    if data.get("audit") != expected_audit:
        return "audit_mismatch"
    cleanup_verified = bool((data.get("cleanup") or {}).get("verified"))
    if status == "exited" and (not cleanup_verified or data.get("read_error")):
        return "exit_cleanup_invalid"
    if scope.sandbox_backend == "seatbelt" and status == "exited" and data.get("returncode") == 0:
        rep = data.get("node_report")
        if (not isinstance(rep, dict) or not rep.get("complete")
                or rep.get("all_skipped") or rep.get("pseudo_zero")
                or int(rep.get("passed") or 0) <= 0
                or not bool((data.get("cleanup") or {}).get("scratch_removed"))):
            return "node_report_exit_invalid"
    expected_ok = bool(status == "exited" and data.get("returncode") == 0
                       and cleanup_verified and not data.get("read_error"))
    if bool(getattr(res, "ok", False)) != expected_ok:
        return "terminal_ok_mismatch"
    return ""


def _host_finalize_dispatch(scope, res):
    """dispatch 未带回结构回执时（pre hook 否决/异常）补成可区分的失败类别。"""
    from . import agent_tools
    data = getattr(res, "data", None)
    if isinstance(data, dict):
        receipt_err = _host_receipt_problem(scope, res, data)
        if not receipt_err:
            return res
        return _host_finish_scope(scope, "unverified" if scope.spawned else "error",
                                  "receipt_provenance_invalid", "dispatch", receipt_error=receipt_err)
    text = _host_redact_text(str(getattr(res, "text", "") or ""))
    if not getattr(res, "ok", False) and not scope.spawned and "pre_tool_use hook 拒绝" in text:
        scope.emit("rejected", stage="prehook", reason="pre_tool_use_hook_denied",
                   spawned=False, returncode=None)
        rec = scope.receipt("rejected", "pre_tool_use_hook_denied", "prehook")
        return agent_tools.ToolResult(False, _host_render_text(rec), data=rec)
    status = "unverified" if scope.spawned else "error"
    reason = "dispatch_lost_receipt"
    scope.emit(status, stage="dispatch", reason=reason,
               spawned=bool(scope.spawned), returncode=scope.returncode)
    rec = scope.receipt(status, reason, "dispatch", error=text[:1000])
    return agent_tools.ToolResult(False, _host_render_text(rec), data=rec)


def _host_scope_peek():
    return _HOST_VERIFY_SCOPE.get()


def _host_scope_claim(scope, ctx):
    return scope.claim(ctx)


def host_execute_verified_tests(ctx, *, root, interpreter, argv, timeout, deadline,
                                budget=None, budget_check=None, budget_charge=None,
                                disconnect_check=None, audit=None):
    """可信宿主唯一入口：不注册模型工具，不接生产主循环，失败即零测试进程。"""
    from . import agent_tools
    ToolResult = agent_tools.ToolResult
    request_id = secrets.token_hex(16)
    audit_events = []
    audit_sink = audit if callable(audit) else None

    def early(status, reason, *, root_text="", interp_text="", argv_tuple=()):
        return _host_early_result(
            ToolResult, request_id, status, reason, "preflight", ctx=ctx,
            root=root_text, interpreter=interp_text, argv=argv_tuple,
            timeout=timeout, deadline=deadline, audit_events=audit_events,
            audit_sink=audit_sink,
        )

    if _HOST_VERIFY_SCOPE.get() is not None:
        return early("rejected", "host_verify_reentrant")
    if not isinstance(root, str) or not root.strip() or "\x00" in root or _host_has_control(root):
        return early("rejected", "root_invalid")
    if not os.path.isabs(root):
        return early("rejected", "root_not_absolute", root_text=root)
    try:
        root_real = str(Path(root).resolve())
    except (OSError, RuntimeError):
        return early("rejected", "root_resolve_error", root_text=root)
    if not os.path.isdir(root_real):
        return early("rejected", "root_missing", root_text=root_real)
    interp_info, interp_err = _host_interpreter_info(interpreter)
    if interp_err:
        return early("rejected", interp_err, root_text=root_real,
                     interp_text=str(interpreter) if isinstance(interpreter, str) else "")
    if isinstance(argv, (str, bytes, dict)):
        return early("rejected", "argv_invalid", root_text=root_real,
                     interp_text=interp_info["path"])
    try:
        argv_tuple = tuple(argv)
    except Exception:
        return early("rejected", "argv_invalid", root_text=root_real,
                     interp_text=interp_info["path"])
    if not argv_tuple:
        return early("rejected", "argv_empty", root_text=root_real, interp_text=interp_info["path"])
    if any(not isinstance(a, str) or "\x00" in a for a in argv_tuple):
        return early("rejected", "argv_invalid", root_text=root_real,
                     interp_text=interp_info["path"], argv_tuple=argv_tuple)
    template_ok, template_err = _host_validate_pytest_argv(argv_tuple)
    if not template_ok:
        return early("rejected", template_err, root_text=root_real,
                     interp_text=interp_info["path"], argv_tuple=argv_tuple)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        return early("rejected", "timeout_invalid", root_text=root_real,
                     interp_text=interp_info["path"], argv_tuple=argv_tuple)
    if isinstance(deadline, bool) or not isinstance(deadline, (int, float)) or not math.isfinite(deadline):
        return early("rejected", "deadline_invalid", root_text=root_real,
                     interp_text=interp_info["path"], argv_tuple=argv_tuple)
    deadline = float(deadline)
    timeout = float(timeout)
    if time.time() >= deadline:
        return early("timeout", "deadline_expired", root_text=root_real,
                     interp_text=interp_info["path"], argv_tuple=argv_tuple)
    if ctx is None or getattr(ctx, "perm", None) is None:
        return early("rejected", "context_or_permission_missing", root_text=root_real,
                     interp_text=interp_info["path"], argv_tuple=argv_tuple)
    prompt_fn = getattr(ctx.perm, "prompt_fn", None)
    if not callable(prompt_fn):
        return early("rejected", "remote_prompt_missing", root_text=root_real,
                     interp_text=interp_info["path"], argv_tuple=argv_tuple)
    cancel_check = getattr(ctx, "cancel_check", None)
    if not callable(cancel_check):
        return early("rejected", "cancel_check_missing", root_text=root_real,
                     interp_text=interp_info["path"], argv_tuple=argv_tuple)
    if disconnect_check is not None and not callable(disconnect_check):
        return early("rejected", "disconnect_check_missing", root_text=root_real,
                     interp_text=interp_info["path"], argv_tuple=argv_tuple)
    channel_gone = _host_channel_gone_check(prompt_fn)
    dcheck = _host_combine_disconnect(disconnect_check, channel_gone)
    if dcheck is None:
        return early("rejected", "disconnect_check_missing", root_text=root_real,
                     interp_text=interp_info["path"], argv_tuple=argv_tuple)
    wall_now = time.time()
    mono_now = time.monotonic()
    wall_remaining = deadline - wall_now
    if wall_remaining <= 0:
        return early("timeout", "deadline_expired", root_text=root_real,
                     interp_text=interp_info["path"], argv_tuple=argv_tuple)
    channel_timeout = _host_channel_timeout(prompt_fn)
    wait_limit = min(timeout, wall_remaining)
    if channel_timeout is not None:
        wait_limit = min(wait_limit, channel_timeout)
    if wait_limit <= 0 or not math.isfinite(wait_limit):
        return early("timeout", "deadline_expired", root_text=root_real,
                     interp_text=interp_info["path"], argv_tuple=argv_tuple)
    effective_deadline = wall_now + wait_limit
    effective_deadline_mono = mono_now + wait_limit

    bcheck = budget_check
    reserve_fn = None
    if budget is not None:
        exhausted = getattr(budget, "exhausted", None) or getattr(budget, "steps_exhausted", None)
        if not callable(exhausted):
            return early("rejected", "budget_invalid", root_text=root_real,
                         interp_text=interp_info["path"], argv_tuple=argv_tuple)
        if bcheck is None:
            def _derived_budget_check(fn=exhausted):
                return not bool(fn())
            bcheck = _derived_budget_check
        if budget_charge is None:
            reserve_fn = _host_turn_budget_reserve(budget)
            if reserve_fn is None:
                return early("rejected", "budget_atomic_reservation_unavailable", root_text=root_real,
                             interp_text=interp_info["path"], argv_tuple=argv_tuple)
        else:
            if not callable(budget_charge):
                return early("rejected", "budget_missing", root_text=root_real,
                             interp_text=interp_info["path"], argv_tuple=argv_tuple)
            reserve_fn = _host_custom_budget_reserve(budget_charge)
    elif not callable(bcheck) or not callable(budget_charge):
        return early("rejected", "budget_missing", root_text=root_real,
                     interp_text=interp_info["path"], argv_tuple=argv_tuple)
    else:
        reserve_fn = _host_custom_budget_reserve(budget_charge)
    if not callable(bcheck) or reserve_fn is None:
        return early("rejected", "budget_missing", root_text=root_real,
                     interp_text=interp_info["path"], argv_tuple=argv_tuple)

    active_token = object()
    busy = False
    with _HOST_VERIFY_ACTIVE_GUARD:
        if _HOST_VERIFY_ACTIVE:
            busy = True
        else:
            _HOST_VERIFY_ACTIVE.add(active_token)
    if busy:
        return early("rejected", "host_verify_busy", root_text=root_real,
                     interp_text=interp_info["path"], argv_tuple=argv_tuple)
    try:
        scope = _HostVerifyScope(
            ctx=ctx, request_id=request_id, root=root_real, interpreter=interp_info["path"],
            argv=argv_tuple, timeout=timeout, deadline=effective_deadline,
            deadline_mono=effective_deadline_mono, prompt_fn=prompt_fn,
            cancel_check=cancel_check, disconnect_check=dcheck, budget_check=bcheck,
            budget_reserve=reserve_fn, audit_sink=audit_sink,
        )
        token = _HOST_VERIFY_SCOPE.set(scope)
        try:
            res = agent_tools.dispatch_result("run_tests", scope.tool_args, ctx)
            res = _host_finalize_dispatch(scope, res)
            return res
        except Exception as exc:  # noqa: BLE001
            status = "unverified" if scope.spawned else "error"
            reason = f"host_exception:{type(exc).__name__}"
            err = _host_redact_text(str(exc)[:1000])
            scope.emit(status, stage="host", reason=reason,
                       spawned=bool(scope.spawned), returncode=scope.returncode)
            rec = scope.receipt(status, reason, "host", error=err)
            return ToolResult(False, _host_render_text(rec), data=rec)
        finally:
            scope.invalidate()
            _HOST_VERIFY_SCOPE.reset(token)
    finally:
        with _HOST_VERIFY_ACTIVE_GUARD:
            _HOST_VERIFY_ACTIVE.discard(active_token)
