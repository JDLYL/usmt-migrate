"""Windows 平台辅助函数：账户/配置文件发现、SID 解析、磁盘与注册表操作。"""

from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wt
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Iterable, Optional

from .models import AccountInfo

IS_WINDOWS = os.name == "nt"

if IS_WINDOWS:
    import winreg

    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    _netapi32 = ctypes.WinDLL("netapi32", use_last_error=True)

    _kernel32.GetCurrentProcess.restype = wt.HANDLE
    _kernel32.CloseHandle.argtypes = [wt.HANDLE]
    _kernel32.CloseHandle.restype = wt.BOOL
    _advapi32.OpenProcessToken.argtypes = [wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE)]
    _advapi32.OpenProcessToken.restype = wt.BOOL
    _advapi32.GetTokenInformation.argtypes = [
        wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD)
    ]
    _advapi32.GetTokenInformation.restype = wt.BOOL
    _advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.LPWSTR)]
    _advapi32.ConvertSidToStringSidW.restype = wt.BOOL
    _advapi32.ConvertStringSidToSidW.argtypes = [wt.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
    _advapi32.ConvertStringSidToSidW.restype = wt.BOOL
    _advapi32.LookupAccountSidW.argtypes = [
        wt.LPCWSTR, ctypes.c_void_p, wt.LPWSTR, ctypes.POINTER(wt.DWORD),
        wt.LPWSTR, ctypes.POINTER(wt.DWORD), ctypes.POINTER(wt.DWORD),
    ]
    _advapi32.LookupAccountSidW.restype = wt.BOOL
    _advapi32.LookupAccountNameW.argtypes = [
        wt.LPCWSTR, wt.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(wt.DWORD),
        wt.LPWSTR, ctypes.POINTER(wt.DWORD), ctypes.POINTER(wt.DWORD),
    ]
    _advapi32.LookupAccountNameW.restype = wt.BOOL
    _netapi32.NetGetJoinInformation.argtypes = [
        wt.LPCWSTR, ctypes.POINTER(wt.LPWSTR), ctypes.POINTER(wt.DWORD)
    ]
    _netapi32.NetGetJoinInformation.restype = wt.DWORD
    _netapi32.NetApiBufferFree.argtypes = [ctypes.c_void_p]
    _netapi32.NetApiBufferFree.restype = wt.DWORD
    _advapi32.RegLoadKeyW.argtypes = [wt.HANDLE, wt.LPCWSTR, wt.LPCWSTR]
    _advapi32.RegLoadKeyW.restype = ctypes.c_long
    _advapi32.RegUnLoadKeyW.argtypes = [wt.HANDLE, wt.LPCWSTR]
    _advapi32.RegUnLoadKeyW.restype = ctypes.c_long
    _advapi32.RegDeleteTreeW.argtypes = [wt.HANDLE, wt.LPCWSTR]
    _advapi32.RegDeleteTreeW.restype = ctypes.c_long
    _advapi32.LookupPrivilegeValueW.argtypes = [wt.LPCWSTR, wt.LPCWSTR, ctypes.c_void_p]
    _advapi32.LookupPrivilegeValueW.restype = wt.BOOL
    _advapi32.AdjustTokenPrivileges.argtypes = [
        wt.HANDLE, wt.BOOL, ctypes.c_void_p, wt.DWORD, ctypes.c_void_p, ctypes.c_void_p,
    ]
    _advapi32.AdjustTokenPrivileges.restype = wt.BOOL

CREATE_NO_WINDOW = 0x08000000 if IS_WINDOWS else 0

_SYSTEM_SIDS = {"S-1-5-18", "S-1-5-19", "S-1-5-20", "S-1-5-90", "S-1-5-96"}
_SYSTEM_SID_PREFIXES = ("S-1-5-80-", "S-1-5-64-", "S-1-5-113", "S-1-5-114")


# ---------------------------------------------------------------------------
# 基础信息
# ---------------------------------------------------------------------------

def is_windows() -> bool:
    return IS_WINDOWS


def is_admin() -> bool:
    """当前进程是否以管理员身份运行。"""
    if not IS_WINDOWS:
        return False
    try:
        return bool(_shell32.IsUserAnAdmin())
    except Exception:
        return False


def is_elevated() -> bool:
    return is_admin()


def current_user() -> tuple[str, str]:
    """返回 (domain, username)，例如 ('LAPTOP-XXX', 'HP')。"""
    domain = os.environ.get("USERDOMAIN", "")
    user = os.environ.get("USERNAME", "")
    if not user:
        try:
            out = subprocess.run(
                ["whoami"], capture_output=True, text=True, encoding="mbcs", errors="replace",
                creationflags=CREATE_NO_WINDOW, timeout=10,
            ).stdout.strip()
            if "\\" in out:
                domain, user = out.split("\\", 1)
        except Exception:
            pass
    return domain, user


def current_sid() -> str:
    """返回当前登录账户的 SID 字符串，失败返回空串。"""
    if not IS_WINDOWS:
        return ""
    try:
        TOKEN_QUERY = 0x0008
        TokenUser = 1
        handle = wt.HANDLE()
        if not _advapi32.OpenProcessToken(
            _kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(handle)
        ):
            return ""
        try:
            size = wt.DWORD(0)
            _advapi32.GetTokenInformation(handle, TokenUser, None, 0, ctypes.byref(size))
            if not size.value:
                return ""
            buf = ctypes.create_string_buffer(size.value)
            if not _advapi32.GetTokenInformation(
                handle, TokenUser, ctypes.cast(buf, ctypes.c_void_p), size.value, ctypes.byref(size)
            ):
                return ""
            sid_ptr = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]
            return _sid_to_string(sid_ptr)
        finally:
            _kernel32.CloseHandle(handle)
    except Exception:
        return ""


def get_computer_name() -> str:
    return os.environ.get("COMPUTERNAME") or platform.node() or ""


def get_os_version() -> tuple[int, int, int]:
    if not IS_WINDOWS:
        return (0, 0, 0)
    try:
        v = sys.getwindowsversion()
        return (v.major, v.minor, v.build)
    except Exception:
        return (0, 0, 0)


def get_os_label() -> str:
    major, minor, build = get_os_version()
    if major == 10 and build >= 22000:
        return f"Windows 11 (Build {build})"
    if major == 10:
        return f"Windows 10 (Build {build})"
    return f"Windows {major}.{minor} (Build {build})" if major else platform.platform()


def get_join_info() -> tuple[bool, str]:
    """返回 (是否已加入域, 域/工作组名称)。"""
    if not IS_WINDOWS:
        return (False, "")
    try:
        name = wt.LPWSTR()
        status = wt.DWORD()
        rc = _netapi32.NetGetJoinInformation(None, ctypes.byref(name), ctypes.byref(status))
        if rc != 0:
            return (False, "")
        try:
            joined = status.value == 3  # NetSetupDomainName
            return (joined, name.value or "")
        finally:
            if name:
                _netapi32.NetApiBufferFree(name)
    except Exception:
        return (False, "")


def default_domain() -> str:
    """域环境返回域名，否则返回本机计算机名。"""
    joined, name = get_join_info()
    if joined and name:
        return name
    return get_computer_name()


# ---------------------------------------------------------------------------
# SID / 账户解析
# ---------------------------------------------------------------------------

def _sid_to_string(sid_ptr) -> str:
    if not sid_ptr:
        return ""
    ptr = sid_ptr if isinstance(sid_ptr, ctypes.c_void_p) else ctypes.c_void_p(sid_ptr)
    out = wt.LPWSTR()
    if not _advapi32.ConvertSidToStringSidW(ptr, ctypes.byref(out)):
        return ""
    try:
        return out.value or ""
    finally:
        _kernel32.LocalFree(out)


def lookup_account_sid(sid: str) -> Optional[tuple[str, str, int]]:
    """SID -> (domain, username, sid_type)，失败返回 None。"""
    if not IS_WINDOWS or not sid:
        return None
    psid = ctypes.c_void_p()
    if not _advapi32.ConvertStringSidToSidW(sid, ctypes.byref(psid)):
        return None
    try:
        name_len = wt.DWORD(0)
        dom_len = wt.DWORD(0)
        use = wt.DWORD(0)
        _advapi32.LookupAccountSidW(
            None, psid, None, ctypes.byref(name_len), None, ctypes.byref(dom_len), ctypes.byref(use)
        )
        name_buf = ctypes.create_unicode_buffer(max(name_len.value, 1) + 1)
        dom_buf = ctypes.create_unicode_buffer(max(dom_len.value, 1) + 1)
        name_len.value = len(name_buf)
        dom_len.value = len(dom_buf)
        ok = _advapi32.LookupAccountSidW(
            None, psid, name_buf, ctypes.byref(name_len), dom_buf, ctypes.byref(dom_len), ctypes.byref(use)
        )
        if not ok:
            return None
        return (dom_buf.value, name_buf.value, int(use.value))
    finally:
        _kernel32.LocalFree(psid)


def lookup_account_name(account: str) -> Optional[str]:
    """DOMAIN\\user -> SID 字符串，失败返回 None。"""
    if not IS_WINDOWS or not account:
        return None
    sid_size = wt.DWORD(0)
    dom_size = wt.DWORD(0)
    use = wt.DWORD(0)
    _advapi32.LookupAccountNameW(
        None, account, None, ctypes.byref(sid_size), None, ctypes.byref(dom_size), ctypes.byref(use)
    )
    if not sid_size.value:
        return None
    sid_buf = ctypes.create_string_buffer(sid_size.value)
    dom_buf = ctypes.create_unicode_buffer(max(dom_size.value, 1) + 1)
    sid_size.value = len(sid_buf)
    dom_size.value = len(dom_buf)
    ok = _advapi32.LookupAccountNameW(
        None, account, sid_buf, ctypes.byref(sid_size), dom_buf, ctypes.byref(dom_size), ctypes.byref(use)
    )
    if not ok:
        return None
    return _sid_to_string(ctypes.cast(sid_buf, ctypes.c_void_p))


def normalize_account(text: str, fallback_domain: str = "") -> tuple[str, str]:
    """把用户输入规范为 (domain, username)。

    支持 ``DOMAIN\\user``、裸用户名（补 fallback_domain）以及 ``user@domain``（尝试解析为
    DOMAIN\\user）。格式非法时抛出 ValueError。
    """
    raw = (text or "").strip().strip('"').strip("'")
    if not raw:
        raise ValueError("账户不能为空")
    if "@" in raw and "\\" not in raw:
        sid = lookup_account_name(raw)
        if sid:
            info = lookup_account_sid(sid)
            if info and info[1]:
                return info[0], info[1]
        raise ValueError(f"无法解析 UPN 账户“{raw}”，请使用 DOMAIN\\用户名 格式")
    if "\\" in raw:
        domain, user = raw.split("\\", 1)
        domain, user = domain.strip(), user.strip()
        if domain == ".":
            domain = get_computer_name()
    else:
        domain, user = fallback_domain.strip(), raw
    if not domain:
        raise ValueError("缺少域或计算机名，请使用 DOMAIN\\用户名 格式")
    if not user:
        raise ValueError("缺少用户名")
    if any(ch in user for ch in '\\/:*?"<>|'):
        raise ValueError(f"用户名“{user}”包含非法字符")
    if any(ch in domain for ch in '\\/:*?"<>|'):
        raise ValueError(f"域名“{domain}”包含非法字符")
    return domain, user


def account_exists(domain: str, username: str) -> Optional[str]:
    """账户可解析时返回 SID，否则 None。"""
    if not domain or not username:
        return None
    return lookup_account_name(f"{domain}\\{username}")


# ---------------------------------------------------------------------------
# 配置文件（ProfileList）
# ---------------------------------------------------------------------------

def _is_sid_loaded(sid: str) -> bool:
    try:
        winreg.OpenKey(winreg.HKEY_USERS, sid).Close()
        return True
    except OSError:
        return False


def is_hive_loaded(sid: str) -> bool:
    """指定 SID 的注册表配置单元（HKU\\<SID>）当前是否已挂载。"""
    return _is_sid_loaded(sid) if sid else False


def _wts_active_sids() -> Optional[set[str]]:
    """返回当前存在登录会话（活动/已连接/断开未注销等）的账户 SID 集合。

    用于区分“真实登录占用”和“USMT 异常退出后遗留的 HKU 挂载”：后者 HKU 键存在
    但 WTS 中已无该账户会话，可以安全卸载而无需重启。查询失败返回 None。
    """
    if not IS_WINDOWS:
        return None
    try:
        wts = ctypes.WinDLL("wtsapi32", use_last_error=True)
    except Exception:
        return None

    class _WtsSessionInfo(ctypes.Structure):
        _fields_ = [
            ("SessionId", wt.DWORD),
            ("pWinStationName", wt.LPWSTR),
            ("State", wt.DWORD),
        ]

    try:
        wts.WTSEnumerateSessionsW.argtypes = [
            wt.HANDLE, wt.DWORD, wt.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wt.DWORD),
        ]
        wts.WTSEnumerateSessionsW.restype = wt.BOOL
        wts.WTSQuerySessionInformationW.argtypes = [
            wt.HANDLE, wt.DWORD, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wt.DWORD),
        ]
        wts.WTSQuerySessionInformationW.restype = wt.BOOL
        wts.WTSFreeMemory.argtypes = [ctypes.c_void_p]
        wts.WTSFreeMemory.restype = None
        sessions_ptr = ctypes.c_void_p()
        count = wt.DWORD(0)
        if not wts.WTSEnumerateSessionsW(None, 0, 1, ctypes.byref(sessions_ptr), ctypes.byref(count)):
            return None
        sids: set[str] = set()
        try:
            arr = ctypes.cast(sessions_ptr, ctypes.POINTER(_WtsSessionInfo))
            for i in range(int(count.value)):
                sess = arr[i]
                if sess.State == 8:  # WTSDown
                    continue
                user_ptr = ctypes.c_void_p()
                user_bytes = wt.DWORD(0)
                dom_ptr = ctypes.c_void_p()
                dom_bytes = wt.DWORD(0)
                try:
                    if not wts.WTSQuerySessionInformationW(
                        None, sess.SessionId, 5, ctypes.byref(user_ptr), ctypes.byref(user_bytes)
                    ):
                        continue
                    if not wts.WTSQuerySessionInformationW(
                        None, sess.SessionId, 7, ctypes.byref(dom_ptr), ctypes.byref(dom_bytes)
                    ):
                        continue
                    user = ctypes.wstring_at(user_ptr.value) if user_ptr.value else ""
                    dom = ctypes.wstring_at(dom_ptr.value) if dom_ptr.value else ""
                    if user:
                        sid = lookup_account_name(f"{dom}\\{user}" if dom else user)
                        if sid:
                            sids.add(sid.upper())
                finally:
                    if user_ptr.value:
                        wts.WTSFreeMemory(user_ptr)
                    if dom_ptr.value:
                        wts.WTSFreeMemory(dom_ptr)
        finally:
            wts.WTSFreeMemory(sessions_ptr)
        return sids
    except Exception:
        return None


def has_active_logon_session(sid: str) -> bool:
    """该 SID 当前是否存在真实登录会话（WTS 查询失败时保守返回 True，避免误卸载）。"""
    if not sid:
        return False
    sids = _wts_active_sids()
    if sids is None:
        return True
    return sid.upper() in sids


def list_profiles(include_system: bool = False) -> list[AccountInfo]:
    """枚举本机 ProfileList 中已存在的用户配置文件。"""
    if not IS_WINDOWS:
        return []
    result: list[AccountInfo] = []
    computer = get_computer_name()
    try:
        root = winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList",
            0,
            winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
        )
    except OSError:
        return []
    with root:
        index = 0
        while True:
            try:
                sid = winreg.EnumKey(root, index)
            except OSError:
                break
            index += 1
            if not include_system:
                if sid in _SYSTEM_SIDS or sid.startswith(_SYSTEM_SID_PREFIXES):
                    continue
                if not (sid.startswith("S-1-5-21-") or sid.startswith("S-1-12-1-")):
                    continue
            try:
                with winreg.OpenKey(root, sid) as key:
                    path, _ = winreg.QueryValueEx(key, "ProfileImagePath")
            except OSError:
                continue
            if not isinstance(path, str) or not path:
                continue
            path = os.path.expandvars(path)
            info = lookup_account_sid(sid)
            if info:
                domain, username, _use = info
            else:
                domain, username = "", Path(path).name
            kind = classify_account(sid, domain, computer)
            result.append(
                AccountInfo(
                    sid=sid,
                    domain=domain or (computer if kind == "local" else ""),
                    username=username or Path(path).name,
                    profile_path=path,
                    kind=kind,
                    loaded=_is_sid_loaded(sid),
                )
            )
    result.sort(key=lambda a: (a.loaded is False, a.kind != "local", a.profile_path.lower()))
    return result


def classify_account(sid: str, domain: str, computer: str | None = None) -> str:
    computer = (computer or get_computer_name()).lower()
    dom = (domain or "").lower()
    if sid.startswith("S-1-12-1-"):
        return "azure"
    if dom in ("microsoftaccount",):
        return "microsoft"
    if dom == computer:
        return "local"
    if dom:
        return "domain"
    return "other"


def find_profile(profiles: Iterable[AccountInfo], domain: str, username: str) -> Optional[AccountInfo]:
    """在配置列表中按 DOMAIN\\user 精确匹配（大小写不敏感）。"""
    dom_l, user_l = domain.lower(), username.lower()
    for p in profiles:
        if p.domain.lower() == dom_l and p.username.lower() == user_l:
            return p
    return None


def resolve_target_profile(domain: str, username: str, profiles: Optional[list[AccountInfo]] = None) -> Optional[AccountInfo]:
    """查找目标账户在本机已有的配置文件；没有则返回 None。"""
    if profiles is None:
        profiles = list_profiles()
    hit = find_profile(profiles, domain, username)
    if hit:
        return hit
    # 账户名大小写或域别名不一致时，尝试通过 SID 匹配
    sid = account_exists(domain, username)
    if sid:
        for p in profiles:
            if p.sid == sid:
                return p
    return None


# ---------------------------------------------------------------------------
# 文件系统
# ---------------------------------------------------------------------------

def _is_reparse(entry: os.DirEntry) -> bool:
    try:
        if entry.is_symlink():
            return True
        st = entry.stat(follow_symlinks=False)
        attrs = getattr(st, "st_file_attributes", 0)
        return bool(attrs & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT
    except OSError:
        return True


def dir_stats(root: str | os.PathLike, skip_rel_prefixes: Iterable[str] = ()) -> tuple[int, int]:
    """递归统计目录体积与文件数，跳过符号链接/联接点。返回 (bytes, files)。"""
    total = 0
    count = 0
    root_path = Path(root)
    if not root_path.is_dir():
        return (0, 0)
    skip = tuple(p.replace("\\", "/").lower().strip("/") for p in skip_rel_prefixes)
    stack: list[tuple[Path, str]] = [(root_path, "")]
    while stack:
        current, rel = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if _is_reparse(entry):
                            continue
                        child_rel = f"{rel}/{entry.name}".lower() if rel else entry.name.lower()
                        if entry.is_dir(follow_symlinks=False):
                            if any(child_rel == p or child_rel.startswith(p + "/") for p in skip):
                                continue
                            stack.append((Path(entry.path), child_rel))
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                            count += 1
                    except OSError:
                        continue
        except OSError:
            continue
    return (total, count)


def profile_stats(profile_path: str) -> tuple[int, int]:
    """统计用户配置文件体积（跳过临时目录与系统缓存）。"""
    skip = (
        "appdata/local/temp",
        "appdata/local/microsoft/windows/inetcache",
        "appdata/local/microsoft/windows/temporary internet files",
        "appdata/local/crashdumps",
    )
    return dir_stats(profile_path, skip)


def get_free_space(path: str | os.PathLike) -> int:
    """返回路径所在卷的可用空间；路径不存在时向上查找最近的已存在父目录。"""
    p = Path(path)
    while not p.exists():
        parent = p.parent
        if parent == p:
            break
        p = parent
    try:
        return shutil.disk_usage(str(p)).free
    except OSError:
        return 0


def get_file_version(path: str | os.PathLike) -> str:
    """读取 PE 文件的 ProductVersion。"""
    if not IS_WINDOWS:
        return ""
    try:
        ver = ctypes.WinDLL("version", use_last_error=True)
        ver.GetFileVersionInfoSizeW.argtypes = [wt.LPCWSTR, ctypes.POINTER(wt.DWORD)]
        ver.GetFileVersionInfoSizeW.restype = wt.DWORD
        ver.GetFileVersionInfoW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p]
        ver.GetFileVersionInfoW.restype = wt.BOOL
        ver.VerQueryValueW.argtypes = [
            ctypes.c_void_p, wt.LPCWSTR, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wt.UINT)
        ]
        ver.VerQueryValueW.restype = wt.BOOL
        handle = wt.DWORD(0)
        size = ver.GetFileVersionInfoSizeW(str(path), ctypes.byref(handle))
        if not size:
            return ""
        buf = ctypes.create_string_buffer(size)
        if not ver.GetFileVersionInfoW(str(path), 0, size, buf):
            return ""
        ptr = ctypes.c_void_p()
        length = wt.UINT()
        buf_ptr = ctypes.cast(buf, ctypes.c_void_p)
        if not ver.VerQueryValueW(buf_ptr, "\\VarFileInfo\\Translation", ctypes.byref(ptr), ctypes.byref(length)):
            return ""
        words = ctypes.cast(ptr, ctypes.POINTER(wt.WORD))
        lang, cp = words[0], words[1]
        sub = f"\\StringFileInfo\\{lang:04x}{cp:04x}\\ProductVersion"
        if not ver.VerQueryValueW(buf_ptr, sub, ctypes.byref(ptr), ctypes.byref(length)):
            return ""
        return ctypes.wstring_at(ptr.value).split("\x00")[0].strip()
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# 进程 / 注册表 / 其他
# ---------------------------------------------------------------------------

def kill_process_tree(pid: int) -> None:
    """强制结束进程及其子进程。"""
    try:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True, creationflags=CREATE_NO_WINDOW, timeout=15,
        )
    except Exception:
        pass


_REG_ROOTS = {
    "HKLM": None,
    "HKEY_LOCAL_MACHINE": None,
    "HKU": None,
    "HKEY_USERS": None,
    "HKCU": None,
    "HKEY_CURRENT_USER": None,
    "HKCR": None,
    "HKEY_CLASSES_ROOT": None,
}


def _reg_root_handle(name: str):
    mapping = {
        "HKLM": winreg.HKEY_LOCAL_MACHINE,
        "HKEY_LOCAL_MACHINE": winreg.HKEY_LOCAL_MACHINE,
        "HKU": winreg.HKEY_USERS,
        "HKEY_USERS": winreg.HKEY_USERS,
        "HKCU": winreg.HKEY_CURRENT_USER,
        "HKEY_CURRENT_USER": winreg.HKEY_CURRENT_USER,
        "HKCR": winreg.HKEY_CLASSES_ROOT,
        "HKEY_CLASSES_ROOT": winreg.HKEY_CLASSES_ROOT,
    }
    return mapping.get(name.upper())


def _split_reg_key(key: str) -> tuple[object, str]:
    parts = key.split("\\", 1)
    root = _reg_root_handle(parts[0])
    if root is None:
        raise ValueError(f"不支持的注册表根键：{key}")
    return root, parts[1] if len(parts) > 1 else ""


def _export_key_tree(key, depth: int = 0) -> dict:
    values = []
    index = 0
    while True:
        try:
            name, data, typ = winreg.EnumValue(key, index)
        except OSError:
            break
        index += 1
        if isinstance(data, bytes):
            encoded: object = {"__b64__": base64.b64encode(data).decode("ascii")}
        elif isinstance(data, list):
            encoded = list(data)
        else:
            encoded = data
        values.append({"name": name, "type": int(typ), "data": encoded})
    subkeys: dict[str, dict] = {}
    index = 0
    while depth < 32:
        try:
            name = winreg.EnumKey(key, index)
        except OSError:
            break
        index += 1
        try:
            with winreg.OpenKey(key, name, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as child:
                subkeys[name] = _export_key_tree(child, depth + 1)
        except OSError:
            subkeys[name] = {"values": [], "subkeys": {}}
    return {"values": values, "subkeys": subkeys}


def _import_key_tree(parent, subkey: str, tree: dict) -> None:
    key = winreg.CreateKeyEx(parent, subkey, 0, winreg.KEY_WRITE | winreg.KEY_WOW64_64KEY)
    try:
        for item in tree.get("values", []):
            data = item.get("data")
            if isinstance(data, dict) and "__b64__" in data:
                data = base64.b64decode(data["__b64__"])
            elif isinstance(data, list):
                data = [str(x) for x in data]
            winreg.SetValueEx(key, item.get("name", ""), 0, int(item.get("type", winreg.REG_SZ)), data)
        for name, child_tree in (tree.get("subkeys") or {}).items():
            _import_key_tree(key, name, child_tree)
    finally:
        key.Close()


def reg_export(key: str, file_path: str | os.PathLike) -> bool:
    """把注册表键树导出为 JSON（不依赖 reg.exe）。"""
    if not IS_WINDOWS:
        return False
    try:
        root, subkey = _split_reg_key(key)
        with winreg.OpenKey(root, subkey, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as hkey:
            tree = _export_key_tree(hkey)
        payload = {"key": key, "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"), "tree": tree}
        Path(file_path).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return True
    except Exception:
        return False


def enable_privilege(name: str) -> bool:
    """在当前进程令牌中启用指定特权（如 SeBackupPrivilege / SeRestorePrivilege）。"""
    if not IS_WINDOWS:
        return False
    token_adjust_privileges = 0x0020
    token_query = 0x0008
    se_privilege_enabled = 0x00000002

    class _Luid(ctypes.Structure):
        _fields_ = [("LowPart", wt.DWORD), ("HighPart", ctypes.c_long)]

    class _LuidAndAttributes(ctypes.Structure):
        _fields_ = [("Luid", _Luid), ("Attributes", wt.DWORD)]

    class _TokenPrivileges(ctypes.Structure):
        _fields_ = [("PrivilegeCount", wt.DWORD), ("Privileges", _LuidAndAttributes * 1)]

    try:
        token = wt.HANDLE()
        if not _advapi32.OpenProcessToken(
            _kernel32.GetCurrentProcess(),
            token_adjust_privileges | token_query,
            ctypes.byref(token),
        ):
            return False
        try:
            luid = _Luid()
            if not _advapi32.LookupPrivilegeValueW(None, name, ctypes.byref(luid)):
                return False
            privileges = _TokenPrivileges()
            privileges.PrivilegeCount = 1
            privileges.Privileges[0].Luid = luid
            privileges.Privileges[0].Attributes = se_privilege_enabled
            if not _advapi32.AdjustTokenPrivileges(
                token, False, ctypes.byref(privileges), 0, None, None
            ):
                return False
            # 成功返回但令牌未持有该特权时 GetLastError = ERROR_NOT_ALL_ASSIGNED (1300)
            return ctypes.get_last_error() == 0
        finally:
            _kernel32.CloseHandle(token)
    except Exception:
        return False


def _ensure_reg_privileges() -> None:
    """RegLoadKeyW/RegUnLoadKeyW 需要 SeBackupPrivilege 与 SeRestorePrivilege（管理员默认处于禁用态）。"""
    enable_privilege("SeBackupPrivilege")
    enable_privilege("SeRestorePrivilege")


def reg_import(file_path: str | os.PathLike) -> bool:
    """从 reg_export 生成的 JSON 还原注册表键树（先删除同名键再重建）。"""
    if not IS_WINDOWS:
        return False
    try:
        payload = json.loads(Path(file_path).read_text(encoding="utf-8"))
        key = payload.get("key", "")
        root, subkey = _split_reg_key(key)
        rc = int(_advapi32.RegDeleteTreeW(ctypes.c_void_p(root), subkey))
        # RegDeleteTreeW 的返回值本身就是 LSTATUS（不是 SetLastError）：
        # 2/3 表示键/路径不存在（可直接重建），其他非 0（如 5 拒绝访问）必须中止
        if rc not in (0, 2, 3):
            return False
        _import_key_tree(root, subkey, payload.get("tree") or {})
        return True
    except Exception:
        return False


def reg_load(hive_path: str | os.PathLike, key_name: str) -> bool:
    """把 NTUSER.DAT 加载到 HKU\\<key_name>（RegLoadKeyW，不依赖 reg.exe）。"""
    if not IS_WINDOWS:
        return False
    try:
        _ensure_reg_privileges()
        rc = _advapi32.RegLoadKeyW(ctypes.c_void_p(winreg.HKEY_USERS), key_name, str(hive_path))
        return rc == 0
    except Exception:
        return False


def reg_unload(key_name: str) -> bool:
    """卸载 HKU 下的临时配置单元，返回是否成功（失败时调用方应记录/重试）。"""
    if not IS_WINDOWS:
        return False
    try:
        _ensure_reg_privileges()
        rc = _advapi32.RegUnLoadKeyW(ctypes.c_void_p(winreg.HKEY_USERS), key_name)
        return rc == 0
    except Exception:
        return False


# 已知文件夹（User Shell Folders 值名，大小写不敏感）→ 配置文件内默认相对目录名
SHELL_FOLDER_VALUE_MAP: dict[str, tuple[str, ...]] = {
    "Desktop": ("Desktop",),
    "Documents": ("Personal",),
    "Downloads": ("{374DE290-123F-4565-9164-39C4925E467B}",),
    "Pictures": ("My Pictures",),
    "Videos": ("My Video",),
    "Music": ("My Music",),
    "Favorites": ("Favorites",),
    "Contacts": ("Contacts",),
}
_USER_SHELL_FOLDERS = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"


def read_shell_folders(profile_path: str | os.PathLike) -> dict[str, str]:
    """读取指定用户配置文件的已知文件夹实际位置（离线加载 NTUSER.DAT）。

    返回 ``{默认目录名: 实际路径}``（如 ``{"Desktop": "E:////桌面", "Documents": "D:////Users////Administrator////Documents"}``），
    仅包含注册表中配置且当前存在于磁盘的目录；非 Windows、hive 被占用/缺失或读取失败时返回 ``{}``，
    调用方回退到配置文件内默认子目录。不修改任何数据。
    """
    if not IS_WINDOWS:
        return {}
    try:
        root = Path(profile_path)
        hive = root / "NTUSER.DAT"
        if not hive.is_file():
            return {}
        if not reg_load(hive, "__USMT_SF_TMP__"):
            # 可能残留同名键或 hive 被占用，换个唯一键再试
            tag = f"USMT_SF_{os.getpid() % 100000}_{int(time.time()) % 100000}"
            if not reg_load(hive, tag):
                return {}
        else:
            tag = "__USMT_SF_TMP__"
        out: dict[str, str] = {}
        try:
            key = winreg.OpenKey(winreg.HKEY_USERS, f"{tag}\\{_USER_SHELL_FOLDERS}", 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY)
            try:
                values: dict[str, str] = {}
                idx = 0
                while True:
                    try:
                        name, data, _typ = winreg.EnumValue(key, idx)
                    except OSError:
                        break
                    idx += 1
                    if isinstance(data, str):
                        values[name.lower()] = data
            finally:
                key.Close()
        finally:
            reg_unload(tag)
        for canonical, value_names in SHELL_FOLDER_VALUE_MAP.items():
            raw = ""
            for vn in value_names:
                raw = values.get(vn.lower(), "")
                if raw:
                    break
            if not raw:
                continue
            # 展开 %USERPROFILE% 等变量：USERPROFILE 必须按目标配置文件（而非当前进程用户）替换
            expanded = raw
            for var in ("%USERPROFILE%", "%USERPROFILE%"):
                expanded = expanded.replace(var, str(root))
            expanded = expanded.replace("%USERPROFILE%", str(root))
            try:
                expanded = os.path.expandvars(expanded)
            except Exception:
                pass
            if "%" in expanded:
                continue
            p = Path(expanded)
            if p.is_dir():
                out[canonical] = str(p)
        return out
    except Exception:
        return {}


def reg_delete_tree(key: str) -> bool:
    if not IS_WINDOWS:
        return False
    try:
        root, subkey = _split_reg_key(key)
        return _advapi32.RegDeleteTreeW(ctypes.c_void_p(root), subkey) == 0
    except Exception:
        return False


def harden_dir_acl(path: str | os.PathLike) -> bool:
    """把目录 ACL 限制为 Administrators 与 SYSTEM（避免暂存包被普通用户读取）。"""
    if not IS_WINDOWS or not is_admin():
        return False
    try:
        proc = subprocess.run(
            [
                "icacls", str(path), "/inheritance:r",
                "/grant:r", "*S-1-5-32-544:(OI)(CI)F",
                "/grant:r", "*S-1-5-18:(OI)(CI)F", "/Q",
            ],
            capture_output=True, creationflags=CREATE_NO_WINDOW, timeout=60,
        )
        return proc.returncode == 0
    except Exception:
        return False


def grant_profile_full_control(
    profile_path: str | os.PathLike,
    sid: str = "",
    account: str = "",
) -> tuple[bool, str]:
    """硬链接迁移后为整个目标配置文件目录树授予目标账户完全控制（含继承）。

    硬链接生成的 "新" 文件与源账户文件是同一对象，ACL 仍是源账户的；若不追加目标账户的
    完全控制 ACE，目标账户登录后无法读写自己的配置文件（黑屏/程序打不开）。
    """
    if not IS_WINDOWS:
        return True, "非 Windows 跳过"
    path = Path(profile_path)
    if not path.is_dir():
        return False, f"目标配置文件目录不存在：{path}"
    ident = f"*{sid}" if sid else account
    if not ident:
        return False, "缺少目标账户 SID/账户名，无法授予权限"
    try:
        proc = subprocess.run(
            ["icacls", str(path), "/grant", f"{ident}:(OI)(CI)F", "/T", "/C", "/Q"],
            capture_output=True, timeout=1800, creationflags=CREATE_NO_WINDOW,
        )
        out = (proc.stdout or b"") + b"\n" + (proc.stderr or b"")
        text = out.decode("mbcs" if os.name == "nt" else "utf-8", errors="replace").strip()
        if proc.returncode == 0:
            return True, f"已授予 {account or ident} 对配置文件的完全控制（递归）"
        return False, f"icacls 退出码 {proc.returncode}：{text[-300:]}"
    except Exception as exc:  # noqa: BLE001
        return False, f"执行 icacls 失败：{exc}"


def open_in_explorer(path: str | os.PathLike) -> None:
    if IS_WINDOWS and Path(path).exists():
        os.startfile(str(path))  # type: ignore[attr-defined]


def enable_dpi_awareness() -> None:
    """在创建 Tk 窗口前声明 DPI 感知，避免高分屏模糊。"""
    if not IS_WINDOWS:
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def human_size(num: Optional[float]) -> str:
    if num is None:
        return "—"
    value = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(value) < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def format_duration(seconds) -> str:
    """把秒数格式化为中文可读时长，例如 “2 分 15 秒”“1 小时 5 分”。"""
    try:
        sec = int(round(float(seconds)))
    except (TypeError, ValueError):
        return "—"
    if sec < 0:
        sec = 0
    if sec < 60:
        return f"{sec} 秒"
    mins, s = divmod(sec, 60)
    if mins < 60:
        return f"{mins} 分 {s} 秒" if s else f"{mins} 分钟"
    hours, mins = divmod(mins, 60)
    return f"{hours} 小时 {mins} 分" if mins else f"{hours} 小时"


def is_short_ascii_path(path: str) -> bool:
    try:
        path.encode("ascii")
    except UnicodeEncodeError:
        return False
    return len(path) <= 180
