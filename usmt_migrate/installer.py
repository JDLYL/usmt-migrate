"""自动下载并安装 Microsoft USMT（Windows ADK 的 User State Migration Tool 组件）。

流程：从 Microsoft 官方 fwlink 下载 adksetup.exe → 校验 Authenticode 数字签名 →
静默安装 ``OptionId.UserStateMigrationTool`` 组件 → 重新探测 USMT。
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Optional

from . import usmt_engine, winutil
from .errors import CanceledError, InstallError
from .models import APP_VERSION
from .usmt_engine import UsmtInstall

# 官方下载地址（learn.microsoft.com/windows-hardware/get-started/adk-install 上的 fwlink）
ADK_SETUP_URLS: tuple[str, ...] = (
    "https://go.microsoft.com/fwlink/?linkid=2337875",  # ADK 10.1.28000.3481（2026-10）
    "https://go.microsoft.com/fwlink/?linkid=2289980",  # ADK 10.1.26100.9457（2026-09）
)
DOWNLOAD_PAGE = usmt_engine.DOWNLOAD_URL
INSTALL_ARGS: tuple[str, ...] = ("/quiet", "/norestart", "/features", "OptionId.UserStateMigrationTool")
MIN_INSTALLER_SIZE = 1_000_000
INSTALL_TIMEOUT = 45 * 60
POST_INSTALL_WAIT = 120
TASK_NAME = "USMTMigrate_ADK_Install"

ProgressFn = Optional[Callable[[int, int], None]]
LogFn = Optional[Callable[[str], None]]


def default_cache_dir() -> Path:
    base = os.environ.get("ProgramData") or r"C:\ProgramData"
    return Path(base) / "USMTMigrate" / "cache"


def build_install_cmd(setup_exe: str | Path) -> list[str]:
    """构造 adksetup.exe 静默安装 USMT 组件的命令行。"""
    return [str(setup_exe), *INSTALL_ARGS]


# ---------------------------------------------------------------------------
# 数字签名校验（WinVerifyTrust）
# ---------------------------------------------------------------------------

def verify_authenticode(path: str | Path) -> tuple[bool, str]:
    """校验 PE 文件的 Authenticode 数字签名；返回 (是否有效, 说明)。"""
    if os.name != "nt":
        return False, "仅支持 Windows"
    p = Path(path)
    if not p.is_file():
        return False, "文件不存在"
    try:
        from ctypes import wintypes

        class GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        class WINTRUST_FILE_INFO(ctypes.Structure):
            _fields_ = [
                ("cbStruct", wintypes.DWORD),
                ("pcwszFilePath", wintypes.LPCWSTR),
                ("hFile", wintypes.HANDLE),
                ("pgKnownSubject", ctypes.c_void_p),
            ]

        class WINTRUST_DATA(ctypes.Structure):
            _fields_ = [
                ("cbStruct", wintypes.DWORD),
                ("pPolicyCallbackData", ctypes.c_void_p),
                ("pSIPClientData", ctypes.c_void_p),
                ("dwUIChoice", wintypes.DWORD),
                ("fdwRevocationChecks", wintypes.DWORD),
                ("dwUnionChoice", wintypes.DWORD),
                ("pFile", ctypes.POINTER(WINTRUST_FILE_INFO)),
                ("dwStateAction", wintypes.DWORD),
                ("hWVTStateData", wintypes.HANDLE),
                ("pwszURLReference", wintypes.LPCWSTR),
                ("dwProvFlags", wintypes.DWORD),
                ("dwUIContext", wintypes.DWORD),
                ("pSignatureSettings", ctypes.c_void_p),
            ]

        file_info = WINTRUST_FILE_INFO()
        file_info.cbStruct = ctypes.sizeof(WINTRUST_FILE_INFO)
        file_info.pcwszFilePath = str(p.resolve())
        file_info.hFile = None
        file_info.pgKnownSubject = None

        data = WINTRUST_DATA()
        data.cbStruct = ctypes.sizeof(WINTRUST_DATA)
        data.dwUIChoice = 2  # WTD_UI_NONE
        data.fdwRevocationChecks = 0  # WTD_REVOKE_NONE
        data.dwUnionChoice = 1  # WTD_CHOICE_FILE
        data.pFile = ctypes.pointer(file_info)
        data.dwStateAction = 1  # WTD_STATEACTION_VERIFY
        data.dwProvFlags = 0x00000010 | 0x00001000  # REVOCATION_CHECK_NONE | CACHE_ONLY_URL_RETRIEVAL

        action = GUID(
            0x00AAC56B,
            0xCD44,
            0x11D0,
            (ctypes.c_ubyte * 8)(0x8C, 0xC2, 0x00, 0xC0, 0x4F, 0xC2, 0x95, 0xEE),
        )
        wintrust = ctypes.WinDLL("wintrust", use_last_error=True)
        wintrust.WinVerifyTrust.argtypes = [wintypes.HWND, ctypes.POINTER(GUID), ctypes.c_void_p]
        wintrust.WinVerifyTrust.restype = ctypes.c_long
        rc = int(wintrust.WinVerifyTrust(None, ctypes.byref(action), ctypes.byref(data)))
        # 释放状态数据
        data.dwStateAction = 2  # WTD_STATEACTION_CLOSE
        wintrust.WinVerifyTrust(None, ctypes.byref(action), ctypes.byref(data))
        if rc == 0:
            return True, "签名有效"
        return False, f"WinVerifyTrust 返回 0x{rc & 0xFFFFFFFF:08X}"
    except Exception as exc:  # noqa: BLE001
        return False, f"签名校验异常：{exc}"


# ---------------------------------------------------------------------------
# 下载
# ---------------------------------------------------------------------------

def _download_one(url: str, dest: Path, *, on_progress: ProgressFn = None, cancel_event=None) -> Path:
    part = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": f"USMTMigrate/{APP_VERSION}"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        last_report = 0.0
        with part.open("wb") as fh:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise CanceledError("已取消下载安装程序")
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                fh.write(chunk)
                done += len(chunk)
                now = time.time()
                if on_progress and (now - last_report >= 0.2 or (total and done >= total)):
                    last_report = now
                    try:
                        on_progress(done, total)
                    except Exception:
                        pass
    if dest.exists():
        try:
            dest.unlink()
        except OSError:
            pass
    part.replace(dest)
    return dest


def download_adksetup(
    dest_dir: Optional[str | Path] = None,
    *,
    on_progress: ProgressFn = None,
    cancel_event=None,
) -> Path:
    """从 Microsoft 官方地址下载 adksetup.exe 到缓存目录并返回路径。"""
    cache = Path(dest_dir) if dest_dir else default_cache_dir()
    cache.mkdir(parents=True, exist_ok=True)
    dest = cache / "adksetup.exe"
    errors: list[str] = []
    for url in ADK_SETUP_URLS:
        try:
            _download_one(url, dest, on_progress=on_progress, cancel_event=cancel_event)
            size = dest.stat().st_size
            if size < MIN_INSTALLER_SIZE:
                errors.append(f"{url}：下载文件过小（{size} 字节）")
                continue
            return dest
        except CanceledError:
            raise
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as exc:
            errors.append(f"{url}：{exc}")
            continue
    raise InstallError(
        "下载 adksetup.exe 失败（已尝试 Microsoft 官方下载地址）：\n  "
        + "\n  ".join(errors)
        + f"\n请检查网络/代理后重试；也可从 {DOWNLOAD_PAGE} 手动下载 adksetup.exe 后放入 "
        + f"{cache}，或手动安装 Windows ADK 的 USMT 组件。",
        code="E2200",
    )


# ---------------------------------------------------------------------------
# 安装
# ---------------------------------------------------------------------------

def describe_install_rc(rc: int) -> str:
    """把 adksetup.exe 退出码翻译为中文说明。"""
    mapping = {
        0: "安装成功",
        5: "拒绝访问：需要以管理员身份运行",
        3010: "安装成功，需重启计算机后生效",
        1602: "安装被取消",
        1603: "安装失败（致命错误 1603），请查看 %TEMP%\\adksetup*.log",
        1618: "另一个安装程序正在运行，请稍后重试",
        1641: "安装成功，安装程序已请求重启",
        0x80070005: "拒绝访问（0x80070005）：需要以管理员身份运行",
    }
    if rc in mapping:
        return mapping[rc]
    return f"安装失败（退出码 {rc}，0x{rc & 0xFFFFFFFF:08X}），请查看 %TEMP%\\adksetup*.log"


def run_adksetup(
    setup_exe: str | Path,
    *,
    on_log: LogFn = None,
    cancel_event=None,
    timeout: int = INSTALL_TIMEOUT,
) -> int:
    """静默运行 adksetup.exe 安装 USMT 组件，返回退出码。"""
    log = on_log or (lambda _m: None)
    cmd = build_install_cmd(setup_exe)
    log("执行安装：" + subprocess.list2cmdline(cmd))
    creationflags = winutil.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            creationflags=creationflags,
        )
    except OSError as exc:
        raise InstallError(f"无法启动 adksetup.exe：{exc}", code="E2202") from exc

    # 必须并发读取 stdout：仅等进程退出后再读，输出超过管道缓冲区（约 4–64 KB）会死锁至超时
    out_chunks: list[bytes] = []
    out_total = {"bytes": 0}

    def _reader() -> None:
        try:
            assert proc.stdout is not None
            read_chunk = getattr(proc.stdout, "read1", None) or proc.stdout.read
            while True:
                chunk = read_chunk(4096)
                if not chunk:
                    break
                if out_total["bytes"] < 256 * 1024:
                    out_chunks.append(chunk)
                    out_total["bytes"] += len(chunk)
        except Exception:
            pass

    reader = None
    if proc.stdout is not None:
        reader = threading.Thread(target=_reader, daemon=True)
        reader.start()

    start = time.time()
    last_log = 0.0
    try:
        while proc.poll() is None:
            now = time.time()
            elapsed = now - start
            if cancel_event is not None and cancel_event.is_set():
                winutil.kill_process_tree(proc.pid)
                try:
                    proc.wait(timeout=10)
                except Exception:
                    pass
                raise CanceledError("已取消安装 USMT")
            if elapsed > timeout:
                winutil.kill_process_tree(proc.pid)
                raise InstallError(f"安装超时（超过 {timeout // 60} 分钟），已终止 adksetup.exe", code="E2204")
            if now - last_log >= 15:
                last_log = now
                log(f"正在安装 USMT 组件…已用 {winutil.format_duration(elapsed)}")
            time.sleep(0.3)
    except KeyboardInterrupt:
        try:
            winutil.kill_process_tree(proc.pid)
            proc.wait(timeout=10)
        except Exception:
            pass
        raise CanceledError("用户中断（Ctrl+C），已终止 adksetup.exe")

    if reader is not None:
        reader.join(timeout=2)
    try:
        if proc.stdout is not None:
            proc.stdout.close()
    except Exception:
        pass
    if out_chunks:
        out = b"".join(out_chunks)
        text = out.decode("mbcs" if os.name == "nt" else "utf-8", errors="replace")
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        for line in lines[:40]:
            log("adksetup: " + line)
        if len(lines) > 40:
            log(f"adksetup 输出共 {len(lines)} 行，其余已省略")
    rc = int(proc.returncode if proc.returncode is not None else -1)
    log(f"安装程序退出：{describe_install_rc(rc)}（退出码 {rc}）")
    return rc


def _run_quiet(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess:
    creationflags = winutil.CREATE_NO_WINDOW if os.name == "nt" else 0
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="mbcs" if os.name == "nt" else "utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=creationflags,
    )


def _adksetup_running() -> bool:
    try:
        res = _run_quiet(["tasklist", "/FI", "IMAGENAME eq adksetup.exe", "/NH", "/FO", "CSV"], timeout=15)
        return "adksetup.exe" in (res.stdout or "").lower()
    except Exception:
        return False


def _ensure_ready_usmt(inst: Optional[UsmtInstall], log: LogFn = None) -> Optional[UsmtInstall]:
    """补齐 USMT 延迟加载依赖（hwcompat.dll / migisol.dll）；无法补齐时返回 None。"""
    if inst is None:
        return None
    dep = usmt_engine.ensure_usmt_dependencies(inst)
    if dep.get("ok"):
        if dep.get("changed") and log is not None:
            log(dep.get("note") or "已补齐 USMT 依赖文件")
        return dep.get("install") or inst
    if log is not None:
        log("USMT 缺少延迟加载依赖且无法自动补齐：" + (dep.get("error") or ", ".join(dep.get("missing") or [])))
    return None


def _find_ready_usmt() -> Optional[UsmtInstall]:
    return _ensure_ready_usmt(usmt_engine.find_usmt())


def run_adksetup_as_system_task(
    setup_exe: str | Path,
    *,
    on_log: LogFn = None,
    cancel_event=None,
    timeout: int = INSTALL_TIMEOUT,
) -> bool:
    """以 SYSTEM 计划任务方式运行 adksetup.exe。

    用于当前进程直接启动安装程序被拒绝（0x80070005）的场景。成功返回 True。
    任务名固定，执行结束（无论成败）都会删除计划任务。
    """
    log = on_log or (lambda _m: None)
    tr = subprocess.list2cmdline(build_install_cmd(setup_exe))
    log("直接运行安装程序被拒绝（0x80070005），改用 SYSTEM 计划任务方式安装…")
    try:
        res = _run_quiet(
            ["schtasks", "/create", "/tn", TASK_NAME, "/tr", tr, "/sc", "once", "/st", "00:00", "/ru", "SYSTEM", "/rl", "HIGHEST", "/f"]
        )
    except Exception as exc:  # noqa: BLE001
        log(f"创建计划任务失败：{exc}")
        return False
    if res.returncode != 0:
        log("创建计划任务失败：" + (res.stderr or res.stdout or "").strip())
        return False
    try:
        res = _run_quiet(["schtasks", "/run", "/tn", TASK_NAME])
        if res.returncode != 0:
            log("启动计划任务失败：" + (res.stderr or res.stdout or "").strip())
            return False
        start = time.time()
        saw_running = False
        last_log = 0.0
        while time.time() - start < timeout:
            if cancel_event is not None and cancel_event.is_set():
                raise CanceledError("已取消安装 USMT")
            running = _adksetup_running()
            if running:
                saw_running = True
            now = time.time()
            if now - last_log >= 15:
                last_log = now
                log(f"正在安装 USMT 组件（SYSTEM 任务）…已用 {winutil.format_duration(now - start)}")
            if saw_running and not running:
                break
            if not saw_running and now - start > 20:
                # 进程可能瞬间完成，也可能任务未能启动；统一按结束处理并检测结果
                break
            time.sleep(1)
        # 进程退出后再给安装收尾留出时间
        for _ in range(20):
            if _find_ready_usmt() is not None:
                return True
            time.sleep(1)
        return _find_ready_usmt() is not None
    finally:
        try:
            _run_quiet(["schtasks", "/delete", "/tn", TASK_NAME, "/f"])
        except Exception:
            pass


def install_usmt(
    *,
    download_dir: Optional[str | Path] = None,
    force: bool = False,
    on_log: LogFn = None,
    on_progress: ProgressFn = None,
    cancel_event=None,
) -> UsmtInstall:
    """确保 USMT 可用：已安装则直接返回；否则下载并静默安装 ADK 的 USMT 组件。"""
    log = on_log or (lambda _m: None)
    if not winutil.is_admin():
        raise InstallError(
            "自动安装 USMT 需要管理员权限：请以管理员身份运行本工具（右键 → 以管理员身份运行，或使用界面上的“以管理员身份重启”）。",
            code="E2210",
        )
    existing = usmt_engine.find_usmt()
    if existing is not None and not force:
        ready = _ensure_ready_usmt(existing, log)
        if ready is not None:
            log(f"USMT 已安装：{ready.root}（v{ready.version or '?'}）")
            return ready
        log("检测到 USMT 目录但缺少延迟加载依赖且未能自动补齐，继续下载安装完整组件…")

    cache = Path(download_dir) if download_dir else default_cache_dir()
    log("正在从 Microsoft 官方地址下载 Windows ADK 安装程序（adksetup.exe，约 2 MB）…")
    setup = download_adksetup(cache, on_progress=on_progress, cancel_event=cancel_event)
    size_mb = setup.stat().st_size / (1024 * 1024)
    log(f"下载完成：{setup}（{size_mb:.1f} MB）")

    ok, msg = verify_authenticode(setup)
    if not ok:
        raise InstallError(
            f"adksetup.exe 数字签名校验失败（{msg}），已中止安装。请手动从 {DOWNLOAD_PAGE} 下载安装。",
            code="E2201",
        )
    ver = winutil.get_file_version(setup)
    log(f"数字签名校验通过{('，文件版本 ' + ver) if ver else ''}")

    log("正在静默安装“用户状态迁移工具（USMT）”组件，通常需要 1–3 分钟，请勿关闭窗口…")
    rc = run_adksetup(setup, on_log=log, cancel_event=cancel_event)
    if rc in (5, 0x80070005):
        if not run_adksetup_as_system_task(setup, on_log=log, cancel_event=cancel_event):
            raise InstallError(
                f"{describe_install_rc(rc)}；SYSTEM 计划任务方式也未成功。\n"
                f"请手动以管理员身份运行：{subprocess.list2cmdline(build_install_cmd(setup))}",
                code="E2203",
            )
        log("SYSTEM 计划任务安装完成")
    elif rc not in (0, 3010, 1641):
        raise InstallError(
            f"{describe_install_rc(rc)}\n"
            f"可手动以管理员身份运行：{subprocess.list2cmdline(build_install_cmd(setup))}",
            code="E2203",
        )
    elif rc in (3010, 1641):
        log("安装程序提示需要重启计算机；正在等待安装收尾并检测 USMT…")

    deadline = time.time() + POST_INSTALL_WAIT
    inst: Optional[UsmtInstall] = None
    last_found: Optional[UsmtInstall] = None
    while time.time() < deadline:
        found = usmt_engine.find_usmt()
        if found is not None:
            last_found = found
            ready = _ensure_ready_usmt(found, log)
            if ready is not None:
                inst = ready
                break
        time.sleep(2)
    if inst is None:
        if last_found is not None:
            detail = "已检测到 USMT 目录，但缺少 scanstate/loadstate 延迟加载所需的 hwcompat.dll / migisol.dll，且未能自动补齐。"
        else:
            detail = "未检测到 scanstate.exe / loadstate.exe。"
        raise InstallError(
            detail
            + "本机 ADK 仅安装了 USMT 组件时不包含这两个 DLL（它们位于 ADK 的 Windows Setup\\amd64\\Sources）。"
            "请改用新版便携包（内置已补齐依赖的 USMT），或从 "
            f"{DOWNLOAD_PAGE} 安装完整 Windows ADK 后重试；也可查看 %TEMP%\\adksetup*.log。",
            code="E2203",
        )
    log(f"USMT 安装成功：{inst.root}（v{inst.version or '?'}）")
    return inst
