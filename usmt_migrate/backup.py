"""回滚点：迁移前备份目标配置文件与 ProfileList 注册表项，并支持一键回滚。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Callable, Iterable, Optional

from . import winutil
from .errors import BackupError, RollbackError
from .models import MigrationPlan

LogFn = Optional[Callable[[str], None]]

_PROFILE_LIST_KEY = r"HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList"

# 回滚备份/还原时跳过的目录（相对目标配置文件根）：
# AppData\Local\Microsoft\WindowsApps 下是 Windows 应用执行别名（AppExecLink/符号链接等
# reparse point，如 Store 版 python.exe / winget.exe）；robocopy 复制会报错误 1920
# “系统无法访问此文件”（退出码 8/9）。它们由 Windows 按需重建、不属于用户数据，
# 备份时排除；回滚时先临时移开再还原，避免 /MIR 把目标机的别名目录删除。
_SKIP_BACKUP_DIRS: tuple[str, ...] = (r"AppData\Local\Microsoft\WindowsApps",)


def _log(log: LogFn, message: str) -> None:
    if log:
        log(message)


def run_robocopy(
    src: str | Path,
    dst: str | Path,
    *,
    mirror: bool = False,
    timeout: int = 3600,
    exclude_dirs: Iterable[str] = (),
    with_acl: bool = True,
    log: LogFn = None,
) -> int:
    """调用 robocopy 复制目录（保留数据/属性/时间戳，默认同时保留文件安全权限 ACL，跳过联接点）。

    返回 robocopy 退出码（0-7 视为成功）。``exclude_dirs`` 中的目录不复制也不处理。
    ``with_acl=True`` 时使用 ``/COPY:DATS`` 保留文件自定义 NTFS 权限，避免回滚后被覆盖/还原文件的
    ACL 退化为目录继承权限；若文件系统不支持或特权不足导致 ACL 复制失败，自动降级 ``/COPY:DAT``
    重试一次并写告警日志。目录 ACL 保持 ``/DCOPY:DAT``（继承目标目录权限），避免根目录 ACL 替换引发访问异常。
    """
    if os.name == "nt":
        winutil.enable_privilege("SeBackupPrivilege")
        winutil.enable_privilege("SeRestorePrivilege")
    src_p, dst_p = str(src), str(dst)
    Path(dst_p).mkdir(parents=True, exist_ok=True)
    excluded = [str(d) for d in (exclude_dirs or ()) if d]
    creationflags = winutil.CREATE_NO_WINDOW if os.name == "nt" else 0

    def _run(copy_flag: str) -> subprocess.CompletedProcess:
        cmd = [
            "robocopy", src_p, dst_p,
            "/MIR" if mirror else "/E",
            # /IM：同大小且同时间戳但内容被覆盖的文件（如源文件覆盖冲突后回滚）也必须复制。
            # 仅 /IT（tweaked）或 /IS（same）在实测中仍会跳过（复制=0 跳过=1）。
            # /IS：ACL 复制时确保已存在的目标文件安全描述符也会被同步（即使文件内容未变）。
            copy_flag, "/DCOPY:DAT", "/IT", "/IM", "/IS", "/XJ",
            "/R:1", "/W:1", "/MT:8", "/NFL", "/NDL", "/NP", "/NJH", "/NJS",
        ]
        if excluded:
            cmd.append("/XD")
            cmd.extend(excluded)
        return subprocess.run(
            cmd, capture_output=True, creationflags=creationflags, timeout=timeout,
            encoding="mbcs" if os.name == "nt" else "utf-8", errors="replace",
        )

    use_acl = bool(with_acl and os.name == "nt")
    proc = _run("/COPY:DATS" if use_acl else "/COPY:DAT")
    if use_acl and proc.returncode >= 8:
        _log(log, f"[警告] 保留 ACL 的 robocopy 复制失败（退出码 {proc.returncode}），自动降级为 /COPY:DAT 重试")
        proc = _run("/COPY:DAT")
    if proc.returncode >= 8:
        detail = (proc.stdout or "")[-1500:] + (proc.stderr or "")[-500:]
        raise BackupError(f"robocopy 失败（退出码 {proc.returncode}）：{detail.strip()}")
    return proc.returncode


def _profile_by_sid(sid: str):
    if not sid:
        return None
    for p in winutil.list_profiles():
        if p.sid.lower() == sid.lower():
            return p
    return None


def create_rollback_point(
    plan: MigrationPlan,
    *,
    log: LogFn = None,
    progress: Optional[Callable[[str], None]] = None,
) -> dict:
    """在 load 之前创建回滚点。

    内容：
      * rollback/rollback.json       回滚清单
      * rollback/target_profile/     目标配置文件完整副本（迁移前）
      * rollback/ProfileList_*.reg   ProfileList 注册表导出
    """
    run_dir = Path(plan.run_dir)
    rb_dir = run_dir / "rollback"
    rb_dir.mkdir(parents=True, exist_ok=True)

    record: dict = {
        "run_id": plan.run_id,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "scenario": plan.scenario,
        "source": {
            "sid": plan.source.sid,
            "qualified": plan.source.qualified,
            "profile_path": plan.source.profile_path,
        },
        "target": {
            "sid": plan.target_sid,
            "qualified": plan.target_qualified,
            "profile_path": plan.target_profile,
        },
        "target_existed": bool(plan.target_profile_exists and plan.target_profile),
        "target_profile_backup": None,
        "profilelist_exports": [],
        "source_profile_existed_at_backup": Path(plan.source.profile_path).is_dir(),
    }

    # 1. 导出 ProfileList（源与目标）
    for label, sid in (("source", plan.source.sid), ("target", plan.target_sid)):
        if not sid:
            continue
        reg_file = rb_dir / f"ProfileList_{label}_{sid}.json"
        if winutil.reg_export(f"{_PROFILE_LIST_KEY}\\{sid}", reg_file):
            record["profilelist_exports"].append({"label": label, "sid": sid, "file": reg_file.name})
        else:
            _log(log, f"[警告] 导出 ProfileList 注册表项失败：{sid}（继续）")

    # 2. 备份目标配置文件（若已存在）
    target_path = plan.target_profile
    if record["target_existed"] and Path(target_path).is_dir():
        backup_dir = rb_dir / "target_profile"
        _log(log, f"备份目标配置文件：{target_path} → {backup_dir}")
        if progress:
            progress("正在备份目标配置文件（回滚点）…")
        exclude_dirs = [str(Path(target_path) / rel) for rel in _SKIP_BACKUP_DIRS]
        for skipped in exclude_dirs:
            if Path(skipped).is_dir():
                _log(log, f"回滚备份跳过系统应用别名目录（reparse point，系统可重建）：{skipped}")
        rc = run_robocopy(target_path, backup_dir, exclude_dirs=exclude_dirs, log=log)
        record["target_profile_backup"] = "target_profile"
        record["acl_copied"] = True
        _log(log, f"目标配置文件备份完成（robocopy 退出码 {rc}）")
    else:
        _log(log, "目标配置文件当前不存在，无需备份目标内容")

    _write_json(rb_dir / "rollback.json", record)
    return record


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def load_rollback_record(run_dir: str | Path) -> dict:
    path = Path(run_dir) / "rollback" / "rollback.json"
    if not path.is_file():
        raise RollbackError(f"未找到回滚清单：{path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise RollbackError(f"回滚清单损坏：{exc}") from exc


def rollback_run(
    run_dir: str | Path,
    *,
    log: LogFn = None,
    progress: Optional[Callable[[str], None]] = None,
) -> dict:
    """按回滚清单恢复目标配置文件与 ProfileList。

    注意：使用 robocopy /MIR 还原，迁移后目标账户中新增的文件会被删除。
    """
    run_dir = Path(run_dir)
    record = load_rollback_record(run_dir)
    # 硬链接模式下源/目标配置文件共享同一文件对象；
    # robocopy /MIR 覆盖目标文件会直接改写源账户共享的数据块，故禁止对硬链接任务自动回滚。
    try:
        plan_file = run_dir / "plan.json"
        plan_data = json.loads(plan_file.read_text(encoding="utf-8")) if plan_file.is_file() else {}
    except Exception:
        plan_data = {}
    if (plan_data.get("options") or {}).get("hardlink"):
        raise RollbackError(
            "该任务以硬链接模式执行（源账户与目标账户文件为同一硬链接对象，共享数据块与权限）："
            "自动回滚会覆盖目标文件并同时改写源账户共享的数据，可能造成源账户数据损坏，已阻止自动回滚；"
            "硬链接模式本身也不创建回滚备份。\n"
            "处置建议：硬链接模式请直接按迁移后流程处理——立即用目标账户登录确认，随后停用并删除源账户；"
            "若确需保留数据，请以管理员账户把两个配置文件复制到其他磁盘/U 盘保存为独立副本后再处理。"
        )
    result: dict = {
        "run_id": record.get("run_id", run_dir.name),
        "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "status": "failed",
        "actions": [],
        "message": "",
    }

    target = record.get("target") or {}
    target_path = target.get("profile_path", "")
    target_sid = target.get("sid", "")

    # 目标账户必须处于注销状态
    profile = _profile_by_sid(target_sid) if target_sid else None
    if profile and profile.loaded:
        raise RollbackError(
            f"目标账户 {target.get('qualified', '')} 当前处于登录状态，无法回滚。请先注销该账户。"
        )

    try:
        backup_rel = record.get("target_profile_backup")
        profile_restored = False
        if backup_rel:
            backup_dir = run_dir / "rollback" / backup_rel
            if not backup_dir.is_dir():
                raise RollbackError(f"回滚备份缺失：{backup_dir}")
            if not target_path:
                raise RollbackError("回滚清单缺少目标配置文件路径")
            _log(log, f"还原目标配置文件：{backup_dir} → {target_path}")
            if progress:
                progress("正在还原目标配置文件…")
            # /MIR 会删除备份中不存在的目标文件；WindowsApps 别名目录未纳入备份，
            # 先临时移开保护，还原完成（无论成败）后再移回原位。
            protected_moves: list[tuple[Path, Path]] = []
            target_root = Path(target_path)
            for rel in _SKIP_BACKUP_DIRS:
                orig = target_root / rel
                if orig.is_dir():
                    # 必须移到目标配置文件目录之外，否则 /MIR 会把这个“额外目录”当成多余项删除
                    tmp = target_root.parent / f".usmt_rb_{os.getpid()}_{orig.name}"
                    if tmp.exists():
                        tmp = target_root.parent / f".usmt_rb_{int(time.time())}_{orig.name}"
                    try:
                        os.rename(orig, tmp)
                    except OSError as exc:
                        raise RollbackError(
                            f"无法临时移开系统应用别名目录以保护它（可能被占用）：{orig}（{exc}）"
                        ) from exc
                    protected_moves.append((tmp, orig))
            try:
                rc = run_robocopy(
                    backup_dir,
                    target_path,
                    mirror=True,
                    exclude_dirs=[str(Path(target_path) / rel) for rel in _SKIP_BACKUP_DIRS],
                    log=log,
                )
            finally:
                restore_error: Optional[OSError] = None
                for tmp, orig in protected_moves:
                    try:
                        if orig.exists():
                            raise OSError(f"目标位置意外出现同名目录：{orig}")
                        os.rename(tmp, orig)
                    except OSError as exc:
                        restore_error = exc
                        _log(log, f"[警告] 恢复系统应用别名目录失败：{tmp} → {orig}（{exc}）")
                if restore_error is not None:
                    raise RollbackError(f"回滚后恢复系统应用别名目录失败：{restore_error}")
            result["actions"].append(
                {"action": "restore_profile", "ok": True, "robocopy": rc, "protected_dirs": len(protected_moves)}
            )
            profile_restored = True
        else:
            result["actions"].append(
                {
                    "action": "restore_profile",
                    "ok": True,
                    "skipped": True,
                    "reason": "迁移前目标配置文件不存在，跳过配置文件还原（迁移后新增文件保留）",
                }
            )

        # 恢复 ProfileList 注册表项；任何一项失败都视为回滚失败（不能写成功结果）
        reg_errors: list[str] = []
        for item in record.get("profilelist_exports") or []:
            reg_file = run_dir / "rollback" / item.get("file", "")
            label = str(item.get("sid") or item.get("file") or "?")
            if reg_file.is_file():
                ok = winutil.reg_import(reg_file)
                result["actions"].append({"action": "import_profilelist", "sid": item.get("sid"), "ok": ok})
                if not ok:
                    _log(log, f"[警告] 恢复 ProfileList 失败：{label}")
                    reg_errors.append(label)
            else:
                _log(log, f"[警告] ProfileList 导出文件缺失：{reg_file}")
                reg_errors.append(label)
        if reg_errors:
            raise RollbackError(
                "目标配置文件已还原，但 ProfileList 注册表项恢复失败（"
                + ", ".join(reg_errors)
                + "）；请检查权限，或手动导入 rollback 目录下的 ProfileList_*.json 后重试"
            )

        result["status"] = "success"
        if profile_restored:
            result["message"] = "已还原迁移前的目标配置文件与 ProfileList 注册表项"
        else:
            result["message"] = (
                "已恢复 ProfileList 注册表项；迁移前目标配置文件不存在，未执行配置文件还原"
                "（迁移后在目标配置文件中新增的文件会保留，请按需手动清理）"
            )
    except Exception as exc:
        result["status"] = "failed"
        result["message"] = str(exc)
        raise
    finally:
        result["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        try:
            # 仅成功时写 rollback-result.json；失败写 rollback-error.json，
            # 避免历史记录把失败的回滚误判为“已回滚”而禁用再次回滚
            if result["status"] == "success":
                _write_json(run_dir / "rollback-result.json", result)
            else:
                _write_json(run_dir / "rollback-error.json", result)
        except Exception:
            pass
    return result
