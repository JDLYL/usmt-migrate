"""迁移编排：准备 → 回滚点 → 采集(scan) → 加载(load) → 校验(verify) → 报告。"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import traceback
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Callable, Optional

from . import backup, postprocess, precheck, retry_files, risk_scan, usmt_engine, usmt_rules, verify, winutil
from .errors import (
    BackupError,
    CanceledError,
    ConfigError,
    LoadError,
    MigrateError,
    PrecheckError,
    ScanError,
    UsmtNotFoundError,
)
from .models import (
    AccountInfo,
    EXIT_CANCELED,
    EXIT_LOAD_FAILED,
    EXIT_OK,
    EXIT_SCAN_FAILED,
    EXIT_UNEXPECTED,
    EXIT_VERIFY_FAILED,
    MigrationOptions,
    MigrationPlan,
    SCENARIO_DOMAIN_TO_DOMAIN,
    SCENARIO_LABELS,
    SCENARIO_LOCAL_TO_DOMAIN,
    STATUS_CANCELED,
    STATUS_FAILED,
    STATUS_SUCCESS,
    STATUS_WARNING,
)
from .usmt_engine import UsmtInstall

EventFn = Optional[Callable[[str, dict], None]]


def _tool_eta_seconds(p: dict) -> Optional[float]:
    """根据 USMT 本阶段进度与已用时间估算本阶段剩余秒数。"""
    pct = int(p.get("percent") or 0)
    elapsed = float(p.get("elapsed") or 0.0)
    if pct < 2 or elapsed <= 0:
        return None
    return elapsed * (100 - pct) / pct


@dataclass
class JobResult:
    run_id: str
    status: str = STATUS_FAILED
    exit_code: int = EXIT_UNEXPECTED
    message: str = ""
    error_code: str = ""
    started_at: str = ""
    finished_at: str = ""
    duration: float = 0.0
    run_dir: str = ""
    plan: dict = field(default_factory=dict)
    stages: dict = field(default_factory=dict)
    verify: dict = field(default_factory=dict)
    rollback: dict = field(default_factory=dict)
    logs: dict = field(default_factory=dict)
    skipped_files: list[str] = field(default_factory=list)  # 漏迁且源存在、目标缺失的逻辑相对路径（可用于补拷）

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "JobResult":
        fields = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in fields})


# ---------------------------------------------------------------------------
# 计划构建
# ---------------------------------------------------------------------------

def _slug(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "", text or "")
    return cleaned[:24] or "user"


def make_run_id(source: AccountInfo, target_username: str) -> str:
    return (
        f"{time.strftime('%Y%m%d-%H%M%S')}_{_slug(source.username)}_to_{_slug(target_username)}_"
        f"{secrets.token_hex(2)}"
    )


def prepare_plan(
    scenario: str,
    source: AccountInfo,
    target_text: str,
    options: MigrationOptions,
    usmt: Optional[UsmtInstall],
    *,
    fallback_domain: str = "",
    profiles: Optional[list[AccountInfo]] = None,
    run_id: Optional[str] = None,
    computer_name: Optional[str] = None,
    migratable_bytes: Optional[int] = None,
    migratable_files: Optional[int] = None,
) -> MigrationPlan:
    """解析目标账户、生成映射参数、规则清单与命令（只读，不写盘、不执行）。

    若未提供 ``migratable_bytes``，会按迁移模式的排除规则遍历源配置文件，
    统计实际可迁移数据量，用于空间与耗时估算（大配置文件可能需要数秒）。
    """
    if scenario not in (SCENARIO_LOCAL_TO_DOMAIN, SCENARIO_DOMAIN_TO_DOMAIN):
        raise ConfigError(f"不支持的迁移场景：{scenario}")
    if options.profile_mode not in ("standard", "full", "documents"):
        raise ConfigError(f"不支持的迁移模式：{options.profile_mode}")
    if not options.work_root or not str(options.work_root).strip():
        raise ConfigError("工作目录不能为空")
    # 硬链接模式（仅限“迁移后立即停用并删除源账户”的电脑刷新式用法）：
    # 源/目标共享文件对象，回滚无意义且可能连累源数据，因此强制关闭回滚备份；
    # 迁移后由 MigrationRunner 为目标配置文件递归授予目标账户完全控制权限。
    if getattr(options, "hardlink", False) and options.backup:
        options = replace(options, backup=False)
    if getattr(options, "conflict_policy", "source") not in ("source", "target"):
        options = replace(options, conflict_policy="source")

    computer = computer_name or winutil.get_computer_name()
    if source.size_bytes is None and source.profile_path and Path(source.profile_path).is_dir():
        try:
            _size, _count = winutil.profile_stats(source.profile_path)
            source = replace(source, size_bytes=_size, file_count=_count)
        except Exception:
            pass
    if migratable_bytes is None and source.profile_path and Path(source.profile_path).is_dir():
        try:
            migratable_bytes, migratable_files = verify.measure_profile(
                source.profile_path, options.profile_mode, extra_excludes=options.extra_excludes
            )
        except Exception:
            migratable_bytes, migratable_files = None, None
    fallback = fallback_domain
    if not fallback:
        if scenario == SCENARIO_DOMAIN_TO_DOMAIN:
            fallback = source.domain
        else:
            joined, name = winutil.get_join_info()
            fallback = name if joined else ""
    try:
        target_domain, target_username = winutil.normalize_account(target_text, fallback)
    except ValueError as exc:
        raise ConfigError(f"目标账户格式错误：{exc}") from exc

    if scenario == SCENARIO_LOCAL_TO_DOMAIN and target_domain.lower() == computer.lower():
        raise ConfigError("本地 → 域场景的目标必须是域账户（DOMAIN\\用户名），不能是本机计算机名")
    if scenario == SCENARIO_DOMAIN_TO_DOMAIN:
        if target_domain.lower() == source.domain.lower() and target_username.lower() == source.username.lower():
            raise ConfigError("源账户与目标账户相同，无需迁移")

    if profiles is None:
        profiles = winutil.list_profiles()
    target_profile = winutil.resolve_target_profile(target_domain, target_username, profiles)
    target_profile_path = target_profile.profile_path if target_profile else ""
    target_profile_exists = bool(target_profile and Path(target_profile.profile_path).is_dir())
    target_sid = target_profile.sid if target_profile else (winutil.account_exists(target_domain, target_username) or "")
    target_size = None
    if target_profile_exists:
        target_size, _count = winutil.profile_stats(target_profile_path)

    mapping_kind, mapping_arg = usmt_engine.build_mapping_arg(
        scenario, source.domain, source.username, target_domain, target_username, computer
    )

    run_id = run_id or make_run_id(source, target_username)
    work_root = Path(options.work_root)
    run_dir = work_root / "runs" / run_id
    store_dir = run_dir / "store"
    logs_dir = run_dir / "logs"

    custom_xml = run_dir / "rules" / "Custom_Profile.xml"
    rule_paths: list[Path] = []
    if usmt is not None and options.profile_mode != "documents":
        rule_paths.append(usmt.xml_dir / "MigApp.xml")
    rule_paths.append(custom_xml)

    config_path = None
    if usmt is not None:
        candidate = usmt.xml_dir / "Config_AppsAndSettings.xml"
        if candidate.is_file():
            config_path = candidate

    scan_cmd: list[str] = []
    load_cmd: list[str] = []
    if usmt is not None:
        scan_cmd = usmt_engine.build_scan_command(
            usmt,
            store_dir,
            rule_paths,
            source.qualified,
            logs_dir / "scanstate.log",
            logs_dir / "scanstate.progress.log",
            hardlink=options.hardlink,
            efs_copyraw=options.efs_copyraw,
            config_path=config_path,
        )
        load_cmd = usmt_engine.build_load_command(
            usmt,
            store_dir,
            rule_paths,
            mapping_arg,
            logs_dir / "loadstate.log",
            logs_dir / "loadstate.progress.log",
            hardlink=options.hardlink,
            config_path=config_path,
        )

    return MigrationPlan(
        run_id=run_id,
        created_at=time.strftime("%Y-%m-%d %H:%M:%S"),
        scenario=scenario,
        source=source,
        target_account=f"{target_domain}\\{target_username}",
        target_domain=target_domain,
        target_username=target_username,
        target_sid=target_sid,
        target_profile=target_profile_path,
        target_profile_exists=target_profile_exists,
        target_profile_size=target_size,
        target_profile_loaded=bool(target_profile and target_profile.loaded),
        source_migratable_bytes=migratable_bytes,
        source_migratable_files=migratable_files,
        mapping_kind=mapping_kind,
        mapping_arg=mapping_arg,
        options=options,
        usmt_dir=str(usmt.root) if usmt else "",
        usmt_version=usmt.version if usmt else "",
        run_dir=str(run_dir),
        store_dir=str(store_dir),
        rules=[str(p) for p in rule_paths],
        config_file=str(config_path) if config_path else "",
        scan_cmd=scan_cmd,
        load_cmd=load_cmd,
    )


# ---------------------------------------------------------------------------
# 执行器
# ---------------------------------------------------------------------------

class MigrationRunner:
    """在后台线程中执行一次迁移；通过 on_event 回调上报日志、阶段与进度。"""

    def __init__(
        self,
        plan: MigrationPlan,
        usmt: Optional[UsmtInstall],
        *,
        on_event: EventFn = None,
        cancel_event: Optional[threading.Event] = None,
        skip_precheck: bool = False,
    ):
        self.plan = plan
        self.usmt = usmt
        self.on_event = on_event
        self.cancel_event = cancel_event or threading.Event()
        self.skip_precheck = skip_precheck
        self.run_dir = Path(plan.run_dir)
        self.store_dir = Path(plan.store_dir)
        self.logs_dir = self.run_dir / "logs"
        self._log_file = self.logs_dir / "app.log"
        self.snapshot: dict[str, verify.FileEntry] = {}
        self.target_pre_snapshot: dict[str, verify.FileEntry] = {}
        self.rollback_record: dict = {}
        self.hardlink = bool(plan.options.hardlink)
        self._stage_times: dict[str, float] = {}
        self._stage_status: dict[str, dict] = {}
        self._last_emit = 0.0
        self._t0: float = 0.0
        self._eta: Optional[float] = None
        self._last_pct: int = 0

    # -- 事件 -------------------------------------------------------------
    def _emit(self, kind: str, payload: dict) -> None:
        if self.on_event:
            try:
                self.on_event(kind, payload)
            except Exception:
                pass

    def _log(self, message: str, level: str = "INFO") -> None:
        now = time.strftime("%H:%M:%S")
        self._emit("log", {"time": now, "level": level, "message": message})
        try:
            self.logs_dir.mkdir(parents=True, exist_ok=True)
            with self._log_file.open("a", encoding="utf-8") as fh:
                fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [{level}] {message}\n")
        except OSError:
            pass

    def _on_tool_log(self, line: str) -> None:
        if line.strip():
            self._log(line, "USMT")

    def _progress(self, stage: str, percent: int, detail: str = "", *, tool_eta: Optional[float] = None) -> None:
        # 总进度只进不退：阶段收尾/失败时传入的较小百分比不会导致进度条回跳
        pct = max(self._last_pct, max(0, min(100, int(percent))))
        self._last_pct = pct
        now = time.time()
        elapsed = max(0.0, now - (self._t0 or now))
        eta: Optional[float] = None
        if pct >= 3:
            raw = elapsed * (100 - pct) / pct
            # 指数平滑，避免 USMT 进度跳跃导致剩余时间大幅抖动
            self._eta = raw if self._eta is None else (self._eta * 0.7 + raw * 0.3)
            eta = self._eta
        self._emit(
            "progress",
            {
                "stage": stage,
                "percent": pct,
                "detail": detail,
                "elapsed": round(elapsed, 1),
                "eta": round(eta, 1) if eta is not None else None,
                "stage_eta": round(float(tool_eta), 1) if tool_eta else None,
            },
        )

    def _stage_begin(self, key: str, label: str, percent: int) -> None:
        self._stage_times[key] = time.time()
        self._stage_status[key] = {"key": key, "label": label, "status": "running", "detail": ""}
        self._emit("stage", dict(self._stage_status[key]))
        self._progress(key, percent, label)

    def _stage_finish(self, key: str, status: str, detail: str = "", percent: Optional[int] = None) -> None:
        started = self._stage_times.get(key, time.time())
        info = self._stage_status.setdefault(key, {"key": key, "label": key})
        info.update(
            {
                "status": status,
                "detail": detail,
                "duration": round(time.time() - started, 2),
                "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
        )
        self._emit("stage", dict(info))
        if percent is not None:
            self._progress(key, percent, detail)

    def _stage_record(self, key: str, status: str, detail: str, **extra) -> None:
        started = self._stage_times.get(key, time.time())
        record = {"status": status, "detail": detail, "duration": round(time.time() - started, 2)}
        record.update(extra)
        self._stage_status[key] = {**self._stage_status.get(key, {"key": key}), **record, "status": status}
        self._emit("stage", dict(self._stage_status[key]))

    # -- 主流程 -----------------------------------------------------------
    def run(self) -> JobResult:
        started = time.time()
        self._t0 = started
        self._eta = None
        self._last_pct = 0
        result = JobResult(
            run_id=self.plan.run_id,
            status=STATUS_FAILED,
            exit_code=EXIT_UNEXPECTED,
            started_at=time.strftime("%Y-%m-%d %H:%M:%S"),
            run_dir=str(self.run_dir),
            plan=self.plan.to_dict(),
        )
        try:
            self._precheck()
            self._prepare()
            self._backup()
            self._scan()
            self._load()
            self._verify()
            self._finalize(result)
        except CanceledError as exc:
            result.status = STATUS_CANCELED
            result.exit_code = EXIT_CANCELED
            result.error_code = exc.code
            result.message = exc.message or "用户已取消迁移"
            self._log(result.message, "WARN")
            self._mark_running_stage("canceled", result.message)
        except PrecheckError as exc:
            result.status = STATUS_FAILED
            result.exit_code = exc.exit_code
            result.error_code = exc.code
            result.message = exc.message
            self._log(f"前置检查未通过：{exc.message}", "ERROR")
            self._mark_running_stage("failed", exc.message)
        except ScanError as exc:
            result.status = STATUS_FAILED
            result.exit_code = EXIT_SCAN_FAILED
            result.error_code = exc.code
            result.message = exc.message
            self._log(exc.message, "ERROR")
            self._mark_running_stage("failed", exc.message)
        except LoadError as exc:
            result.status = STATUS_FAILED
            result.exit_code = EXIT_LOAD_FAILED
            result.error_code = exc.code
            result.message = exc.message
            self._log(exc.message, "ERROR")
            self._mark_running_stage("failed", exc.message)
        except BackupError as exc:
            result.status = STATUS_FAILED
            result.exit_code = EXIT_UNEXPECTED
            result.error_code = exc.code
            result.message = exc.message
            self._log(exc.message, "ERROR")
            self._mark_running_stage("failed", exc.message)
        except MigrateError as exc:
            result.status = STATUS_FAILED
            result.exit_code = exc.exit_code
            result.error_code = exc.code
            result.message = exc.message
            self._log(exc.message, "ERROR")
            self._mark_running_stage("failed", exc.message)
        except Exception as exc:  # noqa: BLE001
            result.status = STATUS_FAILED
            result.exit_code = EXIT_UNEXPECTED
            result.error_code = "E9000"
            result.message = f"未预期异常：{exc}"
            self._log(f"未预期异常：{exc}\n{traceback.format_exc()}", "ERROR")
            self._mark_running_stage("failed", str(exc))
        finally:
            try:
                self._cleanup_stale_mounts()
            except Exception:
                pass
            result.finished_at = time.strftime("%Y-%m-%d %H:%M:%S")
            result.duration = round(time.time() - started, 2)
            result.stages = {
                k: {kk: vv for kk, vv in v.items() if kk not in ("key", "label")}
                for k, v in self._stage_status.items()
            }
            result.rollback = self.rollback_record or {}
            self._write_result(result)
            self._emit("done", result.to_dict())
        return result

    def _mark_running_stage(self, status: str, detail: str) -> None:
        for key, info in self._stage_status.items():
            if info.get("status") == "running":
                self._stage_finish(key, status, detail)

    def _cleanup_stale_mounts(self) -> None:
        """USMT 异常退出可能遗留源/目标账户的 HKU 挂载；无活动登录会话时自动卸载。"""
        for label, sid in (("源账户", self.plan.source.sid), ("目标账户", self.plan.target_sid)):
            if not sid:
                continue
            try:
                if not winutil.is_hive_loaded(sid):
                    continue
                if winutil.has_active_logon_session(sid):
                    continue
                if winutil.reg_unload(sid):
                    self._log(f"已清理{label}残留的注册表配置单元挂载（{sid}）", "WARN")
            except Exception:
                pass

    # -- 阶段实现 ---------------------------------------------------------
    def _prepare_usmt_runtime(self) -> None:
        """确保 USMT 依赖完整；若改用运行时副本则同步更新计划与命令中的路径。"""
        if self.usmt is None:
            return
        old_root = Path(self.usmt.root)
        dep = usmt_engine.ensure_usmt_dependencies(self.usmt)
        if not dep.get("changed"):
            return
        if dep.get("note"):
            self._log(dep["note"])
        if not dep.get("ok"):
            # 依赖仍缺失：交给前置检查给出阻塞项
            return
        new_install = dep.get("install") or self.usmt
        new_root = Path(new_install.root)
        self.usmt = new_install
        if new_root == old_root:
            return
        self.plan.usmt_dir = str(new_root)
        # 规则文件（MigApp.xml / Config_AppsAndSettings.xml）同步改指向副本目录
        self.plan.rules = [
            str(new_root / Path(r).name) if Path(r).parent == old_root else r for r in self.plan.rules
        ]
        if self.plan.config_file and Path(self.plan.config_file).parent == old_root:
            self.plan.config_file = str(new_root / Path(self.plan.config_file).name)
        self._rebuild_commands()

    def _precheck(self) -> None:
        self._stage_begin("precheck", "前置检查", 2)
        self._prepare_usmt_runtime()
        if self.skip_precheck:
            self._stage_finish("precheck", "skipped", "已跳过前置检查", 5)
            return
        if self.usmt is None:
            raise UsmtNotFoundError(usmt_engine.install_hint(), code="E2100")
        items = precheck.run_prechecks(self.plan, self.usmt)
        self.precheck_items = [i.to_dict() for i in items]
        summary = precheck.summarize(items)
        errors = [i for i in items if i.status == "error"]
        if errors:
            detail = "；".join(f"{i.title}：{i.detail}" for i in errors)
            raise PrecheckError(f"前置检查未通过（{len(errors)} 项）：{detail}", code="E2001")
        self._stage_finish("precheck", "done", f"通过（警告 {summary['warnings']} 项）", 5)

    def _prepare(self) -> None:
        self._stage_begin("prepare", "准备规则与文件清单", 5)
        self.run_dir.mkdir(parents=True, exist_ok=True)
        if winutil.harden_dir_acl(self.run_dir):
            self._log("已限制运行目录访问权限（仅 Administrators 与 SYSTEM）")
        else:
            self._log("未能限制运行目录 ACL（非 NTFS、非管理员或权限不足），请自行确认暂存包访问权限", "WARN")
        self.store_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        (self.run_dir / "rollback").mkdir(parents=True, exist_ok=True)
        (self.run_dir / "rules").mkdir(parents=True, exist_ok=True)

        # 规则文件（已知文件夹被重定向时，额外纳入原默认目录中的遗留文件）
        try:
            redirects = usmt_rules.redirected_known_folders(self.plan.source.profile_path)
        except Exception:
            redirects = {}
        legacy_dirs = [usmt_rules.USER_FOLDER_CANONICAL.get(k, k) for k in redirects]
        custom = usmt_rules.write_custom_xml(
            self.run_dir / "rules",
            self.plan.options.profile_mode,
            self.plan.options.extra_excludes,
            legacy_redirect_dirs=legacy_dirs,
            conflict_policy=getattr(self.plan.options, "conflict_policy", "source"),
        )
        if custom:
            self._log(f"已生成自定义规则：{custom}")
        if redirects:
            desc = "；".join(
                f"{usmt_rules.USER_FOLDER_CANONICAL.get(k, k)} → {v}" for k, v in sorted(redirects.items())
            )
            self._log(
                f"检测到源账户已知文件夹重定向：{desc}；已按重定向实际位置采集，并同时纳入原默认目录中的遗留文件"
            )
        if self.usmt is not None:
            for r in self.plan.rules:
                if not Path(r).is_file():
                    raise MigrateError(f"规则文件缺失：{r}", code="E2002")

        # 硬链接条件检查（不同卷自动关闭）
        if self.hardlink:
            store_drive = self.store_dir.drive.lower()
            src_drive = Path(self.plan.source.profile_path).drive.lower()
            tgt_drive = Path(self.plan.target_profile or self.plan.source.profile_path).drive.lower()
            if not (store_drive and store_drive == src_drive == tgt_drive):
                raise MigrateError(
                    f"硬链接模式要求工作目录/存储、源与目标配置文件在同一磁盘卷"
                    f"（当前：{store_drive or '?'} / {src_drive or '?'} / {tgt_drive or '?'}）。"
                    "请把工作目录改到同一卷，或关闭硬链接改用压缩暂存包。",
                    code="E2003",
                )

        # 源文件清单（仅启用校验时建立，用于迁移后逐文件比对）
        if self.plan.options.verify:
            self._log(f"正在索引源配置文件：{self.plan.source.profile_path}")
            self.snapshot = verify.snapshot_profile(
                self.plan.source.profile_path,
                self.plan.options.profile_mode,
                extra_excludes=self.plan.options.extra_excludes,
                on_progress=lambda n: self._progress("prepare", 6, f"已索引 {n} 个文件"),
                cancel_event=self.cancel_event,
            )
            if self.cancel_event.is_set():
                raise CanceledError("用户已取消迁移")
            snap_bytes = sum(e.size for e in self.snapshot.values())
            self._log(f"源文件清单完成：{len(self.snapshot)} 个文件，共 {winutil.human_size(snap_bytes)}")
            try:
                (self.run_dir / "snapshot-stats.json").write_text(
                    json.dumps({"files": len(self.snapshot), "bytes": snap_bytes}, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            except OSError:
                pass
        else:
            self.snapshot = {}
            snap_bytes = 0
            self._log("未启用迁移后校验，跳过源文件索引")
        # 目标优先策略：记录迁移前目标文件大小，便于把“保留目标原有同名文件”与校验失败区分
        if (
            getattr(self.plan.options, "conflict_policy", "source") == "target"
            and self.plan.target_profile
            and Path(self.plan.target_profile).is_dir()
        ):
            try:
                self.target_pre_snapshot = verify.snapshot_profile(
                    self.plan.target_profile,
                    self.plan.options.profile_mode,
                    extra_excludes=self.plan.options.extra_excludes,
                )
                self._log(f"已记录迁移前目标文件清单 {len(self.target_pre_snapshot)} 个（用于目标优先策略校验）")
            except Exception as exc:  # noqa: BLE001
                self.target_pre_snapshot = {}
                self._log(f"目标迁移前快照记录失败（不影响迁移）：{exc}", "WARN")

        # 持久化前置检查结果与源文件风险扫描清单（供报告与诊断包使用）
        try:
            if not hasattr(self, "precheck_items"):
                self.precheck_items = []
            (self.run_dir / "precheck.json").write_text(
                json.dumps(self.precheck_items, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except OSError:
            pass
        try:
            self.risks_info = risk_scan.scan_profile_risks(
                self.plan.source.profile_path,
                self.plan.options.profile_mode,
                extra_excludes=self.plan.options.extra_excludes,
            )
        except Exception as exc:  # noqa: BLE001
            self.risks_info = {}
            self._log(f"特殊文件风险扫描未完成（不影响迁移）：{exc}", "WARN")
        try:
            (self.run_dir / "risk-items.json").write_text(
                json.dumps(self.risks_info or {}, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except OSError:
            pass

        # 写入最终计划
        (self.run_dir / "plan.json").write_text(
            json.dumps(self.plan.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        self._stage_finish("prepare", "done", f"索引 {len(self.snapshot)} 个文件（{winutil.human_size(snap_bytes)}）", 8)

    def _rebuild_commands(self) -> None:
        if self.usmt is None:
            return
        rules = [Path(r) for r in self.plan.rules]
        config_path = Path(self.plan.config_file) if self.plan.config_file else None
        self.plan.scan_cmd = usmt_engine.build_scan_command(
            self.usmt,
            self.store_dir,
            rules,
            self.plan.source.qualified,
            self.logs_dir / "scanstate.log",
            self.logs_dir / "scanstate.progress.log",
            hardlink=self.hardlink,
            efs_copyraw=self.plan.options.efs_copyraw,
            config_path=config_path,
        )
        self.plan.load_cmd = usmt_engine.build_load_command(
            self.usmt,
            self.store_dir,
            rules,
            self.plan.mapping_arg,
            self.logs_dir / "loadstate.log",
            self.logs_dir / "loadstate.progress.log",
            hardlink=self.hardlink,
            config_path=config_path,
        )

    def _backup(self) -> None:
        self._stage_begin("backup", "创建回滚点", 8)
        if not self.plan.options.backup:
            self._stage_finish("backup", "skipped", "未启用回滚备份", 12)
            self._log("未启用回滚备份（跳过）", "WARN")
            return
        try:
            self.rollback_record = backup.create_rollback_point(
                self.plan,
                log=lambda m: self._log(m),
                progress=lambda m: self._progress("backup", 12, m),
            )
        except BackupError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise BackupError(f"创建回滚点失败：{exc}") from exc
        detail = "已备份目标配置文件" if self.rollback_record.get("target_profile_backup") else "已记录回滚清单"
        self._stage_finish("backup", "done", detail, 18)

    def _scan(self) -> None:
        self._stage_begin("scan", "采集用户状态（ScanState）", 18)
        if self.usmt is None:
            raise UsmtNotFoundError(usmt_engine.install_hint())
        self._log("执行：" + subprocess.list2cmdline(self.plan.scan_cmd))
        res = usmt_engine.run_tool(
            self.plan.scan_cmd,
            self.logs_dir / "scanstate.log",
            self.logs_dir / "scanstate.progress.log",
            on_log=self._on_tool_log,
            on_progress=lambda p: self._progress(
                "scan",
                18 + (p.get("percent") or 0) * 0.34,
                f"{p.get('phase') or '采集中'} {p.get('percent', 0)}%"
                + (f"（预计 {p.get('total_mb', 0):.0f} MB）" if p.get("total_mb") else ""),
                tool_eta=_tool_eta_seconds(p),
            ),
            cancel_event=self.cancel_event,
            cwd=str(self.usmt.root),
        )
        log_summary = usmt_engine.analyze_log(self.logs_dir / "scanstate.log")
        record = {
            "returncode": res.returncode,
            "duration": round(res.duration, 2),
            "canceled": res.canceled,
            "progress_lines": res.progress_lines,
            "usmt_percent": res.percent,
            "usmt_phase": res.phase,
            "progress_errors": res.progress_errors,
            "error_count": log_summary.error_count,
            "warning_count": log_summary.warning_count,
            "errors": log_summary.errors[:15],
            "warnings": log_summary.warnings[:15],
            "error_summary": log_summary.error_summary[:10],
            "win32_errors": log_summary.win32_errors[-5:],
            "log": str(self.logs_dir / "scanstate.log"),
        }
        if res.canceled:
            self._stage_finish("scan", "canceled", "已取消", 18)
            raise CanceledError("采集阶段被取消")
        status, message = usmt_engine.explain_exit_code("scan", res.returncode, log_summary)
        if status not in ("ok", "warn"):
            first = f"；{log_summary.errors[0]}" if log_summary.errors else ""
            self._stage_finish("scan", "failed", message, 18)
            raise ScanError(f"{message}{first}", code="E3001")
        if not self.store_dir.is_dir() or not any(self.store_dir.iterdir()):
            self._stage_finish("scan", "failed", "存储目录为空", 18)
            raise ScanError(f"ScanState 返回 {res.returncode}，但未生成有效的暂存包：{self.store_dir}", code="E3002")
        self._log(
            f"采集完成：退出码 {res.returncode}，耗时 {res.duration:.1f}s，日志错误 {log_summary.error_count} 条 / 警告 {log_summary.warning_count} 条"
        )
        self._stage_record("scan", "warn" if res.returncode == 3 else "done", message, **record)
        self._progress("scan", 52, f"采集完成（{winutil.human_size(winutil.dir_stats(self.store_dir)[0])}）")

    def _load(self) -> None:
        self._stage_begin("load", "加载到目标账户（LoadState）", 52)
        if self.usmt is None:
            raise UsmtNotFoundError(usmt_engine.install_hint())
        self._log("执行：" + subprocess.list2cmdline(self.plan.load_cmd))
        res = usmt_engine.run_tool(
            self.plan.load_cmd,
            self.logs_dir / "loadstate.log",
            self.logs_dir / "loadstate.progress.log",
            on_log=self._on_tool_log,
            on_progress=lambda p: self._progress(
                "load",
                52 + (p.get("percent") or 0) * 0.36,
                f"{p.get('phase') or '加载中'} {p.get('percent', 0)}%",
                tool_eta=_tool_eta_seconds(p),
            ),
            cancel_event=self.cancel_event,
            cwd=str(self.usmt.root),
        )
        log_summary = usmt_engine.analyze_log(self.logs_dir / "loadstate.log")
        record = {
            "returncode": res.returncode,
            "duration": round(res.duration, 2),
            "canceled": res.canceled,
            "progress_lines": res.progress_lines,
            "usmt_percent": res.percent,
            "usmt_phase": res.phase,
            "progress_errors": res.progress_errors,
            "error_count": log_summary.error_count,
            "warning_count": log_summary.warning_count,
            "errors": log_summary.errors[:15],
            "warnings": log_summary.warnings[:15],
            "error_summary": log_summary.error_summary[:10],
            "win32_errors": log_summary.win32_errors[-5:],
            "log": str(self.logs_dir / "loadstate.log"),
        }
        if res.canceled:
            self._stage_finish("load", "canceled", "已取消", 52)
            raise CanceledError("加载阶段被取消")
        status, message = usmt_engine.explain_exit_code("load", res.returncode, log_summary)
        if status not in ("ok", "warn"):
            first = f"；{log_summary.errors[0]}" if log_summary.errors else ""
            self._stage_finish("load", "failed", message, 52)
            raise LoadError(f"{message}{first}", code="E4001")
        self._log(
            f"加载完成：退出码 {res.returncode}，耗时 {res.duration:.1f}s，日志错误 {log_summary.error_count} 条 / 警告 {log_summary.warning_count} 条"
        )
        # 刷新目标配置文件路径（正常情况下不变）
        try:
            for p in winutil.list_profiles():
                if self.plan.target_sid and p.sid.lower() == self.plan.target_sid.lower():
                    if p.profile_path and p.profile_path.lower() != self.plan.target_profile.lower():
                        self._log(f"目标配置文件路径变更为：{p.profile_path}", "WARN")
                        self.plan.target_profile = p.profile_path
                    break
        except Exception:
            pass
        if not Path(self.plan.source.profile_path).is_dir():
            self._log("源配置文件目录已不存在（可能被 USMT 移动）。暂存包已保留，可用于恢复或重新加载。", "WARN")
        if self.hardlink:
            # 硬链接还原出的文件与源账户文件是同一对象，ACL 仍属于源账户；必须为目标账户
            # 递归授予完全控制，否则目标账户登录后无法打开自己的文件（黑屏/程序打不开）。
            self._log("硬链接模式：正在为迁移后的目标配置文件递归授予目标账户完全控制权限…")
            ok, msg = winutil.grant_profile_full_control(
                self.plan.target_profile, self.plan.target_sid, self.plan.target_qualified
            )
            if not ok:
                self._stage_finish("load", "failed", "硬链接权限校正失败", 52)
                raise MigrateError(
                    f"硬链接模式需要为目标账户授予配置文件权限，但操作失败：{msg}。"
                    f"请以管理员身份手动执行：icacls \"{self.plan.target_profile}\" /grant \"*{self.plan.target_sid}:(OI)(CI)F\" /T /C",
                    code="E4002",
                )
            self._log(f"硬链接模式权限校正完成：{msg}")
        # LoadState 后处理：重写快捷方式内嵌的源路径 + 清理离线目标环境变量中的旧路径/TEMP/TMP
        self.postprocess_info: dict = {}
        tgt_prof = self.plan.target_profile or ""
        if tgt_prof and Path(tgt_prof).is_dir():
            try:
                reps = postprocess.build_path_replacements(self.plan.source.profile_path, tgt_prof)
                lnk_res = postprocess.rewrite_shortcuts_in_tree(tgt_prof, reps)
                self.postprocess_info["shortcuts"] = lnk_res
                self._log(
                    f"快捷方式路径修正：检查 {lnk_res.get('checked', 0)} 个 .lnk，重写 {lnk_res.get('updated', 0)} 个指向源路径的快捷方式"
                )
                if lnk_res.get("errors"):
                    self._log(f"部分快捷方式重写失败（不影响迁移）：{'; '.join(lnk_res['errors'][:3])}", "WARN")
            except Exception as exc:  # noqa: BLE001
                self._log(f"快捷方式路径重写未完成（不影响迁移）：{exc}", "WARN")
            try:
                env_res = postprocess.fix_environment_values(
                    tgt_prof, self.plan.source.profile_path,
                    log=lambda m, lv="INFO": self._log(m, lv),
                )
                self.postprocess_info["environment"] = env_res
                if env_res.get("available") and not env_res.get("unloaded", True):
                    message += "（注意：目标 NTUSER.DAT 卸载未成功，登录目标账户前请重启计算机）"
            except Exception as exc:  # noqa: BLE001
                self._log(f"环境变量修正未完成（不影响迁移）：{exc}", "WARN")
        self._stage_record("load", "warn" if res.returncode == 3 else "done", message, **record)
        self._progress("load", 88, "加载完成")

    def _verify(self) -> None:
        self._stage_begin("verify", "校验迁移结果", 88)
        if not self.plan.options.verify:
            self._stage_finish("verify", "skipped", "未启用迁移后校验", 95)
            self._log("未启用迁移后校验（跳过）", "WARN")
            return
        target_root = self.plan.target_profile
        if not target_root or not Path(target_root).is_dir():
            raise MigrateError("目标配置文件目录不存在，无法校验", code="E7003")
        if self.cancel_event.is_set():
            raise CanceledError("用户已取消迁移")

        file_result = verify.verify_files(
            self.snapshot,
            target_root,
            mode=self.plan.options.profile_mode,
            conflict_policy=getattr(self.plan.options, "conflict_policy", "source"),
            target_pre_snapshot=self.target_pre_snapshot,
            on_progress=lambda done, total: self._progress("verify", 88 + (done / max(total, 1)) * 6, f"比对文件 {done}/{total}"),
            cancel_event=self.cancel_event,
        )
        if self.plan.options.deep_verify and self.snapshot:
            deep = verify.verify_files_deep(
                self.snapshot,
                self.plan.source.profile_path,
                target_root,
                cancel_event=self.cancel_event,
                conflict_policy=getattr(self.plan.options, "conflict_policy", "source"),
                target_pre_snapshot=self.target_pre_snapshot,
            )
            file_result["deep"] = deep
            critical_hash = deep.get("mismatch_critical")
            if critical_hash is None:
                critical_hash = [rel for rel in deep.get("mismatch", []) if usmt_rules.is_critical_dir(rel)]
            critical_hash_count = int(deep.get("mismatch_critical_count", len(critical_hash)))
            if critical_hash_count:
                file_result["status"] = "failed"
                file_result["passed"] = False
                file_result["hash_mismatch"] = critical_hash
                file_result["summary"] += f"；深度校验发现 {critical_hash_count} 个个人文件哈希不一致"
            elif deep.get("mismatch_count"):
                if file_result["status"] == "ok":
                    file_result["status"] = "warn"
                file_result["summary"] += f"；深度校验：{deep['mismatch_count']} 个 AppData 文件哈希不一致"

        self._progress("verify", 95, "校验 HKCU 注册表设置…")
        reg_result = verify.verify_registry(self.plan.source.profile_path, target_root)
        self.verify_result = {"files": file_result, "registry": reg_result, "target_profile": target_root}

        self._log("文件校验：" + file_result["summary"])
        self._log("注册表校验：" + reg_result.get("summary", reg_result.get("message", "")))
        if file_result.get("missing_critical"):
            self._log("缺失的个人文件（前 20 个）：" + "；".join(file_result["missing_critical"][:20]), "WARN")
        if file_result.get("mismatch_critical"):
            self._log("大小不一致的个人文件（前 20 个）：" + "；".join(file_result["mismatch_critical"][:20]), "WARN")
        if file_result.get("mismatch_regenerated"):
            self._log(
                "系统生成的 Links 快捷方式保留目标账户版本（非阻塞）："
                + "；".join(file_result["mismatch_regenerated"][:20])
            )

        overall = "done"
        detail = file_result["summary"]
        if file_result["status"] == "failed":
            overall = "failed"
        elif file_result["status"] == "warn" or reg_result.get("status") == "warn":
            overall = "warn"
            if reg_result.get("status") == "warn":
                detail += "；注册表校验：" + ("未执行" if not reg_result.get("available") else "未通过")
        self._stage_finish("verify", overall, detail, 98)

    def _finalize(self, result: JobResult) -> None:
        self._stage_begin("finalize", "收尾与报告", 98)
        verify_info = getattr(self, "verify_result", {})
        file_status = verify_info.get("files", {}).get("status") if verify_info else None
        reg = (verify_info.get("registry") or {}) if verify_info else {}
        reg_status = reg.get("status")
        scan_status = self._stage_status.get("scan", {}).get("status")
        load_status = self._stage_status.get("load", {}).get("status")
        hardlink_mode = bool(self.plan.options.hardlink)

        if file_status == "failed":
            result.status = STATUS_FAILED
            result.exit_code = EXIT_VERIFY_FAILED
            result.error_code = "E7003"
            result.message = "迁移已执行，但校验发现个人文件缺失或内容不一致，请查看校验报告"
        elif (
            file_status == "warn"
            or reg_status == "warn"
            or scan_status == "warn"
            or load_status == "warn"
            or hardlink_mode
        ):
            result.status = STATUS_WARNING
            result.exit_code = EXIT_OK
            result.error_code = ""
            reasons: list[str] = []
            if hardlink_mode:
                reasons.append(
                    f"硬链接模式：请立即关机/注销并用目标账户登录确认，随后停用并删除源账户（{self.plan.source.qualified}）的配置文件；"
                    "切勿再用源账户登录或修改其文件，本模式不支持回滚"
                )
            if file_status == "warn":
                files_info = verify_info.get("files") or {}
                bits: list[str] = []
                regen_n = int(files_info.get("mismatch_regenerated_count") or 0)
                if regen_n:
                    bits.append(f"{regen_n} 个系统生成的 Links 快捷方式保留目标账户版本（非阻塞）")
                if files_info.get("missing_appdata_count") or files_info.get("mismatch_appdata_count"):
                    bits.append("部分 AppData 缓存未完全一致")
                reasons.append("文件校验：" + ("；".join(bits) if bits else "存在警告"))
            if reg_status == "warn":
                if not reg.get("available"):
                    why = reg.get("message") or reg.get("summary") or "原因未知"
                    reasons.append(f"注册表校验未执行（{why}）")
                else:
                    reasons.append("注册表校验未通过（HKCU 键保留率低于阈值）")
            if scan_status == "warn" or load_status == "warn":
                reasons.append("USMT 阶段存在非致命警告")
            result.message = "迁移完成，但存在警告：" + "；".join(reasons) + "；请查看日志与校验报告"
        elif not self.plan.options.verify:
            result.status = STATUS_SUCCESS
            result.exit_code = EXIT_OK
            result.error_code = ""
            result.message = "迁移完成（未启用迁移后校验，请登录目标账户确认数据）"
        else:
            result.status = STATUS_SUCCESS
            result.exit_code = EXIT_OK
            result.error_code = ""
            result.message = "迁移完成，文件与注册表校验通过"
        result.verify = verify_info
        result.plan = self.plan.to_dict()
        # 汇总可补拷的漏迁文件（日志跳过路径 + 校验缺失项；只保留源仍存在且目标仍缺失者）
        try:
            # 注意：此处 result.json 尚未写入，必须把内存中的 verify_result 直接传入，避免漏掉未写日志的缺失文件
            cands = retry_files.collect_skipped_candidates(
                self.run_dir,
                max_candidates=3000,
                verify_files_info=(verify_info.get("files") or {}),
            )
            result.skipped_files = [c["rel"] for c in cands if c["src_exists"] and not c["exists_on_target"]]
        except Exception as exc:  # noqa: BLE001
            self._log(f"漏迁文件清单汇总未完成：{exc}", "WARN")
            result.skipped_files = list((verify_info.get("files") or {}).get("missing_critical") or [])[:500]

        # 清理暂存包（仅在成功且用户明确不保留时）
        if result.status == STATUS_SUCCESS and not self.plan.options.keep_store and self.store_dir.is_dir():
            try:
                shutil.rmtree(self.store_dir)
                self._log("已按选项删除暂存包（store）")
            except OSError as exc:
                self._log(f"删除暂存包失败：{exc}", "WARN")

        self._stage_finish("finalize", "done", result.message, 100)
        self._log(f"任务结束：{result.message}（退出码 {result.exit_code}）", "INFO" if result.exit_code == 0 else "ERROR")

    # -- 结果落盘 ---------------------------------------------------------
    def _write_result(self, result: JobResult) -> None:
        try:
            self.run_dir.mkdir(parents=True, exist_ok=True)
            (self.run_dir / "result.json").write_text(
                json.dumps(result.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
            )
            (self.run_dir / "report.txt").write_text(self._build_report(result), encoding="utf-8")
            runs_dir = self.run_dir.parent
            if runs_dir.name.lower() == "runs":
                work_root = runs_dir.parent
                (work_root / "last_run.json").write_text(
                    json.dumps(
                        {
                            "run_id": result.run_id,
                            "run_dir": str(self.run_dir),
                            "status": result.status,
                            "finished_at": result.finished_at,
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )
        except OSError:
            pass

    def _build_report(self, result: JobResult) -> str:
        p = self.plan
        lines = [
            f"{'=' * 70}",
            "USMT 用户状态迁移报告",
            f"{'=' * 70}",
            f"任务编号：{p.run_id}",
            f"迁移场景：{SCENARIO_LABELS.get(p.scenario, p.scenario)}",
            f"源账户：  {p.source.qualified}（{p.source.profile_path}）",
            (
                f"可迁移数据：{winutil.human_size(p.source_migratable_bytes)}"
                + (f"（{p.source_migratable_files} 个文件）" if p.source_migratable_files is not None else "")
                if p.source_migratable_bytes is not None
                else "可迁移数据：未统计"
            ),
            f"目标账户：{p.target_qualified}（{p.target_profile or '未找到配置文件'}）",
            f"映射参数：{p.mapping_arg}",
            f"迁移模式：{p.options.profile_mode}",
            (
                "同名文件策略：目标优先，保留目标已有同名文件（MigXmlHelper.DestinationPriority）"
                if getattr(p.options, "conflict_policy", "source") == "target"
                else "同名文件策略：源文件覆盖目标（MigXmlHelper.SourcePriority）"
            ),
            f"回滚备份：{'启用' if p.options.backup else '关闭'}    校验：{'启用' if p.options.verify else '关闭'}    硬链接：{'启用' if self.hardlink else '关闭'}",
            f"开始时间：{result.started_at}    结束时间：{result.finished_at}    耗时：{result.duration:.1f}s",
            f"结果状态：{result.status}（退出码 {result.exit_code}）",
            f"结果说明：{result.message}",
            "",
            "── 阶段记录 ──",
        ]
        for key, info in self._stage_status.items():
            lines.append(f"  {info.get('label', key):<24} {info.get('status', ''):<10} {info.get('duration', 0)}s  {info.get('detail', '')}")
        if result.verify:
            files = result.verify.get("files") or {}
            reg = result.verify.get("registry") or {}
            lines.extend(["", "── 校验结果 ──"])
            if files:
                lines.append(f"  文件：{files.get('summary', '')}")
                if files.get("missing_critical"):
                    lines.append("  缺失的个人文件：")
                    lines.extend(f"    - {r}" for r in files["missing_critical"][:40])
                if files.get("mismatch_critical"):
                    lines.append("  大小不一致的个人文件：")
                    lines.extend(f"    - {r}" for r in files["mismatch_critical"][:40])
                if files.get("mismatch_regenerated"):
                    lines.append("  系统生成的文件夹快捷方式（保留目标账户版本，非阻塞）：")
                    lines.extend(f"    - {r}" for r in files["mismatch_regenerated"][:40])
            if reg:
                lines.append(f"  注册表：{reg.get('summary') or reg.get('message', '')}")
        # 特殊文件与漏迁清单
        risks = getattr(self, "risks_info", None) or {}
        try:
            if not risks and (self.run_dir / "risk-items.json").is_file():
                risks = json.loads((self.run_dir / "risk-items.json").read_text(encoding="utf-8"))
        except Exception:
            risks = {}
        if risks:
            efs = risks.get("efs") or {}
            cloud = risks.get("cloud") or {}
            lp = risks.get("long_paths") or {}
            if efs.get("count") or cloud.get("count") or lp.get("count"):
                lines.extend(["", "── 特殊文件与路径风险提示 ──"])
                if efs.get("count"):
                    lines.append(f"  EFS 加密文件：{efs['count']} 个（密文原样复制时目标账户需导入源 EFS 证书 .pfx 才能打开）：")
                    for r in (efs.get("files") or efs.get("samples") or [])[:50]:
                        lines.append(f"    - {r}")
                    if len(efs.get("files") or []) > 50:
                        lines.append(f"    …（其余见 risk-items.json，共 {efs['count']} 个）")
                if cloud.get("count"):
                    lines.append(f"  云盘“仅在线”占位文件：{cloud['count']} 个（采集可能触发下载或跳过）")
                if lp.get("count"):
                    lines.append(f"  超长路径（>{risk_scan.LONG_PATH_WARN_LEN} 字符）：{lp['count']} 个（超过 260 字符 {lp.get('over_260', 0)} 个）")
                    for s in (lp.get("samples") or [])[:15]:
                        lines.append(f"    - {s}")
        if result.skipped_files:
            lines.extend([
                "",
                "── 漏迁 / 跳过文件清单（源仍存在、目标缺失）──",
                f"  共 {len(result.skipped_files)} 个。可在 GUI 执行迁移结果卡片点击“补拷漏迁文件”，",
                "  或通过迁移后处理接口 retry_files.retry_missing_files(run_dir) 定向补拷（不覆盖目标已有文件）。",
            ])
            for r in result.skipped_files[:150]:
                lines.append(f"    - {r}")
            if len(result.skipped_files) > 150:
                lines.append(f"    …（其余 {len(result.skipped_files) - 150} 个略，可在结果页直接补拷）")
        pp = getattr(self, "postprocess_info", None) or {}
        if pp:
            lines.extend(["", "── 迁移后路径修正（快捷方式与环境变量）──"])
            lnk = pp.get("shortcuts") or {}
            env = pp.get("environment") or {}
            if lnk:
                lines.append(f"  快捷方式：检查 {lnk.get('checked', 0)} 个，重写目标路径 {lnk.get('updated', 0)} 个")
            if env:
                lines.append(f"  环境变量：{env.get('message', '')}")
        if p.options.hardlink:
            lines.extend([
                "",
                "── 硬链接模式注意事项（重要）──",
                f"  1. 硬链接模式下源账户（{p.source.qualified}）与目标账户（{p.target_qualified}）共享同一批文件对象，",
                "     仅允许“迁移后立即停用并删除源账户”的用法；迁移后切勿再用源账户登录或修改其文件。",
                "  2. 已为目标配置文件递归授予目标账户完全控制权限；源账户删除前不要运行清理工具。",
                "  3. 本模式未创建回滚备份，不支持自动回滚；请按“关机 → 用目标账户登录确认 → 停用并删除源账户”的顺序操作。",
            ])
        lines.extend(["", "── 命令 ──"])
        lines.append("  ScanState: " + subprocess.list2cmdline(p.scan_cmd))
        lines.append("  LoadState: " + subprocess.list2cmdline(p.load_cmd))
        lines.extend(["", "── 产物 ──"])
        lines.append(f"  运行目录：{self.run_dir}")
        lines.append(f"  暂存包：  {self.store_dir}")
        lines.append(f"  日志：    {self.logs_dir}")
        lines.append(f"  回滚点：  {self.run_dir / 'rollback'}")
        lines.append("")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# 历史与回滚入口
# ---------------------------------------------------------------------------

def list_history(work_root: str) -> list[dict]:
    """列出工作目录下的历史任务（按时间倒序）。"""
    runs_dir = Path(work_root) / "runs"
    if not runs_dir.is_dir():
        return []
    out: list[dict] = []
    for child in runs_dir.iterdir():
        if not child.is_dir():
            continue
        res_file = child / "result.json"
        if res_file.is_file():
            try:
                data = json.loads(res_file.read_text(encoding="utf-8"))
                rolled_back = False
                rb_result = child / "rollback-result.json"
                if rb_result.is_file():
                    try:
                        rb_data = json.loads(rb_result.read_text(encoding="utf-8"))
                        rolled_back = rb_data.get("status") == "success"
                    except Exception:
                        rolled_back = False
                out.append(
                    {
                        "run_id": data.get("run_id", child.name),
                        "run_dir": str(child),
                        "status": data.get("status", ""),
                        "message": data.get("message", ""),
                        "started_at": data.get("started_at", ""),
                        "finished_at": data.get("finished_at", ""),
                        "duration": data.get("duration", 0),
                        "source": (data.get("plan") or {}).get("source", {}).get("qualified", ""),
                        "target": (data.get("plan") or {}).get("target_account", ""),
                        "scenario": (data.get("plan") or {}).get("scenario", ""),
                        "has_rollback": (child / "rollback" / "rollback.json").is_file(),
                        "rolled_back": rolled_back,
                    }
                )
                continue
            except Exception:
                pass
        rb = child / "rollback" / "rollback.json"
        if rb.is_file():
            try:
                rec = json.loads(rb.read_text(encoding="utf-8"))
            except Exception:
                rec = {}
            out.append(
                {
                    "run_id": child.name,
                    "run_dir": str(child),
                    "status": "interrupted",
                    "message": "任务未正常结束（可能被中断）",
                    "started_at": rec.get("created_at", ""),
                    "finished_at": "",
                    "duration": 0,
                    "source": (rec.get("source") or {}).get("qualified", ""),
                    "target": (rec.get("target") or {}).get("qualified", ""),
                    "scenario": rec.get("scenario", ""),
                    "has_rollback": True,
                    "rolled_back": False,
                }
            )
    out.sort(key=lambda x: (x.get("finished_at") or x.get("started_at") or ""), reverse=True)
    return out


def rollback_by_run_id(work_root: str, run_id: str, log: Callable[[str], None] = None) -> dict:
    run_dir = Path(work_root) / "runs" / run_id
    if not run_dir.is_dir():
        raise MigrateError(f"未找到任务目录：{run_dir}", code="E5101")
    return backup.rollback_run(run_dir, log=log)
