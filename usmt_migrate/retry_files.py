"""漏迁/跳过文件识别与定向补拷（robocopy 按文件补拷到目标配置文件）。

安全约束：
* 只补拷**源账户仍存在**且**目标账户当前缺失**的文件；使用原子独占创建（O_EXCL），即使扫描后目标新出现同名文件也绝不覆盖。
* 复制中途失败会清理本次创建的不完整目标文件，避免残留半截文件。
* 严格对齐迁移规则的包含/排除范围（复用 ``verify`` 范围过滤），不碰 NTUSER.DAT、系统排除目录。
* 路径映射兼容源/目标已知文件夹重定向：优先按重定向实际目录解析目标落点。
* 硬链接任务直接拒绝（源/目标共享文件对象，且设计上不保留回退语义）。
"""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

from . import usmt_engine, usmt_rules, verify
from .errors import MigrateError


def _long_fs(path: Path | str) -> str:
    """Windows 长路径前缀，保证深目录独占创建/清理不受 MAX_PATH 限制。"""
    s = os.path.abspath(str(path)) if os.name == "nt" else str(path)
    if os.name != "nt" or s.startswith("\\\\?\\"):
        return s
    if s.startswith("\\\\"):
        return "\\\\?\\UNC\\" + s.lstrip("\\")
    return "\\\\?\\" + s


def _copy_exclusive(src: Path, dst: Path) -> bool:
    """原子独占复制文件：目标已存在返回 False（绝不覆盖）；复制异常时清理本次创建的不完整文件。"""
    os.makedirs(_long_fs(dst.parent), exist_ok=True)
    created = False
    try:
        with open(_long_fs(src), "rb") as fin:
            try:
                fout = open(_long_fs(dst), "xb")
            except FileExistsError:
                return False
            created = True
            with fout:
                shutil.copyfileobj(fin, fout, length=1024 * 1024)
        try:
            shutil.copystat(_long_fs(src), _long_fs(dst))
        except OSError:
            pass
        if os.path.getsize(_long_fs(dst)) != os.path.getsize(_long_fs(src)):
            raise OSError(f"补拷后文件大小与源不一致：{dst}")
        return True
    except Exception:
        if created:
            try:
                os.unlink(_long_fs(dst))
            except OSError:
                pass
        raise


def _norm_path_str(p: str) -> str:
    s = (p or "").strip().strip('"').strip("'")
    if s.startswith("\\\\?\\"):
        s = s[4:]
    return os.path.normpath(s.replace("/", "\\"))


def _rel_under(abs_path: str, base: str) -> str | None:
    if not abs_path or not base:
        return None
    try:
        rel = os.path.relpath(abs_path, base)
    except ValueError:
        return None
    if rel == "." or rel.startswith("..") or os.path.isabs(rel):
        return None
    return rel.replace("\\", "/")


def _abs_to_logical_rel(abs_path: str, root: str, redirects: dict) -> str | None:
    """把源或目标配置文件（含重定向目录）下的绝对路径映射为迁移规则逻辑相对路径。"""
    norm_abs = _norm_path_str(abs_path)
    # 先匹配重定向实际目录（如 E:\\桌面 → Desktop/...）
    for logical, actual in (redirects or {}).items():
        sub = _rel_under(norm_abs, _norm_path_str(str(actual)))
        if sub:
            canon = usmt_rules.USER_FOLDER_CANONICAL.get(logical, logical)
            return f"{canon}/{sub}" if sub else canon
    sub = _rel_under(norm_abs, _norm_path_str(root))
    return sub


def _load_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except Exception:
        return {}


def collect_skipped_candidates(
    run_dir: str | Path,
    *,
    max_candidates: int = 3000,
    verify_files_info: dict | None = None,
) -> list[dict]:
    """汇总日志提取路径与校验缺失清单，映射为源/目标物理文件对，返回候选列表。

    ``verify_files_info``：任务收尾阶段传入内存中的文件校验结果（此时尚未落盘 ``result.json``）。
    每项字段：``rel``（逻辑相对路径）、``src``、``dst``、``src_exists``、``exists_on_target``。
    """
    run_dir = Path(run_dir)
    plan_data = _load_json(run_dir / "plan.json")
    if not plan_data:
        plan_data = _load_json(run_dir / "result.json").get("plan") or {}
    src_root = str((plan_data.get("source") or {}).get("profile_path") or "")
    tgt_root = str(plan_data.get("target_profile") or "")
    opts = plan_data.get("options") or {}
    mode = opts.get("profile_mode") or "standard"
    extra_excludes = opts.get("extra_excludes") or []
    if not src_root or not tgt_root:
        return []

    compiled_extra = usmt_rules.compile_extra_excludes(extra_excludes)
    src_redirects = usmt_rules.redirected_known_folders(src_root)
    dst_redirects = usmt_rules.redirected_known_folders(tgt_root)

    rels: list[str] = []
    seen_rel: set[str] = set()

    def _push_rel(rel: str | None) -> None:
        if not rel or len(rels) >= max_candidates:
            return
        norm_rel = rel.replace("\\", "/").strip("/")
        if not norm_rel:
            return
        if not verify._file_in_snapshot_scope(norm_rel, mode, compiled_extra):
            return
        key = norm_rel.lower()
        if key in seen_rel:
            return
        seen_rel.add(key)
        rels.append(norm_rel)

    result_data = _load_json(run_dir / "result.json")
    # 优先复用任务收尾时已算好的漏迁 rel 列表（避免重复解析大日志）；
    # 收尾阶段 result.json 尚未生成时，必须依赖显式传入的 verify_files_info 补齐校验缺失项。
    cached_skipped = result_data.get("skipped_files")
    if isinstance(cached_skipped, list) and cached_skipped:
        for rel in cached_skipped:
            _push_rel(str(rel))
        for rel in (verify_files_info or {}).get("missing_critical") or []:
            _push_rel(str(rel))
    else:
        # 1. 校验缺失清单（已是逻辑 rel；优先用内存传入值，避免收尾阶段 result.json 未写入而漏项）
        vf = verify_files_info if verify_files_info is not None else ((result_data.get("verify") or {}).get("files") or {})
        for rel in vf.get("missing_critical") or []:
            _push_rel(str(rel))

        # 2. USMT 日志中的错误/告警行文件路径
        logs_dir = run_dir / "logs"
        raw_paths: list[str] = []
        for log_name in ("scanstate.log", "loadstate.log"):
            lp = logs_dir / log_name
            if lp.is_file():
                try:
                    raw_paths.extend(usmt_engine.analyze_log(lp).skipped_files)
                except Exception:
                    continue
        for p in raw_paths:
            norm_p = _norm_path_str(p)
            rel_from_src = _abs_to_logical_rel(norm_p, src_root, src_redirects)
            rel_from_dst = _abs_to_logical_rel(norm_p, tgt_root, dst_redirects)
            if rel_from_src and os.path.isfile(norm_p):
                _push_rel(rel_from_src)
            elif rel_from_dst and os.path.isfile(norm_p):
                # LoadState 目标写入失败：若目标同名文件不完整残留但已存在，补拷阶段不会覆盖已有文件
                _push_rel(rel_from_dst)
            elif rel_from_src:
                _push_rel(rel_from_src)

    out: list[dict] = []
    for rel in rels[:max_candidates]:
        src_cands = verify._path_candidates(Path(src_root), src_redirects, rel)
        dst_cands = verify._path_candidates(Path(tgt_root), dst_redirects, rel)
        src_file = next((p for p in src_cands if p.is_file()), None)
        preferred_dst = dst_cands[0] if dst_cands else (Path(tgt_root) / rel)
        exists_on_target = any(p.is_file() for p in dst_cands)
        out.append(
            {
                "rel": rel,
                "src": str(src_file or src_cands[0]),
                "dst": str(preferred_dst),
                "src_exists": src_file is not None,
                "exists_on_target": exists_on_target,
            }
        )
    return out


def missing_retryable_count(run_dir: str | Path) -> int:
    return len(
        [
            c for c in collect_skipped_candidates(run_dir)
            if c["src_exists"] and not c["exists_on_target"]
        ]
    )


def retry_missing_files(
    run_dir: str | Path,
    *,
    max_files: int = 1000,
    log=None,
    cancel_event=None,
) -> dict:
    """把漏迁且目标仍缺失的普通文件原子补拷到目标配置文件（O_EXCL 独占创建，绝不覆盖目标已有文件）。"""

    def _log(msg: str, level: str = "INFO") -> None:
        if log:
            try:
                log(msg, level)
            except TypeError:
                log(msg)

    run_dir = Path(run_dir)
    plan_data = _load_json(run_dir / "plan.json")
    if not plan_data:
        plan_data = _load_json(run_dir / "result.json").get("plan") or {}
    opts = plan_data.get("options") or {}
    if opts.get("hardlink"):
        raise MigrateError("硬链接模式任务不支持自动补拷（源/目标共享文件对象），请手动处理漏迁文件")

    cands = [
        c for c in collect_skipped_candidates(run_dir, max_candidates=max(max_files, 3000))
        if c["src_exists"] and not c["exists_on_target"]
    ][:max_files]
    result = {
        "run_id": plan_data.get("run_id", run_dir.name),
        "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "finished_at": "",
        "copied_count": 0,
        "failed_count": 0,
        "skipped_count": 0,
        "canceled": False,
        "failed_samples": [],
        "message": "",
    }
    if not cands:
        result["message"] = "当前没有可补拷的缺失文件（源不存在或目标已存在同名文件）"
        result["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        return result

    _log(f"开始补拷漏迁文件：候选 {len(cands)} 个（原子独占创建，扫描后目标新出现同名文件也绝不覆盖）…")
    copied: list[str] = []
    failed: list[str] = []
    skipped_existing: list[str] = []
    canceled = False

    for idx, c in enumerate(cands, start=1):
        if cancel_event is not None and cancel_event.is_set():
            canceled = True
            _log("用户取消补拷，停止处理剩余文件", "WARN")
            failed.extend(item["rel"] for item in cands[idx - 1:])
            break
        try:
            if _copy_exclusive(Path(c["src"]), Path(c["dst"])):
                copied.append(c["rel"])
            else:
                # 扫描之后、复制之前目标目录被写入同名文件：遵守不覆盖承诺，记为跳过而非成功补拷
                skipped_existing.append(c["rel"])
        except Exception as exc:  # noqa: BLE001
            _log(f"补拷失败：{c['rel']}（{exc}）", "WARN")
            failed.append(c["rel"])
        if idx % 50 == 0:
            _log(f"补拷进度：已处理 {idx}/{len(cands)} 个…")

    # 仅当有实际补拷文件时才对目标树执行快捷方式路径修正，避免空跑改写无关快捷方式
    if copied:
        try:
            from . import postprocess

            tgt_root = str(plan_data.get("target_profile") or "")
            src_root = str((plan_data.get("source") or {}).get("profile_path") or "")
            reps = postprocess.build_path_replacements(src_root, tgt_root)
            if reps:
                postprocess.rewrite_shortcuts_in_tree(tgt_root, reps, log=lambda m: _log(m, "INFO"))
        except Exception:
            pass

    result["copied_count"] = len(copied)
    result["failed_count"] = len(failed)
    result["skipped_count"] = len(skipped_existing)
    result["canceled"] = canceled
    result["failed_samples"] = failed[:50]
    result["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    result["message"] = (
        f"补拷完成：成功补拷 {len(copied)} 个文件"
        + (f"，{len(skipped_existing)} 个因目标已存在同名文件而跳过（未覆盖）" if skipped_existing else "")
        + (f"，仍有 {len(failed)} 个文件未复制成功（可能被占用/权限不足/已取消）" if failed else "，无未处理文件")
    )
    try:
        (run_dir / "retry-result.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        report_p = run_dir / "report.txt"
        if report_p.is_file():
            with report_p.open("a", encoding="utf-8") as f:
                f.write(
                    f"\n── 漏迁文件二次补拷记录（{result['finished_at']}）──\n"
                    f"  {result['message']}\n"
                )
                for r in result["failed_samples"][:50]:
                    f.write(f"    仍未复制成功：{r}\n")
    except OSError:
        pass
    _log(result["message"], "WARN" if failed else "SUCCESS")
    return result
