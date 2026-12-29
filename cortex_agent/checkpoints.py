"""按轮回退：对话回到某一轮之前，这之后工具改过的文件也恢复原样。

每轮第一次改某个文件之前，把它当时的样子存一份。回退时从后往前恢复；文件在那之后又被
别人（用户自己、别的程序）改过的，**不覆盖**，列成冲突让用户定。

不管的：shell 命令改的文件（没法知道它会改谁）、工作台里的数据（那边有自己的撤销/工单回滚）。
"""
from __future__ import annotations

import hashlib
import json
import shutil
import threading
import time
from pathlib import Path
from typing import Any

from . import config, sessions

_MAX_FILE = 20 * 1024 * 1024
_KEEP_TURNS = 60
ISOLATED_SID_PREFIX = "cortex_local_rewind_"
_ISOLATED_HEX = frozenset("0123456789abcdef")
_lock = threading.RLock()
_active_isolated: set[str] = set()


def is_isolated_sid(sid: str) -> bool:
    if not isinstance(sid, str) or not sid.startswith(ISOLATED_SID_PREFIX):
        return False
    tail = sid[len(ISOLATED_SID_PREFIX):]
    return len(tail) == 32 and all(ch in _ISOLATED_HEX for ch in tail)


def begin_isolated(sid: str) -> None:
    if is_isolated_sid(sid):
        with _lock:
            _active_isolated.add(sid)


def finish_isolated(sid: str | None) -> None:
    if not sid:
        return
    with _lock:
        _active_isolated.discard(str(sid))


def _isolated_busy(sid: str) -> bool:
    with _lock:
        return sid in _active_isolated


def _root(sid: str) -> Path:
    return config.CORTEX_DIR / "checkpoints" / sid


def _sha(p: Path) -> str:
    try:
        return hashlib.sha256(p.read_bytes()).hexdigest()
    except OSError:
        return ""


def _load(d: Path) -> dict[str, Any] | None:
    mp = d / "manifest.json"
    try:
        if mp.is_symlink() or not mp.is_file():
            return None
        resolved_d = d.resolve()
        resolved_mp = mp.resolve()
        if resolved_mp.parent != resolved_d or resolved_mp.name != "manifest.json":
            return None
        data = json.loads(mp.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and data else None
    except (OSError, ValueError, RuntimeError):
        return None


def _manifest_present(d: Path) -> bool:
    mp = d / "manifest.json"
    try:
        return mp.is_symlink() or mp.exists()
    except OSError:
        return True


def _save(d: Path, data: dict[str, Any]) -> None:
    tmp = d / "manifest.json.tmp"
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(d / "manifest.json")


def _clean_root(value: Any) -> Path | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        root = Path(value)
        if not root.is_absolute() or not root.is_dir():
            return None
        canonical = root.resolve()
        return canonical if canonical == root else None
    except (OSError, RuntimeError, ValueError):
        return None


def _resolve_inside(raw: Path, root: Path) -> Path | None:
    try:
        if not raw.is_absolute():
            raw = root / raw
        target = raw.resolve()
        if target == root or not target.is_relative_to(root):
            return None
        return target
    except (OSError, RuntimeError, ValueError):
        return None


def _stored_target(path: Any, root: Path | None) -> Path | None:
    try:
        target = Path(str(path))
        if not target.is_absolute():
            return None
        if root is not None and (target == root or not target.is_relative_to(root)):
            return None
        if target.resolve() != target:
            return None
        return target
    except (OSError, RuntimeError, ValueError):
        return None


def _valid_blob(d: Path, name: Any) -> Path | None:
    if not isinstance(name, str) or not name or Path(name).name != name:
        return None
    blob = d / name
    try:
        if blob.parent != d or blob.is_symlink() or not blob.is_file():
            return None
        resolved_d = d.resolve()
        resolved_blob = blob.resolve()
        if resolved_blob.parent != resolved_d or resolved_blob.name != name:
            return None
        return blob
    except (OSError, RuntimeError, ValueError):
        return None


_BLOB_DIGITS = frozenset("0123456789")
_SHA_HEX = frozenset("0123456789abcdef")
_RESERVED_KEYS = ("isolated", "sid", "root", "prompt")


def _valid_blob_name(name: str) -> bool:
    if not name.endswith(".bin"):
        return False
    stem = name[:-4]
    return len(stem) >= 4 and all(ch in _BLOB_DIGITS for ch in stem)


def _valid_after(value: Any) -> bool:
    if value is None:
        return True
    if not isinstance(value, str):
        return False
    return value == "" or (len(value) == 64 and all(ch in _SHA_HEX for ch in value))


def _valid_files(d: Path, files: Any, root: Path | None) -> dict[str, Any] | None:
    if not isinstance(files, dict) or not files:
        return None
    for path, rec in files.items():
        if not isinstance(path, str) or not path or _stored_target(path, root) is None:
            return None
        if not isinstance(rec, dict):
            return None
        existed = rec.get("existed")
        if type(existed) is not bool:
            return None
        if "blob" not in rec or not isinstance(rec["blob"], str):
            return None
        if "after" not in rec or not _valid_after(rec["after"]):
            return None
        skipped = rec.get("skipped")
        if "skipped" in rec and (not isinstance(skipped, str) or not skipped
                                 or not existed):
            return None
        blob = rec["blob"]
        if existed and not skipped:
            if not _valid_blob_name(blob) or _valid_blob(d, blob) is None:
                return None
        elif blob != "":
            return None
    return files


def _valid_normal_data(d: Path, data: Any) -> dict[str, Any] | None:
    if not isinstance(data, dict) or not data:
        return None
    if any(key in data for key in _RESERVED_KEYS):
        return None
    if _valid_files(d, data.get("files"), None) is None:
        return None
    return data


def _range_turn_data(sid: str, turn: int, *, strict: bool
                     ) -> tuple[list[tuple[Path, dict[str, Any]]], Path | None]:
    file_maps: list[tuple[Path, dict[str, Any]]] = []
    for n, d in _turn_dirs(sid):
        if n < turn:
            continue
        data = _load(d)
        valid = _valid_normal_data(d, data) if data is not None else None
        if valid is None:
            if strict:
                return [], d
            raw_files = None
            if isinstance(data, dict) and not any(key in data for key in _RESERVED_KEYS):
                raw_files = data.get("files")
            file_maps.append((d, raw_files if isinstance(raw_files, dict) else {}))
            continue
        file_maps.append((d, valid["files"]))
    return file_maps, None


def _isolated_ctx(ctx: Any) -> dict[str, str] | None:
    if not getattr(ctx, "checkpoint_isolated", False):
        return None
    sid = str(getattr(ctx, "session_id", "") or "")
    if not is_isolated_sid(sid):
        return None
    if getattr(ctx, "checkpoint_turn", None) != 0:
        return None
    root = str(getattr(ctx, "checkpoint_root", "") or "")
    prompt = getattr(ctx, "checkpoint_prompt", None)
    if not root or not isinstance(prompt, str):
        return None
    try:
        if not Path(root).is_absolute():
            return None
    except (OSError, ValueError):
        return None
    return {"sid": sid, "root": root, "prompt": prompt}


def _valid_isolated_data(sid: str, data: Any, d: Path) -> dict[str, Any] | None:
    if not is_isolated_sid(sid) or not isinstance(data, dict):
        return None
    if data.get("isolated") is not True or data.get("sid") != sid:
        return None
    root_raw = data.get("root")
    prompt = data.get("prompt")
    if not isinstance(root_raw, str) or not root_raw or not isinstance(prompt, str):
        return None
    root = _clean_root(root_raw)
    if root is None or str(root) != root_raw:
        return None
    files = _valid_files(d, data.get("files"), root)
    if files is None:
        return None
    return {"root": root, "prompt": prompt, "files": files}


def _isolated_state(sid: str) -> tuple[str | None, dict[str, Any] | None]:
    if not is_isolated_sid(sid):
        return "reserved", None
    with _lock:
        if _isolated_busy(sid):
            return "busy", None
        if sessions.load(sid):
            return "reserved", None
        dirs = _turn_dirs(sid)
        if len(dirs) != 1 or dirs[0][0] != 0:
            return "missing", None
        d = dirs[0][1]
        data = _load(d)
        info = _valid_isolated_data(sid, data, d)
        if info is None:
            return "missing", None
        return None, {"dir": d, **info}


def isolated_lookup(sid: str) -> tuple[str | None, dict[str, str] | None]:
    problem, info = _isolated_state(sid)
    if problem is not None:
        return problem, None
    return None, {"root": str(info["root"]), "prompt": info["prompt"]}


def _context_turn_dir(ctx: Any) -> tuple[str, Path] | None:
    sid = getattr(ctx, "session_id", "") or ""
    turn = getattr(ctx, "checkpoint_turn", None)
    if not sid or turn is None or not sessions.is_safe_id(sid):
        return None
    if is_isolated_sid(sid):
        if _isolated_ctx(ctx) is None:
            return None
        return str(sid), _root(str(sid)) / "000000"
    return str(sid), _root(sid) / f"{int(turn):06d}"


def capture(ctx: Any, path: str | Path) -> None:
    """改文件之前调一次。失败绝不能挡住写入本身。"""
    target = _context_turn_dir(ctx)
    if target is None:
        return
    sid, d = target
    meta = _isolated_ctx(ctx)
    try:
        with _lock:
            raw = Path(path).expanduser()
            if is_isolated_sid(sid):
                if meta is None:
                    return
                root = _clean_root(meta["root"])
                if root is None or str(root) != meta["root"]:
                    return
                p = _resolve_inside(raw, root)
                if p is None:
                    return
            else:
                p = raw.resolve()
            existed_dir = d.exists()
            d.mkdir(parents=True, exist_ok=True)
            data = _load(d)
            if data is None:
                if existed_dir or _manifest_present(d):
                    return
                data = {}
            if is_isolated_sid(sid):
                if data:
                    info = _valid_isolated_data(sid, data, d)
                    if (info is None or str(info["root"]) != meta["root"]
                            or info["prompt"] != meta["prompt"]):
                        return
                else:
                    data = {"isolated": True, "sid": sid, "root": meta["root"],
                            "prompt": meta["prompt"]}
            elif data and _valid_normal_data(d, data) is None:
                return
            files = data.setdefault("files", {})
            if str(p) in files:
                return
            rec: dict[str, Any] = {"existed": p.is_file(), "blob": "", "after": None}
            if p.is_file():
                if p.stat().st_size > _MAX_FILE:
                    rec["skipped"] = "文件超过 20MB，没有备份"
                else:
                    blob = f"{len(files):04d}.bin"
                    shutil.copyfile(p, d / blob)
                    rec["blob"] = blob
            data.setdefault("ts", time.time())
            files[str(p)] = rec
            _save(d, data)
            _prune(sid)
    except OSError:
        pass


def committed(ctx: Any, path: str | Path) -> None:
    """写完之后记下结果的指纹，回退时据此判断"之后有没有被别人动过"。"""
    target = _context_turn_dir(ctx)
    if target is None:
        return
    sid, d = target
    meta = _isolated_ctx(ctx)
    try:
        with _lock:
            raw = Path(path).expanduser()
            if is_isolated_sid(sid):
                if meta is None:
                    return
                root = _clean_root(meta["root"])
                if root is None or str(root) != meta["root"]:
                    return
                p = _resolve_inside(raw, root)
                if p is None:
                    return
            else:
                p = raw.resolve()
            data = _load(d)
            if data is None:
                return
            if is_isolated_sid(sid):
                info = _valid_isolated_data(sid, data, d)
                if (info is None or str(info["root"]) != meta["root"]
                        or info["prompt"] != meta["prompt"]):
                    return
            elif _valid_normal_data(d, data) is None:
                return
            rec = data["files"].get(str(p))
            if isinstance(rec, dict):
                rec["after"] = _sha(p)
                _save(d, data)
    except OSError:
        pass


def _turn_dirs(sid: str) -> list[tuple[int, Path]]:
    r = _root(sid)
    if not r.is_dir():
        return []
    return sorted((int(x.name), x) for x in r.iterdir()
                  if x.is_dir() and not x.is_symlink() and x.name.isdigit())


def _prune(sid: str) -> None:
    for _, d in _turn_dirs(sid)[:-_KEEP_TURNS]:
        shutil.rmtree(d, ignore_errors=True)


def forget(sid: str) -> None:
    if sessions.is_safe_id(sid):
        shutil.rmtree(_root(sid), ignore_errors=True)


def _make_plan(file_maps: list[tuple[Path, dict[str, Any]]],
               root: Path | None) -> dict[str, Any]:
    first: dict[str, tuple[Path, dict]] = {}
    last: dict[str, dict] = {}
    for d, files in file_maps:
        if not isinstance(files, dict):
            continue
        for path, rec in files.items():
            if not isinstance(path, str) or not isinstance(rec, dict):
                continue
            if rec.get("after") is None:
                return _bad_plan("检查点文件修改尚未确认，没有回退")
            first.setdefault(path, (d, rec))
            last[path] = rec
    restore, conflicts, skipped = [], [], []
    for path, (_, rec) in first.items():
        target = _stored_target(path, root)
        if target is None:
            reason = ("路径不在隔离工作区内或已变化" if root is not None
                      else "路径已失效或发生变化")
            conflicts.append({"path": path, "reason": reason})
        elif rec.get("skipped"):
            skipped.append({"path": path, "reason": rec["skipped"]})
        elif _sha(target) != last[path]["after"]:
            conflicts.append({"path": path, "reason": "这之后又被改过"})
        else:
            restore.append({"path": path, "action": "恢复" if rec.get("existed") else "删除"})
    return {"restore": restore, "conflicts": conflicts, "skipped": skipped, "_first": first}


def _bad_plan(detail: str, error: str = "checkpoint_corrupt") -> dict[str, Any]:
    return {"ok": False, "error": error, "detail": detail,
            "restore": [], "conflicts": [], "skipped": [], "_first": {}}


def plan(sid: str, turn: int) -> dict[str, Any]:
    """回到第 turn 轮**之前**会发生什么（不动手）。"""
    with _lock:
        if is_isolated_sid(sid):
            if turn != 0:
                return {"restore": [], "conflicts": [], "skipped": [], "_first": {}}
            problem, info = _isolated_state(sid)
            if problem is not None:
                if problem == "missing" and _turn_dirs(sid):
                    return _bad_plan("检查点清单缺失或损坏，没有回退")
                return {"restore": [], "conflicts": [], "skipped": [], "_first": {}}
            p = _make_plan([(info["dir"], info["files"])], info["root"])
            p["prompt"] = info["prompt"]
            return p
        if not isinstance(sid, str) or not sessions.is_safe_id(sid):
            return _bad_plan("没有这条会话", "session_not_found")
        file_maps, bad = _range_turn_data(sid, turn, strict=True)
        if bad is not None:
            return _bad_plan("检查点清单缺失或损坏，没有回退")
        return _make_plan(file_maps, None)


def _rewind_files(plan_data: dict[str, Any], *, files: bool, force: bool,
                  root: Path | None) -> tuple[list[str], dict[str, Any] | None]:
    if not files:
        return [], None
    if plan_data.get("ok") is False:
        return [], {key: value for key, value in plan_data.items() if key != "_first"}
    if plan_data["conflicts"] and not force:
        return [], {"ok": False, "error": "conflict", "detail": "有文件在那之后又被改过，没有回退",
                    "conflicts": plan_data["conflicts"]}
    if plan_data["skipped"]:
        return [], {"ok": False, "error": "restore_failed", "detail": "有文件没有备份，没有回退",
                    "restored": [], "failed": [], "skipped": plan_data["skipped"]}
    todo = list(plan_data["restore"]) + (list(plan_data["conflicts"]) if force else [])
    prepared: list[tuple[str, Path, dict[str, Any], Path | None]] = []
    problems: list[dict[str, str]] = []
    for item in todo:
        path = item["path"]
        d, rec = plan_data["_first"][path]
        target = _stored_target(path, root)
        if target is None:
            reason = ("路径不在隔离工作区内或已变化" if root is not None
                      else "路径已失效或发生变化")
            problems.append({"path": path, "reason": reason})
            continue
        if target.is_dir():
            problems.append({"path": path, "reason": "目标路径不是普通文件"})
            continue
        blob: Path | None = None
        if rec.get("existed"):
            blob = _valid_blob(d, rec.get("blob"))
            if blob is None:
                problems.append({"path": path, "reason": "备份文件缺失或不安全"})
                continue
        prepared.append((path, target, rec, blob))
    if problems:
        return [], {"ok": False, "error": "restore_failed",
                    "detail": "有文件无法安全恢复，没有修改任何文件",
                    "restored": [], "failed": problems,
                    "skipped": plan_data["skipped"]}
    done: list[str] = []
    failed: list[dict[str, str]] = []
    for path, target, rec, blob in prepared:
        try:
            if not rec.get("existed"):
                target.unlink(missing_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(blob, target)
            done.append(path)
        except OSError as exc:
            failed.append({"path": path, "reason": str(exc)})
    if failed:
        return done, {"ok": False, "error": "restore_failed",
                      "detail": "有文件没能恢复，备份和会话都还在",
                      "restored": done, "failed": failed,
                      "skipped": plan_data["skipped"]}
    return done, None


def _rewind_isolated(sid: str, turn: int, *, files: bool, force: bool) -> dict[str, Any]:
    with _lock:
        problem, info = _isolated_state(sid)
        if problem == "busy":
            return {"ok": False, "error": "busy", "detail": "这条会话正在跑，先停下再回退。"}
        if problem is not None:
            return {"ok": False, "error": "session_not_found", "detail": "没有这条会话"}
        if turn != 0:
            return {"ok": False, "error": "bad_turn", "detail": "没有这一轮"}
        p = _make_plan([(info["dir"], info["files"])], info["root"])
        prompt = info["prompt"]
        done, err = _rewind_files(p, files=files, force=force, root=info["root"])
        if err is not None:
            if err.get("error") != "conflict":
                err.update({"session_id": sid, "turn": turn, "prompt": prompt})
            return err
        for _, d in _turn_dirs(sid):
            shutil.rmtree(d, ignore_errors=True)
        return {"ok": True, "session_id": sid, "turn": turn, "prompt": prompt,
                "removed_messages": 0, "restored": done, "failed": [],
                "skipped": p["skipped"]}


def rewind(sid: str, turn: int, *, files: bool = True, force: bool = False) -> dict[str, Any]:
    """回到第 turn 轮（从 0 数的真实用户轮）之前。返回恢复了什么、那一轮的原话。"""
    from . import transcript
    with _lock:
        if is_isolated_sid(sid):
            return _rewind_isolated(sid, turn, files=files, force=force)
        if not isinstance(sid, str) or not sessions.is_safe_id(sid):
            return {"ok": False, "error": "session_not_found", "detail": "没有这条会话"}
        saved = sessions.load(sid)
        if not saved:
            return {"ok": False, "error": "session_not_found", "detail": "没有这条会话"}
        msgs = list(saved.get("messages") or [])
        idx = [i for i, m in enumerate(msgs)
               if m.get("role") == "user" and not transcript.is_injected_user_message(m.get("content"))]
        if not 0 <= turn < len(idx):
            return {"ok": False, "error": "bad_turn", "detail": "没有这一轮"}
        prompt = transcript._text_of(transcript._cut_turn_context(msgs[idx[turn]].get("content")))
        file_maps, bad = _range_turn_data(sid, turn, strict=files)
        if bad is not None:
            return {"ok": False, "error": "checkpoint_corrupt",
                    "detail": "检查点清单缺失或损坏，没有回退",
                    "session_id": sid, "turn": turn, "prompt": prompt,
                    "restored": [], "failed": [], "skipped": []}
        p = _make_plan(file_maps, None)
        done, err = _rewind_files(p, files=files, force=force, root=None)
        if err is not None:
            if err.get("error") != "conflict":
                err.update({"session_id": sid, "turn": turn, "prompt": prompt})
            return err
        dropped = msgs[idx[turn]:]
        calls = {tc.get("id") for m in dropped for tc in (m.get("tool_calls") or [])}
        sessions.truncate(sid, idx[turn], turn, calls)
        for n, d in _turn_dirs(sid):
            if n >= turn:
                shutil.rmtree(d, ignore_errors=True)
        return {"ok": True, "session_id": sid, "turn": turn, "prompt": prompt,
                "removed_messages": len(dropped), "restored": done, "failed": [],
                "skipped": p["skipped"]}
