"""命令行入口：detect / precheck / plan / run / list / rollback / install-usmt / gui。"""

from __future__ import annotations

import argparse
import json
import sys
import threading
from pathlib import Path
from typing import Optional

from . import __version__, config, installer, migration, precheck, usmt_engine, winutil
from .errors import MigrateError
from .models import (
    DEFAULT_WORK_ROOT,
    EXIT_OK,
    EXIT_PRECHECK_FAILED,
    MigrationOptions,
    SCENARIO_DOMAIN_TO_DOMAIN,
    SCENARIO_LABELS,
    SCENARIO_LOCAL_TO_DOMAIN,
    STATUS_CANCELED,
)


# ---------------------------------------------------------------------------
# 通用解析
# ---------------------------------------------------------------------------

def _resolve_source(text: str, scenario: str) -> object:
    computer = winutil.get_computer_name()
    joined, name = winutil.get_join_info()
    fallback = computer if scenario == SCENARIO_LOCAL_TO_DOMAIN else (name if joined else computer)
    try:
        domain, username = winutil.normalize_account(text, fallback)
    except ValueError as exc:
        raise MigrateError(f"源账户格式错误：{exc}", code="E2002") from exc
    profiles = winutil.list_profiles()
    hit = winutil.find_profile(profiles, domain, username)
    if hit is None:
        # 本地账户允许只写用户名
        if scenario == SCENARIO_LOCAL_TO_DOMAIN:
            hit = winutil.find_profile(profiles, computer, username)
        if hit is None:
            raise MigrateError(f"未找到源账户 {domain}\\{username} 的本机配置文件", code="E2003")
    return hit


def _build_from_args(args) -> tuple[migration.MigrationPlan, Optional[usmt_engine.UsmtInstall]]:
    settings = config.load_settings()
    scenario = args.scenario or settings.get("scenario", SCENARIO_LOCAL_TO_DOMAIN)
    source = _resolve_source(args.source, scenario)
    usmt = usmt_engine.find_usmt(args.usmt_path or settings.get("usmt_path") or None)
    if usmt is not None:
        dep = usmt_engine.ensure_usmt_dependencies(usmt)
        if dep.get("ok"):
            usmt = dep["install"]
    if getattr(args, "hardlink", False):
        hardlink = True
    elif getattr(args, "no_hardlink", False):
        hardlink = False
    else:
        hardlink = bool(settings.get("hardlink", False))
    conflict_policy = getattr(args, "conflict_policy", None) or settings.get("conflict_policy", "source")
    options = MigrationOptions(
        profile_mode=args.profile_mode or settings.get("profile_mode", "standard"),
        conflict_policy=conflict_policy,
        backup=bool(settings.get("backup", True)) and not args.no_backup,
        verify=bool(settings.get("verify", True)) and not args.no_verify,
        deep_verify=bool(settings.get("deep_verify", False)) or bool(args.deep_verify),
        hardlink=hardlink,
        efs_copyraw=bool(settings.get("efs_copyraw", True)) and not args.no_efs_copyraw,
        keep_store=bool(settings.get("keep_store", True)) and not args.delete_store,
        work_root=args.work_root or settings.get("work_root") or DEFAULT_WORK_ROOT,
        extra_excludes=list(args.exclude or []),
    )
    fallback = ""
    if scenario == SCENARIO_DOMAIN_TO_DOMAIN:
        fallback = source.domain
    elif scenario == SCENARIO_LOCAL_TO_DOMAIN:
        joined, name = winutil.get_join_info()
        fallback = name if joined else ""
    plan = migration.prepare_plan(
        scenario,
        source,
        args.target,
        options,
        usmt,
        fallback_domain=fallback,
    )
    return plan, usmt


def _print_checks(items, as_json: bool = False) -> None:
    if as_json:
        print(json.dumps([i.to_dict() for i in items], ensure_ascii=False, indent=2))
        return
    icons = {"ok": "[OK]  ", "warn": "[WARN]", "error": "[FAIL]", "info": "[INFO]"}
    for item in items:
        print(f"{icons.get(item.status, '[?]')} {item.title}：{item.detail}")
        if item.status in ("error", "warn") and item.fix:
            for line in item.fix.splitlines():
                print(f"         → {line}")


# ---------------------------------------------------------------------------
# 子命令
# ---------------------------------------------------------------------------

def cmd_detect(args) -> int:
    usmt = usmt_engine.find_usmt(args.usmt_path)
    profiles = winutil.list_profiles()
    joined, join_name = winutil.get_join_info()
    data = {
        "version": __version__,
        "os": winutil.get_os_label(),
        "computer": winutil.get_computer_name(),
        "domain_joined": joined,
        "domain_or_workgroup": join_name,
        "is_admin": winutil.is_admin(),
        "current_user": "\\".join(x for x in winutil.current_user() if x),
        "usmt": usmt.to_dict() if usmt else None,
        "usmt_missing_deps": usmt_engine.missing_dependencies(usmt),
        "profiles": [p.to_dict() for p in profiles],
        "free_space": {
            "C": winutil.get_free_space("C:\\"),
            "work_root_default": winutil.get_free_space(DEFAULT_WORK_ROOT),
        },
    }
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return EXIT_OK
    print(f"USMT 用户状态迁移工具 v{__version__}")
    print(f"系统：{data['os']}    计算机：{data['computer']}    域：{join_name or '—'}{'（已加域）' if joined else '（未加域）'}")
    print(f"当前用户：{data['current_user']}    管理员：{'是' if data['is_admin'] else '否'}")
    if usmt:
        print(f"USMT：{usmt.root}  v{usmt.version or '?'}")
        miss = usmt_engine.missing_dependencies(usmt)
        if miss:
            print(f"      缺少延迟加载依赖：{', '.join(miss)}（运行时会自动尝试补齐；也可使用便携包内置 USMT）")
    else:
        print("USMT：未检测到（可运行 python -m usmt_migrate install-usmt 自动安装，或安装 Windows ADK 的 USMT 组件）")
    print("\n本机已有配置文件：")
    for p in profiles:
        size = f"  {winutil.human_size(p.size_bytes)}" if p.size_bytes else ""
        flag = "（已登录）" if p.loaded else ""
        print(f"  {p.qualified:<36} {p.kind_label:<12} {p.profile_path}{size} {flag}")
    return EXIT_OK


def cmd_precheck(args) -> int:
    plan, usmt = _build_from_args(args)
    items = precheck.run_prechecks(plan, usmt)
    summary = precheck.summarize(items)
    if args.json:
        print(json.dumps({"summary": summary, "items": [i.to_dict() for i in items]}, ensure_ascii=False, indent=2))
    else:
        _print_checks(items)
        print(f"\n结论：{'可以执行' if summary['can_run'] else '不可执行'}（错误 {summary['errors']} 项，警告 {summary['warnings']} 项）")
    return EXIT_OK if summary["can_run"] else EXIT_PRECHECK_FAILED


def cmd_plan(args) -> int:
    plan, usmt = _build_from_args(args)
    data = plan.to_dict()
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(f"任务编号：{plan.run_id}")
        print(f"场景：{SCENARIO_LABELS.get(plan.scenario, plan.scenario)}")
        print(f"源：{plan.source.qualified}（{plan.source.profile_path}）")
        print(f"目标：{plan.target_qualified}（{plan.target_profile or '未找到配置文件'}）")
        print(f"映射：{plan.mapping_arg}")
        print(f"工作目录：{plan.run_dir}")
        if plan.source_migratable_bytes is not None:
            files = f"（{plan.source_migratable_files} 个文件）" if plan.source_migratable_files is not None else ""
            print(f"可迁移数据：{winutil.human_size(plan.source_migratable_bytes)}{files}")
        req = precheck.estimate_requirements(plan)
        if plan.options.backup and req["backup_need"]:
            backup_text = f"回滚备份 {winutil.human_size(req['backup_need'])}"
        elif plan.options.backup:
            backup_text = "回滚备份无需额外空间"
        else:
            backup_text = "回滚备份未启用"
        parts = [
            f"暂存包 {winutil.human_size(req['store_need'])}",
            f"目标展开 {winutil.human_size(req['target_need'])}" + ("（硬链接共享）" if req["hardlink_applied"] else ""),
            backup_text,
        ]
        print(f"预计空间：{winutil.human_size(req['total_need'])}（{' + '.join(parts)}）")
        hl_ok = precheck.hardlink_same_volume(plan.store_dir or plan.options.work_root, plan.source.profile_path, plan.target_profile or plan.source.profile_path)
        dur = precheck.estimate_duration_detail(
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
        else:
            backup_note = "未启用回滚备份"
        print(
            f"预计耗时：约 {winutil.format_duration(low)} – {winutil.format_duration(high)}"
            f"（采集 {winutil.format_duration(dur['scan'][0])}–{winutil.format_duration(dur['scan'][1])}，"
            f"加载 {winutil.format_duration(dur['load'][0])}–{winutil.format_duration(dur['load'][1])}，"
            f"校验 {winutil.format_duration(dur['verify'][0])}–{winutil.format_duration(dur['verify'][1])}；{backup_note}）"
        )
        print(f"规则：{', '.join(plan.rules)}")
        print(f"ScanState：{usmt_engine.subprocess.list2cmdline(plan.scan_cmd) if plan.scan_cmd else '（USMT 未就绪）'}")
        print(f"LoadState：{usmt_engine.subprocess.list2cmdline(plan.load_cmd) if plan.load_cmd else '（USMT 未就绪）'}")
    return EXIT_OK


def cmd_run(args) -> int:
    plan, usmt = _build_from_args(args)
    items = precheck.run_prechecks(plan, usmt)
    summary = precheck.summarize(items)
    if not summary["can_run"]:
        _print_checks(items)
        print(f"\n前置检查未通过（{summary['errors']} 项错误），已中止。")
        return EXIT_PRECHECK_FAILED
    if not args.quiet:
        _print_checks([i for i in items if i.status in ("warn", "error")])
    if not args.yes:
        print(f"\n即将把 {plan.source.qualified} 迁移到 {plan.target_qualified}")
        print(f"映射参数：{plan.mapping_arg}")
        if not sys.stdin.isatty():
            # 非交互终端（脚本/计划任务/管道）必须显式 --yes，不能默认放行而覆盖目标配置
            print("错误：当前不是交互终端，无法确认执行；如确认请显式添加 --yes。", file=sys.stderr)
            return EXIT_PRECHECK_FAILED
        answer = input("确认执行？[y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print("已取消")
            return EXIT_OK
    cancel_event = threading.Event()
    last_percent = {"value": -1}

    def on_event(kind: str, payload: dict) -> None:
        if args.quiet:
            return
        if kind == "log":
            level = payload.get("level", "INFO")
            if level == "USMT":
                return
            print(f"[{payload.get('time', '')}] {payload.get('message', '')}")
        elif kind == "stage":
            st = payload.get("status")
            if st in ("running", "done", "warn", "failed", "canceled", "skipped"):
                print(f"== {payload.get('label', payload.get('key'))}：{st} {payload.get('detail', '')}".rstrip())
        elif kind == "progress":
            pct = int(payload.get("percent", 0))
            if pct >= last_percent["value"] + 5:
                last_percent["value"] = pct
                eta = payload.get("stage_eta") or payload.get("eta")
                suffix = f" · 预计剩余 {winutil.format_duration(eta)}" if eta else ""
                print(f"   … {pct}% {payload.get('detail', '')}{suffix}".rstrip())

    try:
        runner = migration.MigrationRunner(plan, usmt, on_event=on_event, cancel_event=cancel_event)
        result = runner.run()
    except KeyboardInterrupt:
        cancel_event.set()
        print("\n已请求取消…")
        return 130
    except MigrateError as exc:
        print(f"\n迁移已终止：{exc}", file=sys.stderr)
        return exc.exit_code
    if not args.quiet:
        print(f"\n结果：{result.status}（退出码 {result.exit_code}）— {result.message}")
        print(f"运行目录：{result.run_dir}")
        print(f"报告：{Path(result.run_dir) / 'report.txt'}")
    return result.exit_code


def cmd_list(args) -> int:
    work_root = args.work_root or config.load_settings().get("work_root") or DEFAULT_WORK_ROOT
    history = migration.list_history(work_root)
    if args.json:
        print(json.dumps(history, ensure_ascii=False, indent=2))
        return EXIT_OK
    if not history:
        print(f"暂无历史任务（工作目录：{work_root}）")
        return EXIT_OK
    print(f"{'任务编号':<42} {'状态':<12} {'源 → 目标':<44} {'完成时间':<20}")
    print("-" * 122)
    for h in history:
        src_dst = f"{h.get('source', '')} → {h.get('target', '')}"
        print(f"{h['run_id']:<42} {h['status']:<12} {src_dst:<44} {h.get('finished_at', ''):<20}")
    return EXIT_OK


def cmd_rollback(args) -> int:
    work_root = args.work_root or config.load_settings().get("work_root") or DEFAULT_WORK_ROOT
    try:
        result = migration.rollback_by_run_id(work_root, args.run_id, log=lambda m: print("  " + m))
    except MigrateError as exc:
        print(f"回滚失败：{exc}")
        return exc.exit_code
    print(f"回滚结果：{result.get('status')} — {result.get('message', '')}")
    return EXIT_OK if result.get("status") == "success" else 5


def cmd_install_usmt(args) -> int:
    """自动下载并安装 Microsoft USMT（Windows ADK 的 USMT 组件）。"""
    existing = usmt_engine.find_usmt()
    if existing is not None and not args.force:
        if args.json:
            print(json.dumps({"installed": True, "already": True, "usmt": existing.to_dict()}, ensure_ascii=False, indent=2))
        else:
            print(f"USMT 已安装：{existing.root}（v{existing.version or '?'}）；如需重新安装/修复请加 --force")
        return EXIT_OK
    if not winutil.is_admin():
        print("错误：自动安装 USMT 需要管理员权限，请以管理员身份运行命令行（或直接使用图形界面中的“自动安装 USMT”）。", file=sys.stderr)
        return EXIT_PRECHECK_FAILED
    state = {"last": -1, "inline": False}

    def on_progress(done: int, total: int) -> None:
        if args.quiet:
            return
        pct = int(done * 100 / total) if total else 0
        if pct >= state["last"] + 10 or (total and done >= total):
            state["last"] = pct
            state["inline"] = True
            if total:
                print(f"\r下载 adksetup.exe：{pct}%（{done / 1048576:.1f} / {total / 1048576:.1f} MB）", end="", flush=True)
            else:
                print(f"\r下载 adksetup.exe：{done / 1048576:.1f} MB", end="", flush=True)

    def on_log(msg: str) -> None:
        if args.quiet:
            return
        if state["inline"]:
            print()
            state["inline"] = False
        print(msg, flush=True)

    try:
        inst = installer.install_usmt(
            download_dir=args.download_dir,
            force=args.force,
            on_log=on_log,
            on_progress=on_progress,
        )
    except MigrateError as exc:
        print(f"\n自动安装失败：{exc}", file=sys.stderr)
        return exc.exit_code
    if args.json:
        print(json.dumps({"installed": True, "already": False, "usmt": inst.to_dict()}, ensure_ascii=False, indent=2))
    else:
        print(f"USMT 就绪：{inst.root}（v{inst.version or '?'}）")
    return EXIT_OK


def cmd_gui(args) -> int:
    try:
        from .gui import main as gui_main
    except Exception as exc:  # 通常是缺少 tkinter
        print(f"无法启动图形界面：{exc}", file=sys.stderr)
        print("当前 Python 解释器可能不包含 tkinter。请使用完整安装版 Python（py -3 -m usmt_migrate.gui），或使用命令行子命令。", file=sys.stderr)
        return 2
    return gui_main()


# ---------------------------------------------------------------------------
# 参数定义
# ---------------------------------------------------------------------------

def _add_common(p: argparse.ArgumentParser, with_target: bool = True) -> None:
    p.add_argument("--scenario", choices=[SCENARIO_LOCAL_TO_DOMAIN, SCENARIO_DOMAIN_TO_DOMAIN], default=None,
                   help="迁移场景：local-to-domain（本地→域）或 domain-to-domain（域→域）")
    p.add_argument("--source", required=True, help="源账户，例如 PC\\alice 或 EXAMPLE\\alice")
    if with_target:
        p.add_argument("--target", required=True, help="目标域账户，例如 EXAMPLE\\alice")
    p.add_argument("--profile-mode", choices=["standard", "full", "documents"], default=None,
                   help="迁移内容：standard（标准无损）/ full（完整克隆）/ documents（仅个人文件）")
    p.add_argument("--conflict-policy", choices=["source", "target"], default=None,
                   help="同名文件冲突策略：source（源覆盖目标同名文件，默认）/ target（保留目标已有同名文件，仅补充缺失）")
    p.add_argument("--work-root", default=None, help=f"工作目录（默认 {DEFAULT_WORK_ROOT}）")
    p.add_argument("--usmt-path", default=None, help="手动指定 USMT 的 amd64 目录或 scanstate.exe")
    p.add_argument("--no-backup", action="store_true", help="不创建回滚备份")
    p.add_argument("--no-verify", action="store_true", help="跳过迁移后校验")
    p.add_argument("--deep-verify", action="store_true", help="深度校验（对 ≤8MB 文件做 SHA-256 抽样比对）")
    p.add_argument("--hardlink", action="store_true", help="硬链接加速（省空间；仅限迁移后立即停用/删除源账户的场景，不创建回滚备份、不可回滚）")
    p.add_argument("--no-hardlink", action="store_true", help="关闭硬链接加速（默认关闭，使用压缩暂存包）")
    p.add_argument("--no-efs-copyraw", action="store_true", help="跳过 EFS 加密文件（默认按原始加密复制）")
    p.add_argument("--delete-store", action="store_true", help="成功后删除暂存包（默认保留）")
    p.add_argument("--exclude", action="append", default=[], metavar="PATTERN",
                   help="追加排除规则（USMT 路径写法，可重复；如 %%CSIDL_LOCAL_APPDATA%%\\Temp\\*）")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="usmt_migrate",
        description="USMT 用户状态迁移工具：本地账户 → 域账户 / 域账户 → 域账户的同机无损迁移",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_detect = sub.add_parser("detect", help="检测环境、USMT 与本机账户")
    p_detect.add_argument("--usmt-path", default=None)
    p_detect.add_argument("--json", action="store_true")
    p_detect.set_defaults(func=cmd_detect)

    p_pre = sub.add_parser("precheck", help="执行前置检查")
    _add_common(p_pre)
    p_pre.add_argument("--json", action="store_true")
    p_pre.set_defaults(func=cmd_precheck)

    p_plan = sub.add_parser("plan", help="生成迁移计划并显示命令（不执行）")
    _add_common(p_plan)
    p_plan.add_argument("--json", action="store_true")
    p_plan.set_defaults(func=cmd_plan)

    p_run = sub.add_parser("run", help="执行完整迁移")
    _add_common(p_run)
    p_run.add_argument("--yes", action="store_true", help="不再交互确认")
    p_run.add_argument("--quiet", action="store_true", help="仅输出最终结果")
    p_run.set_defaults(func=cmd_run)

    p_list = sub.add_parser("list", help="列出历史任务")
    p_list.add_argument("--work-root", default=None)
    p_list.add_argument("--json", action="store_true")
    p_list.set_defaults(func=cmd_list)

    p_rb = sub.add_parser("rollback", help="按任务编号回滚")
    p_rb.add_argument("--run-id", required=True)
    p_rb.add_argument("--work-root", default=None)
    p_rb.set_defaults(func=cmd_rollback)

    p_inst = sub.add_parser("install-usmt", help="自动下载并安装 Microsoft USMT（Windows ADK 组件）")
    p_inst.add_argument("--download-dir", default=None, help="adksetup.exe 保存目录（默认 %%ProgramData%%\\USMTMigrate\\cache）")
    p_inst.add_argument("--force", action="store_true", help="已安装时也重新下载并安装（修复/升级）")
    p_inst.add_argument("--quiet", action="store_true", help="仅输出错误与最终结果")
    p_inst.add_argument("--json", action="store_true")
    p_inst.set_defaults(func=cmd_install_usmt)

    p_gui = sub.add_parser("gui", help="启动图形界面")
    p_gui.set_defaults(func=cmd_gui)

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except MigrateError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        print("\n已取消", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
