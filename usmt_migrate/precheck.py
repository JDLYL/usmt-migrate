"""迁移前置检查：权限、USMT、账户与配置文件状态、会话占用、磁盘空间、路径等。"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from . import risk_scan, usmt_engine, winutil
from .models import (
    CheckItem,
    MigrationPlan,
    SCENARIO_DOMAIN_TO_DOMAIN,
    SCENARIO_LOCAL_TO_DOMAIN,
)
from .usmt_engine import UsmtInstall, install_hint

MARGIN_BYTES = 300 * 1024 * 1024
MB = 1024 * 1024
STORE_RATIO = 0.65  # USMT 压缩暂存包约为可迁移数据的 50%–70%，取中值估算


def hardlink_same_volume(store_dir: str, source_profile: str, target_profile: str) -> bool:
    """硬链接要求暂存存储、源配置文件与目标配置文件位于同一磁盘卷。"""
    try:
        store_drive = Path(store_dir).drive.lower() if store_dir else ""
        src_drive = Path(source_profile).drive.lower() if source_profile else ""
        tgt_drive = Path(target_profile or source_profile).drive.lower() if (target_profile or source_profile) else ""
    except Exception:
        return False
    return bool(store_drive and store_drive == src_drive == tgt_drive)


def estimate_space(
    *,
    source_size: int = 0,
    migratable_size: Optional[int] = None,
    target_exists: bool = False,
    target_size: int = 0,
    backup: bool = False,
    hardlink: bool = False,
    hardlink_ok: bool = False,
) -> dict:
    """估算磁盘需求（字节）。

    * ``migratable_size`` 为按迁移规则统计出的可迁移数据量；未知时退回配置文件总大小粗估。
    * 硬链接生效时（同卷），暂存包与目标文件与源共享数据块，仅需少量注册表/元数据空间。
    * 未勾选回滚备份时 ``backup_need`` 为 0，且不计入总量。
    """
    data = int(migratable_size) if migratable_size is not None else int(source_size or 0)
    target_size = int(target_size or 0)
    hardlink_applied = bool(hardlink and hardlink_ok)
    if hardlink_applied:
        store_need = 64 * MB if data > 0 else 0
        target_need = max(128 * MB, int(data * 0.02)) if data > 0 else 0
    else:
        store_need = int(data * STORE_RATIO)
        if target_exists:
            target_need = max(0, data - target_size)
        else:
            target_need = data
    backup_need = target_size if backup else 0
    total = store_need + target_need + backup_need + MARGIN_BYTES
    return {
        "source_size": int(source_size or 0),
        "data_size": data,
        "store_need": store_need,
        "target_need": target_need,
        "backup_need": backup_need,
        "total_need": total,
        "hardlink_applied": hardlink_applied,
        "estimated": migratable_size is not None,
    }


def estimate_duration_detail(
    *,
    data_size: int,
    target_size: int = 0,
    backup: bool = False,
    hardlink: bool = False,
    hardlink_ok: bool = False,
    verify: bool = True,
    deep_verify: bool = False,
) -> dict:
    """分阶段粗估耗时（秒），每项为 (乐观, 保守)。

    吞吐量为经验假设：普通模式采集约 30–70 MB/s、加载约 20–45 MB/s；硬链接模式更快。
    实际耗时受磁盘类型（SSD/HDD）、文件数量与安全软件影响，仅供参考。
    回滚备份只备份**目标**配置文件：目标不存在或为空时不产生备份耗时。
    """
    gb = max(0.0, float(data_size or 0)) / (1024 ** 3)
    if hardlink and hardlink_ok:
        scan_low, scan_high = 30 + gb * 3, 90 + gb * 7
        load_low, load_high = 30 + gb * 3, 90 + gb * 8
    else:
        scan_low, scan_high = 20 + gb * (1024 / 70), 60 + gb * (1024 / 30)
        load_low, load_high = 25 + gb * (1024 / 45), 60 + gb * (1024 / 20)
    backup_low = backup_high = 0.0
    if backup and target_size:
        tgb = float(target_size) / (1024 ** 3)
        backup_low = 3 + tgb * 1024 / 120
        backup_high = 8 + tgb * 1024 / 50
    verify_low, verify_high = (5.0, 15.0) if verify else (0.0, 0.0)
    if deep_verify and gb:
        verify_high += gb * 60
    total_low = scan_low + load_low + backup_low + verify_low
    total_high = scan_high + load_high + backup_high + verify_high
    return {
        "scan": (int(max(1, scan_low)), int(max(2, scan_high))),
        "load": (int(max(1, load_low)), int(max(2, load_high))),
        "backup": (int(backup_low), int(backup_high)),
        "verify": (int(verify_low), int(verify_high)),
        "total": (int(max(30, total_low)), int(max(60, total_high))),
    }


def estimate_duration(
    *,
    data_size: int,
    target_size: int = 0,
    backup: bool = False,
    hardlink: bool = False,
    hardlink_ok: bool = False,
    verify: bool = True,
    deep_verify: bool = False,
) -> tuple[int, int]:
    """粗估总耗时（秒），返回 (乐观, 保守)。"""
    return estimate_duration_detail(
        data_size=data_size,
        target_size=target_size,
        backup=backup,
        hardlink=hardlink,
        hardlink_ok=hardlink_ok,
        verify=verify,
        deep_verify=deep_verify,
    )["total"]


def estimate_requirements(plan: MigrationPlan) -> dict:
    """按迁移计划估算磁盘需求（字节）。"""
    src_path = plan.source.profile_path
    store_dir = plan.store_dir or plan.options.work_root
    hl_ok = hardlink_same_volume(store_dir, src_path, plan.target_profile or src_path)
    return estimate_space(
        source_size=plan.source.size_bytes or 0,
        migratable_size=plan.source_migratable_bytes,
        target_exists=bool(plan.target_profile_exists and plan.target_profile),
        target_size=plan.target_profile_size or 0,
        backup=bool(plan.options.backup),
        hardlink=bool(plan.options.hardlink),
        hardlink_ok=hl_ok,
    )


def estimate_plan_duration(plan: MigrationPlan) -> tuple[int, int]:
    src_path = plan.source.profile_path
    store_dir = plan.store_dir or plan.options.work_root
    hl_ok = hardlink_same_volume(store_dir, src_path, plan.target_profile or src_path)
    data = plan.source_migratable_bytes if plan.source_migratable_bytes is not None else (plan.source.size_bytes or 0)
    return estimate_duration(
        data_size=data,
        target_size=plan.target_profile_size or 0,
        backup=bool(plan.options.backup),
        hardlink=bool(plan.options.hardlink),
        hardlink_ok=hl_ok,
        verify=bool(plan.options.verify),
        deep_verify=bool(plan.options.deep_verify),
    )


def space_by_volume(req: dict, work_root: str, target_profile: str, source_profile: str = "") -> list[dict]:
    """把空间需求拆分到各磁盘卷。

    * 工作目录所在卷：暂存包 + 回滚备份（备份写在运行目录 rollback 下）+ 余量
    * 目标配置文件所在卷：目标展开 + 余量（跨卷时单独校验，不能只看工作目录盘）
    """
    target_path = target_profile or source_profile
    work_drive = Path(work_root).drive.upper() if work_root else ""
    target_drive = Path(target_path).drive.upper() if target_path else work_drive
    if not work_drive or not target_drive or work_drive == target_drive:
        return [
            {
                "drive": work_drive,
                "same_volume": True,
                "label": "工作目录卷",
                "path": work_root,
                "need": req["total_need"],
                "store_need": req["store_need"],
                "target_need": req["target_need"],
                "backup_need": req["backup_need"],
                "margin": MARGIN_BYTES,
            }
        ]
    return [
        {
            "drive": work_drive,
            "same_volume": False,
            "label": "工作目录卷",
            "path": work_root,
            "need": req["store_need"] + req["backup_need"] + MARGIN_BYTES,
            "store_need": req["store_need"],
            "target_need": 0,
            "backup_need": req["backup_need"],
            "margin": MARGIN_BYTES,
        },
        {
            "drive": target_drive,
            "same_volume": False,
            "label": "目标配置文件卷",
            "path": target_path,
            "need": req["target_need"] + MARGIN_BYTES,
            "store_need": 0,
            "target_need": req["target_need"],
            "backup_need": 0,
            "margin": MARGIN_BYTES,
        },
    ]


def _under(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except Exception:
        return False


def run_prechecks(
    plan: MigrationPlan,
    usmt: Optional[UsmtInstall],
    *,
    current_sid: Optional[str] = None,
    current_account: Optional[tuple[str, str]] = None,
    profiles: Optional[list] = None,
) -> list[CheckItem]:
    """执行全部前置检查，返回检查项列表。"""
    items: list[CheckItem] = []
    computer = winutil.get_computer_name()
    joined, join_name = winutil.get_join_info()
    cur_sid = current_sid if current_sid is not None else winutil.current_sid()
    cur_dom, cur_user = current_account or winutil.current_user()
    cur_qual = f"{cur_dom}\\{cur_user}" if cur_dom else cur_user
    if profiles is None:
        profiles = winutil.list_profiles()

    # 会话占用以传入的最新 profiles 为准（plan 里的 loaded 是构建计划时的快照）
    def _fresh_loaded(sid: str, fallback: bool) -> bool:
        if sid:
            for prof in profiles:
                if prof.sid and prof.sid.lower() == sid.lower():
                    return bool(prof.loaded)
        return bool(fallback)

    source_loaded = _fresh_loaded(plan.source.sid, plan.source.loaded)
    target_loaded = _fresh_loaded(plan.target_sid, plan.target_profile_loaded)

    # 1. 操作系统
    if not winutil.is_windows():
        items.append(CheckItem("os", "操作系统", "error", "本工具仅支持 Windows 10/11", "请在目标 Windows 计算机上运行"))
    else:
        major, _minor, build = winutil.get_os_version()
        if major < 10:
            items.append(CheckItem("os", "操作系统", "error", f"当前系统 {winutil.get_os_label()} 不受支持", "需要 Windows 10 / 11"))
        elif build < 19041:
            items.append(CheckItem("os", "操作系统", "warn", f"{winutil.get_os_label()}，版本较旧", "建议 Windows 10 2004 及以上或 Windows 11"))
        else:
            items.append(CheckItem("os", "操作系统", "ok", winutil.get_os_label()))

    # 2. 管理员权限
    if winutil.is_admin():
        items.append(CheckItem("admin", "管理员权限", "ok", f"已以管理员身份运行（{cur_qual}）"))
    else:
        items.append(
            CheckItem(
                "admin", "管理员权限", "error",
                f"当前进程不是管理员（{cur_qual}）",
                "右键程序选择“以管理员身份运行”，或使用界面上的“以管理员身份重启”",
            )
        )

    # 3. USMT
    if usmt is None:
        items.append(CheckItem("usmt", "Microsoft USMT", "error", "未检测到 scanstate.exe / loadstate.exe", install_hint()))
    else:
        missing = [n for n in ("scanstate.exe", "loadstate.exe", "MigApp.xml") if not (usmt.root / n).is_file()]
        if missing:
            items.append(CheckItem("usmt", "Microsoft USMT", "error", f"USMT 目录缺少：{', '.join(missing)}", "请重新安装 Windows ADK 的“用户状态迁移工具”组件"))
        else:
            ver = f" v{usmt.version}" if usmt.version else ""
            base_detail = f"{usmt.root}（{usmt.arch}{ver}）"
            # scanstate/loadstate 延迟加载 HWCOMPAT.dll，其又静态依赖 MIGISOL.dll；
            # 两者不在 USMT\amd64 目录内，而在 ADK 的 Windows Setup\<arch>\Sources 下。
            # 先尝试自动补齐；仍缺失则阻塞（否则 ScanState 必以 0xC06D007E 异常退出）。
            deps = usmt_engine.ensure_usmt_dependencies(usmt)
            if deps.get("ok"):
                if deps.get("changed"):
                    note = deps.get("note") or "已自动补齐 USMT 延迟加载依赖"
                    items.append(CheckItem("usmt", "Microsoft USMT", "ok", f"{base_detail}；{note}"))
                else:
                    items.append(CheckItem("usmt", "Microsoft USMT", "ok", base_detail))
            else:
                dep_missing = deps.get("missing") or usmt_engine.missing_dependencies(usmt)
                reason = f"；{deps['error']}" if deps.get("error") else ""
                if dep_missing:
                    problem = (
                        f"缺少延迟加载依赖：{', '.join(dep_missing)}；"
                        "ScanState 会在扫描阶段以 0xC06D007E（延迟加载 DLL 失败：模块未找到）异常退出"
                    )
                else:
                    problem = "延迟加载依赖无法正常加载；ScanState 可能以 0xC06D007E（模块未找到）异常退出"
                items.append(
                    CheckItem(
                        "usmt", "Microsoft USMT", "error",
                        f"{base_detail} {problem}{reason}",
                        "处理方式（任选其一）：\n"
                        "  1. 使用新版便携包（内置已补齐 hwcompat.dll / migisol.dll / dismapi.dll / servicingcommon.dll 的 USMT）；\n"
                        "  2. 安装完整 Windows ADK（含 Deployment Tools，提供 Windows Setup\\amd64\\Sources 下的四个 DLL）后重新检测；\n"
                        "  3. 手动把与当前 USMT 同版本的上述四个 DLL 复制到该 USMT 目录，"
                        "或放入环境变量 USMT_DEPS_DIR 指向的目录后重新检测。",
                    )
                )

    # 4. 场景与账户类型
    scenario_ok = True
    if plan.scenario == SCENARIO_LOCAL_TO_DOMAIN:
        if plan.source.kind != "local":
            scenario_ok = False
            items.append(
                CheckItem(
                    "scenario", "迁移场景", "error",
                    f"源账户 {plan.source.qualified} 不是本地账户（类型：{plan.source.kind_label}）",
                    "本地 → 域场景请选择本机已有的本地账户作为源；域账户迁移请改用“域账户 → 域账户”场景",
                )
            )
        elif plan.target_domain.lower() == computer.lower():
            scenario_ok = False
            items.append(
                CheckItem(
                    "scenario", "迁移场景", "error",
                    f"目标域“{plan.target_domain}”是本机计算机名，不是域",
                    "请输入 DOMAIN\\用户名 形式的域账户，例如 EXAMPLE\\zhangsan",
                )
            )
        else:
            items.append(CheckItem("scenario", "迁移场景", "ok", f"本地账户 {plan.source.qualified} → 域账户 {plan.target_qualified}"))
    elif plan.scenario == SCENARIO_DOMAIN_TO_DOMAIN:
        if plan.source.kind != "domain":
            scenario_ok = False
            items.append(
                CheckItem(
                    "scenario", "迁移场景", "error",
                    f"源账户 {plan.source.qualified} 不是域账户（类型：{plan.source.kind_label}）",
                    "域 → 域场景请选择本机已有的域账户作为源",
                )
            )
        elif plan.source.qualified.lower() == plan.target_qualified.lower():
            scenario_ok = False
            items.append(CheckItem("scenario", "迁移场景", "error", "源账户与目标账户相同", "请选择不同的目标域账户"))
        else:
            items.append(CheckItem("scenario", "迁移场景", "ok", f"域账户 {plan.source.qualified} → {plan.target_qualified}"))
    else:
        scenario_ok = False
        items.append(CheckItem("scenario", "迁移场景", "error", f"未知场景：{plan.scenario}"))

    if scenario_ok and plan.scenario == SCENARIO_LOCAL_TO_DOMAIN and not joined:
        items.append(
            CheckItem(
                "domain_join", "域环境", "warn",
                f"本机当前未加入域（{join_name or 'WORKGROUP'}）",
                "本机未加域时域账户无法完成首次登录并生成配置文件；请确认目标账户已在本机缓存过凭据，或先将计算机加入域",
            )
        )
    elif scenario_ok:
        items.append(CheckItem("domain_join", "域环境", "info", f"{'已加入域：' + join_name if joined else '工作组：' + join_name}；计算机名：{computer}"))

    # 5. 映射参数
    if plan.mapping_arg:
        kind_label = "域映射 /md" if plan.mapping_kind == "md" else "用户映射 /mu"
        items.append(CheckItem("mapping", "账户映射", "ok", f"{kind_label}：{plan.mapping_arg}"))
    else:
        items.append(CheckItem("mapping", "账户映射", "error", "未能生成 loadstate 映射参数", "请检查源/目标账户格式"))

    # 6. 源配置文件
    src_path = Path(plan.source.profile_path)
    if src_path.is_dir():
        size = plan.source.size_bytes
        detail = f"{src_path}" + (f"（{winutil.human_size(size)}）" if size is not None else "")
        items.append(CheckItem("source_profile", "源配置文件", "ok", detail))
    else:
        items.append(CheckItem("source_profile", "源配置文件", "error", f"源配置文件目录不存在：{src_path}", "请刷新账户列表后重新选择源账户"))

    # 7. 源账户会话占用
    if cur_sid and plan.source.sid and cur_sid.lower() == plan.source.sid.lower():
        items.append(
            CheckItem(
                "source_session", "源账户会话", "error",
                f"当前登录账户就是源账户（{cur_qual}），配置文件正在使用",
                "请注销当前账户，改用管理员账户（非源/目标账户）登录后运行本工具",
            )
        )
    elif source_loaded:
        cleaned = False
        # 区分真实登录与 USMT 异常退出遗留的 HKU 挂载：无活动登录会话时自动卸载清理
        if plan.source.sid and not winutil.has_active_logon_session(plan.source.sid):
            if winutil.reg_unload(plan.source.sid):
                cleaned = True
                source_loaded = False
                plan.source.loaded = False
        if cleaned:
            items.append(
                CheckItem(
                    "source_session", "源账户会话", "warn",
                    f"检测到源账户 {plan.source.qualified} 的注册表配置单元残留挂载（无活动登录会话，可能由上次 USMT 异常退出遗留），已自动卸载清理",
                    "无需重启；若迁移时仍提示占用，请注销该账户或重启计算机",
                )
            )
        else:
            items.append(
                CheckItem(
                    "source_session", "源账户会话", "error",
                    f"源账户 {plan.source.qualified} 当前处于登录状态，配置文件已加载（若确认未登录，可能为残留挂载且自动卸载失败，请重启计算机）",
                    "请注销该账户的所有会话（可在“任务管理器 → 用户”中确认）后重试；仍无法解除时重启计算机",
                )
            )
    else:
        items.append(CheckItem("source_session", "源账户会话", "ok", "源账户未登录，配置文件未被占用"))

    # 8. 目标账户与配置文件
    if plan.target_profile_exists and plan.target_profile and Path(plan.target_profile).is_dir():
        detail = f"{plan.target_profile}"
        if plan.target_profile_size is not None:
            detail += f"（{winutil.human_size(plan.target_profile_size)}）"
        items.append(CheckItem("target_profile", "目标配置文件", "ok", detail))
    else:
        fix = (
            "目标域账户必须在本机登录过至少一次以生成配置文件：\n"
            "  1. 注销当前账户，用目标域账户登录本机（首次登录需域控可达或已缓存凭据）；\n"
            "  2. 登录成功后立即注销（不要运行程序，避免文件被占用）；\n"
            "  3. 用管理员账户重新登录并打开本工具，点击“重新检测”。"
        )
        items.append(
            CheckItem(
                "target_profile", "目标配置文件", "error",
                f"未找到目标账户 {plan.target_qualified} 在本机的配置文件",
                fix,
            )
        )

    # 9. 目标账户会话占用
    if cur_sid and plan.target_sid and cur_sid.lower() == plan.target_sid.lower():
        items.append(
            CheckItem(
                "target_session", "目标账户会话", "error",
                f"当前登录账户就是目标账户（{plan.target_qualified}）",
                "请注销目标账户，改用管理员账户登录后运行本工具",
            )
        )
    elif target_loaded:
        cleaned = False
        if plan.target_sid and not winutil.has_active_logon_session(plan.target_sid):
            if winutil.reg_unload(plan.target_sid):
                cleaned = True
                target_loaded = False
                plan.target_profile_loaded = False
        if cleaned:
            items.append(
                CheckItem(
                    "target_session", "目标账户会话", "warn",
                    f"检测到目标账户 {plan.target_qualified} 的注册表配置单元残留挂载（无活动登录会话，可能由上次 USMT 异常退出遗留），已自动卸载清理",
                    "无需重启；若迁移时仍提示占用，请注销该账户或重启计算机",
                )
            )
        else:
            items.append(
                CheckItem(
                    "target_session", "目标账户会话", "error",
                    f"目标账户 {plan.target_qualified} 当前处于登录状态（若确认未登录，可能为残留挂载且自动卸载失败，请重启计算机）",
                    "请注销目标账户的所有会话后再执行迁移；仍无法解除时重启计算机",
                )
            )
    elif plan.target_profile_exists:
        items.append(CheckItem("target_session", "目标账户会话", "ok", "目标账户未登录，配置文件未被占用"))

    # 10. 源与目标是否同一配置文件
    if plan.target_profile and src_path.is_dir():
        try:
            if Path(plan.target_profile).resolve() == src_path.resolve():
                items.append(CheckItem("distinct_profile", "配置文件独立性", "error", "源与目标是同一个配置文件目录", "请确认源/目标账户选择是否正确"))
        except OSError:
            pass

    # 11. 目标已有数据提示
    if plan.target_profile_exists and (plan.target_profile_size or 0) > 20 * 1024 * 1024:
        if getattr(plan.options, "conflict_policy", "source") == "target":
            items.append(
                CheckItem(
                    "target_existing", "目标已有数据", "info",
                    f"目标配置文件已有 {winutil.human_size(plan.target_profile_size)} 数据；当前为“目标优先”策略，目标已有同名文件将保留不被覆盖",
                    "源账户仅补充目标缺失的文件、合并新增子目录与文件；若希望源同名文件覆盖目标版本，请将同名文件冲突策略改为“源优先”",
                )
            )
        elif plan.options.backup:
            items.append(
                CheckItem(
                    "target_existing", "目标已有数据", "warn",
                    f"目标配置文件已有 {winutil.human_size(plan.target_profile_size)} 数据，迁移时源文件将覆盖目标同名文件（SourcePriority）",
                    "已启用回滚备份，迁移前的目标配置会保存在回滚点中，被覆盖的同名文件可回滚找回；如目标账户已有重要数据，请先确认或手动备份",
                )
            )
        else:
            items.append(
                CheckItem(
                    "target_existing", "目标已有数据", "warn",
                    f"目标配置文件已有 {winutil.human_size(plan.target_profile_size)} 数据，且未启用回滚备份（源文件将覆盖目标同名文件）",
                    "强烈建议勾选“创建回滚备份”后再执行，否则被覆盖的目标同名文件无法找回",
                )
            )

    # 12. 工作目录与磁盘空间
    work_root = Path(plan.options.work_root)
    if not plan.options.work_root or not str(plan.options.work_root).strip():
        items.append(CheckItem("work_root", "工作目录", "error", "未设置工作目录", "请选择有足够空间的本地目录，例如 C:\\ProgramData\\USMTMigrate"))
    else:
        if not winutil.is_short_ascii_path(str(work_root)):
            items.append(
                CheckItem(
                    "work_root_ascii", "工作目录路径", "warn",
                    f"工作目录包含非 ASCII 字符或路径较长：{work_root}",
                    "USMT 对命令行路径长度有限制（约 256 字符），建议使用 C:\\ProgramData\\USMTMigrate 这类短英文路径",
                )
            )
        if src_path.is_dir() and _under(work_root, src_path):
            items.append(CheckItem("work_root_location", "工作目录位置", "error", "工作目录不能位于源配置文件目录内", "请改用其他目录，例如 C:\\ProgramData\\USMTMigrate"))
        if plan.target_profile and Path(plan.target_profile).is_dir() and _under(work_root, Path(plan.target_profile)):
            items.append(CheckItem("work_root_location", "工作目录位置", "error", "工作目录不能位于目标配置文件目录内", "请改用其他目录，例如 C:\\ProgramData\\USMTMigrate"))
        req = estimate_requirements(plan)
        hl_ok = hardlink_same_volume(plan.store_dir or str(work_root), str(src_path), plan.target_profile or str(src_path))
        data_note = (
            f"可迁移数据 {winutil.human_size(req['data_size'])}"
            if req["estimated"]
            else f"按配置文件总大小 {winutil.human_size(req['data_size'])} 粗估"
        )
        if plan.options.backup and req["backup_need"]:
            backup_text = f"回滚备份 {winutil.human_size(req['backup_need'])}"
        elif plan.options.backup:
            backup_text = "回滚备份无需额外空间（目标配置文件不存在或为空）"
        elif plan.options.hardlink:
            backup_text = "回滚备份未启用（硬链接模式）"
        else:
            backup_text = "回滚备份未启用"
        parts = [
            f"暂存包 {winutil.human_size(req['store_need'])}",
            f"目标展开 {winutil.human_size(req['target_need'])}" + ("（硬链接共享）" if req["hardlink_applied"] else ""),
            backup_text,
        ]
        vols = space_by_volume(req, str(work_root), plan.target_profile, plan.source.profile_path)
        for v in vols:
            v["free"] = winutil.get_free_space((v["drive"] + "\\") if v["drive"] else str(work_root))
        if len(vols) == 1:
            free = vols[0]["free"]
            detail = (
                f"工作目录 {work_root}（{vols[0]['drive'] or '?'} 卷）；可用 {winutil.human_size(free)}，"
                f"预计需要 {winutil.human_size(req['total_need'])}（{data_note}：{' + '.join(parts)}）"
            )
        else:
            wv, tv = vols
            detail = (
                f"工作目录卷 {wv['drive']}：可用 {winutil.human_size(wv['free'])}，需要 {winutil.human_size(wv['need'])}"
                f"（{data_note}：暂存包 {winutil.human_size(req['store_need'])} + {backup_text} + 余量）；"
                f"目标配置文件卷 {tv['drive']}：可用 {winutil.human_size(tv['free'])}，需要 {winutil.human_size(tv['need'])}"
                f"（目标展开 {winutil.human_size(req['target_need'])}{'（硬链接共享）' if req['hardlink_applied'] else ''} + 余量）；"
                f"合计需要 {winutil.human_size(req['total_need'])}"
            )
        fix_parts = []
        if not plan.options.hardlink and hl_ok:
            fix_parts.append("源、目标与工作目录位于同一磁盘卷，勾选“同机硬链接加速”可大幅降低额外空间占用")
        if plan.options.backup and req["backup_need"]:
            fix_parts.append(f"如不需要回滚，可取消“创建回滚备份”释放约 {winutil.human_size(req['backup_need'])} 估算空间")
        fix_parts.append("请清理磁盘空间，或将工作目录/目标配置文件放到空间充足的卷")
        fix_text = "；".join(fix_parts)
        shortfalls = [v for v in vols if v["free"] and v["free"] < v["need"]]
        tight = [v for v in vols if v["free"] and v["need"] <= v["free"] < v["need"] * 1.25]
        if shortfalls:
            who = "、".join(f"{v['label']}（{v['drive'] or '?'}）" for v in shortfalls)
            items.append(CheckItem("disk_space", "磁盘空间", "error", detail, f"{who}空间不足；" + fix_text))
        elif tight:
            who = "、".join(f"{v['label']}（{v['drive'] or '?'}）" for v in tight)
            items.append(CheckItem("disk_space", "磁盘空间", "warn", detail, f"{who}空间偏紧，建议再预留 25% 余量；" + fix_text))
        else:
            items.append(CheckItem("disk_space", "磁盘空间", "ok", detail))

        dur = estimate_duration_detail(
            data_size=req["data_size"],
            target_size=plan.target_profile_size or 0,
            backup=bool(plan.options.backup),
            hardlink=bool(plan.options.hardlink),
            hardlink_ok=hl_ok,
            verify=bool(plan.options.verify),
            deep_verify=bool(plan.options.deep_verify),
        )
        low, high = dur["total"]
        if plan.options.backup:
            backup_note = "含回滚备份" if req["backup_need"] else "回滚备份目标为空，不增加耗时"
        elif plan.options.hardlink:
            backup_note = "未启用回滚备份（硬链接模式）"
        else:
            backup_note = "未启用回滚备份"
        items.append(
            CheckItem(
                "time_estimate", "预计耗时", "info",
                f"约 {winutil.format_duration(low)} – {winutil.format_duration(high)}"
                f"（粗估：采集 {winutil.format_duration(dur['scan'][0])}–{winutil.format_duration(dur['scan'][1])}，"
                f"加载 {winutil.format_duration(dur['load'][0])}–{winutil.format_duration(dur['load'][1])}，"
                f"校验 {winutil.format_duration(dur['verify'][0])}–{winutil.format_duration(dur['verify'][1])}；"
                f"{backup_note}；实际以运行进度为准）",
            )
        )

    # 13. 硬链接条件
    if plan.options.hardlink:
        store_drive = Path(plan.store_dir or work_root).drive.lower()
        src_drive = src_path.drive.lower()
        tgt_drive = Path(plan.target_profile or src_path).drive.lower()
        if not (store_drive and store_drive == src_drive == tgt_drive):
            items.append(
                CheckItem(
                    "hardlink", "硬链接加速", "error",
                    f"硬链接要求存储、源配置文件、目标配置文件在同一卷（当前：{store_drive or '?'} / {src_drive or '?'} / {tgt_drive or '?'}）",
                    r"把工作目录改到与源/目标配置文件同一磁盘卷（如 C:\ProgramData\USMTMigrate），或取消勾选硬链接改用压缩暂存包（需要额外磁盘空间）",
                )
            )
        else:
            items.append(
                CheckItem(
                    "hardlink", "硬链接加速", "warn",
                    "已启用硬链接加速：存储、源与目标位于同一卷；硬链接模式下不创建回滚备份、不支持回滚。"
                    "迁移完成后必须立即停用并删除源账户，之后只能用目标账户登录，切勿再使用源账户或修改其文件",
                    "确认可立即停用源账户；迁移结束（校验通过）后先关机/注销，用目标账户登录确认，再在“系统属性 → 用户配置文件”删除源账户配置文件并停用源账户",
                )
            )

    # 14. 源文件特殊风险（EFS / 云盘按需占位 / 超长路径）与 Defender CFA 状态
    if src_path and Path(src_path).is_dir():
        try:
            risks = risk_scan.scan_profile_risks(
                src_path, plan.options.profile_mode, extra_excludes=plan.options.extra_excludes
            )
        except Exception as exc:  # noqa: BLE001
            risks = None
            items.append(CheckItem("file_risk_scan", "特殊文件扫描", "info", f"扫描未完成（不影响迁移）：{exc}"))
        if risks is not None:
            efs = risks["efs"]
            if efs["count"]:
                sample_txt = "；".join(efs["samples"][:4])
                if plan.options.efs_copyraw:
                    items.append(CheckItem(
                        "efs_files", "EFS 加密文件", "warn",
                        f"迁移范围内有 {efs['count']} 个 EFS 加密文件（约 {winutil.human_size(efs['bytes'])}），"
                        f"当前按密文原样复制（/efs:copyraw）。示例：{sample_txt}",
                        "EFS 证书与源账户私钥绑定，原样复制后目标账户无法直接打开！请在源账户中先导出 EFS 证书（.pfx，含私钥）"
                        "并在目标账户登录后导入；或在源账户中先解密这些文件再迁移。完整清单见迁移报告",
                    ))
                else:
                    items.append(CheckItem(
                        "efs_files", "EFS 加密文件", "warn",
                        f"迁移范围内有 {efs['count']} 个 EFS 加密文件，当前设置将跳过（/efs:skip），这些文件不会被迁移！示例：{sample_txt}",
                        "如需要这些文件，请勾选“EFS 加密文件按原始加密复制”并准备目标侧证书导入，或在源账户先解密后迁移",
                    ))

            cloud = risks["cloud"]
            if cloud["count"]:
                sample_txt = "；".join(cloud["samples"][:3])
                items.append(CheckItem(
                    "cloud_placeholders", "云盘按需占位文件", "warn",
                    f"有 {cloud['count']} 个云盘（OneDrive 等）“仅在线”占位文件（逻辑大小约 {winutil.human_size(cloud['bytes'])}）尚未下载到本地。示例：{sample_txt}",
                    "采集时读取这些文件会触发云端下载（耗时与流量增加），或被 USMT 跳过；建议先在源账户将其设为“始终保留在此设备上”并确认下载完成后再迁移",
                ))

            lp = risks["long_paths"]
            if lp["count"]:
                sample_txt = "；".join(lp["samples"][:3])
                items.append(CheckItem(
                    "long_paths", "超长文件路径", "warn",
                    f"有 {lp['count']} 个迁移范围内文件的完整路径超过 {risk_scan.LONG_PATH_WARN_LEN} 字符"
                    f"（其中 {lp['over_260']} 个超过 {risk_scan.LONG_PATH_HARD_LEN} 字符，最长 {lp['max_len']} 字符）。示例：{sample_txt}",
                    "路径过长易导致 USMT 读取/写入失败并静默跳过（/c），建议迁移前缩短深层文件夹层级或文件名",
                ))

    cfa = risk_scan.get_defender_cfa_status()
    if cfa.get("available") and cfa.get("status") == 1:
        items.append(CheckItem(
            "defender_cfa", "受控文件夹访问 (CFA)", "warn",
            "Windows Defender「受控文件夹访问」当前处于开启拦截状态，LoadState 写入桌面/文档等受保护文件夹可能被拦截或大幅拖慢",
            "建议在 Windows 安全中心临时关闭“受控文件夹访问”（迁移完成后恢复），或将 scanstate.exe / loadstate.exe 加入允许的应用；本工具不会自动修改安全设置",
        ))
    elif cfa.get("available") and cfa.get("status") == 2:
        items.append(CheckItem("defender_cfa", "受控文件夹访问 (CFA)", "info", "CFA 处于“仅审核”模式（只记录日志，不拦截写入）"))
    elif cfa.get("available"):
        items.append(CheckItem("defender_cfa", "受控文件夹访问 (CFA)", "ok", "CFA 当前关闭（状态正常）"))

    # 15. 运行目录
    if plan.run_dir and Path(plan.run_dir).exists():
        items.append(CheckItem("run_dir", "运行目录", "error", f"运行目录已存在：{plan.run_dir}", "请重新生成任务或更换工作目录"))
    else:
        items.append(CheckItem("run_dir", "运行目录", "info", plan.run_dir))

    return items


def summarize(items: list[CheckItem]) -> dict:
    errors = [i for i in items if i.status == "error"]
    warns = [i for i in items if i.status == "warn"]
    return {
        "total": len(items),
        "errors": len(errors),
        "warnings": len(warns),
        "can_run": not errors,
        "blocking": [i.title for i in errors],
    }
