"""USMT (ScanState / LoadState) 探测、命令构造、执行与日志解析。"""

from __future__ import annotations

import codecs
import ctypes
import locale
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional

from . import winutil
from .errors import CanceledError
from .models import APP_NAME, APP_VERSION

USMT_ADK_REL = r"Windows Kits\10\Assessment and Deployment Kit\User State Migration Tool\amd64"
USMT_ADK_REL_X86 = r"Windows Kits\10\Assessment and Deployment Kit\User State Migration Tool\x86"

DOWNLOAD_URL = "https://learn.microsoft.com/windows-hardware/get-started/adk-install"
ADK_SETUP_ARGS = "/quiet /norestart /features OptionId.UserStateMigrationTool"


@dataclass
class UsmtInstall:
    root: Path
    scanstate: Path
    loadstate: Path
    xml_dir: Path
    version: str = ""
    source: str = ""

    @property
    def arch(self) -> str:
        return self.root.name.lower()

    def has_rule(self, name: str) -> bool:
        return (self.xml_dir / name).is_file()

    def to_dict(self) -> dict:
        return {
            "root": str(self.root),
            "scanstate": str(self.scanstate),
            "loadstate": str(self.loadstate),
            "xml_dir": str(self.xml_dir),
            "version": self.version,
            "arch": self.arch,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "UsmtInstall":
        root = Path(data.get("root") or "")
        return cls(
            root=root,
            scanstate=Path(data.get("scanstate") or (root / "scanstate.exe")),
            loadstate=Path(data.get("loadstate") or (root / "loadstate.exe")),
            xml_dir=Path(data.get("xml_dir") or root),
            version=str(data.get("version") or ""),
            source=str(data.get("source") or ""),
        )


def _validate_usmt_dir(directory: Path, source: str = "") -> Optional[UsmtInstall]:
    scan = directory / "scanstate.exe"
    load = directory / "loadstate.exe"
    if not (scan.is_file() and load.is_file()):
        return None
    if not (directory / "MigApp.xml").is_file():
        return None
    version = winutil.get_file_version(scan)
    return UsmtInstall(
        root=directory,
        scanstate=scan,
        loadstate=load,
        xml_dir=directory,
        version=version,
        source=source,
    )


def _app_root() -> Path:
    """程序根目录：打包后为 exe 所在目录，源码运行为项目根目录。"""
    if getattr(sys, "frozen", False) and getattr(sys, "executable", ""):
        try:
            return Path(sys.executable).resolve().parent
        except Exception:
            pass
    return Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# 延迟加载依赖（hwcompat.dll / migisol.dll / dismapi.dll / servicingcommon.dll）
# ---------------------------------------------------------------------------

# scanstate.exe / loadstate.exe / migcore.dll / csiagent.dll 的延迟加载依赖：
#   * scanstate/loadstate → HWCOMPAT.dll（BuildDriverFilesList）、DismApi.dll（DISM API）
#   * HWCOMPAT.dll 又静态依赖 MIGISOL.dll
#   * migcore.dll / csiagent.dll → ServicingCommon.dll
# 这四个 DLL 都不在 ADK 的 USMT\<arch> 目录内，而在 ADK 的 Windows Setup\<arch>\Sources 下；
# 缺任一个都会在扫描/加载阶段以 0xC06D007E（延迟加载 DLL 失败：模块未找到）异常退出。
# DismApi.dll / ServicingCommon.dll 在多数 Windows 上 System32 也有，但部分精简系统或
# 镜像缺失/版本不符时仍会触发同一错误，因此随 USMT 目录一并补齐最稳妥。
USMT_REQUIRED_DEPS: tuple[str, ...] = (
    "hwcompat.dll",
    "migisol.dll",
    "dismapi.dll",
    "servicingcommon.dll",
)
# 依赖探测时实际尝试加载的模块（含 USMT 自身的 WIMGAPI.dll，验证整条延迟加载链）
_USMT_PROBE_MODULES: tuple[str, ...] = ("hwcompat.dll", "migisol.dll", "wimgapi.dll") + USMT_REQUIRED_DEPS


def missing_dependencies(install: Optional["UsmtInstall"]) -> list[str]:
    """返回 USMT 目录缺少的延迟加载依赖文件名。"""
    if install is None:
        return []
    return [name for name in USMT_REQUIRED_DEPS if not (install.root / name).is_file()]


def _is_pe_image(path: Path) -> bool:
    """粗判文件是否为 64/32 位 PE 映像（占位/损坏文件不参与加载探测）。"""
    try:
        with path.open("rb") as fh:
            head = fh.read(64)
            if len(head) < 64 or head[:2] != b"MZ":
                return False
            e_lfanew = int.from_bytes(head[0x3C:0x40], "little")
            fh.seek(e_lfanew)
            return fh.read(4) == b"PE\x00\x00"
    except OSError:
        return False


def _probe_load(path_or_name: str, *, full_path: bool) -> tuple[bool, int]:
    """用 LoadLibraryExW 试加载模块；返回 (是否成功, Win32 错误码)。

    对 USMT 目录内的文件使用 ``LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | DEFAULT_DIRS``，
    使其按“同目录优先”解析依赖（与 scanstate 进程的加载语境一致）；
    对 system 模块按默认搜索顺序（System32 等）加载。
    """
    if os.name != "nt":
        return True, 0
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.LoadLibraryExW.restype = ctypes.c_void_p
    k32.LoadLibraryExW.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_uint]
    k32.FreeLibrary.argtypes = [ctypes.c_void_p]
    # LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR(0x100) | LOAD_LIBRARY_SEARCH_DEFAULT_DIRS(0x1000)
    flags = 0x100 | 0x1000 if full_path else 0x1000
    ctypes.set_last_error(0)
    handle = k32.LoadLibraryExW(path_or_name, None, flags)
    err = ctypes.get_last_error()
    if handle:
        try:
            k32.FreeLibrary(ctypes.c_void_p(handle))
        except Exception:
            pass
        return True, 0
    return False, int(err)


def probe_runtime_dependencies(install: Optional["UsmtInstall"]) -> list[dict]:
    """实际试加载 USMT 关键 DLL，返回加载失败的模块列表。

    每项：``{"module": 文件名, "path": 实际尝试路径, "winerror": 错误码, "detail": 说明}``。
    真实 PE 文件才探测（测试占位文件跳过），用于提前发现 System32 也缺
    DismApi.dll / ServicingCommon.dll 之类仅靠文件存在检查发现不了的问题。
    """
    if install is None or os.name != "nt":
        return []
    failures: list[dict] = []
    seen: set[str] = set()
    for name in _USMT_PROBE_MODULES:
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        local = install.root / name
        required = name in USMT_REQUIRED_DEPS
        if local.is_file():
            if not _is_pe_image(local):
                continue  # 占位/非 PE 文件，无法用 LoadLibrary 验证
            ok, err = _probe_load(str(local), full_path=True)
            tried = str(local)
        elif required and name in ("dismapi.dll", "servicingcommon.dll"):
            # 目录内没有时由系统目录提供；若系统也没有则会在这里暴露
            ok, err = _probe_load(name, full_path=False)
            tried = name
        elif required:
            ok, err = False, 126
            tried = str(local)
        else:
            continue  # 非必需模块（如 wimgapi.dll）不在目录内时不做判定
        if not ok:
            detail = f"Win32 错误 {err}"
            try:
                detail = f"Win32 错误 {err}：{ctypes.FormatError(err)}"
            except Exception:
                pass
            failures.append({"module": name, "path": tried, "winerror": err, "detail": detail})
    return failures


def _usmt_arch(root: Path) -> str:
    name = root.name.lower()
    return name if name in ("amd64", "x86", "arm64") else "amd64"


def _usmt_dirs_shared(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return a == b


def dependency_source_dirs(install: UsmtInstall, extra: Iterable[str | Path] = ()) -> list[Path]:
    """按优先级返回可能提供 USMT 延迟加载依赖的候选目录。

    1. 同 ADK 安装的 ``Windows Setup\\<arch>\\Sources``（hwcompat / migisol / dismapi /
       servicingcommon 四个 DLL 同版本齐全，首选）
    2. 本机 Program Files 下 ADK 的 Sources（含旧版 ADK 8.x）与 ``Deployment Tools\\<arch>\\DISM``
    3. 系统目录（``System32`` / ``SysWOW64`` 及各自 ``Dism`` 子目录，提供 DismApi.dll /
       ServicingCommon.dll；按 USMT 架构匹配目录）
    4. 程序内置 USMT 目录（便携包 ``usmt\\<arch>``）
    5. 环境变量 ``USMT_DEPS_DIR`` 指向的目录（手动放置同版本 DLL）
    6. 调用方传入的附加目录 ``extra``
    """
    arch = _usmt_arch(install.root)
    found: list[Path] = []

    def add(path: Path) -> None:
        if not path.is_dir():
            return
        if any(_usmt_dirs_shared(path, existing) for existing in found):
            return
        found.append(path)

    cur = install.root
    for _ in range(6):
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
        add(cur / "Windows Setup" / arch / "Sources")

    for base in (
        os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)",
        os.environ.get("ProgramFiles") or r"C:\Program Files",
    ):
        for adk_root in (
            Path(base) / "Windows Kits" / "10" / "Assessment and Deployment Kit",
            *(Path(base) / "Windows Kits" / ver / "Assessment and Deployment Kit" for ver in ("8.1", "8")),
        ):
            add(adk_root / "Windows Setup" / arch / "Sources")
            add(adk_root / "Deployment Tools" / arch / "DISM")

    # 系统目录：按 USMT 架构选择 64 位（System32）或 32 位（SysWOW64）目录
    system_root = Path(os.environ.get("SystemRoot") or r"C:\Windows")
    sys_dirs = [system_root / "System32", system_root / "System32" / "Dism"]
    if arch == "x86":
        sys_dirs = [system_root / "SysWOW64", system_root / "SysWOW64" / "Dism"] + sys_dirs
    for d in sys_dirs:
        add(d)

    app = _app_root()
    for bundled in (app / "usmt" / arch, app / "usmt", app / "_internal" / "usmt" / arch):
        add(bundled)

    env_deps = os.environ.get("USMT_DEPS_DIR", "").strip().strip('"')
    if env_deps:
        add(Path(env_deps))
    for item in extra:
        text = str(item).strip().strip('"')
        if text:
            add(Path(text))
    return found


def _source_version_for(directory: Path, arch: str) -> str:
    """推导依赖来源目录对应的 USMT 版本，避免混用不同 ADK 版本的 DLL。

    * 目录本身含 scanstate.exe（程序内置 USMT / 另一份 USMT 目录）→ 取其版本；
    * ADK ``Windows Setup\\<arch>\\Sources`` → 取同级 ``User State Migration Tool\\<arch>`` 的版本；
    * 无法判断（仅手动放置 DLL 的目录）→ 返回空字符串，不做版本限制。
    """
    try:
        local = directory / "scanstate.exe"
        if local.is_file():
            return winutil.get_file_version(local)
        parents = list(directory.parents)
        idx = next((i for i, p in enumerate(parents) if p.name.lower() == "windows setup"), None)
        if idx is None:
            return ""
        adk_root = parents[idx].parent  # "...\Assessment and Deployment Kit"（Windows Setup 的上级）
        paired = adk_root / "User State Migration Tool" / arch / "scanstate.exe"
        if paired.is_file():
            return winutil.get_file_version(paired)
    except Exception:
        pass
    return ""


def _collect_dependency_sources(
    install: UsmtInstall, source_dirs: Iterable[Path]
) -> tuple[dict[str, Path], list[str]]:
    """为缺失依赖挑选版本兼容的来源文件，返回 ({文件名: 源路径}, 跳过的来源说明)。"""
    missing = missing_dependencies(install)
    picked: dict[str, Path] = {}
    skipped: list[str] = []
    arch = _usmt_arch(install.root)
    for directory in source_dirs:
        available = [n for n in missing if n not in picked and (directory / n).is_file()]
        if not available:
            continue
        src_version = _source_version_for(directory, arch)
        if install.version and src_version and src_version != install.version:
            skipped.append(f"{directory}（版本 {src_version} ≠ 当前 USMT {install.version}）")
            continue
        for name in available:
            picked[name] = directory / name
        if len(picked) == len(missing):
            break
    return picked, skipped


def _copy_dep_files(sources: dict[str, Path], dest: Path) -> None:
    """把依赖文件复制到 dest（独立函数便于测试替换权限失败场景）。"""
    dest.mkdir(parents=True, exist_ok=True)
    for name, src in sources.items():
        shutil.copy2(src, dest / name)


def _default_runtime_root(arch: str) -> Path:
    base = os.environ.get("ProgramData") or r"C:\ProgramData"
    return Path(base) / "USMTMigrate" / "runtime" / "usmt" / arch


def _format_probe_failures(failures: Iterable[dict]) -> str:
    return "；".join(f"{f.get('module')}（{f.get('detail')}）" for f in failures)


def ensure_usmt_dependencies(
    install: Optional[UsmtInstall],
    *,
    runtime_root: Optional[str | Path] = None,
    allow_runtime_copy: bool = True,
    extra_source_dirs: Iterable[str | Path] = (),
    dry_run: bool = False,
) -> dict:
    """确保 USMT 目录包含 scanstate/loadstate/migcore 延迟加载所需的依赖 DLL。

    处理顺序：
      1. 依赖已齐全且可正常加载 → 直接返回；
      2. 从同版本 ADK ``Windows Setup\\<arch>\\Sources``、系统目录或程序内置 USMT 复制到 USMT 目录；
      3. 无法写入该目录（权限等）时，把整个 USMT 目录复制到
         ``%ProgramData%\\USMTMigrate\\runtime\\usmt\\<arch>`` 并补齐依赖，返回新的 install。

    返回 dict：``ok`` / ``changed`` / ``install``（可能是运行时副本）/ ``copied`` /
    ``missing`` / ``probe_failures`` / ``source_dirs`` / ``skipped_sources`` / ``runtime_dir`` /
    ``note`` / ``error``。
    """
    result: dict = {
        "ok": False,
        "changed": False,
        "install": install,
        "copied": [],
        "missing": [],
        "probe_failures": [],
        "source_dirs": [],
        "skipped_sources": [],
        "runtime_dir": "",
        "note": "",
        "error": "",
    }
    if install is None:
        result["ok"] = True
        return result
    missing = missing_dependencies(install)
    if not missing:
        failures = probe_runtime_dependencies(install)
        result["probe_failures"] = failures
        if not failures:
            result["ok"] = True
            return result
        result["error"] = f"USMT 关键依赖无法加载：{_format_probe_failures(failures)}"
        return result
    result["missing"] = list(missing)

    dirs = dependency_source_dirs(install, extra_source_dirs)
    result["source_dirs"] = [str(d) for d in dirs]
    picked, skipped = _collect_dependency_sources(install, dirs)
    result["skipped_sources"] = skipped
    if len(picked) < len(missing):
        absent = [n for n in missing if n not in picked]
        hint = f"（已跳过不兼容来源：{'；'.join(skipped[:2])}）" if skipped else ""
        result["error"] = (
            f"未找到与当前 USMT（{install.version or '未知版本'}）匹配的依赖文件：{', '.join(absent)}{hint}"
        )
        return result

    src_dirs = sorted({str(p.parent) for p in picked.values()})
    src_desc = src_dirs[0] if len(src_dirs) == 1 else "、".join(src_dirs)
    copied_info = [{"name": n, "from": str(p), "to": str(install.root / n)} for n, p in picked.items()]
    if dry_run:
        result.update(ok=True, changed=True, copied=copied_info)
        result["note"] = f"可从 {src_desc} 补齐 {', '.join(picked)}"
        return result

    # 1) 原位补齐
    copy_error = ""
    try:
        _copy_dep_files(picked, install.root)
        still = missing_dependencies(install)
        if not still:
            failures = probe_runtime_dependencies(install)
            result["probe_failures"] = failures
            if not failures:
                result.update(ok=True, changed=True, missing=[], copied=copied_info)
                result["note"] = (
                    f"已自动补齐 USMT 延迟加载依赖：从 {src_desc} 复制 {', '.join(picked)} 到 {install.root}"
                )
                return result
            result.update(changed=True, missing=[], copied=copied_info)
            result["error"] = f"依赖文件已补齐但仍无法加载：{_format_probe_failures(failures)}"
            return result
        copy_error = f"复制后仍缺少：{', '.join(still)}"
    except OSError as exc:
        copy_error = str(exc)

    # 2) 回落：复制整份 USMT 目录到可写位置作为运行时副本
    if not allow_runtime_copy:
        result["error"] = f"无法写入 USMT 目录 {install.root}：{copy_error}；且不允许创建运行时副本"
        return result
    arch = _usmt_arch(install.root)
    dst = Path(runtime_root) if runtime_root else _default_runtime_root(arch)
    try:
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(install.root, dst)
        _copy_dep_files(picked, dst)
    except OSError as exc:
        result["error"] = (
            f"补齐依赖失败：无法写入 USMT 目录 {install.root}（{copy_error}），"
            f"且创建运行时副本 {dst} 失败：{exc}"
        )
        return result

    new_install = UsmtInstall(
        root=dst,
        scanstate=dst / "scanstate.exe",
        loadstate=dst / "loadstate.exe",
        xml_dir=dst,
        version=install.version,
        source=(install.source or "USMT") + "（运行时副本）",
    )
    still = missing_dependencies(new_install)
    if still:
        result["error"] = f"运行时副本 {dst} 仍缺少依赖：{', '.join(still)}"
        result["install"] = new_install
        result["runtime_dir"] = str(dst)
        return result
    failures = probe_runtime_dependencies(new_install)
    result["probe_failures"] = failures
    if failures:
        result["error"] = f"运行时副本 {dst} 的依赖无法加载：{_format_probe_failures(failures)}"
        result["install"] = new_install
        result["runtime_dir"] = str(dst)
        return result
    copied_info = [{"name": n, "from": str(p), "to": str(dst / n)} for n, p in picked.items()]
    result.update(
        ok=True,
        changed=True,
        install=new_install,
        missing=[],
        copied=copied_info,
        runtime_dir=str(dst),
    )
    result["note"] = (
        f"USMT 目录 {install.root} 无法直接补齐（{copy_error}），已创建运行时副本 {dst} 并补齐 {', '.join(picked)}"
    )
    return result


def find_usmt(explicit: Optional[str] = None) -> Optional[UsmtInstall]:
    """按显式路径、环境变量、ADK 默认安装目录、程序内置、PATH 顺序探测 USMT。

    依赖不完整的候选（缺少 hwcompat.dll / migisol.dll / dismapi.dll / servicingcommon.dll）
    不会优先于完整候选：例如本机 ADK 只装了 USMT 组件（缺依赖）而程序自带完整内置 USMT 时，
    选用内置目录，避免 ScanState 以 0xC06D007E 崩溃。
    """
    candidates: list[tuple[Path, str]] = []

    def add_candidate(path: Path, source: str) -> None:
        if path.is_file() and path.name.lower() in ("scanstate.exe", "loadstate.exe"):
            path = path.parent
        candidates.append((path, source))

    if explicit:
        p = Path(explicit.strip().strip('"'))
        add_candidate(p, "手动指定")
        add_candidate(p / "amd64", "手动指定")
        first_valid: Optional[UsmtInstall] = None
        seen_exp: set[str] = set()
        for directory, source in candidates:
            key = str(directory).lower()
            if key in seen_exp:
                continue
            seen_exp.add(key)
            if directory.is_dir():
                install = _validate_usmt_dir(directory, source)
                if install:
                    if not missing_dependencies(install):
                        return install
                    if first_valid is None:
                        first_valid = install
        return first_valid  # 显式指定无效时不回退到自动探测，避免掩盖路径错误
    env_path = os.environ.get("USMT_PATH", "").strip().strip('"')
    if env_path:
        add_candidate(Path(env_path), "环境变量 USMT_PATH")

    program_dirs = [
        os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        os.environ.get("ProgramFiles", r"C:\Program Files"),
    ]
    for base in program_dirs:
        add_candidate(Path(base) / USMT_ADK_REL, "Windows ADK")
        add_candidate(Path(base) / USMT_ADK_REL_X86, "Windows ADK")
        # 旧版 ADK（8.x）
        for ver in ("8.1", "8"):
            add_candidate(
                Path(base) / f"Windows Kits\\{ver}\\Assessment and Deployment Kit\\User State Migration Tool\\amd64",
                f"Windows ADK {ver}",
            )

    # 便携包内置的 USMT（解压即用；无 ADK 的目标机直接从这里加载）
    app_root = _app_root()
    add_candidate(app_root / "usmt" / "amd64", "程序内置 USMT")
    add_candidate(app_root / "usmt", "程序内置 USMT")

    which = shutil.which("scanstate.exe")
    if which:
        add_candidate(Path(which), "PATH")

    seen: set[str] = set()
    first_valid: Optional[UsmtInstall] = None
    for directory, source in candidates:
        key = str(directory).lower()
        if key in seen:
            continue
        seen.add(key)
        if directory.is_dir():
            install = _validate_usmt_dir(directory, source)
            if install:
                # 完整（含 hwcompat.dll / migisol.dll）的候选优先；不完整的留作兜底（便于后续补齐）
                if not missing_dependencies(install):
                    return install
                if first_valid is None:
                    first_valid = install
    return first_valid


def rule_files_for(install: UsmtInstall, mode: str, custom_xml: Optional[Path]) -> list[Path]:
    """返回传给 /i 的规则文件列表（MigApp + 自定义配置文件规则）。"""
    files: list[Path] = []
    if mode != "documents":
        files.append(install.xml_dir / "MigApp.xml")
    if custom_xml is not None:
        files.append(Path(custom_xml))
    return files


# ---------------------------------------------------------------------------
# 命令构造
# ---------------------------------------------------------------------------

def _rule_args(rules: Iterable[Path]) -> list[str]:
    return [f"/i:{Path(r)}" for r in rules]


def build_scan_command(
    install: UsmtInstall,
    store_dir: str | Path,
    rules: Iterable[Path],
    source_qualified: str,
    log_path: str | Path,
    progress_path: str | Path,
    *,
    hardlink: bool = False,
    efs_copyraw: bool = True,
    config_path: Optional[Path] = None,
) -> list[str]:
    """构造 scanstate 命令。

    仅采集指定源账户（``/ue:*\\* /ui:<source>``），不扫描网络/可移动驱动器
    （``/localonly``），遇到非致命错误继续（``/c``），覆盖旧存储（``/o``）。
    """
    cmd: list[str] = [
        str(install.scanstate),
        str(store_dir),
        *_rule_args(rules),
        r"/ue:*\*",
        f"/ui:{source_qualified}",
        "/o",
        "/c",
        "/v:5",
        f"/l:{log_path}",
        f"/progress:{progress_path}",
        "/localonly",
        "/efs:copyraw" if efs_copyraw else "/efs:skip",
    ]
    if config_path is not None:
        cmd.append(f"/config:{config_path}")
    if hardlink:
        cmd.extend(["/hardlink", "/nocompress"])
    return cmd


def build_load_command(
    install: UsmtInstall,
    store_dir: str | Path,
    rules: Iterable[Path],
    mapping_arg: str,
    log_path: str | Path,
    progress_path: str | Path,
    *,
    hardlink: bool = False,
    config_path: Optional[Path] = None,
) -> list[str]:
    """构造 loadstate 命令；mapping_arg 为 ``/md:...`` 或 ``/mu:...``。"""
    cmd: list[str] = [
        str(install.loadstate),
        str(store_dir),
        *_rule_args(rules),
        mapping_arg,
        "/c",
        "/v:5",
        f"/l:{log_path}",
        f"/progress:{progress_path}",
    ]
    if config_path is not None:
        cmd.append(f"/config:{config_path}")
    if hardlink:
        cmd.extend(["/hardlink", "/nocompress"])
    return cmd


def build_mapping_arg(
    scenario: str,
    source_domain: str,
    source_username: str,
    target_domain: str,
    target_username: str,
    computer_name: Optional[str] = None,
) -> tuple[str, str]:
    """根据场景与账户名生成 loadstate 映射参数。

    返回 ``(kind, arg)``，kind 为 ``md`` 或 ``mu``：
      * 用户名相同、仅域变化（含本地 → 域同名）→ ``/md:<OldDomain>:<NewDomain>``
      * 用户名变化（含跨域/同域改名）→ ``/mu:<OldDomain>\\<OldUser>:<NewDomain>\\<NewUser>``
    """
    computer = computer_name or winutil.get_computer_name()
    src_dom = source_domain or computer
    if source_username.lower() == target_username.lower():
        return ("md", f"/md:{src_dom}:{target_domain}")
    return ("mu", f"/mu:{src_dom}\\{source_username}:{target_domain}\\{target_username}")


# ---------------------------------------------------------------------------
# 执行
# ---------------------------------------------------------------------------

@dataclass
class ToolResult:
    returncode: int
    canceled: bool
    duration: float
    log_path: str
    progress_path: str
    progress_lines: int = 0
    percent: int = 0
    phase: str = ""
    total_mb: float = 0.0
    progress_errors: int = 0
    tail: list[str] = field(default_factory=list)


def _decode_console(data: bytes) -> str:
    """USMT 控制台输出为 UTF-16LE；兼容 ANSI/UTF-8 回退。"""
    if not data:
        return ""
    if data.startswith(b"\xff\xfe"):
        return data[2:].decode("utf-16-le", errors="replace")
    if data.startswith(b"\xfe\xff"):
        return data[2:].decode("utf-16-be", errors="replace")
    if len(data) >= 4 and data[1:2] == b"\x00" and data[3:4] == b"\x00":
        return data.decode("utf-16-le", errors="replace")
    for enc in (("mbcs", "utf-8") if os.name == "nt" else ("utf-8",)):
        try:
            return data.decode(enc, errors="replace")
        except Exception:
            continue
    return data.decode("utf-8", errors="replace")


def _read_new_progress(path: Path, offset: int, *, flush: bool = False) -> tuple[int, list[str]]:
    """读取进度日志新增的**完整行**，返回 (新偏移, 新增行列表)。

    不完整的半行（USMT 尚在写入）不消费，留待下次轮询，避免 45% 被拆成 "4" 与 "5" 误判。
    进程结束后可传 ``flush=True`` 处理末尾无换行的残余行。
    """
    try:
        if not path.exists():
            return offset, []
        size = path.stat().st_size
        if size <= offset:
            return offset, []
        with path.open("rb") as fh:
            # offset 越过文件头后 chunk 不再含 BOM，需单独读取文件头判断编码
            head = fh.read(2) if offset > 0 else b""
            fh.seek(offset)
            chunk = fh.read()
    except OSError:
        return offset, []
    if not chunk:
        return offset, []

    enc, skip, newline = "utf-8", 0, b"\n"
    if chunk.startswith(b"\xff\xfe"):
        enc, skip, newline = "utf-16-le", 2, b"\n\x00"
    elif chunk.startswith(b"\xfe\xff"):
        enc, skip, newline = "utf-16-be", 2, b"\x00\n"
    elif offset > 0 and head == b"\xff\xfe":
        enc, newline = "utf-16-le", b"\n\x00"
    elif offset > 0 and head == b"\xfe\xff":
        enc, newline = "utf-16-be", b"\x00\n"
    elif offset == 0 and len(chunk) >= 4 and chunk[1:2] == b"\x00" and chunk[3:4] == b"\x00":
        enc, newline = "utf-16-le", b"\n\x00"

    if flush:
        end = len(chunk)
    else:
        idx = chunk.rfind(newline)
        if idx < 0:
            return offset, []
        end = idx + len(newline)
    complete = chunk[:end]
    consumed = end
    data = complete[skip:] if (skip and offset == 0) else complete
    text = data.decode(enc, errors="replace").lstrip("\ufeff")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return offset + consumed, lines


def _parse_progress_line(line: str, state: dict) -> None:
    """解析 USMT progress 日志（CSV 风格）中的进度字段。"""
    m = re.search(r"totalPercentageCompleted,\s*(\d+)", line)
    if m:
        state["percent"] = max(0, min(100, int(m.group(1))))
    m = re.search(r",\s*PHASE,\s*([^,]+)$", line)
    if m:
        state["phase"] = m.group(1).strip()
    m = re.search(r"totalSizeInMBToTransfer,\s*([\d.]+)", line)
    if m:
        try:
            state["total_mb"] = float(m.group(1))
        except ValueError:
            pass
    if re.search(r",\s*error,\s", line):
        state["progress_errors"] = state.get("progress_errors", 0) + 1


def _ansi_encoding() -> str:
    try:
        enc = locale.getpreferredencoding(False)
        if enc:
            codecs.lookup(enc)
            return enc
    except Exception:
        pass
    return "utf-8"


def run_tool(
    cmd: list[str],
    log_path: str | Path,
    progress_path: str | Path,
    *,
    on_log: Optional[Callable[[str], None]] = None,
    on_progress: Optional[Callable[[dict], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    cwd: Optional[str] = None,
    env: Optional[dict] = None,
) -> ToolResult:
    """运行 scanstate/loadstate，实时转发控制台输出并轮询进度日志。"""
    log_path = Path(log_path)
    progress_path = Path(progress_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    start = time.time()

    creationflags = winutil.CREATE_NO_WINDOW if os.name == "nt" else 0
    popen_env = os.environ.copy()
    if env:
        popen_env.update(env)
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        cwd=cwd,
        env=popen_env,
        creationflags=creationflags,
    )

    tail: list[str] = []
    done_flag = threading.Event()
    decoder_state: dict = {"dec": None}
    text_buffer = {"rest": ""}

    def _make_decoder(first: bytes) -> tuple[object, bytes]:
        if first.startswith(b"\xff\xfe"):
            return codecs.getincrementaldecoder("utf-16-le")("replace"), first[2:]
        if first.startswith(b"\xfe\xff"):
            return codecs.getincrementaldecoder("utf-16-be")("replace"), first[2:]
        if len(first) >= 4 and first[1:2] == b"\x00" and first[3:4] == b"\x00":
            return codecs.getincrementaldecoder("utf-16-le")("replace"), first
        return codecs.getincrementaldecoder(_ansi_encoding())("replace"), first

    def _emit_text(text: str, final: bool = False) -> None:
        buf = text_buffer["rest"] + text
        parts = re.split(r"\r\n|\n|\r", buf)
        if final:
            lines, rest = parts, ""
        else:
            lines, rest = parts[:-1], parts[-1]
        text_buffer["rest"] = rest
        for raw_line in lines:
            line = raw_line.strip("\x00 \t")
            if not line:
                continue
            tail.append(line)
            if len(tail) > 80:
                del tail[: len(tail) - 80]
            if on_log:
                try:
                    on_log(line)
                except Exception:
                    pass

    def _reader() -> None:
        assert proc.stdout is not None
        # 用 read1：管道有数据就返回，不等缓冲凑满，保证控制台日志实时转发
        read_chunk = getattr(proc.stdout, "read1", None) or proc.stdout.read
        try:
            while True:
                chunk = read_chunk(4096)
                if not chunk:
                    break
                if decoder_state["dec"] is None:
                    dec, data = _make_decoder(chunk)
                    decoder_state["dec"] = dec
                else:
                    data = chunk
                try:
                    text = decoder_state["dec"].decode(data)  # type: ignore[attr-defined]
                except Exception:
                    text = ""
                if text:
                    _emit_text(text)
        except Exception:
            pass
        finally:
            try:
                dec = decoder_state["dec"]
                rest = dec.decode(b"", final=True) if dec is not None else ""  # type: ignore[attr-defined]
                _emit_text(rest, final=True)
            except Exception:
                pass
            done_flag.set()

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()

    offset = 0
    progress_lines = 0
    canceled = False
    last_progress_poll = 0.0
    state: dict = {"percent": 0, "phase": "", "total_mb": 0.0, "progress_errors": 0}

    def _poll_progress(now: float, flush: bool = False) -> None:
        nonlocal offset, progress_lines
        offset, new_lines = _read_new_progress(progress_path, offset, flush=flush)
        if not new_lines:
            return
        progress_lines += len(new_lines)
        for line in new_lines:
            _parse_progress_line(line, state)
        if on_progress:
            try:
                on_progress(
                    {
                        "lines": progress_lines,
                        "elapsed": now - start,
                        "percent": state["percent"],
                        "phase": state["phase"],
                        "total_mb": state["total_mb"],
                        "errors": state.get("progress_errors", 0),
                    }
                )
            except Exception:
                pass

    try:
        while True:
            rc = proc.poll()
            now = time.time()
            if now - last_progress_poll >= 0.4:
                last_progress_poll = now
                _poll_progress(now)
            if cancel_event is not None and cancel_event.is_set() and rc is None:
                canceled = True
                winutil.kill_process_tree(proc.pid)
                try:
                    proc.wait(timeout=10)
                except Exception:
                    pass
                rc = proc.returncode if proc.returncode is not None else -1
            if rc is not None:
                deadline = time.time() + 1.5
                while not done_flag.is_set() and time.time() < deadline:
                    time.sleep(0.05)
                break
            time.sleep(0.1)
    except KeyboardInterrupt:
        # CLI 下 Ctrl+C：必须终止子进程树，避免 scanstate/loadstate 成为孤儿进程继续写目标配置
        try:
            winutil.kill_process_tree(proc.pid)
            proc.wait(timeout=10)
        except Exception:
            pass
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except Exception:
            pass
        raise CanceledError("用户中断（Ctrl+C），已终止 USMT 进程")

    # 收尾：处理进度日志末尾可能没有换行的残余行
    _poll_progress(time.time(), flush=True)
    try:
        reader.join(timeout=2)
    except Exception:
        pass
    try:
        if proc.stdout is not None:
            proc.stdout.close()
    except Exception:
        pass
    duration = time.time() - start
    return ToolResult(
        returncode=int(rc if rc is not None else -1),
        canceled=canceled,
        duration=duration,
        log_path=str(log_path),
        progress_path=str(progress_path),
        progress_lines=progress_lines,
        percent=int(state.get("percent", 0)),
        phase=str(state.get("phase", "")),
        total_mb=float(state.get("total_mb", 0.0)),
        progress_errors=int(state.get("progress_errors", 0)),
        tail=tail,
    )


# ---------------------------------------------------------------------------
# 日志与退出码
# ---------------------------------------------------------------------------

def read_text_auto(path: str | Path) -> str:
    """读取 USMT 日志（兼容 UTF-16LE / UTF-8 / ANSI）。"""
    p = Path(path)
    try:
        data = p.read_bytes()
    except OSError:
        return ""
    if data.startswith(b"\xff\xfe"):
        return data[2:].decode("utf-16-le", errors="replace")
    if data.startswith(b"\xfe\xff"):
        return data[2:].decode("utf-16-be", errors="replace")
    if data.startswith(b"\xef\xbb\xbf"):
        return data.decode("utf-8-sig", errors="replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("mbcs" if os.name == "nt" else "latin-1", errors="replace")


@dataclass
class LogSummary:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error_count: int = 0
    warning_count: int = 0
    summary_lines: list[str] = field(default_factory=list)
    # USMT ERROR SUMMARY 段落（USMT 常以 Info 级别输出，如 LoadState 退出码 71 的真实原因）
    error_summary: list[str] = field(default_factory=list)
    # 日志中出现的 Windows/Win32 错误码（如 1332 账户名与 SID 无映射）
    win32_errors: list[int] = field(default_factory=list)
    # 仅 ERROR SUMMARY 段落内出现的 Windows 错误码（优先于全文的无关早期错误）
    summary_win32_errors: list[int] = field(default_factory=list)
    # 日志 Error/Warning/失败行中提取出的 Windows 文件路径（候选漏迁文件，由调用方按目录范围过滤）
    skipped_files: list[str] = field(default_factory=list)


_LOG_LINE_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2},\s*(Error|Warning|Info|Status)\s+\[0x[0-9a-fA-F]+\]\s+(.*)$"
)

# USMT 内置清单/环境探测产生的已知噪声，不计入有效错误
_BENIGN_LOG_PATTERNS = (
    "Can't retrieve group information for user NT SERVICE",
    "CSIAgent: Invalid xml format",
    "Duplicate manifest identity exists",
)


_WIN32_ERROR_RE = re.compile(r"(?:Windows|Win32)\s+error\s+(\d+)", re.I)
_BENIGN_ERROR_SUMMARY_RE = re.compile(r"^(?:no\s+errors?|none|ok|无错误|0\s+errors?)\b", re.I)
_USMT_ERROR_CODE_LINE_RE = re.compile(r"^\*\s*USMT\s+error\s+code\s+\d+", re.I)

# 日志错误/告警行中出现的 Windows 绝对路径（引号内完整提取，裸路径按无空格分词提取，存在性由调用方校验）
_QUOTED_WIN_PATH_RE = re.compile(r'"([A-Za-z]:\\[^"\r\n]+)"|\'([A-Za-z]:\\[^\'\r\n]+)\'')
_BARE_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s<>\"'|?*;]+")
_ERR_LINE_HINT_RE = re.compile(
    r"(?:\bError\b|\bWarning\b|windows\s+error|win32\s+error|\bfailed\b|\bunable\s+to\b|\bcannot\b|access\s+is\s+denied|0x80[0-9a-f]{5})",
    re.I,
)
_ERR_PATH_EXCLUDE_SUBSTR = (
    "adding domain account",
    "cannot find the user profile",
    "skipping unmapped",
)


def extract_error_file_paths(text: str, max_paths: int = 3000) -> list[str]:
    """从 USMT 日志错误/告警相关行提取候选文件绝对路径（去重，保序，不做存在性判断）。"""
    found: list[str] = []
    seen: set[str] = set()
    for raw in (text or "").splitlines():
        if not raw or not _ERR_LINE_HINT_RE.search(raw):
            continue
        low = raw.lower()
        if any(sub in low for sub in _ERR_PATH_EXCLUDE_SUBSTR):
            continue
        candidates: list[str] = []
        for m in _QUOTED_WIN_PATH_RE.finditer(raw):
            candidates.append(m.group(1) or m.group(2) or "")
        # 去掉引号内路径后再匹配裸路径，避免重复或从引号内部截断
        stripped = _QUOTED_WIN_PATH_RE.sub(" ", raw)
        for m in _BARE_WIN_PATH_RE.finditer(stripped):
            candidates.append(m.group(0))
        for p in candidates:
            cleaned = (p or "").strip().rstrip(".,;:)]}").strip()
            if len(cleaned) <= 4:
                continue
            # 过滤掉明显的 URL / 注册表路径误判
            if "\\\\" in cleaned[:2]:
                continue
            key = cleaned.lower()
            if key in seen:
                continue
            seen.add(key)
            found.append(cleaned)
            if len(found) >= max_paths:
                return found
    return found


def _is_box_border(text: str) -> bool:
    """判断 USMT ERROR SUMMARY 的 ASCII 框线（如 +-------+ / -----）。"""
    s = text.strip()
    if len(s) < 4:
        return False
    return bool(re.fullmatch(r"[+\-| ]+", s)) and ("-" in s or "+" in s)


def analyze_log(log_path: str | Path, limit: int = 30) -> LogSummary:
    """从 USMT 日志中提取有效 Error/Warning 条目与 ERROR SUMMARY 诊断信息。

    真实 USMT 会以 Info 级别输出 ``----- USMT ERROR SUMMARY -----`` 横幅与
    ``+---+`` 框线，正文行带 ``|`` 前缀；成功日志框内为
    ``No error in migration process is recorded.``，必须跳过且不能污染摘要。
    """
    summary = LogSummary()
    text = read_text_auto(log_path)
    if not text:
        return summary
    seen_err: set[str] = set()
    seen_warn: set[str] = set()
    in_summary = False
    box_started = False
    summary_left = 0
    for raw in text.splitlines():
        line = raw.strip().lstrip("\ufeff")
        if not line:
            continue
        upper = line.upper()
        marker = "USMT ERROR SUMMARY"
        if marker in upper:
            idx = upper.find(marker)
            tail = line[idx + len(marker):].strip(" \t:：-*_")
            if tail and _BENIGN_ERROR_SUMMARY_RE.match(tail):
                # 例如 "USMT ERROR SUMMARY: No error" 属正常日志
                in_summary = False
                box_started = False
                summary_left = 0
                continue
            in_summary = True
            box_started = False
            summary_left = 25
            if tail:
                cleaned = tail[:300]
                if cleaned not in summary.error_summary and len(summary.error_summary) < 12:
                    summary.error_summary.append(cleaned)
            continue
        if in_summary:
            any_m = _LOG_LINE_RE.match(line)
            content = (any_m.group(2) if any_m else _clean_log_line(line)).strip()
            summary_left -= 1
            if not content:
                if summary_left <= 0:
                    in_summary = False
                continue
            if _is_box_border(content):
                # 首个框线为开框；再次遇到框线为收框 → 结束摘要窗口
                if box_started:
                    in_summary = False
                else:
                    box_started = True
                if summary_left <= 0:
                    in_summary = False
                continue
            body = content.strip("|").strip()
            if _USMT_ERROR_CODE_LINE_RE.match(body):
                if summary_left <= 0:
                    in_summary = False
                continue
            low_body = body.lower()
            if (
                not body
                or _BENIGN_ERROR_SUMMARY_RE.match(body)
                or "no error in migration" in low_body
            ):
                # 明确“无错误”：摘要窗口到此结束，不保留任何文本
                in_summary = False
                continue
            if "leaving loadstate" in low_body or "leaving scanstate" in low_body or "usmt completed" in low_body:
                in_summary = False
                continue
            wm_s = _WIN32_ERROR_RE.search(body)
            if wm_s:
                try:
                    code = int(wm_s.group(1))
                    if code not in summary.summary_win32_errors:
                        summary.summary_win32_errors.append(code)
                    if code not in summary.win32_errors:
                        summary.win32_errors.append(code)
                except ValueError:
                    pass
            if not any(p in body for p in _BENIGN_LOG_PATTERNS):
                cleaned = body[:300]
                if cleaned not in summary.error_summary and len(summary.error_summary) < 12:
                    summary.error_summary.append(cleaned)
            if summary_left <= 0:
                in_summary = False
            continue
        wm = _WIN32_ERROR_RE.search(line)
        if wm:
            try:
                code = int(wm.group(1))
                if code not in summary.win32_errors:
                    summary.win32_errors.append(code)
            except ValueError:
                pass
        m = _LOG_LINE_RE.match(line)
        if not m:
            continue
        level, message = m.group(1), m.group(2).strip()
        if any(p in message for p in _BENIGN_LOG_PATTERNS):
            continue
        if level == "Error":
            summary.error_count += 1
            cleaned = message[:400]
            if cleaned not in seen_err and len(seen_err) < limit:
                seen_err.add(cleaned)
                summary.errors.append(cleaned)
        elif level == "Warning":
            summary.warning_count += 1
            cleaned = message[:400]
            if cleaned not in seen_warn and len(seen_warn) < limit:
                seen_warn.add(cleaned)
                summary.warnings.append(cleaned)
        elif len(summary.summary_lines) < 12 and re.search(r"(total|migrated|gathered|processed)", message.lower()):
            if re.search(r"\d", message):
                summary.summary_lines.append(message[:300])
    summary.skipped_files = extract_error_file_paths(text)
    return summary


def _clean_log_line(line: str) -> str:
    # 去掉常见前缀时间戳/线程号，保留可读内容
    cleaned = re.sub(r"^\d{4}[-/]\d{2}[-/]\d{2}\s+\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\s*", "", line)
    cleaned = re.sub(r"^\[[^\]]{1,40}\]\s*", "", cleaned)
    return cleaned.strip()[:400]


_EXIT_MESSAGES = {
    0: ("ok", "成功"),
    1: ("error", "请求了命令行帮助，未执行迁移"),
    2: ("canceled", "迁移被取消，或因 EFS 加密文件中止"),
    3: ("warn", "已完成，但有部分文件/设置因非致命错误被跳过（/c 继续模式），请查看日志"),
    11: ("error", "命令行参数冲突或无效"),
    12: ("error", "参数或存储路径超过 256 字符限制"),
    13: ("error", "日志路径无效"),
    14: ("error", "无法创建本地账户（未指定 /lac）"),
    26: ("error", "USMT 初始化失败（常见原因：XML 规则文件无效或系统存在多个 Windows 安装）"),
    27: ("error", "存储路径不可用（已存在旧存储、路径不可写或存储损坏）"),
    28: ("error", "找不到 /i 指定的 XML 规则文件，或规则文件无效"),
    29: ("error", "USMT 无法启动（临时空间不足、已有迁移进程或 XML 错误）"),
    34: ("error", "权限不足：请以管理员身份运行"),
    35: ("error", "无法删除旧存储（可能被占用）"),
    36: ("error", "当前平台不受 USMT 支持"),
    37: ("error", "存储已加密但未提供正确密钥"),
    38: ("error", "访问存储失败"),
    40: ("error", "无法创建进度日志"),
    41: ("error", "无法覆盖已有进度日志文件"),
    42: ("error", "存储内容损坏"),
    61: ("error", "I/O 错误导致迁移中止（可检查磁盘空间与权限）"),
    71: ("error", "运行环境初始化失败（常见原因：目标域账户无法解析/账户映射失败、权限不足、日志路径不可写）"),
    72: ("error", "迁移过程失败：磁盘空间不足、存储写入错误或配置文件被占用"),
}

_WIN32_ERROR_HINTS = {
    2: "系统找不到指定的文件",
    3: "系统找不到指定的路径",
    5: "拒绝访问（权限不足）",
    32: "文件正被另一个进程占用",
    87: "参数错误",
    112: "磁盘空间不足",
    1314: "客户端没有所需的特权（请以管理员身份运行）",
    1326: "登录失败：用户名或密码错误，或凭据不可用",
    1332: "账户名与安全标识之间没有映射：目标域账户无法解析（请确认本机已加入该域、域控可达、账户名正确）",
    1355: "域不存在或无法联系（请检查网络与域控可达性）",
    1359: "内部错误",
}

# USMT 进程以 NTSTATUS/异常码（HRESULT 风格）退出时的说明
_EXCEPTION_CODE_HINTS = {
    0xC06D007E: (
        "延迟加载 DLL 失败（模块未找到）：USMT 缺少依赖文件（常见为 HWCOMPAT.dll、MIGISOL.dll、"
        "DismApi.dll、ServicingCommon.dll，来自 ADK 的 Windows Setup\\<arch>\\Sources）；"
        "请使用新版便携包，或重新打开工具自动补齐 USMT 目录依赖"
    ),
    0xC06D007F: "延迟加载 DLL 中的函数找不到（USMT 组件版本不匹配）",
    0xC0000005: "访问冲突（内存访问违规）：请检查杀毒软件拦截或规则文件异常",
    0xC0000135: "找不到依赖 DLL（USMT 组件不完整）",
    0xC0000142: "DLL 初始化失败（请检查系统文件与安全软件拦截）",
}


def _normalize_exit_code(code: int) -> int:
    return int(code) & 0xFFFFFFFF


def classify_exit_code(tool: str, code: int) -> tuple[str, str]:
    """把 USMT 退出码映射为 (status, 中文说明)。"""
    prefix = "ScanState" if tool == "scan" else "LoadState"
    if code in _EXIT_MESSAGES:
        status, message = _EXIT_MESSAGES[code]
        return status, f"{prefix} 退出码 {code}：{message}"
    unsigned = _normalize_exit_code(code)
    hint = _EXCEPTION_CODE_HINTS.get(unsigned)
    if hint is not None or unsigned > 0xFFFF:
        hex_text = f"0x{unsigned:08X}"
        if hint:
            return "error", f"{prefix} 异常退出（{hex_text}）：{hint}"
        return "error", f"{prefix} 返回未知退出码 {code}（{hex_text}）"
    return "error", f"{prefix} 返回未知退出码 {code}"


def explain_exit_code(tool: str, code: int, log_summary: Optional[LogSummary] = None) -> tuple[str, str]:
    """结合 USMT 日志中的 ERROR SUMMARY / Windows 错误码给出更准确的失败说明。

    退出码 71 等泛化错误本身无法区分原因，需要读取日志里以 Info 级别记录的
    ``USMT ERROR SUMMARY``（例如 ``Windows error 1332`` → 域账户无法解析）。
    """
    status, message = classify_exit_code(tool, code)
    if log_summary is None or status in ("ok", "warn", "canceled"):
        return status, message
    extras: list[str] = []
    first_line = log_summary.error_summary[0] if log_summary.error_summary else ""
    # 优先使用 ERROR SUMMARY 段落内定位到的错误码，避免日志更早的无关 Windows 错误覆盖真因
    if log_summary.summary_win32_errors:
        code32 = log_summary.summary_win32_errors[-1]
        hint = _WIN32_ERROR_HINTS.get(code32, "")
        extras.append(f"日志显示 Windows 错误 {code32}" + (f"（{hint}）" if hint else ""))
        if first_line and "windows error" not in first_line.lower():
            extras.append("USMT 错误摘要：" + first_line[:160])
    elif first_line:
        extras.append("USMT 错误摘要：" + first_line[:200])
    elif log_summary.win32_errors:
        code32 = log_summary.win32_errors[-1]
        hint = _WIN32_ERROR_HINTS.get(code32, "")
        extras.append(f"日志显示 Windows 错误 {code32}" + (f"（{hint}）" if hint else ""))
    if extras:
        message = message + "；" + "；".join(extras)
    return status, message


def install_hint() -> str:
    return (
        "未检测到 Microsoft USMT（scanstate.exe / loadstate.exe）。\n"
        "自动安装（需管理员权限与联网）：在图形界面点击左侧“自动安装 USMT”，"
        "或执行 python -m usmt_migrate install-usmt；\n"
        "也可手动安装 Windows ADK 的“用户状态迁移工具”组件：\n"
        "  1. 打开 https://learn.microsoft.com/windows-hardware/get-started/adk-install 下载 adksetup.exe；\n"
        f"  2. 以管理员身份运行：adksetup.exe {ADK_SETUP_ARGS}；\n"
        "  3. 安装完成后回到本工具点击“重新检测”，或手动指定 USMT 的 amd64 目录。"
    )
