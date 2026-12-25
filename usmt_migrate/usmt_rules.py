"""USMT 迁移规则：生成“用户配置文件全量”自定义 XML，并提供校验用的排除语义。

USMT 内置 MigUser.xml 会按扩展名扫描整个固定磁盘并把其他位置的文件一并采集，
对“同机账户切换”场景既慢又可能带入无关文件；内置 MigApp.xml 只覆盖部分受支持应用。
因此本工具使用 MigApp.xml + 自定义规则：

  * 个人文件夹：桌面、文档、下载、图片、视频、音乐、收藏夹、联系人、链接、搜索、Saved Games
  * 开发/工具配置：.ssh、.gitconfig、.vscode、.config
  * AppData\\Local（含 Local\\Programs 用户级程序）、AppData\\Roaming、AppData\\LocalLow
  * HKCU\\Software（程序注册表设置与缓存）

“标准无损”模式仅排除临时文件、系统缓存与锁文件；“完整克隆”模式保留可再生成缓存。
"""

from __future__ import annotations

import fnmatch
import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Iterable
from xml.sax.saxutils import escape

from .models import APP_URLID, PROFILE_MODES

# 账户绑定的系统状态目录：全部模式排除。
# 这些目录由 Windows 按用户账户/SID 生成或绑定（UWP 包数据、通知/云同步/设备平台缓存等），
# 从源账户复制到目标账户会导致设置、开始菜单、背景、现代应用等异常，必须让目标账户自建。
_ACCOUNT_STATE_EXCLUDES: list[tuple[str, str]] = [
    (r"%CSIDL_LOCAL_APPDATA%\Packages\*", "*"),
    (r"%CSIDL_LOCAL_APPDATA%\Microsoft\Windows\CloudStore\*", "*"),
    (r"%CSIDL_LOCAL_APPDATA%\Microsoft\Windows\Caches\*", "*"),
    (r"%CSIDL_LOCAL_APPDATA%\Microsoft\Windows\Notifications\*", "*"),
    (r"%CSIDL_LOCAL_APPDATA%\Microsoft\Windows\SNotifications\*", "*"),
    (r"%CSIDL_LOCAL_APPDATA%\Microsoft\Windows\SettingsSync\*", "*"),
    (r"%CSIDL_LOCAL_APPDATA%\ConnectedDevicesPlatform\*", "*"),
    (r"%CSIDL_LOCAL_APPDATA%\Comms\*", "*"),
    (r"%CSIDL_LOCAL_APPDATA%\TileDataLayer\*", "*"),
]

# 目录级排除： (USMT 路径, 文件名过滤器)
_STANDARD_EXCLUDES: list[tuple[str, str]] = [
    (r"%CSIDL_LOCAL_APPDATA%\Temp\*", "*"),
    (r"%CSIDL_LOCAL_APPDATA%\Microsoft\Windows\INetCache\*", "*"),
    (r"%CSIDL_LOCAL_APPDATA%\Microsoft\Windows\Temporary Internet Files\*", "*"),
    (r"%CSIDL_LOCAL_APPDATA%\Microsoft\Windows\WebCache\*", "*"),
    (r"%CSIDL_LOCAL_APPDATA%\Microsoft\Windows", "UsrClass.dat*"),
    (r"%CSIDL_LOCAL_APPDATA%\Microsoft\Windows\Explorer", "thumbcache_*.db"),
    (r"%CSIDL_LOCAL_APPDATA%\Microsoft\Windows\WER\*", "*"),
    (r"%CSIDL_LOCAL_APPDATA%\CrashDumps\*", "*"),
    # 浏览器 HTTP 缓存（可再生成；书签/密码/Cookie/历史仍在 User Data\*\ 下保留）
    (r"%CSIDL_LOCAL_APPDATA%\Google\Chrome\User Data\*\Cache\*", "*"),
    (r"%CSIDL_LOCAL_APPDATA%\Google\Chrome\User Data\*\Code Cache\*", "*"),
    (r"%CSIDL_LOCAL_APPDATA%\Google\Chrome\User Data\*\GPUCache\*", "*"),
    (r"%CSIDL_LOCAL_APPDATA%\Microsoft\Edge\User Data\*\Cache\*", "*"),
    (r"%CSIDL_LOCAL_APPDATA%\Microsoft\Edge\User Data\*\Code Cache\*", "*"),
    (r"%CSIDL_LOCAL_APPDATA%\Microsoft\Edge\User Data\*\GPUCache\*", "*"),
    (r"%CSIDL_LOCAL_APPDATA%\Mozilla\Firefox\Profiles\*\cache2\*", "*"),
    (r"%CSIDL_LOCAL_APPDATA%\Mozilla\Firefox\Profiles\*\startupCache\*", "*"),
]

_FULL_EXCLUDES: list[tuple[str, str]] = [
    (r"%CSIDL_LOCAL_APPDATA%\Temp\*", "*"),
    (r"%CSIDL_LOCAL_APPDATA%\Microsoft\Windows\WebCache\*", "*"),
    (r"%CSIDL_LOCAL_APPDATA%\Microsoft\Windows", "UsrClass.dat*"),
    (r"%CSIDL_LOCAL_APPDATA%\CrashDumps\*", "*"),
    (r"%CSIDL_LOCAL_APPDATA%\Microsoft\Windows\WER\*", "*"),
]

_COMMON_FILE_EXCLUDES: list[tuple[str, str]] = [
    (r"%CSIDL_PROFILE%\*", "~$*"),
    (r"%CSIDL_PROFILE%\*", "Thumbs.db"),
    (r"%CSIDL_PROFILE%\*", "*.tmp"),
]

# Windows 在用户配置文件首次登录时自动生成的 Links 文件夹快捷方式：
# 内容内嵌目标账户自己的 SID 与配置文件路径（C://Users//<用户>//Desktop 等），
# 迁移后应保留目标账户自动生成的版本（源账户副本指向旧配置文件路径，覆盖反而失效）。
# 由 unconditionalExclude 全局排除，不参与采集、空间统计与校验比对。
_GENERATED_LINK_EXCLUDES: list[tuple[str, str]] = [
    (r"%CSIDL_PROFILE%\Links", "Desktop.lnk"),
    (r"%CSIDL_PROFILE%\Links", "Downloads.lnk"),
]
_GENERATED_LINK_RELS = ("links/desktop.lnk", "links/downloads.lnk")

# 注册表排除：这些键与目标账户自身的 UsrClass.dat / 配置文件路径强绑定，
# 从源账户直接覆盖会导致文件关联、桌面/下载等文件夹路径指向旧配置文件，破坏目标账户。
_REGISTRY_EXCLUDES: list[str] = [
    r"HKCU\Software\Classes\*",
    r"HKCU\Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders\*",
    r"HKCU\Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders\*",
]

_USER_DATA_INCLUDES: list[str] = [
    r"%CSIDL_DESKTOP%\*",
    r"%CSIDL_PERSONAL%\*",
    r"%CSIDL_PROFILE%\Downloads\*",
    r"%CSIDL_MYPICTURES%\*",
    r"%CSIDL_MYVIDEO%\*",
    r"%CSIDL_MYMUSIC%\*",
    r"%CSIDL_FAVORITES%\*",
    r"%CSIDL_CONTACTS%\*",
    r"%CSIDL_PROFILE%\Links\*",
    r"%CSIDL_PROFILE%\Searches\*",
    r"%CSIDL_PROFILE%\Saved Games\*",
    r"%CSIDL_PROFILE%\.ssh\*",
    r"%CSIDL_PROFILE%\.vscode\*",
    r"%CSIDL_PROFILE%\.config\*",
]

_APPDATA_INCLUDES: list[str] = [
    r"%CSIDL_LOCAL_APPDATA%\*",
    r"%CSIDL_APPDATA%\*",
    r"%CSIDL_PROFILE%\AppData\LocalLow\*",
]

# 验证阶段按相对路径忽略的系统/易变文件（USMT 不保证逐字节复制或本来就不迁移）
_SYSTEM_VOLATILE_PREFIXES = (
    "appdata/local/microsoft/windows/webcache",
    "appdata/local/microsoft/windows/inetcache",
    "appdata/local/microsoft/windows/temporary internet files",
    "appdata/local/microsoft/windows/explorer",
    "appdata/local/microsoft/windows/notifications",
    "appdata/local/microsoft/windows/snotifications",
    "appdata/local/microsoft/windows/settingsync",
    "appdata/local/microsoft/windows/cloudstore",
    "appdata/local/microsoft/windows/caches",
    "appdata/local/microsoft/windows/usrclass.dat",
    "appdata/local/microsoft/windows/usrclass.dat.log",
    "appdata/local/connecteddevicesplatform",
    "appdata/local/comms",
    "appdata/local/tiledatalayer",
    "appdata/local/packages",
    "appdata/local/temp",
    "appdata/local/crashdumps",
    "appdata/local/microsoft/windows/wer",
)

_SYSTEM_VOLATILE_FILES = (
    "ntuser.dat",
    "ntuser.dat.log1",
    "ntuser.dat.log2",
    "ntuser.ini",
    "ntuser.pol",
)

# 已知文件夹逻辑名（_USER_DATA_DIRS）→ 配置文件内默认子目录名（同时用于 USMT 路径 %CSIDL_PROFILE%\<名称>）
USER_FOLDER_CANONICAL: dict[str, str] = {
    "desktop": "Desktop",
    "documents": "Documents",
    "downloads": "Downloads",
    "pictures": "Pictures",
    "videos": "Videos",
    "music": "Music",
    "favorites": "Favorites",
    "contacts": "Contacts",
    "links": "Links",
    "saved games": "Saved Games",
    "searches": "Searches",
}


def redirected_known_folders(profile_path: str | Path) -> dict[str, Path]:
    """返回源/目标账户被重定向的已知文件夹：``{逻辑名小写: 实际目录}``。

    用户可通过“属性 → 位置”把桌面/文档等重定向到其他磁盘（如 E:////桌面、D:////Users////x////Documents）；
    USMT 规则中的 ``%CSIDL_DESKTOP%`` / ``%CSIDL_PERSONAL%`` 会跟随重定向，而快照、可迁移量统计与
    校验必须同步按实际目录处理，否则会把原默认目录里的遗留文件误判为缺失，并漏检重定向目录内容。
    读取失败（hive 被占用/无权限/非 Windows）返回 ``{}``，调用方回退默认目录。
    """
    try:
        from . import winutil

        root = Path(profile_path)
        raw = winutil.read_shell_folders(root)
    except Exception:
        return {}
    out: dict[str, Path] = {}
    for canonical, actual in raw.items():
        logical = canonical.lower()
        if logical not in USER_FOLDER_CANONICAL:
            continue
        try:
            actual_norm = os.path.normcase(os.path.abspath(actual))
            default_norm = os.path.normcase(os.path.abspath(str(root / canonical)))
        except Exception:
            continue
        if actual_norm != default_norm:
            out[logical] = Path(actual)
    return out


_USER_DATA_DIRS = (
    "desktop",
    "documents",
    "downloads",
    "pictures",
    "videos",
    "music",
    "favorites",
    "contacts",
    "links",
    "saved games",
    "searches",
)


def _file_pattern(path: str, file_filter: str = "*", indent: str = "            ") -> str:
    return f'{indent}<pattern type="File">{escape(path)} [{escape(file_filter)}]</pattern>'


def _registry_pattern(indent: str = "            ") -> str:
    return f'{indent}<pattern type="Registry">HKCU\\Software\\* [*]</pattern>'


def _registry_exclude_pattern(path: str, indent: str = "            ") -> str:
    return f'{indent}<pattern type="Registry">{escape(path)} [*]</pattern>'


def build_custom_xml(
    mode: str = "standard",
    extra_excludes: Iterable[str] = (),
    legacy_redirect_dirs: Iterable[str] = (),
    conflict_policy: str = "source",
) -> str:
    """生成自定义迁移规则 XML 文本。

    ``legacy_redirect_dirs``：被重定向的已知文件夹的默认目录名（如 ``["Desktop", "Documents"]``）。
    源账户把桌面/文档重定向到其他磁盘后，原默认目录（``%CSIDL_PROFILE%\\Desktop``）中可能残留
    历史文件；这些目录默认不在 ``%CSIDL_DESKTOP%`` 的解析范围内，需额外加入包含/合并规则，
    迁移到目标账户对应默认目录，避免源配置文件删除后遗留文件丢失。
    ``conflict_policy``：``source``（源优先，同名文件覆盖目标）或 ``target``（目标优先，保留目标已有同名文件）。
    """
    if mode not in PROFILE_MODES:
        raise ValueError(f"未知迁移模式：{mode}")
    if conflict_policy not in ("source", "target"):
        conflict_policy = "source"

    user_includes: list[str] = list(_USER_DATA_INCLUDES)
    for canonical in legacy_redirect_dirs or ():
        name = (canonical or "").strip().strip("\\/")
        if not name:
            continue
        pattern = f"%CSIDL_PROFILE%\\{name}\\*"
        if pattern not in user_includes:
            user_includes.append(pattern)

    include_lines: list[str] = [_file_pattern(p) for p in user_includes]
    # 单文件配置项（path=目录，filter=文件名）
    include_lines.append(_file_pattern(r"%CSIDL_PROFILE%", ".gitconfig"))
    merge_paths: list[str] = list(user_includes)
    merge_filters: list[tuple[str, str]] = [(r"%CSIDL_PROFILE%", ".gitconfig")]
    if mode != "documents":
        include_lines.extend(_file_pattern(p) for p in _APPDATA_INCLUDES)
        merge_paths.extend(_APPDATA_INCLUDES)
    # 同名文件冲突策略：默认源优先（SourcePriority），可选目标优先（DestinationPriority）。
    # 不设置时 USMT 默认把源文件改名为 "name (1).ext"，与“无损切换账户”预期及原名校验冲突。
    merge_helper = "MigXmlHelper.SourcePriority()" if conflict_policy == "source" else "MigXmlHelper.DestinationPriority()"
    merge_lines = [_file_pattern(p) for p in merge_paths]
    merge_lines.extend(_file_pattern(p, f) for p, f in merge_filters)

    excludes: list[tuple[str, str]] = list(_ACCOUNT_STATE_EXCLUDES)
    if mode == "standard":
        excludes.extend(_STANDARD_EXCLUDES)
    elif mode == "full":
        excludes.extend(_FULL_EXCLUDES)
    for item in extra_excludes or ():
        raw = (item or "").strip()
        if not raw:
            continue
        if "[" in raw and raw.endswith("]"):
            path_part, filt = raw.rsplit("[", 1)
            path_part = path_part.strip()
            filt = filt[:-1].strip() or "*"
        else:
            path_part, filt = raw, "*"
        if not path_part.startswith("%") and not (len(path_part) > 1 and path_part[1] == ":"):
            path_part = "%CSIDL_PROFILE%\\" + path_part.lstrip("\\/").replace("/", "\\")
        excludes.append((path_part, filt))
    exclude_lines = [_file_pattern(p, f) for p, f in excludes]
    reg_exclude_lines = [_registry_exclude_pattern(p) for p in _REGISTRY_EXCLUDES]
    # 全局排除锁文件/临时文件：路径比 include 更宽，普通 <exclude> 会因“目录优先于扩展名”
    # 被更具体的 include 覆盖，必须使用 <unconditionalExclude>。
    # 另全局排除 Windows 自动生成的 Links 快捷方式（Desktop.lnk / Downloads.lnk），
    # 目标账户已自带指向自身配置文件路径的版本，保留即可。
    uncond_lines = [_file_pattern(p, f) for p, f in [*_COMMON_FILE_EXCLUDES, *_GENERATED_LINK_EXCLUDES]]

    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<migration urlid="{APP_URLID}/profile">',
        '  <component type="Documents" context="User">',
        "    <displayName>User profile data (USMT Migrate)</displayName>",
        '    <role role="Data">',
        "      <rules>",
        "        <include>",
        "          <objectSet>",
        *include_lines,
        "          </objectSet>",
        "        </include>",
        # 冲突合并策略（源优先覆盖 / 目标优先保留）；已排除的文件不会进入合并阶段
        f'        <merge script="{merge_helper}">',
        "          <objectSet>",
        *merge_lines,
        "          </objectSet>",
        "        </merge>",
        "        <exclude>",
        "          <objectSet>",
        *exclude_lines,
        *reg_exclude_lines,
        "          </objectSet>",
        "        </exclude>",
        "        <unconditionalExclude>",
        "          <objectSet>",
        *uncond_lines,
        "          </objectSet>",
        "        </unconditionalExclude>",
        "      </rules>",
        "    </role>",
        "  </component>",
    ]
    if mode != "documents":
        lines.extend(
            [
                '  <component type="Application" context="User">',
                "    <displayName>User registry settings HKCU Software (USMT Migrate)</displayName>",
                '    <role role="Settings">',
                "      <rules>",
                "        <include>",
                "          <objectSet>",
                _registry_pattern(),
                "            <pattern type=\"Registry\">HKCU\\Environment\\* [*]</pattern>",
                "            <pattern type=\"Registry\">HKCU\\Keyboard Layout\\* [*]</pattern>",
                "          </objectSet>",
                "        </include>",
                "      </rules>",
                "    </role>",
                "  </component>",
            ]
        )
    lines.extend(["</migration>", ""])
    return "\n".join(lines)


def validate_xml(text: str) -> bool:
    """校验 XML 结构；失败抛出 ElementTree.ParseError。"""
    root = ET.fromstring(text)
    return root.tag == "migration"


def write_custom_xml(
    rules_dir: str | Path,
    mode: str = "standard",
    extra_excludes: Iterable[str] = (),
    legacy_redirect_dirs: Iterable[str] = (),
    conflict_policy: str = "source",
) -> Path:
    """把自定义规则写入运行目录的 rules/ 下，返回文件路径。"""
    text = build_custom_xml(mode, extra_excludes, legacy_redirect_dirs, conflict_policy=conflict_policy)
    validate_xml(text)
    rules_dir = Path(rules_dir)
    rules_dir.mkdir(parents=True, exist_ok=True)
    target = rules_dir / "Custom_Profile.xml"
    target.write_text(text, encoding="utf-8")
    return target


# ---------------------------------------------------------------------------
# Python 侧排除语义（用于迁移前快照与迁移后校验，与 XML 规则保持一致）
# ---------------------------------------------------------------------------

def _prefix_match(rel: str, prefix: str) -> bool:
    return rel == prefix or rel.startswith(prefix + "/")


def _is_browser_cache(rel: str) -> bool:
    """判断相对路径是否位于主流浏览器的 HTTP/代码缓存目录内（可再生成缓存）。"""
    if not (
        rel.startswith("appdata/local/google/chrome/user data/")
        or rel.startswith("appdata/local/microsoft/edge/user data/")
        or rel.startswith("appdata/local/mozilla/firefox/profiles/")
    ):
        return False
    parts = rel.split("/")
    return any(seg in ("cache", "code cache", "gpucache", "cache2", "startupcache") for seg in parts[:-1])


# 迁移规则包含的顶层目录（与 _USER_DATA_INCLUDES / _APPDATA_INCLUDES 对应）
_MIGRATION_USER_ROOTS = (
    "desktop", "documents", "downloads", "pictures", "videos", "music",
    "favorites", "contacts", "links", "searches", "saved games",
    ".ssh", ".vscode", ".config",
)
_MIGRATION_APPDATA_SUBS = ("local", "roaming", "locallow")
_MIGRATION_ROOT_FILES = (".gitconfig",)


def migration_scope_kind(rel_path: str) -> str:
    """判断相对路径属于迁移规则的哪类范围：``user`` / ``appdata`` / ``dir`` / ``""``。"""
    rel = rel_path.replace("\\", "/").strip("/").lower()
    if not rel:
        return "dir"
    parts = rel.split("/")
    first = parts[0]
    if len(parts) == 1 and first in _MIGRATION_ROOT_FILES:
        return "user"
    if first in _MIGRATION_USER_ROOTS:
        return "user"
    if first == "appdata":
        if len(parts) == 1:
            return "dir"
        return "appdata" if parts[1] in _MIGRATION_APPDATA_SUBS else ""
    return ""


def is_regenerated_shell_link(rel_path: str) -> bool:
    """是否为 Windows 在 Links 目录自动生成的文件夹快捷方式（Desktop.lnk / Downloads.lnk 等）。

    这类 .lnk 内嵌当前用户 SID 与配置文件路径，由系统按账户生成；迁移时应保留目标账户
    自己的版本，因此校验时对大小/哈希差异按“非阻塞”处理。
    """
    rel = rel_path.replace("\\", "/").strip("/").lower()
    parts = rel.split("/")
    return len(parts) == 2 and parts[0] == "links" and parts[1].endswith(".lnk")


def is_migration_excluded(rel_path: str, mode: str = "standard") -> bool:
    """与 ``Custom_Profile.xml`` 规则对齐的“不迁移”判断（用于可迁移数据量统计）。"""
    rel = rel_path.replace("\\", "/").strip("/").lower()
    if not rel:
        return False
    base = rel.rsplit("/", 1)[-1]
    # unconditionalExclude：锁文件 / 缩略图数据库 / 临时文件（所有模式）
    if base == "thumbs.db" or base.startswith("~$") or base.endswith(".tmp"):
        return True
    # Windows 自动生成的 Links 文件夹快捷方式（全部模式）
    if rel in _GENERATED_LINK_RELS:
        return True
    # 账户绑定的系统状态目录（全部模式，含 full / documents）
    for prefix in (
        "appdata/local/packages",
        "appdata/local/microsoft/windows/cloudstore",
        "appdata/local/microsoft/windows/caches",
        "appdata/local/microsoft/windows/notifications",
        "appdata/local/microsoft/windows/snotifications",
        "appdata/local/microsoft/windows/settingssync",
        "appdata/local/connecteddevicesplatform",
        "appdata/local/comms",
        "appdata/local/tiledatalayer",
    ):
        if _prefix_match(rel, prefix):
            return True
    if mode == "documents":
        return False
    # full 与 standard 共有的 AppData 排除项
    if _prefix_match(rel, "appdata/local/temp"):
        return True
    if _prefix_match(rel, "appdata/local/microsoft/windows/webcache"):
        return True
    if _prefix_match(rel, "appdata/local/crashdumps"):
        return True
    if _prefix_match(rel, "appdata/local/microsoft/windows/wer"):
        return True
    if rel.rsplit("/", 1)[0] == "appdata/local/microsoft/windows" and base.startswith("usrclass.dat"):
        return True
    if mode == "full":
        return False
    # standard 额外排除项
    if _prefix_match(rel, "appdata/local/microsoft/windows/inetcache"):
        return True
    if _prefix_match(rel, "appdata/local/microsoft/windows/temporary internet files"):
        return True
    if rel.rsplit("/", 1)[0] == "appdata/local/microsoft/windows/explorer" and base.startswith("thumbcache_") and base.endswith(".db"):
        return True
    if _is_browser_cache(rel):
        return True
    return False


def in_migration_scope(rel_path: str, mode: str = "standard") -> bool:
    """路径是否位于迁移规则（Custom_Profile.xml）的包含范围内。"""
    kind = migration_scope_kind(rel_path)
    if kind == "user":
        return True
    if kind == "appdata":
        return mode != "documents"
    return False


# ---------------------------------------------------------------------------
# extra_excludes（--exclude）解析：与 XML 规则同样的路径语义
# ---------------------------------------------------------------------------

_CSIDL_TO_REL: dict[str, str] = {
    "%CSIDL_PROFILE%": "",
    "%CSIDL_DESKTOP%": "desktop",
    "%CSIDL_PERSONAL%": "documents",
    "%CSIDL_MYPICTURES%": "pictures",
    "%CSIDL_MYVIDEO%": "videos",
    "%CSIDL_MYMUSIC%": "music",
    "%CSIDL_FAVORITES%": "favorites",
    "%CSIDL_CONTACTS%": "contacts",
    "%CSIDL_LOCAL_APPDATA%": "appdata/local",
    "%CSIDL_APPDATA%": "appdata/roaming",
}


def _normalize_extra_path(path_part: str) -> str:
    s = path_part.strip().replace("\\", "/")
    upper = s.upper()
    for token, rep in _CSIDL_TO_REL.items():
        if upper.startswith(token):
            s = rep + s[len(token):]
            break
    s = s.strip("/").lower()
    while s.endswith("/*"):
        s = s[:-2]
    if s in (".", "*", "**"):
        s = ""
    return s


def compile_extra_excludes(extra_excludes: Iterable[str]) -> list[tuple[str, str]]:
    """把 extra_excludes 编译为 (相对路径正则, 文件名过滤器) 列表。"""
    compiled: list[tuple[str, str]] = []
    for raw in extra_excludes or ():
        raw = (raw or "").strip()
        if not raw:
            continue
        if "[" in raw and raw.endswith("]"):
            path_part, filt = raw.rsplit("[", 1)
            path_part = path_part.strip()
            filt = filt[:-1].strip() or "*"
        else:
            path_part, filt = raw, "*"
        norm = _normalize_extra_path(path_part)
        if not norm:
            re_pat = r"^.*$"
        elif norm.startswith("*"):
            tail = re.escape(norm[1:]).replace(r"\*", r"[^/]*")
            re_pat = r"^.*" + tail + r"(?:/.*)?$"
        else:
            parts = [re.escape(seg).replace(r"\*", r"[^/]*") for seg in norm.split("/")]
            re_pat = r"^" + r"/".join(parts) + r"(?:/.*)?$"
        compiled.append((re_pat, filt.lower()))
    return compiled


def matches_extra_exclude(rel_path: str, compiled: list[tuple[str, str]]) -> bool:
    """判断相对路径是否命中 extra_excludes（路径正则 + 文件名 fnmatch）。"""
    if not compiled:
        return False
    rel = rel_path.replace("\\", "/").strip("/").lower()
    if not rel:
        return False
    base = rel.rsplit("/", 1)[-1]
    for re_pat, filt in compiled:
        try:
            if not re.match(re_pat, rel):
                continue
        except re.error:
            continue
        if filt == "*" or fnmatch.fnmatch(base, filt):
            return True
    return False


def is_ignored_for_verify(rel_path: str, mode: str = "standard") -> bool:
    """判断相对 profile 根的路径是否应在校验时忽略。"""
    rel = rel_path.replace("\\", "/").strip("/").lower()
    if not rel:
        return True
    base = rel.rsplit("/", 1)[-1]
    if base in _SYSTEM_VOLATILE_FILES or base.startswith("ntuser.dat.log") or base.startswith("usrclass.dat"):
        return True
    # 锁文件/缩略图/临时文件在全部模式下都由 unconditionalExclude 排除
    if base in ("thumbs.db",) or base.startswith("~$") or base.endswith(".tmp"):
        return True
    if mode == "documents":
        # 仅个人文件夹与开发配置；AppData 与其他点目录不在该模式的迁移范围内
        first = rel.split("/", 1)[0]
        if first == "appdata":
            return True
        if first.startswith(".") and first not in (".gitconfig", ".ssh", ".vscode", ".config"):
            return True
        return False
    if any(_prefix_match(rel, p) for p in _SYSTEM_VOLATILE_PREFIXES):
        return True
    if mode == "standard":
        if "/explorer/" in rel and base.startswith("thumbcache_") and base.endswith(".db"):
            return True
        if _is_browser_cache(rel):
            return True
    return False


def is_ignored_dir(rel_path: str, mode: str = "standard") -> bool:
    """目录是否应整棵跳过（用于快照/校验遍历剪枝）。"""
    rel = rel_path.replace("\\", "/").strip("/")
    if not rel:
        return False
    return is_ignored_for_verify(rel + "/_probe_", mode)


def is_critical_dir(rel_path: str) -> bool:
    """个人文件目录（非 AppData）视为关键目录，缺失即判校验失败。"""
    rel = rel_path.replace("\\", "/").strip("/").lower()
    first = rel.split("/", 1)[0]
    return first in _USER_DATA_DIRS or not rel.startswith("appdata/")


def is_appdata_path(rel_path: str) -> bool:
    return rel_path.replace("\\", "/").strip("/").lower().startswith("appdata/")


def verify_roots(mode: str) -> tuple[str, ...]:
    """校验范围（相对 profile 根）。"""
    if mode == "documents":
        return _USER_DATA_DIRS
    return ("",)  # 整个 profile
