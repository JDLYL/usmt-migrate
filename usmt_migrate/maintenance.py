"""历史任务目录清理（防误删校验）与脱敏诊断包导出。

安全原则：
* 清理操作只允许作用于 ``<work_root>/runs/<直接子目录>``，拒绝根目录、跨级目录、符号链接/目录联接。
* ``mode="store_only"`` 只删除 ``run_dir/store``（USMT 暂存包），保留回滚备份 ``rollback/``、日志与报告。
* ``mode="full"`` 删除整个任务目录（含回滚备份），由 GUI 明确列清单并二次确认后调用。
* 诊断包只收集报告、JSON 元数据与文本日志（不收集用户文件、NTUSER.DAT、暂存包内容），
  打包前替换 SID、域/账户名、用户配置文件路径、计算机名。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
import zipfile
from pathlib import Path

from . import APP_VERSION, usmt_engine, winutil
from .errors import MigrateError

_MAX_LOG_CHARS = 10 * 1024 * 1024  # 单日志文件最大保留字符数（超出时保留头 4MB + 尾 6MB）


def validate_run_dir(work_root: str | Path, run_dir: str | Path) -> Path:
    """校验目标目录确为 ``<work_root>/runs`` 的直接子目录且非链接/联接，返回解析后 Path。"""
    runs_root = Path(work_root).resolve() / "runs"
    run_p = Path(run_dir).resolve()
    if run_p.parent != runs_root or run_p.name in ("", ".", "..") or run_p == runs_root:
        raise MigrateError(f"拒绝操作非历史任务目录（必须位于 {runs_root} 下）：{run_dir}")
    if not run_p.exists() or not run_p.is_dir():
        raise MigrateError(f"任务目录不存在：{run_p}")
    raw_p = Path(run_dir)
    if raw_p.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(str(raw_p))):
        raise MigrateError(f"拒绝清理链接/目录联接路径：{run_dir}")
    return run_p


def _dir_size(path: Path) -> int:
    if not path.is_dir():
        return 0
    total = 0
    stack = [path]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        st = entry.stat(follow_symlinks=False)
                        if getattr(st, "st_file_attributes", 0) & 0x400 and entry.is_dir(follow_symlinks=False):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        else:
                            total += int(st.st_size or 0)
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def run_storage_summary(work_root: str | Path, run_dir: str | Path) -> dict:
    run_p = validate_run_dir(work_root, run_dir)
    store_p = run_p / "store"
    rb_p = run_p / "rollback"
    store_sz = _dir_size(store_p)
    rb_sz = _dir_size(rb_p)
    total_sz = _dir_size(run_p)
    return {
        "run_dir": str(run_p),
        "store_size": store_sz,
        "rollback_size": rb_sz,
        "total_size": total_sz,
        "store_exists": store_p.is_dir(),
        "has_rollback": (rb_p / "rollback.json").is_file(),
    }


def _cleanup_last_run_ref(work_root: str | Path, run_p: Path) -> None:
    lr = Path(work_root) / "last_run.json"
    if not lr.is_file():
        return
    try:
        data = json.loads(lr.read_text(encoding="utf-8"))
        ref = str(data.get("run_dir") or data.get("dir") or "")
        if ref and Path(ref).resolve() == run_p:
            lr.unlink()
    except Exception:
        pass


def cleanup_run(work_root: str | Path, run_dir: str | Path, mode: str = "store_only") -> dict:
    """清理指定历史任务的暂存包（``store_only``）或整个任务目录（``full``）。"""
    if mode not in ("store_only", "full"):
        raise MigrateError(f"未知清理模式：{mode}")
    run_p = validate_run_dir(work_root, run_dir)
    if mode == "store_only":
        store_p = run_p / "store"
        if not store_p.is_dir():
            return {"mode": mode, "run_dir": str(run_p), "freed_bytes": 0, "removed_store": False}
        if store_p.resolve().parent != run_p or store_p.is_symlink():
            raise MigrateError(f"暂存包目录路径异常，已拒绝删除：{store_p}")
        freed = _dir_size(store_p)
        shutil.rmtree(store_p, ignore_errors=False)
        return {"mode": mode, "run_dir": str(run_p), "freed_bytes": freed, "removed_store": True}

    # full：删除整个任务目录（含回滚备份与日志）
    freed = _dir_size(run_p)
    shutil.rmtree(run_p, ignore_errors=False)
    _cleanup_last_run_ref(work_root, run_p)
    return {"mode": mode, "run_dir": str(run_p), "freed_bytes": freed, "removed_full": True}


def _store_age_days(run_p: Path) -> float:
    ts_file = run_p / "result.json"
    if not ts_file.is_file():
        ts_file = run_p
    try:
        mtime = (run_p / "result.json").stat().st_mtime if (run_p / "result.json").is_file() else run_p.stat().st_mtime
        return max(0.0, (time.time() - mtime) / 86400.0)
    except OSError:
        return 0.0


def find_old_stores(work_root: str | Path, older_than_days: int = 30) -> dict:
    runs_root = Path(work_root) / "runs"
    items: list[tuple[Path, int]] = []
    if runs_root.is_dir():
        for child in runs_root.iterdir():
            if not child.is_dir() or child.is_symlink():
                continue
            store_p = child / "store"
            if not store_p.is_dir():
                continue
            if _store_age_days(child) >= older_than_days:
                items.append((child, _dir_size(store_p)))
    return {
        "count": len(items),
        "bytes": sum(sz for _, sz in items),
        "run_dirs": [str(p) for p, _ in items],
    }


def cleanup_old_stores(work_root: str | Path, older_than_days: int = 30) -> dict:
    cand = find_old_stores(work_root, older_than_days)
    freed = 0
    cleaned = 0
    errors: list[str] = []
    for rd in cand["run_dirs"]:
        try:
            res = cleanup_run(work_root, rd, mode="store_only")
            freed += res.get("freed_bytes", 0)
            cleaned += 1
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{rd}: {exc}")
    return {"cleaned": cleaned, "freed_bytes": freed, "errors": errors}


# ---------------------------------------------------------------------------
# 脱敏诊断包
# ---------------------------------------------------------------------------

_GENERIC_TOKENS = {
    "user", "users", "admin", "administrator", "administrators", "default", "public",
    "system", "windows", "unknown", "none", "computer", "workgroup", "desktop", "documents",
}

_SID_RE = re.compile(r"\bS-1-5-21-\d+-\d+-\d+(?:-\d+)?\b", re.I)
_USER_PROFILE_BS_RE = re.compile(r"([A-Za-z]:\\Users\\)[^\\/\s\"'<>|]+", re.I)
_USER_PROFILE_SLASH_RE = re.compile(r"([A-Za-z]:/Users/)[^\\/\s\"'<>|]+", re.I)


def collect_sensitive_tokens(run_dir: str | Path) -> dict[str, str]:
    """从运行目录的 plan/result/rollback 元数据提取需要替换的标识。"""
    run_dir = Path(run_dir)
    mapping: dict[str, str] = {}
    tokens = {"domains": set(), "users": set(), "sids": set(), "paths": set(), "others": set()}

    def _read(p: Path) -> dict:
        try:
            return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
        except Exception:
            return {}

    plan = _read(run_dir / "plan.json") or (_read(run_dir / "result.json").get("plan") or {})
    rb = _read(run_dir / "rollback" / "rollback.json")
    src = plan.get("source") or {}
    for sid in (src.get("sid"), plan.get("target_sid"), (rb.get("target") or {}).get("sid")):
        if sid:
            tokens["sids"].add(str(sid))
    for dom in (src.get("domain"), plan.get("target_domain"), (plan.get("mapping_arg") or "").split(":")[-1]):
        d = str(dom or "").strip()
        if d and len(d) >= 3 and d.lower() not in _GENERIC_TOKENS and d != winutil.get_computer_name():
            tokens["domains"].add(d)
    for uname in (src.get("username"), plan.get("target_username")):
        u = str(uname or "").strip()
        if u and len(u) >= 3 and u.lower() not in _GENERIC_TOKENS:
            tokens["users"].add(u)
    for p in (src.get("profile_path"), plan.get("target_profile"), (rb.get("target") or {}).get("profile_path")):
        if p and len(str(p)) >= 6:
            tokens["paths"].add(str(p))

    comp = winutil.get_computer_name()
    if comp and len(comp) >= 3:
        mapping[comp] = "<COMPUTER>"
    cur_dom, cur_user = winutil.current_user()
    if cur_user and cur_user.lower() not in _GENERIC_TOKENS and len(cur_user) >= 3:
        tokens["users"].add(cur_user)

    # 先处理 SID 字符串本身（正则也会统一兜底），长路径优先于短用户名
    for s in tokens["sids"]:
        mapping[s] = "<SID>"
    for p in sorted(tokens["paths"], key=len, reverse=True):
        # 配置文件完整路径保留前缀标签
        label = "<SRC_PROFILE>" if p.lower() == str(src.get("profile_path", "")).lower() else "<TGT_PROFILE>"
        mapping[p] = label
        mapping[p.replace("\\", "/")] = label
    for d in tokens["domains"]:
        mapping[d] = "<DOMAIN>"
    for u in tokens["users"]:
        # 仅在用户名长度 ≥3 且非通用词时替换，且边界匹配避免误伤英文单词
        mapping[u] = "<USER>"
    return mapping


def sanitize_text(text: str, mapping: dict[str, str] | None = None) -> str:
    """替换文本中的敏感标识：显式映射（长串优先、边界匹配）+ SID/用户目录正则兜底。"""
    if not text:
        return ""
    out = text
    # 1. 用户配置文件根目录统一收敛为 C:\Users\<USER>\...
    out = _USER_PROFILE_BS_RE.sub(lambda m: m.group(1) + "<USER>", out)
    out = _USER_PROFILE_SLASH_RE.sub(lambda m: m.group(1) + "<USER>", out)
    # 2. SID 统一脱敏
    out = _SID_RE.sub("<SID>", out)
    # 3. 显式敏感词替换（长词优先，前后非字母数字下划线边界）
    items = sorted(((k, v) for k, v in (mapping or {}).items() if k and len(k) >= 3), key=lambda kv: len(kv[0]), reverse=True)
    for k, v in items:
        pat = re.escape(k)
        if k[0].isalnum():
            pat = r"(?<![A-Za-z0-9_])" + pat
        if k[-1].isalnum():
            pat = pat + r"(?![A-Za-z0-9_])"
        out = re.sub(pat, lambda _m, rep=v: rep, out, flags=re.I)
    return out


def _read_log_capped(path: Path) -> str:
    text = usmt_engine.read_text_auto(path)
    if len(text) > _MAX_LOG_CHARS:
        half_head = _MAX_LOG_CHARS // 3
        text = text[:half_head] + "\n...[中间日志已截断以控制诊断包大小]...\n" + text[-(_MAX_LOG_CHARS - half_head):]
    return text


def export_diagnostics_zip(run_dir: str | Path, dest_zip: str | Path, extra_tokens: dict[str, str] | None = None) -> dict:
    """把指定任务目录中的报告、JSON 元数据与脱敏日志打包为 zip（不打包任何用户文件）。"""
    run_dir = Path(run_dir)
    if not run_dir.is_dir():
        raise MigrateError(f"任务目录不存在：{run_dir}")
    mapping = collect_sensitive_tokens(run_dir)
    if extra_tokens:
        mapping.update({k: v for k, v in extra_tokens.items() if k})

    members: list[tuple[str, Path, bool]] = []  # (arcname, path, is_log)
    for rel in ("report.txt", "result.json", "plan.json", "precheck.json", "risk-items.json", "retry-result.json"):
        p = run_dir / rel
        if p.is_file():
            members.append((rel, p, False))
    rb_meta = run_dir / "rollback" / "rollback.json"
    if rb_meta.is_file():
        members.append(("rollback/rollback.json", rb_meta, False))
    for log_rel in ("logs/app.log", "logs/scanstate.log", "logs/loadstate.log", "logs/scanstate.progress.log", "logs/loadstate.progress.log"):
        p = run_dir / log_rel
        if p.is_file():
            members.append((log_rel, p, True))

    dest = Path(dest_zip)
    dest.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arc, p, is_log in members:
            try:
                raw_txt = _read_log_capped(p) if is_log else p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            clean = sanitize_text(raw_txt, mapping)
            zf.writestr(arc, clean.encode("utf-8"))
            written += 1
        summary = (
            f"USMTMigrate v{APP_VERSION} 脱敏诊断包\n"
            f"导出时间：{time.strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"已脱敏内容：用户 SID、域 NetBIOS 名、账户用户名、配置文件根路径、计算机名；日志超过 10MB 自动截断首尾。\n"
            f"未包含：任何用户数据文件、NTUSER.DAT、暂存包或回滚目录中的实际文件副本。\n"
        )
        zf.writestr("README-脱敏说明.txt", summary.encode("utf-8"))
    return {"zip_path": str(dest), "file_count": written, "size_bytes": dest.stat().st_size}
