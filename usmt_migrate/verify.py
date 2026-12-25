"""迁移后校验：文件清单比对（大小/可选 SHA-256）与 HKCU 注册表键比对。"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from . import usmt_rules, winutil
from .usmt_rules import is_critical_dir, is_ignored_dir, is_ignored_for_verify

if os.name == "nt":
    import winreg


@dataclass
class FileEntry:
    rel: str
    size: int
    mtime_ns: int


def _is_reparse(entry: os.DirEntry) -> bool:
    try:
        if entry.is_symlink():
            return True
        attrs = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
        return bool(attrs & 0x400)
    except OSError:
        return True


def _canonical(logical: str) -> str:
    return usmt_rules.USER_FOLDER_CANONICAL.get(logical, logical)


def _redirect_entries(root: Path) -> list[tuple[Path, str]]:
    """被重定向的已知文件夹实际目录（放在遍历栈末尾，使 root 先处理、重定向实际目录后处理覆盖重复项）。"""
    entries: list[tuple[Path, str]] = []
    try:
        redirects = usmt_rules.redirected_known_folders(root)
    except Exception:
        redirects = {}
    for logical, actual in redirects.items():
        try:
            if actual.is_dir():
                entries.append((actual, _canonical(logical)))
        except OSError:
            continue
    return entries


def _path_candidates(root: Path, redirects: dict[str, Path], rel: str) -> list[Path]:
    """逻辑相对路径对应的候选物理路径：优先重定向后的已知文件夹，其次配置文件内默认路径。"""
    parts = rel.split("/", 1)
    logical = parts[0].lower()
    out: list[Path] = []
    base = redirects.get(logical)
    if base is not None and len(parts) > 1 and logical in usmt_rules.USER_FOLDER_CANONICAL:
        out.append(base / parts[1])
    out.append(root / rel)
    return out


def _dir_should_descend(rel_dir: str, mode: str, compiled_extra: list[tuple[str, str]]) -> bool:
    """目录是否可能包含纳入迁移/校验范围的文件（范围、排除规则、易变目录剪枝）。"""
    kind = usmt_rules.migration_scope_kind(rel_dir)
    if kind == "":
        return False
    if kind == "appdata" and mode == "documents":
        return False
    probe = rel_dir + "/_probe_"
    if usmt_rules.is_migration_excluded(probe, mode):
        return False
    if usmt_rules.matches_extra_exclude(probe, compiled_extra):
        return False
    if is_ignored_dir(rel_dir, mode):
        return False
    return True


def _file_in_snapshot_scope(rel: str, mode: str, compiled_extra: list[tuple[str, str]]) -> bool:
    """文件是否纳入迁移后校验清单（与 Custom_Profile.xml + --exclude 对齐）。"""
    if not usmt_rules.in_migration_scope(rel, mode):
        return False
    if usmt_rules.is_migration_excluded(rel, mode):
        return False
    if usmt_rules.matches_extra_exclude(rel, compiled_extra):
        return False
    if is_ignored_for_verify(rel, mode):
        return False
    return True


def _iter_profile_files(
    root: Path,
    mode: str,
    *,
    extra_excludes=(),
    on_progress: Optional[Callable[[int], None]] = None,
    cancel_event: Optional[threading.Event] = None,
):
    """遍历纳入迁移/校验范围的文件，产出 (相对路径, 大小, mtime_ns)。"""
    compiled_extra = usmt_rules.compile_extra_excludes(extra_excludes)
    # root 最后压栈 → 先遍历 root（含默认目录中的遗留文件），再遍历重定向实际目录
    stack: list[tuple[Path, str]] = _redirect_entries(root) + [(root, "")]
    count = 0
    while stack:
        if cancel_event is not None and cancel_event.is_set():
            break
        current, rel = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if _is_reparse(entry):
                            continue
                        child_rel = f"{rel}/{entry.name}" if rel else entry.name
                        if entry.is_dir(follow_symlinks=False):
                            if not _dir_should_descend(child_rel, mode, compiled_extra):
                                continue
                            stack.append((Path(entry.path), child_rel))
                        elif entry.is_file(follow_symlinks=False):
                            if not _file_in_snapshot_scope(child_rel, mode, compiled_extra):
                                continue
                            st = entry.stat(follow_symlinks=False)
                            count += 1
                            if on_progress and count % 2000 == 0:
                                on_progress(count)
                            yield child_rel, st.st_size, st.st_mtime_ns
                    except OSError:
                        continue
        except OSError:
            continue
    if on_progress:
        on_progress(count)


def snapshot_profile(
    profile_path: str | Path,
    mode: str = "standard",
    *,
    extra_excludes=(),
    on_progress: Optional[Callable[[int], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> dict[str, FileEntry]:
    """遍历源配置文件，建立用于迁移后比对的清单。

    清单范围严格对齐 ``Custom_Profile.xml`` 的包含/排除规则与 ``extra_excludes``，
    避免把 USMT 本来不迁移的目录（如 OneDrive、根目录散落文件）当作关键文件误报缺失。
    """
    entries: dict[str, FileEntry] = {}
    root = Path(profile_path)
    if not root.is_dir():
        return entries
    for rel, size, mtime_ns in _iter_profile_files(
        root, mode, extra_excludes=extra_excludes, on_progress=on_progress, cancel_event=cancel_event
    ):
        entries[rel.lower()] = FileEntry(rel, size, mtime_ns)
    return entries


def measure_modes(
    profile_path: str | Path,
    *,
    extra_excludes=(),
    on_progress: Optional[Callable[[int], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> dict[str, tuple[int, int]]:
    """一次遍历，按迁移规则精确统计三种模式的可迁移数据量（字节数, 文件数）。

    与 ``snapshot_profile`` 的校验忽略语义不同，这里严格对齐 ``Custom_Profile.xml``：
      * 仅统计规则包含的目录（个人文件夹、开发配置、AppData Local/Roaming/LocalLow）
      * standard 额外排除 INetCache、Packages、缩略图缓存、浏览器 HTTP 缓存等可再生成缓存
      * full 保留上述缓存，仅排除 Temp、WebCache、CrashDumps、WER、UsrClass.dat* 与锁文件
      * documents 仅统计个人文件夹与开发配置（不含 AppData）
      * ``extra_excludes``（--exclude）在所有模式下都会扣除
    """
    compiled_extra = usmt_rules.compile_extra_excludes(extra_excludes)
    totals = {m: [0, 0] for m in ("standard", "full", "documents")}
    root = Path(profile_path)
    if not root.is_dir():
        return {m: (0, 0) for m in totals}
    stack: list[tuple[Path, str]] = _redirect_entries(root) + [(root, "")]
    count = 0
    while stack:
        if cancel_event is not None and cancel_event.is_set():
            break
        current, rel = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if _is_reparse(entry):
                            continue
                        child_rel = f"{rel}/{entry.name}" if rel else entry.name
                        if entry.is_dir(follow_symlinks=False):
                            if usmt_rules.migration_scope_kind(child_rel) == "":
                                continue
                            # full 模式的排除项是 standard 的子集，按 full 剪枝即可同时覆盖三种模式
                            if usmt_rules.is_migration_excluded(child_rel + "/_probe_", "full"):
                                continue
                            if usmt_rules.matches_extra_exclude(child_rel + "/_probe_", compiled_extra):
                                continue
                            stack.append((Path(entry.path), child_rel))
                        elif entry.is_file(follow_symlinks=False):
                            kind = usmt_rules.migration_scope_kind(child_rel)
                            if kind not in ("user", "appdata"):
                                continue
                            if usmt_rules.matches_extra_exclude(child_rel, compiled_extra):
                                continue
                            st = entry.stat(follow_symlinks=False)
                            size = st.st_size
                            count += 1
                            if on_progress and count % 2000 == 0:
                                on_progress(count)
                            if not usmt_rules.is_migration_excluded(child_rel, "full"):
                                totals["full"][0] += size
                                totals["full"][1] += 1
                                if not usmt_rules.is_migration_excluded(child_rel, "standard"):
                                    totals["standard"][0] += size
                                    totals["standard"][1] += 1
                            if kind == "user" and not usmt_rules.is_migration_excluded(child_rel, "documents"):
                                totals["documents"][0] += size
                                totals["documents"][1] += 1
                    except OSError:
                        continue
        except OSError:
            continue
    if on_progress:
        on_progress(count)
    return {m: (int(v[0]), int(v[1])) for m, v in totals.items()}


def measure_profile(
    profile_path: str | Path,
    mode: str = "standard",
    *,
    extra_excludes=(),
    on_progress: Optional[Callable[[int], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> tuple[int, int]:
    """按迁移规则统计指定模式的可迁移数据量（字节数, 文件数），用于空间/耗时估算。"""
    modes = measure_modes(
        profile_path, extra_excludes=extra_excludes, on_progress=on_progress, cancel_event=cancel_event
    )
    return modes.get(mode, (0, 0))


def _sha256(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _kept_target_map(
    target_pre_snapshot: Optional[dict[str, FileEntry]],
    conflict_policy: str,
) -> dict[str, FileEntry]:
    if conflict_policy != "target" or not target_pre_snapshot:
        return {}
    return {e.rel.lower(): e for e in target_pre_snapshot.values()}


def verify_files(
    snapshot: dict[str, FileEntry],
    target_root: str | Path,
    *,
    mode: str = "standard",
    deep: bool = False,
    conflict_policy: str = "source",
    target_pre_snapshot: Optional[dict[str, FileEntry]] = None,
    on_progress: Optional[Callable[[int, int], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> dict:
    """比对快照与目标配置文件。

    判定：
      * 个人文件目录（桌面/文档/图片等）缺失或内容不一致 → failed
      * 仅 AppData 中个别文件缺失/不一致（常见于被占用的缓存）→ warn
      * 仅 Links 下系统生成的快捷方式（Desktop.lnk / Downloads.lnk 等）保留目标账户
        版本（大小不同）→ warn（非阻塞：这类 .lnk 内嵌账户自身 SID/路径，应由系统生成）
      * 全部一致 → ok
    """
    target = Path(target_root)
    try:
        dst_redirects = usmt_rules.redirected_known_folders(target)
    except Exception:
        dst_redirects = {}
    total = len(snapshot)
    matched = 0
    missing_critical: list[str] = []
    missing_appdata: list[str] = []
    mismatch_critical: list[str] = []
    mismatch_appdata: list[str] = []
    mismatch_regenerated: list[str] = []
    hash_mismatch: list[str] = []
    hash_checked = 0
    max_list = 120
    kept_target_count = 0
    kept_target: list[str] = []
    lnk_diff_count = 0
    pre_map: dict[str, FileEntry] = _kept_target_map(target_pre_snapshot, conflict_policy)

    def _append(bucket: list[str], item: str) -> None:
        if len(bucket) < max_list:
            bucket.append(item)

    for idx, entry in enumerate(snapshot.values(), start=1):
        if cancel_event is not None and cancel_event.is_set():
            break
        if on_progress and idx % 1000 == 0:
            on_progress(idx, total)
        critical = is_critical_dir(entry.rel)
        st = None
        for cand in _path_candidates(target, dst_redirects, entry.rel):
            try:
                st = cand.stat()
                break
            except OSError:
                continue
        if st is None:
            (missing_critical if critical else missing_appdata).append(entry.rel)
            continue
        # 目标优先策略：迁移前就存在、且当前大小仍等于迁移前大小的文件均视为“保留目标版本”。
        # 必须在源/目标大小比较之前判断，否则同大小不同内容的保留文件会被漏记并在深度校验中误判哈希不一致。
        pre = pre_map.get(entry.rel.lower())
        if conflict_policy == "target" and pre is not None and st.st_size == pre.size:
            kept_target_count += 1
            _append(kept_target, entry.rel)
            continue
        if st.st_size != entry.size:
            if critical and usmt_rules.is_regenerated_shell_link(entry.rel):
                # Links\Desktop.lnk / Downloads.lnk 属目标账户自身生成的快捷方式：保留原行为（非阻塞 warn）
                _append(
                    mismatch_regenerated,
                    f"{entry.rel}（源 {entry.size} 字节，目标 {st.st_size} 字节）",
                )
            elif entry.rel.lower().endswith(".lnk"):
                # 普通快捷方式（桌面/开始菜单等）在迁移后会被重写为指向目标账户路径，大小变化属正常，只校验存在性
                lnk_diff_count += 1
            elif critical:
                _append(mismatch_critical, entry.rel)
            else:
                _append(mismatch_appdata, entry.rel)
            continue
        matched += 1

    if on_progress:
        on_progress(total, total)

    regen_note = ""
    if mismatch_regenerated:
        regen_note = f"{len(mismatch_regenerated)} 个系统生成的文件夹快捷方式（Links\\*.lnk）保留目标账户版本"
    if missing_critical or mismatch_critical or hash_mismatch:
        status = "failed"
        passed = False
    elif mismatch_regenerated or missing_appdata or mismatch_appdata:
        status = "warn"
        passed = True
    else:
        status = "ok"
        passed = True

    if status == "ok":
        if kept_target_count:
            summary = f"按目标优先策略校验通过：{matched} 个文件与源一致，{kept_target_count} 个同名文件保留目标原有版本"
        else:
            summary = f"全部一致：{total} 个文件全部存在于目标配置文件且大小一致"
    elif status == "warn":
        parts = [f"基本通过：{matched}/{total} 个文件一致"]
        if regen_note:
            parts.append(regen_note + "（非阻塞）")
        if missing_appdata or mismatch_appdata:
            parts.append(
                f"AppData 中 {len(missing_appdata)} 个文件缺失、"
                f"{len(mismatch_appdata)} 个大小不同（多为被占用的缓存或系统易变文件）"
            )
        summary = "；".join(parts)
    else:
        summary = (
            f"校验未通过：个人文件缺失 {len(missing_critical)} 个、大小不一致 {len(mismatch_critical)} 个；"
            f"AppData 缺失 {len(missing_appdata)} 个"
        )
        if regen_note:
            summary += f"；另有 {regen_note}（非阻塞）"
    if kept_target_count and status != "ok":
        summary += f"；{kept_target_count} 个同名文件按目标优先策略保留目标原有版本（预期）"
    if lnk_diff_count:
        summary += f"；{lnk_diff_count} 个快捷方式因路径重写/系统生成仅校验存在性（正常）"

    return {
        "status": status,
        "passed": passed,
        "total": total,
        "matched": matched,
        "kept_target_count": kept_target_count,
        "kept_target": kept_target,
        "lnk_size_diff_count": lnk_diff_count,
        "missing_critical_count": len(missing_critical),
        "missing_appdata_count": len(missing_appdata),
        "mismatch_critical_count": len(mismatch_critical),
        "mismatch_appdata_count": len(mismatch_appdata),
        "mismatch_regenerated_count": len(mismatch_regenerated),
        "missing_critical": missing_critical,
        "missing_appdata": missing_appdata,
        "mismatch_critical": mismatch_critical,
        "mismatch_appdata": mismatch_appdata,
        "mismatch_regenerated": mismatch_regenerated,
        "hash_mismatch": hash_mismatch,
        "hash_checked": hash_checked,
        "summary": summary,
    }


def verify_files_deep(
    snapshot: dict[str, FileEntry],
    source_root: str | Path,
    target_root: str | Path,
    *,
    on_progress: Optional[Callable[[int, int], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    max_files: int = 3000,
    max_size: int = 8 * 1024 * 1024,
    conflict_policy: str = "source",
    target_pre_snapshot: Optional[dict[str, FileEntry]] = None,
) -> dict:
    """对快照中已存在于目标、大小一致且不超过限制的文件做 SHA-256 抽样比对。

    ``conflict_policy="target"`` 时，按迁移前目标快照识别出的“保留目标原有版本”文件跳过哈希比对，
    避免与 ``verify_files`` 的 DestinationPriority 语义冲突。
    """
    source = Path(source_root)
    target = Path(target_root)
    try:
        src_redirects = usmt_rules.redirected_known_folders(source)
    except Exception:
        src_redirects = {}
    try:
        dst_redirects = usmt_rules.redirected_known_folders(target)
    except Exception:
        dst_redirects = {}
    pre_map = _kept_target_map(target_pre_snapshot, conflict_policy)
    checked = 0
    mismatched: list[str] = []
    mismatched_critical: list[str] = []
    mismatched_appdata: list[str] = []
    errors = 0
    candidates = [e for e in snapshot.values() if e.size <= max_size]
    total = min(len(candidates), max_files)
    for idx, entry in enumerate(candidates[:max_files], start=1):
        if cancel_event is not None and cancel_event.is_set():
            break
        if on_progress and idx % 200 == 0:
            on_progress(idx, total)
        if entry.rel.lower().endswith(".lnk"):
            continue  # 快捷方式会被重写为目标账户路径或由系统生成，内容哈希不做一致性要求
        src_file = next(
            (p for p in _path_candidates(source, src_redirects, entry.rel) if p.is_file()),
            source / entry.rel,
        )
        dst_file = next(
            (p for p in _path_candidates(target, dst_redirects, entry.rel) if p.is_file()),
            None,
        )
        try:
            if dst_file is None or dst_file.stat().st_size != entry.size:
                continue
            pre = pre_map.get(entry.rel.lower())
            if conflict_policy == "target" and pre is not None and dst_file.stat().st_size == pre.size:
                continue  # 预期保留的目标原有同名文件，不要求与源哈希一致
            checked += 1
            if _sha256(src_file) != _sha256(dst_file):
                mismatched.append(entry.rel)
                if is_critical_dir(entry.rel):
                    mismatched_critical.append(entry.rel)
                else:
                    mismatched_appdata.append(entry.rel)
        except OSError:
            errors += 1
    return {
        "checked": checked,
        "mismatch_count": len(mismatched),
        "mismatch": mismatched[:120],
        # 关键目录（个人文件）不一致必须完整保留，不能因前 120 条被 AppData 占满而漏判
        "mismatch_critical": mismatched_critical[:120],
        "mismatch_critical_count": len(mismatched_critical),
        "mismatch_appdata": mismatched_appdata[:120],
        "mismatch_appdata_count": len(mismatched_appdata),
        "errors": errors,
        "summary": f"深度校验：抽查 {checked} 个文件（≤8MB），哈希不一致 {len(mismatched)} 个",
    }


# ---------------------------------------------------------------------------
# 注册表校验
# ---------------------------------------------------------------------------

_PROBE_KEYS = (
    r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
    r"Software\Microsoft\Windows\CurrentVersion\Explorer\Advanced",
    r"Software\Microsoft\Windows\CurrentVersion\Run",
    r"Software\Microsoft\Office",
    r"Software\Microsoft\Internet Explorer\Main",
    r"Software\Google\Chrome",
    r"Software\Mozilla",
    r"Software\Tencent",
    r"Software\WXWork",
    r"Software\Kingsoft",
    r"Software\JetBrains",
    r"Software\Classes",
)


def _count_subkeys(root_name: str, subkey: str, max_keys: int = 40000, max_depth: int = 9) -> tuple[int, list[str]]:
    """递归统计键数量并返回第一层子键名列表。"""
    count = 0
    top: list[str] = []
    if os.name != "nt":
        return (0, [])
    try:
        root = winreg.OpenKey(winreg.HKEY_USERS, f"{root_name}\\{subkey}", 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY)
    except OSError:
        return (0, [])
    stack: list[tuple[object, int, str]] = [(root, 0, "")]
    try:
        while stack and count < max_keys:
            key, depth, prefix = stack.pop()
            try:
                i = 0
                while True:
                    try:
                        name = winreg.EnumKey(key, i)
                    except OSError:
                        break
                    i += 1
                    count += 1
                    if depth == 0:
                        top.append(name)
                    if depth + 1 < max_depth:
                        try:
                            child = winreg.OpenKey(key, name, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY)
                            stack.append((child, depth + 1, f"{prefix}\\{name}" if prefix else name))
                        except OSError:
                            pass
            finally:
                try:
                    key.Close()  # type: ignore[attr-defined]
                except Exception:
                    pass
    finally:
        try:
            root.Close()
        except Exception:
            pass
    return (count, top)


def verify_registry(source_profile: str | Path, target_profile: str | Path) -> dict:
    """加载源/目标 NTUSER.DAT，对比 HKCU\\Software 键数量与关键应用键。"""
    result: dict = {
        "available": False,
        "passed": False,
        "status": "warn",
        "message": "",
        "source_key_count": 0,
        "target_key_count": 0,
        "top_level_source": 0,
        "top_level_present": 0,
        "probes_checked": 0,
        "probes_present": 0,
        "probe_details": [],
        "summary": "注册表校验未执行",
    }
    def _skip(reason: str) -> dict:
        # summary 与 message 同步写入真因，避免汇总/报告只显示“注册表校验未执行”
        result.update(
            {
                "available": False,
                "passed": False,
                "status": "warn",
                "message": reason,
                "summary": f"注册表校验未执行：{reason}",
            }
        )
        return result

    if os.name != "nt":
        return _skip("非 Windows 环境")
    src_hive = Path(source_profile) / "NTUSER.DAT"
    dst_hive = Path(target_profile) / "NTUSER.DAT"
    if not src_hive.is_file() or not dst_hive.is_file():
        return _skip("源或目标 NTUSER.DAT 不存在")

    tag = f"USMTMIG_{os.getpid() % 100000}"
    src_key = f"{tag}_S"
    dst_key = f"{tag}_T"
    loaded_src = loaded_dst = False
    try:
        if not winutil.reg_load(src_hive, src_key):
            return _skip("无法加载源 NTUSER.DAT（可能仍被占用）")
        loaded_src = True
        if not winutil.reg_load(dst_hive, dst_key):
            return _skip("无法加载目标 NTUSER.DAT（目标账户可能处于登录状态）")
        loaded_dst = True

        src_count, src_top = _count_subkeys(src_key, "Software")
        dst_count, dst_top = _count_subkeys(dst_key, "Software")
        if src_count <= 0 or not src_top:
            # 源 Software 键为空/读取失败时不能把 0→0 当成 100% 通过
            result.update(
                {
                    "available": True,
                    "passed": False,
                    "status": "warn",
                    "source_key_count": src_count,
                    "target_key_count": dst_count,
                    "summary": f"注册表校验未通过：源 HKCU\\Software 键数量为 {src_count}，无法比较（源 hive 可能为空或读取失败）",
                    "message": "源注册表 HKCU\\Software 键为空或读取失败",
                }
            )
            return result
        dst_top_set = {t.lower() for t in dst_top}
        present = sum(1 for t in src_top if t.lower() in dst_top_set)

        probes_checked = probes_present = 0
        details: list[dict] = []
        for probe in _PROBE_KEYS:
            try:
                winreg.OpenKey(winreg.HKEY_USERS, f"{src_key}\\{probe}", 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY).Close()
            except OSError:
                continue
            probes_checked += 1
            ok = False
            try:
                winreg.OpenKey(winreg.HKEY_USERS, f"{dst_key}\\{probe}", 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY).Close()
                ok = True
                probes_present += 1
            except OSError:
                ok = False
            details.append({"key": probe, "present": ok})

        top_ratio = (present / len(src_top)) if src_top else 1.0
        count_ratio = (dst_count / src_count) if src_count else 1.0
        probe_ratio = (probes_present / probes_checked) if probes_checked else 1.0
        passed = count_ratio >= 0.70 and top_ratio >= 0.80 and probe_ratio >= 0.60

        result.update(
            {
                "available": True,
                "passed": passed,
                "status": "ok" if passed else "warn",
                "source_key_count": src_count,
                "target_key_count": dst_count,
                "top_level_source": len(src_top),
                "top_level_present": present,
                "probes_checked": probes_checked,
                "probes_present": probes_present,
                "probe_details": details,
                "summary": (
                    f"HKCU\\Software 键数量：源 {src_count} → 目标 {dst_count}"
                    f"（{count_ratio * 100:.0f}%）；顶层键保留 {present}/{len(src_top)}；"
                    f"关键应用键 {probes_present}/{probes_checked}"
                ),
            }
        )
    finally:
        unload_failed: list[str] = []
        if loaded_dst and not winutil.reg_unload(dst_key):
            unload_failed.append(dst_key)
        if loaded_src and not winutil.reg_unload(src_key):
            unload_failed.append(src_key)
        if unload_failed:
            result["unload_failed"] = unload_failed
            note = "注意：临时注册表配置单元卸载失败（" + ", ".join(unload_failed) + "），重启后可自动清理"
            result["message"] = (result.get("message") + "；" + note) if result.get("message") else note
            result["summary"] = (result.get("summary", "") + "；" + note).strip("；")
    return result
