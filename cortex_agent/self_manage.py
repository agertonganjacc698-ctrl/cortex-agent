"""Self-management helpers for install lifecycle tasks."""
from __future__ import annotations

import os
import math
import json
import shutil
import signal
import subprocess
import sys
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import http.client

from . import __version__, config, policy


def _run_dir() -> Path:
    return config.CORTEX_DIR / "run"


def _log_dir() -> Path:
    return config.CORTEX_DIR / "logs"


def _pid_file() -> Path:
    return _run_dir() / "cortex-agent.pid"


def _service_log_file() -> Path:
    return _log_dir() / "cortex-agent.log"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _service_python() -> str:
    """Interpreter for the background serve. On Windows prefer pythonw.exe (GUI
    subsystem → never allocates a console), so the embedded service doesn't show
    a black console window in the taskbar when launched by KLIEOP."""
    exe = sys.executable
    if os.name == "nt":
        pyw = Path(exe).with_name("pythonw.exe")
        if pyw.exists():
            return str(pyw)
    return exe


def _service_command(host: str = "127.0.0.1", port: int = 8765, allow_remote: bool = False) -> list[str]:
    cmd = [_service_python(), "-m", "cortex_agent.cli", "serve", "--host", host, "--port", str(int(port))]
    if allow_remote:
        cmd.append("--allow-remote")
    return cmd


def _is_local_host(host: str) -> bool:
    return host in ("127.0.0.1", "localhost", "::1")


def _pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        proc = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        return str(pid) in proc.stdout
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _pid_cmdline(pid: int) -> list[str]:
    if pid <= 0 or os.name == "nt":
        return []
    path = Path("/proc") / str(pid) / "cmdline"
    try:
        raw = path.read_bytes()
    except OSError:
        return []
    return [part.decode("utf-8", errors="replace") for part in raw.split(b"\0") if part]


def _discover_service_pid(port: int) -> int:
    """在 pidfile 之外，按"谁真的在跑这个 serve"找出 PID。

    **为什么必须有这条兜底**：service_stop 原本只认 pidfile，pidfile 不在或里面是
    个陈旧 PID 时直接 `return already_stopped=True` —— 可服务明明还在跑。这台机上
    实测就是这样：pidfile 里躺着一个早就死掉的 PID，health 却是通的，于是
    `cortex self service-stop` **谎报停止成功，旧进程原封不动**。KLIEOP 的升级流程
    正是先调它再启新进程，结果是"版本号更新了、跑的还是旧代码"，而且毫无报错。

    凡是不经 `self service-start` 拉起的 serve 都会命中这个坑：systemd 托管的、
    手动 `python -m cortex_agent.cli serve` 起的、以及 setsid 起的孤儿进程。

    只在 Linux 上按 /proc 扫（能拿到 cmdline 做精确匹配）；其它平台返回 0，
    交给原有的 pidfile 路径——宁可不动，也不能凭猜杀进程。
    """
    if os.name == "nt" or not Path("/proc").exists():
        return 0
    try:
        pids = [int(p) for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return 0
    me = os.getpid()
    for pid in pids:
        if pid == me:
            continue
        if _pid_matches_service(pid, port) and _pid_cmdline(pid):
            return pid
    return 0


def _pid_matches_service(pid: int, port: int | None = None) -> bool:
    parts = _pid_cmdline(pid)
    if not parts:
        proc_cmdline = Path("/proc") / str(pid) / "cmdline"
        if os.name != "nt" and Path("/proc").exists() and proc_cmdline.exists():
            return False
        return True
    names = {Path(part).name.lower() for part in parts[:2]}
    joined = " ".join(parts)
    is_cortex = "cortex_agent.cli" in joined or "cortex_agent" in joined or bool(names & {"cortex", "cortex.exe"})
    if not is_cortex or "serve" not in parts:
        return False
    if port is None:
        return True
    wanted = str(int(port))
    for idx, part in enumerate(parts):
        if part == "--port" and idx + 1 < len(parts):
            return parts[idx + 1] == wanted
        if part.startswith("--port="):
            return part.split("=", 1)[1] == wanted
    return wanted == "8765"


def _read_pid_meta() -> dict[str, Any]:
    path = _pid_file()
    if not path.exists():
        return {}
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return {}
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        try:
            return {"pid": int(raw)}
        except ValueError:
            return {}


def _write_pid_meta(meta: dict[str, Any]) -> None:
    _run_dir().mkdir(parents=True, exist_ok=True)
    _pid_file().write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")


def _probe_health(host: str = "127.0.0.1", port: int = 8765, timeout: float = 1.5,
                  *, api_token: str = "", ready: bool = False) -> dict[str, Any]:
    """Probe the configured local listener directly. Never proxy or follow redirects."""
    address = {"localhost": "127.0.0.1", "0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
    if address not in ("127.0.0.1", "::1") or not 1 <= port <= 65535:
        return {"ok": False, "error": "not_local_listener"}
    headers = {"Authorization": f"Bearer {api_token}"} if api_token else {}
    conn = http.client.HTTPConnection(address, port, timeout=timeout)
    try:
        conn.request("GET", "/health?ready=1" if ready else "/health", headers=headers)
        with conn.getresponse() as resp:
            if resp.status != 200:
                return {"ok": False, "error": f"http_{resp.status}", "reachable": True}
            data = json.loads(resp.read(1024 * 1024))
        if not isinstance(data, dict) or data.get("ok") is not True or data.get("name", "cortex-agent") != "cortex-agent":
            return {"ok": False, "error": "invalid_health", "reachable": True}
        if ready and "ready" in data and data.get("ready") is not True:
            return {"ok": False, "error": "not_ready", "reachable": True}
        if api_token and api_token in json.dumps(data, ensure_ascii=False):
            return {"ok": True}
        return data
    except ConnectionRefusedError:
        return {"ok": False, "error": "connection_refused"}
    except (OSError, ValueError, http.client.HTTPException):
        # A protocol error or timeout does not establish that the port is free.
        return {"ok": False, "error": "health_probe_failed", "reachable": True}
    finally:
        conn.close()


def service_log_tail(lines: int = 80) -> dict[str, Any]:
    path = _service_log_file()
    limit = max(1, min(int(lines or 80), 500))
    if not path.exists():
        return {"ok": True, "path": str(path), "lines": [], "text": ""}
    try:
        rows = path.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]
    except OSError as exc:
        return {"ok": False, "path": str(path), "lines": [], "text": "", "error": str(exc)}
    return {"ok": True, "path": str(path), "lines": rows, "text": "\n".join(rows)}


def service_status(host: str = "127.0.0.1", port: int = 8765, probe: bool = True, *,
                   api_token: str = "", timeout: float = 1.5, ready: bool = False) -> dict[str, Any]:
    meta = _read_pid_meta()
    pid = int(meta.get("pid") or 0)
    pid_process_running = _pid_running(pid) if pid else False
    wrong_port = bool(pid_process_running and str(meta.get("port", 8765)) != str(port))
    pid_matches_service = pid_process_running and not wrong_port and _pid_matches_service(pid, int(port))
    pid_running = bool(pid_process_running and pid_matches_service)
    if not probe:
        health = {"ok": False, "skipped": True}
    elif wrong_port:
        health = {"ok": False, "error": "pid_port_mismatch"}
    else:
        health = _probe_health(host, port, timeout=timeout, api_token=api_token, ready=ready)
    health_running = bool(health.get("ok"))
    running = bool(pid_running or health_running)
    stale_pid = bool(pid and not wrong_port and not pid_running and not health_running)
    return {
        "ok": True,
        "running": running,
        "pid": pid if pid else None,
        "pid_process_running": pid_process_running,
        "pid_matches_service": pid_matches_service,
        "pid_port_mismatch": wrong_port,
        "pid_running": pid_running,
        "health_running": health_running,
        "stale_pid": stale_pid,
        "host": host,
        "port": int(port),
        "base_url": f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}",
        "pid_file": str(_pid_file()),
        "log_file": str(_service_log_file()),
        "meta": meta,
        "health": health,
        "command": " ".join(_service_command(host, port, allow_remote=not _is_local_host(host))),
    }


def service_start(
    host: str = "127.0.0.1",
    port: int = 8765,
    allow_remote: bool = False,
    api_token: str = "",
    wait: bool = True,
    timeout: float = 10.0,
    *, from_http: bool = False,
) -> dict[str, Any]:
    host = host or "127.0.0.1"
    port = int(port)
    if not 1 <= port <= 65535:
        return {"ok": False, "error": "invalid_port"}
    if not _is_local_host(host) and not allow_remote:
        return {"ok": False, "error": "remote_bind_requires_allow_remote", "detail": "非 localhost 监听必须设置 allow_remote=True"}
    # A caller-provided token configures the new child. It must not be sent
    # to whoever is already listening on a caller-selected HTTP target.
    token = api_token or ("" if from_http else os.environ.get("CORTEX_API_TOKEN", ""))
    if not _is_local_host(host) and not token:
        return {"ok": False, "error": "remote_bind_requires_token", "detail": "非 localhost 监听必须配置 CORTEX_API_TOKEN"}

    if not math.isfinite(timeout) or timeout <= 0:
        return {"ok": False, "error": "invalid_timeout"}
    budget = float(timeout)
    deadline = time.monotonic() + budget
    current = service_status(host, port, api_token="" if from_http else token,
                             timeout=min(budget, 1.5), ready=True)
    health = current["health"]
    if current["pid_port_mismatch"] or (health.get("reachable") and not current["health_running"]):
        return {"ok": False, "error": health["error"], "service": current}
    if current["running"]:
        if wait and not current["health_running"]:
            return {"ok": False, "error": "service_not_ready", "service": current}
        return {"ok": True, "already_running": True, "service": current}
    if wait and health.get("error") == "not_local_listener":
        return {"ok": False, "error": "nonlocal_probe_requires_no_wait"}

    config.ensure_dirs()
    _run_dir().mkdir(parents=True, exist_ok=True)
    _log_dir().mkdir(parents=True, exist_ok=True)
    cmd = _service_command(host, port, allow_remote=allow_remote)
    env = os.environ.copy()
    env.pop("CORTEX_API_TOKEN", None)
    if token:
        env["CORTEX_API_TOKEN"] = token
    # 日志落文件 = stdout 不是控制台 = Windows 默认按系统代码页(GBK)编码，
    # 而日志通篇中文。子进程自己也会 force_utf8()，这里是第二道保险。
    env.setdefault("PYTHONUTF8", "1")
    log_path = _service_log_file()
    log_fh = log_path.open("ab")
    creationflags = 0
    start_new_session = os.name != "nt"
    if os.name == "nt":
        creationflags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            env=env,
            close_fds=os.name != "nt",
            start_new_session=start_new_session,
            creationflags=creationflags,
        )
    finally:
        log_fh.close()

    meta = {
        "pid": proc.pid,
        "host": host,
        "port": port,
        "started_at": _now(),
        "python": sys.executable,
        "command": " ".join(cmd),
        "api_token_configured": bool(token),
    }
    _write_pid_meta(meta)

    if not wait:
        return {"ok": True, "started": True, "pid": proc.pid, "service": service_status(host, port, probe=False)}

    last_health: dict[str, Any] = {}
    while (remaining := deadline - time.monotonic()) > 0:
        if proc.poll() is not None:
            return {"ok": False, "started": False, "pid": proc.pid,
                    "returncode": proc.returncode, "error": "process_exited"}
        last_health = _probe_health(host, port, timeout=min(1.0, remaining), api_token=token,
                                    ready=True)
        if last_health.get("ok") and proc.poll() is None:
            state = service_status(host, port, probe=False)
            state.update(health=last_health, health_running=True, running=True)
            return {"ok": True, "started": True, "pid": proc.pid, "service": state}
        if last_health.get("error") in ("http_401", "http_403"):
            return {"ok": False, "started": False, "pid": proc.pid, "error": last_health["error"]}
        time.sleep(max(0.0, min(0.25, deadline - time.monotonic())))
    return {"ok": False, "started": False, "pid": proc.pid,
            "error": "health_timeout", "health": last_health}


def service_stop(timeout: float = 10.0, force: bool = False, port: int = 8765, *,
                 api_token: str = "", host: str = "127.0.0.1") -> dict[str, Any]:
    # probe=True：**必须真探一下端口**。只看 pidfile 的话，pidfile 缺失或过期时会
    # 直接报"已停止"，而服务还在好好地跑（见 _discover_service_pid 的说明）。
    if not math.isfinite(timeout) or timeout <= 0:
        return {"ok": False, "error": "invalid_timeout"}
    deadline = time.monotonic() + timeout
    current = service_status(host, port, api_token=api_token, timeout=min(1.5, timeout))
    health = current["health"]
    if (current["pid_port_mismatch"] or health.get("error") == "not_local_listener"
            or (health.get("reachable") and not current["health_running"])):
        return {"ok": False, "error": health["error"], "service": current}
    pid = int(current.get("pid") or 0)
    discovered = 0
    if not pid or not current.get("pid_running"):
        # pidfile 不可信 → 按端口找真身。找不到、且健康检查也不通，才算真的停了。
        discovered = _discover_service_pid(int(port))
        if not discovered:
            if current.get("health_running"):
                return {"ok": False, "error": "service_running_but_pid_unknown",
                        "detail": f"{port} 端口仍在响应，但找不到对应进程，无法停止。"
                                  "请手动确认后停止（该端口的监听进程）。",
                        "service": current}
            try:
                _pid_file().unlink(missing_ok=True)
            except OSError:
                pass
            return {"ok": True, "already_stopped": True, "service": current}
        pid = discovered

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return {"ok": False, "error": "stop_timeout", "service": current}
    try:
        if os.name == "nt":
            cmd = ["taskkill", "/PID", str(pid), "/T"]
            if force:
                cmd.append("/F")
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  text=True, encoding="utf-8", errors="replace", timeout=remaining)
            stopped = proc.returncode == 0
        else:
            os.kill(pid, signal.SIGKILL if force else signal.SIGTERM)
            while _pid_running(pid) and (remaining := deadline - time.monotonic()) > 0:
                time.sleep(min(0.25, remaining))
            stopped = not _pid_running(pid)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "stop_timeout", "service": current}
    except OSError:
        return {"ok": False, "error": "stop_failed", "service": current}
    if not stopped:
        return {"ok": False, "stopped": False, "pid": pid, "error": "stop_failed", "service": current}
    try:
        if _read_pid_meta() == current["meta"]:
            _pid_file().unlink(missing_ok=True)
    except OSError:
        pass
    # 收尾也要真探端口：systemd 托管时进程被杀会立刻拉起新的，那**不是**失败——
    # 端口照样通，且跑的是新代码。这里如实报出来，让调用方自己判断。
    remaining = deadline - time.monotonic()
    after = service_status(host, port, api_token=api_token, probe=remaining > 0,
                           timeout=min(1.5, remaining))
    return {"ok": stopped, "stopped": stopped, "pid": pid,
            "discovered_pid": bool(discovered),
            "port_still_serving": bool(after.get("health_running")) if remaining > 0 else None,
            "service": after}


def autostart_files(host: str = "127.0.0.1", port: int = 8765) -> dict[str, Any]:
    host = host or "127.0.0.1"
    port = int(port or 8765)
    cmd = _service_command(host, port, allow_remote=not _is_local_host(host))
    if sys.platform == "darwin":
        target = Path.home() / "Library" / "LaunchAgents" / "com.cortex.agent.plist"
        content = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.cortex.agent</string>
  <key>ProgramArguments</key>
  <array>
{args}
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>{log}</string>
  <key>StandardErrorPath</key><string>{log}</string>
</dict>
</plist>
""".format(
            args="\n".join(f"    <string>{_xml_escape(part)}</string>" for part in cmd),
            log=_xml_escape(str(_service_log_file())),
        )
        enable_commands = [f"launchctl load -w {target}"]
        platform = "macos-launchd"
    elif os.name == "nt":
        target = config.CORTEX_DIR / "start-cortex-agent.ps1"
        content = " ".join(_powershell_quote(part) for part in cmd)
        enable_commands = [
            "schtasks /Create /TN cortex /SC ONLOGON /TR "
            + _powershell_quote(f"powershell -NoProfile -ExecutionPolicy Bypass -File {target}")
        ]
        platform = "windows-task-scheduler"
    else:
        target = Path.home() / ".config" / "systemd" / "user" / "cortex-agent.service"
        content = "\n".join([
            "[Unit]",
            "Description=cortex serve (local HTTP API)",
            "After=network.target",
            "",
            "[Service]",
            "Type=simple",
            # 从源码目录起时必须给 WorkingDirectory：`python -m cortex_agent.cli` 按
            # cwd 解析包，缺了它 systemd 会在 / 下找不到而直接启动失败。
            f"WorkingDirectory={Path(__file__).resolve().parent.parent}",
            # HOME 要显式给：配置、知识库、会话、密钥全在 ~/.cortex 下，systemd 不
            # 继承登录 shell 的环境，缺了它会静默用一套空配置（比启动失败更难查）。
            f"Environment=HOME={Path.home()}",
            "Environment=PYTHONUNBUFFERED=1",
            f"Environment=CORTEX_HOME={config.CORTEX_DIR}",
            "ExecStart=" + " ".join(cmd),
            # always 而不是 on-failure：升级流程会先把它 SIGTERM 掉（正常退出，
            # on-failure 不会拉回来），再由 systemd 用**新代码**重新拉起。
            "Restart=always",
            "RestartSec=3",
            "TimeoutStopSec=20",
            # 别跟着别人的 cgroup 一起死：从终端复用器（ttyd/tmux）里手动拉起过的
            # 实例，宿主一 OOM 就会被连坐带走。
            "OOMPolicy=continue",
            "",
            "[Install]",
            "WantedBy=default.target",
            "",
        ])
        enable_commands = ["systemctl --user daemon-reload", "systemctl --user enable --now cortex-agent.service"]
        platform = "linux-systemd-user"
    return {
        "ok": True,
        "platform": platform,
        "target": str(target),
        "content": content,
        "enable_commands": enable_commands,
    }


def write_autostart(host: str = "127.0.0.1", port: int = 8765) -> dict[str, Any]:
    plan = autostart_files(host, port)
    target = Path(str(plan["target"])).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(str(plan["content"]), encoding="utf-8")
    return {**plan, "written": True, "target": str(target)}


def _xml_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _powershell_quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def install_info() -> dict[str, Any]:
    exe = Path(sys.executable).resolve()
    prefix = Path(sys.prefix).resolve()
    cortex_dir = config.CORTEX_DIR.expanduser().resolve()
    method = "unknown"
    if "pipx" in str(prefix).lower() or os.environ.get("PIPX_HOME"):
        method = "pipx"
    elif str(prefix).startswith(str(cortex_dir / "runtime")):
        method = "cortex-runtime"
    elif (prefix / "pyvenv.cfg").exists():
        method = "venv"
    elif hasattr(sys, "base_prefix") and sys.prefix != sys.base_prefix:
        method = "venv"
    return {
        "version": __version__,
        "python": str(exe),
        "prefix": str(prefix),
        "method": method,
        "cortex_dir": str(cortex_dir),
        "cortex_bin": shutil.which("cortex") or "",
        "pipx": shutil.which("pipx") or "",
        "platform": sys.platform,
    }


def install_doctor(info: dict[str, Any] | None = None) -> dict[str, Any]:
    info = info or install_info()
    checks: list[dict[str, Any]] = []

    version_ok = sys.version_info >= (3, 9)
    checks.append({
        "name": "python",
        "status": "ok" if version_ok else "fail",
        "detail": f"{sys.version.split()[0]} at {info.get('python')}",
        "fix": "安装 Python 3.9+；Windows 安装时勾选 Add Python to PATH。" if not version_ok else "",
    })

    cortex_bin = info.get("cortex_bin") or ""
    checks.append({
        "name": "cortex command",
        "status": "ok" if cortex_bin else "warn",
        "detail": cortex_bin or "当前 shell 找不到 cortex",
        "fix": _path_fix(info) if not cortex_bin else "",
    })

    cortex_dir = Path(str(info.get("cortex_dir") or config.CORTEX_DIR)).expanduser()
    try:
        cortex_dir.mkdir(parents=True, exist_ok=True)
        probe = cortex_dir / ".write-test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        data_status, data_detail, data_fix = "ok", str(cortex_dir), ""
    except OSError as exc:
        data_status, data_detail, data_fix = "fail", f"{cortex_dir}: {exc}", "检查目录权限，或设置 CORTEX_HOME 到可写目录。"
    checks.append({"name": "data dir", "status": data_status, "detail": data_detail, "fix": data_fix})

    checks.append({
        "name": "install method",
        "status": "ok" if info.get("method") != "unknown" else "warn",
        "detail": str(info.get("method") or "unknown"),
        "fix": "建议使用一键安装脚本或 pipx，便于升级和卸载。" if info.get("method") == "unknown" else "",
    })

    optional = []
    for module, label, fix in [
        ("pandas", "pandas reports", "需要表格分析时安装：python -m pip install pandas openpyxl"),
        ("PIL", "image audit", "需要图片尺寸/格式分析时安装：python -m pip install pillow"),
    ]:
        try:
            __import__(module)
            optional.append({"name": label, "status": "ok", "detail": module, "fix": ""})
        except ImportError:
            optional.append({"name": label, "status": "warn", "detail": f"{module} not installed", "fix": fix})
    checks.extend(optional)

    from . import retrieval_embeddings
    emb = retrieval_embeddings.status()
    if emb["configured_backend"] == "hash":
        checks.append({
            "name": "retrieval embeddings",
            "status": "ok",
            "detail": f"default {emb['active_backend']} ({emb['vector_kind']})",
            "fix": "",
        })
    elif emb["semantic_enabled"]:
        checks.append({
            "name": "retrieval embeddings",
            "status": "ok",
            "detail": f"{emb['active_backend']} {emb['model']} ({emb['vector_kind']})",
            "fix": "",
        })
    else:
        checks.append({
            "name": "retrieval embeddings",
            "status": "warn",
            "detail": f"fallback to {emb['active_backend']}: {emb.get('fallback_reason') or 'not ready'}",
            "fix": emb.get("install_hint") or "运行 `cortex retrieval embeddings --backend hash` 使用默认本地索引。",
        })

    ok = all(c["status"] != "fail" for c in checks)
    return {"ok": ok, "info": info, "checks": checks, "next_steps": _doctor_next_steps(checks)}


def ops_bootstrap(host: str = "127.0.0.1", port: int = 8765) -> dict[str, Any]:
    """Return a local integration contract for KLIEOP installers/settings pages."""
    safe_host = host or "127.0.0.1"
    safe_port = int(port or 8765)
    base_url = f"http://{safe_host}:{safe_port}"
    info = install_info()
    doctor = install_doctor(info)
    return {
        "ok": bool(doctor.get("ok")),
        "name": "cortex-agent",
        "version": __version__,
        "mode": "local-http-plus-stdio-mcp",
        "install": {
            "linux_macos": "curl -fsSL https://raw.githubusercontent.com/agertonganjacc698-ctrl/cortex-agent/main/scripts/install.sh | bash",
            "windows": "iwr https://raw.githubusercontent.com/agertonganjacc698-ctrl/cortex-agent/main/scripts/install.ps1 -UseBasicParsing | iex",
            "offline": "下载 release 离线包后执行 bash install.sh 或 powershell -ExecutionPolicy Bypass -File .\\install.ps1",
        },
        "start": {
            "command": "cortex",
            "args": ["serve", "--host", safe_host, "--port", str(safe_port)],
            "local_default_auth_required": False,
            "remote_bind_requires": ["--allow-remote", "--api-token/CORTEX_API_TOKEN"],
        },
        "urls": {
            "base": base_url,
            "health": f"{base_url}/health",
            "manifest": f"{base_url}/v1/manifest",
            "openapi": f"{base_url}/v1/openapi.json",
            "system_status": f"{base_url}/v1/system/status",
            "system_doctor": f"{base_url}/v1/system/doctor",
            "service_status": f"{base_url}/v1/system/service/status",
            "service_logs": f"{base_url}/v1/system/service/logs",
        },
        "mcp": {
            "transport": "stdio",
            "command": "cortex",
            "args": ["mcp", "serve"],
            "read_only": True,
        },
        "startup_templates": _startup_templates(safe_host, safe_port),
        "service_management": {
            "status": "cortex self service-status",
            "start": f"cortex self service-start --host {safe_host} --port {safe_port}",
            "stop": "cortex self service-stop",
            "logs": "cortex self service-logs",
            "autostart": f"cortex self service-autostart --host {safe_host} --port {safe_port}",
            "pid_file": str(_pid_file()),
            "log_file": str(_service_log_file()),
        },
        "recommended_flow": [
            "安装 cortex-agent",
            "运行 cortex self doctor 检查 Python/PATH/数据目录/检索依赖",
            "运行 cortex retrieval sync 初始化或同步本地知识/记忆索引",
            f"启动本地服务：cortex serve --host {safe_host} --port {safe_port}",
            f"KLIEOP 读取 {base_url}/v1/manifest 和 /v1/openapi.json 自动发现能力",
        ],
        "info": info,
        "doctor": {
            "ok": bool(doctor.get("ok")),
            "checks": doctor.get("checks") or [],
            "next_steps": doctor.get("next_steps") or [],
        },
    }


def _startup_templates(host: str, port: int) -> dict[str, str]:
    command = f"cortex serve --host {host} --port {port}"
    return {
        "systemd_user": "\n".join([
            "[Unit]",
            "Description=cortex local API",
            "",
            "[Service]",
            "ExecStart=" + command,
            "Restart=on-failure",
            "RestartSec=3",
            "",
            "[Install]",
            "WantedBy=default.target",
        ]),
        "launchd_plist_hint": "ProgramArguments: cortex, serve, --host, "
        f"{host}, --port, {port}; KeepAlive=true; RunAtLoad=true",
        "windows_task": "powershell -NoProfile -WindowStyle Hidden -Command "
        f"\"cortex serve --host {host} --port {port}\"",
    }


def _path_fix(info: dict[str, Any]) -> str:
    # 入口所在的 bin 目录因安装方式而异：pipx 默认放 ~/.local/bin，
    # 离线 wheelhouse（cortex-runtime）放 ~/.cortex/bin。别一律指向 ~/.cortex/bin。
    if info.get("method") == "cortex-runtime":
        candidate = str(Path.home() / ".cortex" / "bin")
    else:
        candidate = str(Path.home() / ".local" / "bin")
    if sys.platform.startswith("win"):
        return f"重开 PowerShell（安装时已把该目录加入用户 PATH）；仍不可用时把 {candidate} 加入用户 PATH。"
    return f"重开终端，或先执行：export PATH=\"{candidate}:$PATH\""


def _doctor_next_steps(checks: list[dict[str, Any]]) -> list[str]:
    steps = []
    if any(c["status"] == "fail" for c in checks):
        steps.append("先处理 fail 项，再重新运行 `cortex self doctor`。")
    if any(c["name"] == "cortex command" and c["status"] != "ok" for c in checks):
        steps.append("修复 PATH 后重开终端，确认 `cortex --help` 能执行。")
    steps.append("首次使用运行 `cortex config` 选择模型并配置密钥。")
    steps.append("配置完成后运行 `cortex doctor` 或 `cortex chat` 验证。")
    return steps


def upgrade_plan(version: str = "latest", ref: str = "", method: str = "") -> dict[str, Any]:
    info = install_info()
    chosen = method or info["method"]
    commands: list[str] = []
    if chosen == "pipx":
        if version and version != "latest":
            commands.append(f"CORTEX_VERSION={version} curl -fsSL https://raw.githubusercontent.com/agertonganjacc698-ctrl/cortex-agent/main/scripts/install.sh | bash")
        elif ref:
            commands.append(f"CORTEX_REF={ref} curl -fsSL https://raw.githubusercontent.com/agertonganjacc698-ctrl/cortex-agent/main/scripts/install.sh | bash")
        else:
            commands.append("pipx upgrade cortex-agent")
            # pipx 的 extras 记在初装时的 spec 里，升级会保留；这里不重复注入。
    elif chosen == "cortex-runtime":
        commands.append("curl -fsSL https://raw.githubusercontent.com/agertonganjacc698-ctrl/cortex-agent/main/scripts/install.sh | bash")
    else:
        # 带 [feishu]：飞书接收端跟着 serve 跑，SDK 不在就悄悄不启动。
        # 升级时丢掉 extra，等于把一个本来在用的功能升没了。
        commands.append('python -m pip install --upgrade "cortex-agent[feishu]"')
    return {"action": "upgrade", "info": info, "method": chosen, "commands": commands}


def uninstall_plan(keep_data: bool = True, method: str = "") -> dict[str, Any]:
    info = install_info()
    chosen = method or info["method"]
    commands: list[str] = []
    if chosen == "pipx":
        commands.append("pipx uninstall cortex-agent")
    elif chosen == "cortex-runtime":
        commands.append("python -m pip uninstall -y cortex-agent")
    else:
        commands.append("python -m pip uninstall -y cortex-agent")
    manual_steps = []
    if chosen == "cortex-runtime":
        manual_steps.append(f"如需完全删除 runtime，请手动删除：{Path(info['cortex_dir']) / 'runtime'}")
        manual_steps.append(f"如需删除启动器，请手动删除：{Path.home() / '.local' / 'bin' / 'cortex'}")
    if not keep_data:
        manual_steps.append(f"用户数据不会自动删除；确认备份后可手动删除：{info['cortex_dir']}")
    return {
        "action": "uninstall",
        "info": info,
        "method": chosen,
        "keep_data": keep_data,
        "commands": commands,
        "manual_steps": manual_steps,
    }


def execute_plan(plan: dict[str, Any], timeout: int = 300) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    for command in plan.get("commands") or []:
        assessed = policy.assess_command(command)
        if not assessed.get("ok"):
            results.append({"command": command, "ok": False, "output": "\n".join(assessed.get("reasons") or [])})
            break
        shell = ["cmd", "/c", command] if os.name == "nt" else ["bash", "-c", command]
        proc = subprocess.run(
            shell,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        results.append({"command": command, "ok": proc.returncode == 0, "returncode": proc.returncode, "output": proc.stdout.strip()})
        if proc.returncode != 0:
            break
    return {"ok": all(r.get("ok") for r in results), "plan": plan, "results": results}


def backup(path: str | Path | None = None) -> Path:
    src = config.CORTEX_DIR.expanduser().resolve()
    out = Path(path).expanduser() if path else src / "backups" / f"cortex-backup-{__version__}.zip"
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        if not src.exists():
            return out
        for item in src.rglob("*"):
            if item == out or "backups" in item.relative_to(src).parts:
                continue
            if item.is_file():
                zf.write(item, item.relative_to(src).as_posix())
    return out


def render_status(info: dict[str, Any] | None = None) -> str:
    info = info or install_info()
    return "\n".join([
        "Cortex Self Status",
        "",
        f"- version: {info.get('version')}",
        f"- method: {info.get('method')}",
        f"- python: {info.get('python')}",
        f"- prefix: {info.get('prefix')}",
        f"- cortex_bin: {info.get('cortex_bin') or '-'}",
        f"- cortex_dir: {info.get('cortex_dir')}",
        f"- pipx: {info.get('pipx') or '-'}",
    ])


def render_doctor(data: dict[str, Any]) -> str:
    lines = [
        "Cortex Install Doctor",
        "",
        f"- ok: {data.get('ok')}",
        f"- platform: {(data.get('info') or {}).get('platform')}",
        f"- method: {(data.get('info') or {}).get('method')}",
    ]
    lines.extend(["", "Checks"])
    for check in data.get("checks") or []:
        fix = f" | fix: {check.get('fix')}" if check.get("fix") else ""
        lines.append(f"- {check.get('status')} {check.get('name')}: {check.get('detail')}{fix}")
    steps = data.get("next_steps") or []
    if steps:
        lines.extend(["", "Next Steps"])
        lines.extend(f"{i}. {step}" for i, step in enumerate(steps, start=1))
    return "\n".join(lines)


def render_ops_bootstrap(data: dict[str, Any] | None = None) -> str:
    data = data or ops_bootstrap()
    start = data.get("start") or {}
    urls = data.get("urls") or {}
    mcp = data.get("mcp") or {}
    lines = [
        "KLIEOP Bootstrap",
        "",
        f"- ok: {data.get('ok')}",
        f"- version: {data.get('version')}",
        f"- mode: {data.get('mode')}",
        f"- start: {start.get('command')} {' '.join(start.get('args') or [])}",
        f"- health: {urls.get('health')}",
        f"- manifest: {urls.get('manifest')}",
        f"- openapi: {urls.get('openapi')}",
        f"- mcp: {mcp.get('command')} {' '.join(mcp.get('args') or [])} ({mcp.get('transport')}, read_only={mcp.get('read_only')})",
    ]
    flow = data.get("recommended_flow") or []
    if flow:
        lines.extend(["", "Recommended Flow"])
        lines.extend(f"{i}. {step}" for i, step in enumerate(flow, start=1))
    templates = data.get("startup_templates") or {}
    if templates:
        lines.extend(["", "Startup Templates"])
        lines.append("- systemd_user: ~/.config/systemd/user/cortex-agent.service")
        lines.append("- launchd: use launchd_plist_hint in ~/Library/LaunchAgents/com.cortex.agent.plist")
        lines.append("- windows_task: use windows_task in Task Scheduler or PowerShell")
    return "\n".join(lines)


def render_plan(plan: dict[str, Any]) -> str:
    lines = [
        "Cortex Self Plan",
        "",
        f"- action: {plan.get('action')}",
        f"- method: {plan.get('method')}",
    ]
    if "keep_data" in plan:
        lines.append(f"- keep_data: {plan.get('keep_data')}")
    lines.append("")
    lines.append("Commands:")
    lines.extend(f"- {cmd}" for cmd in plan.get("commands") or [])
    manual = plan.get("manual_steps") or []
    if manual:
        lines.append("")
        lines.append("Manual steps:")
        lines.extend(f"- {step}" for step in manual)
    return "\n".join(lines)


def render_execution(result: dict[str, Any]) -> str:
    lines = ["Cortex Self Execution", "", f"- ok: {result.get('ok')}"]
    for row in result.get("results") or []:
        lines.append("")
        lines.append(f"$ {row.get('command')}")
        lines.append(f"ok={row.get('ok')} returncode={row.get('returncode', '-')}")
        if row.get("output"):
            lines.append(str(row["output"])[:2000])
    return "\n".join(lines)


def render_service_status(data: dict[str, Any] | None = None) -> str:
    data = data or service_status()
    health = data.get("health") if isinstance(data.get("health"), dict) else {}
    lines = [
        "cortex Service",
        "",
        f"- running: {data.get('running')}",
        f"- pid: {data.get('pid') or '-'}",
        f"- base_url: {data.get('base_url')}",
        f"- pid_file: {data.get('pid_file')}",
        f"- log_file: {data.get('log_file')}",
        f"- health: {health.get('ok')}",
    ]
    if data.get("stale_pid"):
        lines.append("- warning: stale pid file detected")
    if health.get("error"):
        lines.append(f"- health_error: {health.get('error')}")
    return "\n".join(lines)


def render_service_logs(data: dict[str, Any]) -> str:
    lines = ["cortex Service Logs", "", f"- path: {data.get('path')}"]
    if not data.get("ok"):
        lines.append(f"- error: {data.get('error')}")
        return "\n".join(lines)
    text = data.get("text") or ""
    if text:
        lines.extend(["", text])
    else:
        lines.append("- empty")
    return "\n".join(lines)


def render_autostart(data: dict[str, Any]) -> str:
    lines = [
        "cortex Autostart",
        "",
        f"- platform: {data.get('platform')}",
        f"- target: {data.get('target')}",
        f"- written: {data.get('written', False)}",
    ]
    commands = data.get("enable_commands") or []
    if commands:
        lines.extend(["", "Enable commands:"])
        lines.extend(f"- {cmd}" for cmd in commands)
    return "\n".join(lines)
