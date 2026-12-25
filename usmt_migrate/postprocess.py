"""LoadState 后处理：快捷方式（.lnk）目标路径重写与 HKCU\\Environment 环境变量清理。

设计要点：
* 快捷方式通过 Windows 自带 ``WScript.Shell`` COM（PowerShell 调用）读取/修改 ``TargetPath``、
  ``WorkingDirectory``、``Arguments``，不直接改二进制字节，保证 .lnk 结构完整。
* 替换规则只做“源配置路径 → 目标配置路径”的映射（含源重定向目录实际位置），避免误改普通文本。
* 环境变量清理在目标账户离线状态下加载 NTUSER.DAT 进行：强制修正 TEMP/TMP 为
  ``%USERPROFILE%\\AppData\\Local\\Temp``，并把其他字符串值中的源配置路径替换为 ``%USERPROFILE%``。
  句柄在 finally 中关闭并做 GC + 多次卸载重试，严禁把目标 NTUSER.DAT 留在已挂载状态。
"""

from __future__ import annotations

import base64
import gc
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

from . import usmt_rules, winutil


def _clean_prefix(p: str) -> str:
    s = (p or "").strip().replace("/", "\\").rstrip("\\")
    return s


# 路径前缀的后边界：仅允许分隔符、引号、命令/PATH 分隔符、括号或空白。
# 明确排除 '.' 与 '-'，防止把 C:\Users\alice.old / C:\Users\zhangsan.EXAMPLE 误当成 alice / zhangsan 目录。
_PATH_BOUNDARY_CHARS = frozenset(('\\', '/', '"', "'", ';', ',', ')', ']', '}', '>', '<', '|'))


def _is_path_boundary_char(ch: str) -> bool:
    return ch in _PATH_BOUNDARY_CHARS or ch.isspace()


def _replace_insensitive(text: str, find: str, repl: str) -> str:
    """不区分大小写子串替换，要求前后处于路径/参数边界（避免 alice 误伤 alice.old 或 alice_backup）。"""
    if not text or not find:
        return text or ""
    low_t = text.lower()
    low_f = find.lower()
    out: list[str] = []
    pos = 0
    n = len(text)
    flen = len(find)
    while pos < n:
        idx = low_t.find(low_f, pos)
        if idx < 0:
            out.append(text[pos:])
            break
        end_idx = idx + flen
        # 前置边界：若 find 以字母数字开头，前一个字符不能是字母数字/下划线（防 D:\... 拼在更长路径词尾）
        if find[0].isalnum() and idx > 0 and (text[idx - 1].isalnum() or text[idx - 1] == "_"):
            out.append(text[pos:end_idx])
            pos = end_idx
            continue
        if end_idx < n and not _is_path_boundary_char(text[end_idx]):
            out.append(text[pos:end_idx])
            pos = end_idx
            continue
        out.append(text[pos:idx])
        out.append(repl)
        pos = end_idx
    return "".join(out)


def _replace_path_field(value: str, replacements: list[tuple[str, str]]) -> str:
    if not value or not isinstance(value, str):
        return value
    out = value
    for src, dst in replacements:
        if not src or not dst:
            continue
        out = _replace_insensitive(out, src, dst)
        fwd_src = src.replace("\\", "/")
        fwd_dst = dst.replace("\\", "/")
        if fwd_src != src:
            out = _replace_insensitive(out, fwd_src, fwd_dst)
    return out


def rewrite_shortcut_fields(fields: dict[str, str], replacements: list[tuple[str, str]]) -> tuple[dict[str, str], bool]:
    """纯函数：重写快捷方式 TargetPath / WorkingDirectory / Arguments 中的源路径。"""
    out = dict(fields or {})
    changed = False
    for key in ("TargetPath", "WorkingDirectory", "Arguments"):
        old = out.get(key) or ""
        new = _replace_path_field(old, replacements)
        if new != old:
            out[key] = new
            changed = True
    return out, changed


def build_path_replacements(source_root: str | Path, target_root: str | Path) -> list[tuple[str, str]]:
    """构建 (源路径前缀, 目标路径前缀) 替换对（按长度从长到短排序、按源路径去重）。"""
    src_root = _clean_prefix(str(source_root))
    tgt_root = _clean_prefix(str(target_root))
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(s: str, d: str) -> None:
        s_c = _clean_prefix(s)
        d_c = _clean_prefix(d)
        if not s_c or not d_c or s_c.lower() == d_c.lower():
            return
        k = s_c.lower()
        if k in seen:
            return
        seen.add(k)
        pairs.append((s_c, d_c))

    # 先放更具体的重定向子目录，再写根目录前缀
    try:
        src_redir = usmt_rules.redirected_known_folders(src_root)
    except Exception:
        src_redir = {}
    try:
        dst_redir = usmt_rules.redirected_known_folders(tgt_root)
    except Exception:
        dst_redir = {}
    for logical, actual in (src_redir or {}).items():
        canon = usmt_rules.USER_FOLDER_CANONICAL.get(logical, logical)
        tgt_dir = str(dst_redir[logical]) if logical in dst_redir else str(Path(tgt_root) / canon)
        _add(str(actual), tgt_dir)
        # 源默认目录残留文件迁移后落到目标默认/重定向位置，也对应修正
        _add(str(Path(src_root) / canon), tgt_dir)
    _add(src_root, tgt_root)
    pairs.sort(key=lambda kv: len(kv[0]), reverse=True)
    return pairs


_PS_SCRIPT = r"""
param([string]$ReplsFile, [string]$PathsFile)
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$ErrorActionPreference = 'Continue'
function ConvertFrom-B64([string]$s) { return [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String($s)) }
function Replace-PathField([string]$text, $srcs, $dsts) {
    if ([string]::IsNullOrEmpty($text)) { return $text }
    $out = $text
    $n = $srcs.Count
    for ($i = 0; $i -lt $n; $i++) {
        $src = [string]$srcs[$i]
        $dst = [string]$dsts[$i]
        foreach ($variant in @(@($src, $dst), @($src.Replace('\','/'), $dst.Replace('\','/')))) {
            $f = $variant[0]; $r = $variant[1]
            if ([string]::IsNullOrEmpty($f)) { continue }
            $lowOut = $out.ToLowerInvariant(); $lowF = $f.ToLowerInvariant()
            $sb = New-Object System.Text.StringBuilder
            $pos = 0
            $flen = $f.Length
            while ($pos -lt $out.Length) {
                $idx = $lowOut.IndexOf($lowF, $pos, [System.StringComparison]::Ordinal)
                if ($idx -lt 0) { [void]$sb.Append($out.Substring($pos)); break }
                $endIdx = $idx + $flen
                if ($endIdx -lt $out.Length) {
                    $nc = $out[$endIdx]
                    $okBoundary = ($nc -eq '\' -or $nc -eq '/' -or $nc -eq '"' -or $nc -eq "'" -or $nc -eq ';' -or $nc -eq ',' -or $nc -eq ')' -or $nc -eq ']' -or $nc -eq '}' -or [char]::IsWhiteSpace($nc))
                    if (-not $okBoundary) {
                        [void]$sb.Append($out.Substring($pos, $endIdx - $pos)); $pos = $endIdx; continue
                    }
                }
                if ($idx -gt 0 -and ([char]::IsLetterOrDigit($out[$idx - 1]) -or $out[$idx - 1] -eq '_')) {
                    [void]$sb.Append($out.Substring($pos, $endIdx - $pos)); $pos = $endIdx; continue
                }
                [void]$sb.Append($out.Substring($pos, $idx - $pos))
                [void]$sb.Append($r)
                $pos = $endIdx
            }
            $out = $sb.ToString()
        }
    }
    return $out
}
$srcs = New-Object System.Collections.ArrayList
$dsts = New-Object System.Collections.ArrayList
foreach ($line in (Get-Content -LiteralPath $ReplsFile -Encoding UTF8)) {
    if ([string]::IsNullOrWhiteSpace($line)) { continue }
    $sep = $line.IndexOf('|')
    if ($sep -gt 0) {
        [void]$srcs.Add((ConvertFrom-B64 $line.Substring(0, $sep)))
        [void]$dsts.Add((ConvertFrom-B64 $line.Substring($sep + 1)))
    }
}
$paths = @(Get-Content -LiteralPath $PathsFile -Encoding UTF8 | Where-Object { -not [string]::IsNullOrWhiteSpace($_) })
$wsh = New-Object -ComObject WScript.Shell
$updated = 0; $checked = 0; $errs = New-Object System.Collections.ArrayList
foreach ($p in $paths) {
    try {
        $sc = $wsh.CreateShortcut($p)
        $t = [string](Replace-PathField $sc.TargetPath $srcs $dsts)
        $w = [string](Replace-PathField $sc.WorkingDirectory $srcs $dsts)
        $a = [string](Replace-PathField $sc.Arguments $srcs $dsts)
        $checked++
        if ($t -ne [string]$sc.TargetPath -or $w -ne [string]$sc.WorkingDirectory -or $a -ne [string]$sc.Arguments) {
            $sc.TargetPath = $t; $sc.WorkingDirectory = $w; $sc.Arguments = $a
            $sc.Save()
            $updated++
        }
    } catch {
        if ($errs.Count -lt 10) { [void]$errs.Add(($_.Exception.Message -replace "`r?`n", ' ')) }
    }
}
([ordered]@{ updated = $updated; checked = $checked; errors = @($errs) } | ConvertTo-Json -Compress)
"""


def rewrite_shortcuts_in_tree(target_root: str | Path, replacements: list[tuple[str, str]], log=None, max_shortcuts: int = 8000) -> dict:
    """遍历目标配置文件中的 .lnk 并重写源路径（Windows 上调用 COM，非 Windows 跳过）。"""
    root = Path(target_root)
    if not root.is_dir() or not replacements:
        return {"available": False, "checked": 0, "updated": 0, "errors": []}

    paths: list[str] = []
    stack = [root]
    while stack and len(paths) < max_shortcuts:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        st = entry.stat(follow_symlinks=False)
                        if entry.is_dir(follow_symlinks=False):
                            if not (getattr(st, "st_file_attributes", 0) & 0x400):
                                stack.append(Path(entry.path))
                        elif entry.name.lower().endswith(".lnk"):
                            paths.append(str(Path(entry.path)))
                            if len(paths) >= max_shortcuts:
                                break
                    except OSError:
                        continue
        except OSError:
            continue

    if not paths:
        return {"available": True, "checked": 0, "updated": 0, "errors": []}
    if os.name != "nt":
        return {"available": False, "checked": len(paths), "updated": 0, "errors": ["非 Windows 环境未执行 COM 重写"]}

    tmp_dir = Path(tempfile.mkdtemp(prefix="usmt_lnk_"))
    try:
        repls_p = tmp_dir / "repls.txt"
        paths_p = tmp_dir / "paths.txt"
        script_p = tmp_dir / "fix_lnk.ps1"
        repl_lines = []
        for s, d in replacements:
            bs = base64.b64encode(s.encode("utf-8")).decode("ascii")
            bd = base64.b64encode(d.encode("utf-8")).decode("ascii")
            repl_lines.append(f"{bs}|{bd}")
        repls_p.write_text("\n".join(repl_lines), encoding="utf-8")
        paths_p.write_text("\n".join(paths), encoding="utf-8-sig")
        script_p.write_text(_PS_SCRIPT, encoding="utf-8-sig")

        proc = subprocess.run(
            [
                "powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                "-File", str(script_p), "-ReplsFile", str(repls_p), "-PathsFile", str(paths_p),
            ],
            capture_output=True, timeout=300,
            creationflags=winutil.CREATE_NO_WINDOW,
            encoding="utf-8", errors="replace",
        )
        out_lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
        data = {}
        if out_lines:
            try:
                data = json.loads(out_lines[-1])
            except json.JSONDecodeError:
                data = {}
        errs = list(data.get("errors") or [])
        if proc.returncode != 0 and not data:
            errs.append((proc.stderr or proc.stdout or "")[-300:])
        return {"available": True, "checked": int(data.get("checked", 0)), "updated": int(data.get("updated", 0)), "errors": errs}
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "checked": len(paths), "updated": 0, "errors": [str(exc)]}
    finally:
        import shutil

        shutil.rmtree(tmp_dir, ignore_errors=True)


def normalize_env_value(value: str, source_profile: str) -> str:
    """把环境变量值中的源配置路径替换为 ``%USERPROFILE%``（保留变量可移植性）。"""
    if not value or not isinstance(value, str):
        return value
    src = _clean_prefix(str(source_profile))
    out = value
    # 先正斜杠变体后反斜杠变体（两者前缀文本不同不会重复匹配），统一补成反斜杠分隔
    for variant in (src.replace("\\", "/"), src):
        out = _replace_insensitive(out, variant, "%USERPROFILE%")
    out = out.replace("%USERPROFILE%/", "%USERPROFILE%\\")
    return out


def fix_environment_values(target_root: str | Path, source_profile: str, log=None) -> dict:
    """在离线目标 NTUSER.DAT 中修正 TEMP/TMP 与包含源路径的环境变量值，并确保卸载 hive。"""
    result = {"available": False, "updated": 0, "unloaded": True, "message": ""}
    if os.name != "nt":
        result["message"] = "非 Windows 环境跳过"
        return result
    import winreg

    hive = Path(target_root) / "NTUSER.DAT"
    if not hive.is_file():
        result["message"] = "目标 NTUSER.DAT 不存在"
        return result

    tag = f"USMT_ENV_{os.getpid() % 100000}_{int(time.time()) % 100000}"
    if not winutil.reg_load(hive, tag):
        result["message"] = "无法加载目标 NTUSER.DAT（可能被占用）"
        return result

    loaded = True
    key_handle = None
    try:
        result["available"] = True
        key_path = f"{tag}\\Environment"
        try:
            key_handle = winreg.OpenKey(winreg.HKEY_USERS, key_path, 0, winreg.KEY_READ | winreg.KEY_WRITE)
        except OSError:
            # Environment 键不存在则创建
            key_handle = winreg.CreateKeyEx(winreg.HKEY_USERS, key_path, 0, winreg.KEY_READ | winreg.KEY_WRITE)

        # 先快照值列表，再逐个修改（避免边枚举边写索引变动）
        values: list[tuple[str, object, int]] = []
        idx = 0
        while True:
            try:
                name, data, typ = winreg.EnumValue(key_handle, idx)
            except OSError:
                break
            idx += 1
            values.append((name, data, typ))

        temp_default = r"%USERPROFILE%\AppData\Local\Temp"
        for name, data, typ in values:
            if not isinstance(data, str):
                continue
            lname = name.lower()
            if lname in ("temp", "tmp"):
                new_data = temp_default
            else:
                new_data = normalize_env_value(data, str(source_profile))
            if new_data != data:
                # 保留 REG_EXPAND_SZ / REG_SZ 类型
                use_type = typ if typ in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) else winreg.REG_EXPAND_SZ
                winreg.SetValueEx(key_handle, name, 0, use_type, new_data)
                result["updated"] += 1
        result["message"] = f"环境变量修正完成：更新 {result['updated']} 项（含 TEMP/TMP 默认路径保护）"
    except Exception as exc:  # noqa: BLE001
        result["message"] = f"环境变量修正异常：{exc}"
    finally:
        if key_handle is not None:
            try:
                key_handle.Close()
            except Exception:
                pass
            key_handle = None
        del key_handle
        # 释放 Python winreg 内部可能缓存的句柄引用后重试卸载
        gc.collect()
        ok = False
        for _ in range(5):
            if winutil.reg_unload(tag):
                ok = True
                break
            gc.collect()
            time.sleep(0.4)
        result["unloaded"] = ok
        if loaded and not ok:
            result["message"] = (result["message"] + "；" if result["message"] else "") + "警告：目标 NTUSER.DAT 卸载失败，需重启或手工卸载后再登录目标账户"
        if log:
            log(result["message"], "INFO" if ok else "WARN")
    return result
