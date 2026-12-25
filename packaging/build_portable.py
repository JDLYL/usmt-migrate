"""构建 Windows 免安装便携包：PyInstaller 打包 GUI/CLI + 内置 USMT + 压缩 zip。

用法（使用带 PyInstaller 的完整 Python，例如 py -3）：
    py -3 packaging/build_portable.py
    py -3 packaging/build_portable.py --skip-build    # 复用 build_pkg 下已构建产物
    py -3 packaging/build_portable.py --no-usmt      # 不内置 USMT（依赖目标机 ADK 或自动安装）
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from usmt_migrate import usmt_engine  # noqa: E402
from usmt_migrate.models import APP_VERSION  # noqa: E402

BUILD_DIR = ROOT / "build_pkg"
DIST_GUI = BUILD_DIR / "dist_gui"
DIST_CLI = BUILD_DIR / "dist_cli"
STAGING_PARENT = BUILD_DIR / "pkg"

LAUNCHER_BAT = """@echo off
setlocal
cd /d "%~dp0"
if not exist "%~dp0USMTMigrate.exe" (
  echo [ERROR] USMTMigrate.exe not found in this folder.
  pause
  exit /b 2
)
start "" "%~dp0USMTMigrate.exe"
exit /b 0
"""

QUICK_START = """USMT 用户状态迁移工具 v{VERSION}（免安装便携版）
============================================================

一、运行环境
  · Windows 10 / 11 x64，需管理员权限（已内置 Python 运行时，无需安装 Python）。
  · 双击 USMTMigrate.exe 时会请求管理员权限，请点击“是”。
  · 解压路径建议使用不含特殊符号的目录（如 D:\\Tools\\USMTMigrate）。

二、启动方式
  · 图形界面：双击 USMTMigrate.exe，或双击 启动迁移工具.bat。
  · 命令行：usmt-migrate-cli.exe --help（支持 detect / precheck / plan / run / list / rollback / install-usmt）。

三、内置 USMT（重要）
  · 包内 usmt\\amd64 目录是 Microsoft Windows ADK 的“用户状态迁移工具”（官方 scanstate.exe /
    loadstate.exe / MigApp.xml / Config_AppsAndSettings.xml 等，版本 10.1.28000.3481），并已补齐
    延迟加载所需的四个 DLL：hwcompat.dll、migisol.dll、dismapi.dll、servicingcommon.dll
    （来自 ADK Windows Setup\\amd64\\Sources，与 USMT 同版本）。
  · 程序按“依赖完整优先”选择 USMT：优先使用目标机已安装且依赖完整的 Windows ADK；若本机 ADK
    只装了 USMT 组件（缺 hwcompat.dll / migisol.dll），会自动从 ADK Sources 补齐，或直接改用本目录
    内置的完整 USMT；未安装 ADK 时同样使用内置目录，无需联网、无需另装 ADK。
  · 如公司合规要求不随包分发 ADK 组件，可删除 usmt 目录：程序会提示“USMT 未安装”，此时可点击界面
    “自动安装 USMT”（需联网并以管理员运行）或把本机已装 ADK 的 User State Migration Tool\\amd64
    目录通过“选择本机 USMT 目录…”指定。

四、快速步骤
  1. 准备账户：源账户注销（配置文件未被占用）；目标域账户在本机登录过至少一次并注销；
     用第三个管理员账户登录（不能是源账户或目标账户）。
  2. 双击 USMTMigrate.exe → 选择场景 → 选择源/目标账户 → 选择迁移模式与选项 → 执行迁移页
     前置检查通过后点击“开始迁移”并确认。
  3. 完成后注销管理员账户，用目标账户登录；部分系统设置（壁纸、字体等）首次登录后生效。
  4. 迁移不会删除源账户：确认目标账户正常使用 1–2 周后，再删除源账户配置文件。

五、数据与配置
  · 默认工作目录：C:\\ProgramData\\USMTMigrate（暂存包、日志、回滚点）。
  · 设置文件：程序目录 config\\settings.json（首次保存设置时自动创建；目录不可写时回退到
    %LOCALAPPDATA%\\USMTMigrate\\settings.json）。
  · 同名文件冲突：源文件覆盖目标同名文件（SourcePriority）；启用“创建回滚备份”可找回被覆盖文件。
  · 本压缩包不包含任何用户数据或机密配置；详细说明见同目录 README.md。
"""


def _run(cmd: list[str], *, cwd: Path = ROOT) -> None:
    print("[build] " + subprocess.list2cmdline(cmd))
    proc = subprocess.run(cmd, cwd=str(cwd))
    if proc.returncode != 0:
        raise SystemExit(f"构建失败（退出码 {proc.returncode}）：{cmd[0]}")


def build_gui() -> None:
    _run([
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--windowed", "--onedir", "--uac-admin",
        "--name", "USMTMigrate",
        "--distpath", str(DIST_GUI),
        "--workpath", str(BUILD_DIR / "work_gui"),
        "--specpath", str(BUILD_DIR / "spec_gui"),
        "--paths", str(ROOT),
        "--version-file", str(ROOT / "packaging" / "version_info.txt"),
        str(ROOT / "packaging" / "gui_entry.py"),
    ])


def build_cli() -> None:
    _run([
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile", "--console",
        "--name", "usmt-migrate-cli",
        "--distpath", str(DIST_CLI),
        "--workpath", str(BUILD_DIR / "work_cli"),
        "--specpath", str(BUILD_DIR / "spec_cli"),
        "--paths", str(ROOT),
        str(ROOT / "packaging" / "cli_entry.py"),
    ])


def _copy_tree(src: Path, dst: Path) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))


def assemble(*, include_usmt: bool) -> Path:
    pkg_name = f"USMTMigrate_v{APP_VERSION}"
    staging = STAGING_PARENT / pkg_name
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    gui_src = DIST_GUI / "USMTMigrate"
    if not (gui_src / "USMTMigrate.exe").is_file():
        raise SystemExit(f"未找到 GUI 构建产物：{gui_src / 'USMTMigrate.exe'}，请先执行构建")
    _copy_tree(gui_src, staging)

    cli_exe = DIST_CLI / "usmt-migrate-cli.exe"
    if not cli_exe.is_file():
        raise SystemExit(f"未找到 CLI 构建产物：{cli_exe}，请先执行构建")
    shutil.copy2(cli_exe, staging / "usmt-migrate-cli.exe")

    (staging / "config").mkdir(exist_ok=True)
    shutil.copy2(ROOT / "config" / "config.example.json", staging / "config" / "config.example.json")
    shutil.copy2(ROOT / "README.md", staging / "README.md")
    (staging / "启动迁移工具.bat").write_text(LAUNCHER_BAT, encoding="ascii", errors="replace")
    (staging / "README-快速开始.txt").write_text(
        QUICK_START.format(VERSION=APP_VERSION), encoding="utf-8-sig"
    )

    if include_usmt:
        inst = usmt_engine.find_usmt()
        if inst is None:
            raise SystemExit("本机未检测到 USMT，无法内置；可加 --no-usmt 跳过")
        usmt_dst = staging / "usmt" / "amd64"
        _copy_tree(inst.root, usmt_dst)
        # scanstate/loadstate 延迟加载 HWCOMPAT.dll（BuildDriverFilesList），而 HWCOMPAT.dll
        # 又依赖 MIGISOL.dll；这两个 DLL 不在 USMT\amd64 目录内，而在 ADK 的
        # Windows Setup\amd64\Sources 下。缺它们时 scanstate 会以 0xC06D007E 崩溃。
        stage_inst = usmt_engine.UsmtInstall(
            root=usmt_dst,
            scanstate=usmt_dst / "scanstate.exe",
            loadstate=usmt_dst / "loadstate.exe",
            xml_dir=usmt_dst,
            version=inst.version,
            source=inst.source,
        )
        dep = usmt_engine.ensure_usmt_dependencies(
            stage_inst,
            allow_runtime_copy=False,
            extra_source_dirs=usmt_engine.dependency_source_dirs(inst),
        )
        if not dep.get("ok"):
            raise SystemExit(
                "内置 USMT 缺少运行所需依赖 hwcompat.dll / migisol.dll，且无法从本机 ADK "
                f"Windows Setup\\amd64\\Sources 补齐：{dep.get('error')}\n"
                "请确认本机 ADK 完整安装（含 Deployment Tools），或使用 --no-usmt 生成不内置 USMT 的包"
            )
        for item in dep.get("copied", []):
            print(f"[build] 内置 USMT 依赖：{item['name']} ← {item['from']}")

    return staging


def make_zip(staging: Path) -> Path:
    zip_path = ROOT / f"USMTMigrate_v{APP_VERSION}_portable.zip"
    if zip_path.exists():
        zip_path.unlink()
    base = staging.parent
    files = sorted(p for p in staging.rglob("*") if p.is_file())
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for p in files:
            zf.write(p, p.relative_to(base).as_posix())
    return zip_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建 USMT 迁移工具免安装便携包")
    parser.add_argument("--skip-build", action="store_true", help="复用 build_pkg 下已构建的 exe")
    parser.add_argument("--no-usmt", action="store_true", help="不内置 USMT 目录")
    args = parser.parse_args(argv)
    if not args.skip_build:
        build_gui()
        build_cli()
    staging = assemble(include_usmt=not args.no_usmt)
    zip_path = make_zip(staging)
    size_mb = zip_path.stat().st_size / (1024 * 1024)
    print(f"[ok] 便携目录：{staging}")
    print(f"[ok] 压缩包：{zip_path}（{size_mb:.1f} MB）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
