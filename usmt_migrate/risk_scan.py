"""迁移前源文件风险扫描：EFS 加密文件、云盘按需占位文件、超长路径与 Defender CFA 状态。

全部为只读检查：
* 目录枚举使用 ``os.scandir`` + ``entry.stat(follow_symlinks=False)``，只读取元数据，不打开文件内容，
  因此不会触发 OneDrive 等云盘占位文件的水合下载（水合发生在实际读取文件数据时）。
* 云盘占位文件本身带 reparse point 属性，不能简单按普通联接点跳过；这里跳过目录型 reparse/symlink
  （防止目录联接循环），对非目录文件检查其云占位/加密属性并按迁移规则过滤范围。
* 不修改 Defender 或系统安全设置，只读取 ``Get-MpPreference`` 的受控文件夹访问状态。
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from . import verify, winutil

FILE_ATTRIBUTE_ENCRYPTED = 0x00002000
FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x00400000
FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x00040000

# Windows MAX_PATH 为 260 字符；超过 240 即可能在 USMT/子组件拼接路径后越界，提前预警
LONG_PATH_WARN_LEN = 240
LONG_PATH_HARD_LEN = 260


def _win_long(path: Path | str) -> str:
    """Windows 下长路径遍历前缀（``\\\\?\\``），其他平台原样返回。"""
    s = str(path)
    if os.name != "nt" or s.startswith("\\\\?\\"):
        return s
    if s.startswith("\\\\"):
        return "\\\\?\\UNC\\" + s.lstrip("\\")
    return "\\\\?\\" + s


def scan_profile_risks(
    profile_path: str | Path,
    mode: str = "standard",
    *,
    extra_excludes=(),
    sample_limit: int = 6,
    collect_limit: int = 1000,
) -> dict:
    """扫描源配置文件中迁移范围内文件的 EFS、云占位与超长路径风险。

    返回 ``efs`` / ``cloud`` / ``long_paths`` 三个字典，每项含 ``count`` 与 ``samples``（示例相对路径），
    ``efs.files`` 与 ``cloud`` 额外保留 ``bytes``（逻辑大小）便于报告展示。
    """
    root = Path(profile_path)
    out = {
        "efs": {"count": 0, "bytes": 0, "samples": [], "files": []},
        "cloud": {"count": 0, "bytes": 0, "samples": []},
        "long_paths": {"count": 0, "over_260": 0, "max_len": 0, "samples": []},
        "scanned_files": 0,
    }
    if not root.is_dir():
        return out

    try:
        from .usmt_rules import compile_extra_excludes, matches_extra_exclude

        compiled_extra = compile_extra_excludes(extra_excludes)
    except Exception:
        compiled_extra = []

    from .usmt_rules import (
        in_migration_scope,
        is_ignored_for_verify,
        is_migration_excluded,
    )

    stack: list[tuple[Path, str]] = [(root, "")]
    try:
        redirects = verify._redirect_entries(root)
        # root 最后压栈先处理，重定向实际目录后处理
        stack = list(redirects) + [(root, "")]
    except Exception:
        pass

    while stack:
        current, rel = stack.pop()
        cur_str = str(current)
        cur_plain = cur_str[4:] if cur_str.startswith("\\\\?\\") else cur_str
        try:
            with os.scandir(_win_long(current)) as it:
                for entry in it:
                    try:
                        name = entry.name
                        child_rel = f"{rel}/{name}" if rel else name
                        entry_path_str = entry.path
                        entry_plain = entry_path_str[4:] if entry_path_str.startswith("\\\\?\\") else entry_path_str
                        if os.path.basename(entry_path_str) == name and cur_plain:
                            # Windows scandir 在带 \\?\ 前缀时 entry.path 也带前缀
                            entry_plain = os.path.join(cur_plain, name)
                        st = entry.stat(follow_symlinks=False)
                        attrs = getattr(st, "st_file_attributes", 0)
                        is_dir = entry.is_dir(follow_symlinks=False)
                        is_link = entry.is_symlink()
                        if is_dir:
                            # 不跟随目录联接/符号链接，避免循环与跨目录重复扫描
                            if is_link or (attrs & FILE_ATTRIBUTE_REPARSE_POINT):
                                continue
                            rel_probe = child_rel.replace("\\", "/")
                            if not verify._dir_should_descend(rel_probe, mode, compiled_extra):
                                continue
                            stack.append((Path(entry_path_str), child_rel))
                            continue

                        rel_norm = child_rel.replace("\\", "/").strip("/")
                        if not in_migration_scope(rel_norm, mode):
                            continue
                        if is_migration_excluded(rel_norm, mode):
                            continue
                        if matches_extra_exclude(rel_norm, compiled_extra):
                            continue
                        if is_ignored_for_verify(rel_norm, mode):
                            continue

                        out["scanned_files"] += 1
                        size = int(st.st_size or 0)

                        if attrs & FILE_ATTRIBUTE_ENCRYPTED:
                            item = out["efs"]
                            item["count"] += 1
                            item["bytes"] += size
                            if len(item["samples"]) < sample_limit:
                                item["samples"].append(rel_norm)
                            if len(item["files"]) < collect_limit:
                                item["files"].append(rel_norm)

                        if attrs & (FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS | FILE_ATTRIBUTE_RECALL_ON_OPEN):
                            item = out["cloud"]
                            item["count"] += 1
                            item["bytes"] += size
                            if len(item["samples"]) < sample_limit:
                                item["samples"].append(rel_norm)

                        path_len = len(entry_plain)
                        if path_len > LONG_PATH_WARN_LEN:
                            item = out["long_paths"]
                            item["count"] += 1
                            if path_len > LONG_PATH_HARD_LEN:
                                item["over_260"] += 1
                            item["max_len"] = max(item["max_len"], path_len)
                            if len(item["samples"]) < sample_limit:
                                item["samples"].append(f"[{path_len} 字符] {rel_norm}")
                    except OSError:
                        continue
        except OSError:
            continue
    return out


def get_defender_cfa_status(timeout: int = 12) -> dict:
    """只读查询 Windows Defender「受控文件夹访问」(CFA) 状态。

    返回 ``{"available": bool, "status": int | None, "label": str}``：
    status 0=关闭，1=启用拦截，2=仅审核（不拦截）。查询失败/超时不报错，返回 available=False。
    """
    if not winutil.is_windows():
        return {"available": False, "status": None, "label": "非 Windows 环境"}
    cmd = [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy", "Bypass",
        "-Command",
        "try { (Get-MpPreference -ErrorAction Stop).EnableControlledFolderAccess } catch { 'ERR' }",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            creationflags=winutil.CREATE_NO_WINDOW if os.name == "nt" else 0,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
        )
    except Exception:
        return {"available": False, "status": None, "label": "查询超时或不可用"}
    out_text = (proc.stdout or "").strip()
    if proc.returncode != 0 or not out_text or out_text == "ERR":
        return {"available": False, "status": None, "label": "无法读取（可能未启用 Defender 或已被第三方杀软接管）"}
    try:
        val = int(out_text.splitlines()[0].strip())
    except (ValueError, IndexError):
        return {"available": False, "status": None, "label": "返回值无法解析"}
    labels = {0: "关闭", 1: "启用拦截", 2: "仅审核（不拦截）"}
    return {"available": True, "status": val, "label": labels.get(val, f"未知状态({val})")}
