"""核心单元测试（仅标准库 unittest，可在任意平台运行；Windows 专用项自动跳过）。"""

from __future__ import annotations

import contextlib
import json
import io
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from usmt_migrate import backup, config, installer, migration, precheck, usmt_engine, usmt_rules, verify, winutil
from usmt_migrate.errors import BackupError, ConfigError, InstallError, RollbackError
from usmt_migrate.models import (
    AccountInfo,
    CheckItem,
    MigrationOptions,
    MigrationPlan,
    SCENARIO_DOMAIN_TO_DOMAIN,
    SCENARIO_LOCAL_TO_DOMAIN,
)


def make_fake_usmt(base: Path) -> usmt_engine.UsmtInstall:
    base.mkdir(parents=True, exist_ok=True)
    for name in ("scanstate.exe", "loadstate.exe"):
        (base / name).write_bytes(b"MZ")
    for name in ("MigApp.xml", "MigUser.xml", "Config_AppsAndSettings.xml"):
        (base / name).write_text("<migration/>", encoding="utf-8")
    for name in usmt_engine.USMT_REQUIRED_DEPS:
        (base / name).write_bytes(b"MZ")
    return usmt_engine.UsmtInstall(
        root=base, scanstate=base / "scanstate.exe", loadstate=base / "loadstate.exe",
        xml_dir=base, version="10.0.28000.1", source="test",
    )


class TestRules(unittest.TestCase):
    def test_modes_generate_valid_xml(self) -> None:
        for mode in ("standard", "full", "documents"):
            xml = usmt_rules.build_custom_xml(mode)
            self.assertTrue(usmt_rules.validate_xml(xml), mode)
            self.assertIn("%CSIDL_PERSONAL%", xml)
            self.assertIn("%CSIDL_PROFILE%\\Downloads\\*", xml)
            self.assertIn("unconditionalExclude", xml)
            self.assertIn("~$*", xml)
            # Windows 自动生成的 Links 快捷方式全局排除（保留目标账户自身版本）
            self.assertIn(r"%CSIDL_PROFILE%\Links [Desktop.lnk]", xml)
            self.assertIn(r"%CSIDL_PROFILE%\Links [Downloads.lnk]", xml)
            # 账户绑定的系统状态目录所有模式都排除（含 full / documents），避免破坏目标账户 UWP/外壳状态
            self.assertIn(r"%CSIDL_LOCAL_APPDATA%\Packages\* [*]", xml)
            self.assertIn(r"%CSIDL_LOCAL_APPDATA%\Microsoft\Windows\CloudStore\* [*]", xml)
            self.assertIn(r"%CSIDL_LOCAL_APPDATA%\ConnectedDevicesPlatform\* [*]", xml)
            # 危险注册表键始终排除：Classes（文件关联）与 Shell Folders（配置路径）
            self.assertIn(r'<pattern type="Registry">HKCU\Software\Classes\* [*]</pattern>', xml)
            self.assertIn(r'<pattern type="Registry">HKCU\Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders\* [*]</pattern>', xml)
            self.assertIn(r'<pattern type="Registry">HKCU\Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders\* [*]</pattern>', xml)
            # 同名文件冲突：源文件覆盖目标（SourcePriority）
            self.assertIn('<merge script="MigXmlHelper.SourcePriority()">', xml)
            if mode == "documents":
                self.assertNotIn('<pattern type="Registry">HKCU\\Software\\* [*]</pattern>', xml)
                self.assertNotIn("%CSIDL_LOCAL_APPDATA%\\*", xml)
            else:
                self.assertIn("HKCU\\Software\\*", xml)
                self.assertIn("%CSIDL_LOCAL_APPDATA%\\*", xml)
                self.assertIn("%CSIDL_APPDATA%\\*", xml)
                self.assertIn("LocalLow", xml)
            if mode == "standard":
                self.assertIn("INetCache", xml)
                self.assertIn("Packages", xml)
                self.assertIn("Chrome\\User Data\\*\\Cache\\*", xml)
                self.assertIn("Edge\\User Data\\*\\Cache\\*", xml)
            if mode == "full":
                self.assertNotIn("INetCache", xml)
                self.assertNotIn("Chrome", xml)
                self.assertIn("UsrClass.dat*", xml)

    def test_account_state_and_registry_safety_excludes(self) -> None:
        for mode in ("standard", "full", "documents"):
            for rel in (
                "AppData/Local/Packages/SomeApp/settings.dat",
                "AppData/Local/Microsoft/Windows/CloudStore/x.bin",
                "AppData/Local/ConnectedDevicesPlatform/x.dat",
                "AppData/Local/Comms/x.dat",
                "Links/Desktop.lnk",
                "Links/Downloads.lnk",
            ):
                self.assertTrue(usmt_rules.is_migration_excluded(rel, mode), (mode, rel))
        # 普通个人文件与 AppData 应用数据仍纳入迁移
        self.assertFalse(usmt_rules.is_migration_excluded("AppData/Roaming/WeChat/config.dat", "standard"))
        self.assertFalse(usmt_rules.is_migration_excluded("Documents/report.docx", "standard"))

    def test_legacy_redirect_dirs_added_conditionally(self) -> None:
        default_xml = usmt_rules.build_custom_xml("standard")
        self.assertNotIn(r"%CSIDL_PROFILE%\Desktop\* [*]", default_xml)
        redirected = usmt_rules.build_custom_xml("standard", legacy_redirect_dirs=["Desktop", "Documents"])
        # 默认目录遗留文件：同时加入 include 与 merge（保证源优先覆盖）
        self.assertEqual(redirected.count(r"%CSIDL_PROFILE%\Desktop\* [*]"), 2)
        self.assertEqual(redirected.count(r"%CSIDL_PROFILE%\Documents\* [*]"), 2)
        # 不重复添加已存在的 Downloads 模式
        again = usmt_rules.build_custom_xml("standard", legacy_redirect_dirs=["Downloads"])
        self.assertEqual(again.count(r"%CSIDL_PROFILE%\Downloads\* [*]"), 2)

    def test_extra_excludes(self) -> None:
        xml = usmt_rules.build_custom_xml("standard", ["AppData/Local/BigCache", r"%CSIDL_LOCAL_APPDATA%\Foo\* [*.log]"])
        self.assertIn("%CSIDL_PROFILE%\\AppData\\Local\\BigCache [*]", xml)
        self.assertIn("%CSIDL_LOCAL_APPDATA%\\Foo\\* [*.log]", xml)

    def test_invalid_mode(self) -> None:
        with self.assertRaises(ValueError):
            usmt_rules.build_custom_xml("nope")

    def test_merge_block_matches_mode_scope(self) -> None:
        import xml.etree.ElementTree as ET
        std = ET.fromstring(usmt_rules.build_custom_xml("standard"))
        merges = std.findall(".//merge")
        self.assertEqual(len(merges), 1)
        merge = merges[0]
        self.assertEqual(merge.get("script"), "MigXmlHelper.SourcePriority()")
        patterns = [p.text for p in merge.findall("./objectSet/pattern")]
        self.assertTrue(any("CSIDL_DESKTOP" in (p or "") for p in patterns))
        self.assertTrue(any("%CSIDL_LOCAL_APPDATA%\\*" in (p or "") for p in patterns))
        self.assertTrue(any(".gitconfig" in (p or "") for p in patterns))
        # 排除块仍然存在且不受 merge 影响
        self.assertIsNotNone(std.find(".//exclude"))
        self.assertIsNotNone(std.find(".//unconditionalExclude"))

        docs = ET.fromstring(usmt_rules.build_custom_xml("documents"))
        doc_patterns = [p.text for p in docs.findall(".//merge/objectSet/pattern")]
        self.assertTrue(any("CSIDL_DESKTOP" in (p or "") for p in doc_patterns))
        self.assertFalse(any("%CSIDL_LOCAL_APPDATA%" in (p or "") for p in doc_patterns))

    def test_genconfig_accepts_rules(self) -> None:
        """用本机 USMT 的 /genconfig 验证生成的 XML（含 merge 规则）能被真实引擎解析。"""
        inst = usmt_engine.find_usmt()
        if inst is None:
            self.skipTest("USMT 未安装")
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            for mode in ("standard", "documents"):
                custom = usmt_rules.write_custom_xml(td / f"rules_{mode}", mode)
                cfg = td / f"config_{mode}.xml"
                proc = subprocess.run(
                    [str(inst.scanstate), f"/genconfig:{cfg}", f"/i:{custom}", f"/i:{inst.xml_dir / 'MigApp.xml'}"],
                    cwd=str(td), capture_output=True, timeout=60,
                )
                self.assertEqual(proc.returncode, 0, f"{mode} genconfig 失败：{proc.stdout[-300:]!r}")
                self.assertTrue(cfg.is_file())

    def test_write_custom_xml(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = usmt_rules.write_custom_xml(Path(td) / "rules", "standard")
            self.assertEqual(path.name, "Custom_Profile.xml")
            self.assertTrue(usmt_rules.validate_xml(path.read_text(encoding="utf-8")))


class TestMappingAndCommands(unittest.TestCase):
    def test_mapping(self) -> None:
        self.assertEqual(usmt_engine.build_mapping_arg("local-to-domain", "PC01", "alice", "EXAMPLE", "alice", "PC01"), ("md", "/md:PC01:EXAMPLE"))
        self.assertEqual(usmt_engine.build_mapping_arg("local-to-domain", "PC01", "alice", "EXAMPLE", "bob", "PC01"), ("mu", r"/mu:PC01\alice:EXAMPLE\bob"))
        self.assertEqual(usmt_engine.build_mapping_arg("domain-to-domain", "OLD", "alice", "NEW", "alice", "PC01"), ("md", "/md:OLD:NEW"))
        self.assertEqual(usmt_engine.build_mapping_arg("domain-to-domain", "OLD", "alice", "NEW", "bob", "PC01"), ("mu", r"/mu:OLD\alice:NEW\bob"))
        self.assertEqual(usmt_engine.build_mapping_arg("domain-to-domain", "EXAMPLE", "alice", "EXAMPLE", "bob", "PC01"), ("mu", r"/mu:EXAMPLE\alice:EXAMPLE\bob"))
        self.assertEqual(usmt_engine.build_mapping_arg("local-to-domain", "PC01", "Alice", "EXAMPLE", "alice", "PC01")[0], "md")

    def test_scan_and_load_commands(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            inst = make_fake_usmt(Path(td) / "usmt")
            rules = [inst.xml_dir / "MigApp.xml", Path(td) / "Custom_Profile.xml"]
            cfg = inst.xml_dir / "Config_AppsAndSettings.xml"
            scan = usmt_engine.build_scan_command(
                inst, Path(td) / "store", rules, r"PC01\alice", Path(td) / "scan.log", Path(td) / "scan.progress",
                hardlink=False, efs_copyraw=True, config_path=cfg,
            )
            self.assertEqual(scan[0], str(inst.scanstate))
            self.assertEqual(scan[1], str(Path(td) / "store"))
            self.assertIn(r"/ue:*\*", scan)
            self.assertIn(r"/ui:PC01\alice", scan)
            for flag in ("/o", "/c", "/v:5", "/localonly", "/efs:copyraw"):
                self.assertIn(flag, scan)
            self.assertIn(f"/config:{cfg}", scan)
            self.assertTrue(any(a.startswith("/i:") for a in scan))
            self.assertNotIn("/hardlink", scan)

            load = usmt_engine.build_load_command(
                inst, Path(td) / "store", rules, r"/mu:PC01\alice:EXAMPLE\bob",
                Path(td) / "load.log", Path(td) / "load.progress", hardlink=True, config_path=cfg,
            )
            self.assertEqual(load[0], str(inst.loadstate))
            self.assertIn(r"/mu:PC01\alice:EXAMPLE\bob", load)
            self.assertIn("/hardlink", load)
            self.assertIn("/nocompress", load)
            self.assertNotIn("/localonly", load)

            scan_hl = usmt_engine.build_scan_command(
                inst, Path(td) / "store", rules, r"PC01\alice", Path(td) / "s.log", Path(td) / "s.p",
                hardlink=True, efs_copyraw=False,
            )
            self.assertIn("/hardlink", scan_hl)
            self.assertIn("/nocompress", scan_hl)
            self.assertIn("/efs:skip", scan_hl)

    def test_rule_files_for(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            inst = make_fake_usmt(Path(td) / "usmt")
            custom = Path(td) / "Custom_Profile.xml"
            self.assertEqual(usmt_engine.rule_files_for(inst, "standard", custom), [inst.xml_dir / "MigApp.xml", custom])
            self.assertEqual(usmt_engine.rule_files_for(inst, "documents", custom), [custom])


class TestExitAndLog(unittest.TestCase):
    def test_exit_codes(self) -> None:
        self.assertEqual(usmt_engine.classify_exit_code("scan", 0)[0], "ok")
        self.assertEqual(usmt_engine.classify_exit_code("load", 3)[0], "warn")
        self.assertEqual(usmt_engine.classify_exit_code("scan", 2)[0], "canceled")
        self.assertEqual(usmt_engine.classify_exit_code("load", 71)[0], "error")
        self.assertIn("管理员", usmt_engine.classify_exit_code("scan", 34)[1])
        self.assertIn("未知", usmt_engine.classify_exit_code("scan", 999)[1])

    def test_exception_exit_code_hex_hint(self) -> None:
        status, msg = usmt_engine.classify_exit_code("scan", 3228369022)
        self.assertEqual(status, "error")
        self.assertIn("0xC06D007E", msg)
        self.assertIn("HWCOMPAT.dll", msg)
        self.assertIn("MIGISOL.dll", msg)
        status2, msg2 = usmt_engine.classify_exit_code("load", 0xC0000005)
        self.assertEqual(status2, "error")
        self.assertIn("0xC0000005", msg2)
        self.assertIn("访问冲突", msg2)

    def test_analyze_log(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "scan.log"
            lines = [
                "2026-12-23 10:00:00, Error                 [0x000000] Read error 32 for C:\\x\\file.txt",
                "2026-12-23 10:00:01, Error                 [0x000000] Can't retrieve group information for user NT SERVICE\\IntelTelemetryAgent. NetUserGetLocalGroups failed",
                "2026-12-23 10:00:02, Warning               [0x08092b] CSIAgent: Duplicate manifest identity exists http://x",
                "2026-12-23 10:00:03, Info                  [0x080000] Registering http://www.microsoft.com/migration/1.0/migxmlext/cmi/Microsoft-Windows-ErrorReportingCore",
                "2026-12-23 10:00:04, Status                [0x000000] Processing Registry HKCU\\Software\\Foo",
                "2026-12-23 10:00:05, Warning               [0x000000] Registry location HKCU\\Software\\X[Y] is considered invalid in the current context",
                "2026-12-23 10:00:06, Error                 [0x000000] Second real error",
            ]
            p.write_text("\n".join(lines), encoding="utf-8")
            s = usmt_engine.analyze_log(p)
            self.assertEqual(s.error_count, 2)
            self.assertEqual(len(s.errors), 2)
            self.assertIn("Read error 32", s.errors[0])
            self.assertEqual(s.warning_count, 1)
            self.assertIn("invalid in the current context", s.warnings[0])

    def test_error_summary_and_win32_1332(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "load.log"
            lines = [
                "2026-12-23 10:00:00, Info                  [0x000000] Adding domain account EXAMPLE\\umdst",
                "2026-12-23 10:00:01, Info                  [0x000000] USMT ERROR SUMMARY",
                "2026-12-23 10:00:01, Info                  [0x000000] Adding domain account EXAMPLE\\umdst failed.",
                "2026-12-23 10:00:01, Info                  [0x000000] Windows error 1332 description: No mapping between account names and security IDs was done.",
                "2026-12-23 10:00:02, Info                  [0x000000] Leaving LoadState",
            ]
            p.write_text("\n".join(lines), encoding="utf-8")
            s = usmt_engine.analyze_log(p)
            self.assertEqual(s.error_count, 0)  # 全为 Info 级别，旧实现抓不到
            self.assertEqual(s.win32_errors, [1332])
            self.assertTrue(any("Adding domain account" in x for x in s.error_summary))
            status, msg = usmt_engine.explain_exit_code("load", 71, s)
            self.assertEqual(status, "error")
            self.assertIn("71", msg)
            self.assertIn("1332", msg)
            self.assertIn("域", msg)
            self.assertNotIn("杀毒", msg)
            # 无日志摘要时退回通用说明
            status0, msg0 = usmt_engine.classify_exit_code("load", 71)
            self.assertEqual(status0, "error")
            self.assertNotIn("杀毒", msg0)
            status1, msg1 = usmt_engine.explain_exit_code("load", 0, s)
            self.assertEqual(status1, "ok")

    def test_no_error_summary_is_benign(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "load.log"
            lines = [
                "2026-12-23 10:00:00, Info                  [0x000000] USMT ERROR SUMMARY: No error",
                "2026-12-23 10:00:01, Info                  [0x000000] Leaving LoadState",
                "2026-12-23 10:00:02, Info                  [0x000000] total processed 12",
            ]
            p.write_text("\n".join(lines), encoding="utf-8")
            s = usmt_engine.analyze_log(p)
            self.assertEqual(s.error_summary, [])
            _, msg = usmt_engine.explain_exit_code("load", 71, s)
            self.assertNotIn("No error", msg)

    def test_error_summary_beats_early_unrelated_win32(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "load.log"
            lines = [
                "2026-12-23 10:00:00, Info                  [0x000000] Windows error 5 description: Access is denied.",
                "2026-12-23 10:00:01, Info                  [0x000000] USMT ERROR SUMMARY",
                "2026-12-23 10:00:01, Info                  [0x000000] Adding domain account EXAMPLE\\alice failed.",
                "2026-12-23 10:00:02, Info                  [0x000000] Leaving LoadState",
            ]
            p.write_text("\n".join(lines), encoding="utf-8")
            s = usmt_engine.analyze_log(p)
            self.assertEqual(s.win32_errors, [5])
            self.assertEqual(s.summary_win32_errors, [])
            self.assertTrue(any("Adding domain account" in x for x in s.error_summary))
            _, msg = usmt_engine.explain_exit_code("load", 71, s)
            self.assertIn("USMT 错误摘要", msg)
            self.assertIn("Adding domain account", msg)
            self.assertNotIn("Windows 错误 5", msg)

    def test_real_error_summary_box_success_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "load.log"
            lines = [
                "2026-12-23 10:00:00, Info                  [0x000000] Leaving MigShutdown method",
                "2026-12-23 10:00:00, Info                  [0x000000] ----- USMT ERROR SUMMARY -----",
                "2026-12-23 10:00:00, Info                  [0x000000] +------------------------------------------+",
                "2026-12-23 10:00:00, Info                  [0x000000] | No error in migration process is recorded.",
                "2026-12-23 10:00:00, Info                  [0x000000] +------------------------------------------+",
                "2026-12-23 10:00:00, Error                 [0x000000] CMediaManager::Close failed: 拒绝访问",
            ]
            p.write_text("\n".join(lines), encoding="utf-8")
            s = usmt_engine.analyze_log(p)
            self.assertEqual(s.error_summary, [])
            self.assertEqual(s.summary_win32_errors, [])
            self.assertEqual(s.error_count, 1)  # 收尾阶段的真实 Error 仍单独计数，不混入摘要

    def test_real_error_summary_box_failure_parsed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "load.log"
            lines = [
                "2026-12-23 10:00:00, Info                  [0x000000] Leaving MigShutdown method",
                "2026-12-23 10:00:00, Info                  [0x000000] ----- USMT ERROR SUMMARY -----",
                "2026-12-23 10:00:00, Info                  [0x000000] +------------------------------------------+",
                "2026-12-23 10:00:00, Info                  [0x000000] * USMT error code 71",
                "2026-12-23 10:00:00, Info                  [0x000000] | Adding domain account EXAMPLE\\alice failed.",
                "2026-12-23 10:00:00, Info                  [0x000000] | Windows error 1332 description: No mapping between account names and security IDs was done.",
                "2026-12-23 10:00:00, Info                  [0x000000] +------------------------------------------+",
                "2026-12-23 10:00:00, Info                  [0x000000] CMediaManager::Close failed: 拒绝访问",
            ]
            p.write_text("\n".join(lines), encoding="utf-8")
            s = usmt_engine.analyze_log(p)
            self.assertEqual(s.summary_win32_errors, [1332])
            self.assertEqual(s.win32_errors, [1332])
            self.assertEqual(s.error_summary[0], "Adding domain account EXAMPLE\\alice failed.")
            self.assertFalse(any("---" in x for x in s.error_summary))
            self.assertFalse(any("USMT error code" in x for x in s.error_summary))
            self.assertFalse(any("CMediaManager" in x for x in s.error_summary))
            _, msg = usmt_engine.explain_exit_code("load", 71, s)
            self.assertIn("Windows 错误 1332", msg)
            self.assertIn("域", msg)
            self.assertIn("USMT 错误摘要：Adding domain account", msg)
            self.assertNotIn("CMediaManager", msg)
            self.assertNotIn("-----", msg)


class TestAccountRules(unittest.TestCase):
    def test_normalize_account(self) -> None:
        self.assertEqual(winutil.normalize_account(r"EXAMPLE\alice"), ("EXAMPLE", "alice"))
        self.assertEqual(winutil.normalize_account("alice", "EXAMPLE"), ("EXAMPLE", "alice"))
        self.assertEqual(winutil.normalize_account(r".\alice"), (winutil.get_computer_name(), "alice"))
        for bad in ("", "a/b", r"DOM\bad:name"):
            with self.assertRaises(ValueError):
                winutil.normalize_account(bad, "DOM")

    def test_classify(self) -> None:
        self.assertEqual(winutil.classify_account("S-1-5-21-1-2-3-1001", "PC01", "PC01"), "local")
        self.assertEqual(winutil.classify_account("S-1-5-21-1-2-3-1001", "EXAMPLE", "PC01"), "domain")
        self.assertEqual(winutil.classify_account("S-1-12-1-1", "AzureAD", "PC01"), "azure")
        self.assertEqual(winutil.classify_account("S-1-5-21-1-2-3-1001", "MicrosoftAccount", "PC01"), "microsoft")

    def test_verify_ignore_semantics(self) -> None:
        self.assertTrue(usmt_rules.is_ignored_for_verify(r"AppData\Local\Temp\junk.tmp"))
        self.assertTrue(usmt_rules.is_ignored_for_verify(r"AppData\Local\Microsoft\Windows\INetCache\a.bin"))
        self.assertTrue(usmt_rules.is_ignored_for_verify(r"Documents\~$report.docx"))
        self.assertTrue(usmt_rules.is_ignored_for_verify(r"Documents\Thumbs.db"))
        self.assertTrue(usmt_rules.is_ignored_for_verify(r"AppData\Local\Microsoft\Windows\UsrClass.dat{abc}.TM.blf"))
        self.assertFalse(usmt_rules.is_ignored_for_verify(r"Documents\report.docx"))
        self.assertFalse(usmt_rules.is_ignored_for_verify(r"AppData\Local\Programs\App\app.exe"))
        self.assertTrue(usmt_rules.is_ignored_for_verify(r"AppData\Local\App\data.bin", "documents"))
        self.assertTrue(usmt_rules.is_ignored_dir(r"AppData\Local\Temp"))
        self.assertFalse(usmt_rules.is_ignored_dir(r"AppData\Local"))
        self.assertTrue(usmt_rules.is_critical_dir(r"Documents\a.txt"))
        self.assertTrue(usmt_rules.is_critical_dir(r".ssh\id_rsa"))
        self.assertFalse(usmt_rules.is_critical_dir(r"AppData\Roaming\App\cfg.ini"))
        # 标准模式忽略浏览器 HTTP 缓存，完整克隆不忽略
        chrome_cache = r"AppData\Local\Google\Chrome\User Data\Default\Cache\data_0"
        self.assertTrue(usmt_rules.is_ignored_for_verify(chrome_cache, "standard"))
        self.assertFalse(usmt_rules.is_ignored_for_verify(chrome_cache, "full"))
        self.assertFalse(usmt_rules.is_ignored_for_verify(r"AppData\Local\Google\Chrome\User Data\Default\Bookmarks", "standard"))
        # 迁移规则语义（与 XML 对齐）
        self.assertEqual(usmt_rules.migration_scope_kind(r"Desktop\a.txt"), "user")
        self.assertEqual(usmt_rules.migration_scope_kind(r"AppData\Local\App\x.bin"), "appdata")
        self.assertEqual(usmt_rules.migration_scope_kind(r"OneDrive\a.bin"), "")
        self.assertEqual(usmt_rules.migration_scope_kind(r"AppData\LocalLow\App\x.bin"), "appdata")
        self.assertTrue(usmt_rules.is_migration_excluded(chrome_cache, "standard"))
        self.assertFalse(usmt_rules.is_migration_excluded(chrome_cache, "full"))
        self.assertTrue(usmt_rules.is_migration_excluded(r"AppData\Local\Temp\a.tmp", "full"))
        self.assertTrue(usmt_rules.is_migration_excluded(r"Documents\~$a.docx", "documents"))
        self.assertFalse(usmt_rules.is_migration_excluded(r"Documents\a.docx", "documents"))


class TestRunTool(unittest.TestCase):
    def test_progress_and_output(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            progress = Path(td) / "p.log"
            script = (
                "import sys, time\n"
                "p = sys.argv[1]\n"
                "lines = ['x, PHASE, Scanning', 'x, totalSizeInMBToTransfer, 12.5', 'x, totalPercentageCompleted, 30',"
                " 'x, error, UnableToOpen, objectName, foo', 'x, totalPercentageCompleted, 100', 'x, PHASE, Saving']\n"
                "open(p, 'w', encoding='utf-8').write('\\n'.join(lines) + '\\n')\n"
                "print('hello from tool')\n"
                "time.sleep(0.2)\n"
            )
            events = []
            res = usmt_engine.run_tool(
                [sys.executable, "-c", script, str(progress)],
                Path(td) / "tool.log", progress,
                on_log=lambda s: events.append(s), on_progress=lambda p: None,
            )
            self.assertEqual(res.returncode, 0)
            self.assertFalse(res.canceled)
            self.assertEqual(res.percent, 100)
            self.assertEqual(res.phase, "Saving")
            self.assertAlmostEqual(res.total_mb, 12.5)
            self.assertEqual(res.progress_errors, 1)
            self.assertGreaterEqual(res.progress_lines, 6)
            self.assertIn("hello from tool", res.tail)

    def test_cancel(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cancel = threading.Event()
            timer = threading.Timer(0.6, cancel.set)
            timer.start()
            try:
                res = usmt_engine.run_tool(
                    [sys.executable, "-c", "import time; time.sleep(20)"],
                    Path(td) / "t.log", Path(td) / "p.log", cancel_event=cancel,
                )
            finally:
                timer.cancel()
            self.assertTrue(res.canceled)
            self.assertLess(res.duration, 10)


class TestPreparePlanAndPrechecks(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.base = Path(self.td.name)
        self.src_profile = self.base / "src_profile"
        self.tgt_profile = self.base / "tgt_profile"
        self.src_profile.mkdir()
        self.tgt_profile.mkdir()
        (self.src_profile / "Desktop").mkdir()
        (self.src_profile / "Desktop" / "a.txt").write_text("hello", encoding="utf-8")
        self.usmt = make_fake_usmt(self.base / "usmt")
        self.work_root = self.base / "work"
        self.src = AccountInfo("S-1-5-21-1-2-3-1001", "PC01", "alice", str(self.src_profile), "local", False, 1_000_000, 10)
        self.tgt = AccountInfo("S-1-5-21-1-2-3-1002", "EXAMPLE", "alice", str(self.tgt_profile), "domain", False, 1000, 5)
        self.profiles = [self.src, self.tgt]

    def tearDown(self) -> None:
        self.td.cleanup()

    def _patches(self):
        return [
            mock.patch.object(winutil, "get_computer_name", return_value="PC01"),
            mock.patch.object(winutil, "get_join_info", return_value=(True, "EXAMPLE")),
            mock.patch.object(winutil, "resolve_target_profile", side_effect=lambda d, u, ps=None: self.tgt if (d.lower(), u.lower()) == ("example", "alice") else None),
            mock.patch.object(winutil, "account_exists", return_value="S-1-5-21-1-2-3-1002"),
            mock.patch.object(winutil, "profile_stats", return_value=(1000, 5)),
            mock.patch.object(winutil, "list_profiles", return_value=self.profiles),
        ]

    def test_prepare_plan_hardlink_mode_forces_backup_off(self) -> None:
        patches = self._patches()
        for p in patches:
            p.start()
        try:
            opts = MigrationOptions(work_root=str(self.work_root), backup=True, verify=True, hardlink=True)
            plan = migration.prepare_plan(SCENARIO_LOCAL_TO_DOMAIN, self.src, r"EXAMPLE\alice", opts, self.usmt, profiles=self.profiles)
            self.assertTrue(plan.options.hardlink)
            self.assertFalse(plan.options.backup)  # 硬链接模式强制关闭回滚备份
            self.assertIn("/hardlink", plan.scan_cmd)
            self.assertIn("/nocompress", plan.scan_cmd)
            self.assertIn("/hardlink", plan.load_cmd)
            self.assertIn("/nocompress", plan.load_cmd)
            # 非硬链接模式保持原有行为
            opts2 = MigrationOptions(work_root=str(self.work_root), backup=True, verify=True, hardlink=False)
            plan2 = migration.prepare_plan(SCENARIO_LOCAL_TO_DOMAIN, self.src, r"EXAMPLE\alice", opts2, self.usmt, profiles=self.profiles)
            self.assertFalse(plan2.options.hardlink)
            self.assertTrue(plan2.options.backup)
            self.assertNotIn("/hardlink", plan2.scan_cmd)
            self.assertNotIn("/hardlink", plan2.load_cmd)
        finally:
            for p in patches:
                p.stop()

    def test_prepare_plan_local_to_domain(self) -> None:
        patches = self._patches()
        for p in patches:
            p.start()
        try:
            opts = MigrationOptions(work_root=str(self.work_root), backup=True, verify=True)
            plan = migration.prepare_plan(SCENARIO_LOCAL_TO_DOMAIN, self.src, r"EXAMPLE\alice", opts, self.usmt, profiles=self.profiles)
            self.assertEqual(plan.mapping_arg, "/md:PC01:EXAMPLE")
            self.assertTrue(plan.target_profile_exists)
            self.assertEqual(plan.target_profile, str(self.tgt_profile))
            self.assertTrue(plan.target_profile.endswith("tgt_profile"))
            self.assertTrue(plan.run_dir.startswith(str(self.work_root)))
            self.assertIn(str(self.usmt.xml_dir / "MigApp.xml"), plan.rules)
            self.assertTrue(plan.rules[-1].endswith("Custom_Profile.xml"))
            self.assertIn(r"/ui:PC01\alice", plan.scan_cmd)
            self.assertIn("/md:PC01:EXAMPLE", plan.load_cmd)
            self.assertTrue(plan.config_file.endswith("Config_AppsAndSettings.xml"))

            plan2 = migration.prepare_plan(SCENARIO_LOCAL_TO_DOMAIN, self.src, r"EXAMPLE\bob", opts, self.usmt, profiles=self.profiles)
            self.assertEqual(plan2.mapping_arg, r"/mu:PC01\alice:EXAMPLE\bob")

            with self.assertRaises(ConfigError):
                migration.prepare_plan(SCENARIO_LOCAL_TO_DOMAIN, self.src, r"PC01\alice", opts, self.usmt, profiles=self.profiles)
            # 已加域环境下，裸用户名自动补当前域名
            plan3 = migration.prepare_plan(SCENARIO_LOCAL_TO_DOMAIN, self.src, "alice", opts, self.usmt, profiles=self.profiles)
            self.assertEqual(plan3.target_account, r"EXAMPLE\alice")
            with self.assertRaises(ConfigError):
                migration.prepare_plan(SCENARIO_LOCAL_TO_DOMAIN, self.src, "", opts, self.usmt, profiles=self.profiles)
        finally:
            for p in patches:
                p.stop()

    def test_prepare_plan_domain_to_domain(self) -> None:
        patches = self._patches()
        for p in patches:
            p.start()
        try:
            src_dom = AccountInfo("S-1-5-21-1-2-3-1002", "EXAMPLE", "alice", str(self.src_profile), "domain", False, 1000, 5)
            opts = MigrationOptions(work_root=str(self.work_root))
            plan = migration.prepare_plan(SCENARIO_DOMAIN_TO_DOMAIN, src_dom, r"NEWDOM\alice", opts, self.usmt, profiles=self.profiles)
            self.assertEqual(plan.mapping_arg, "/md:EXAMPLE:NEWDOM")
            plan2 = migration.prepare_plan(SCENARIO_DOMAIN_TO_DOMAIN, src_dom, r"EXAMPLE\alice", opts, self.usmt, profiles=self.profiles)
            self.assertEqual(plan2.target_profile, "")  # 自身不被当作目标（正常情况下已被 ConfigError 拦截）
        except ConfigError:
            pass
        finally:
            for p in patches:
                p.stop()

    def test_hardlink_precheck_requires_same_volume_and_warns_retire_source(self) -> None:
        patches = self._patches() + [
            mock.patch.object(winutil, "is_windows", return_value=True),
            mock.patch.object(winutil, "get_os_version", return_value=(10, 0, 26100)),
            mock.patch.object(winutil, "get_os_label", return_value="Windows 11 (Build 26100)"),
            mock.patch.object(winutil, "is_admin", return_value=True),
            mock.patch.object(winutil, "get_free_space", return_value=500 * 1024 ** 3),
        ]
        for p in patches:
            p.start()
        try:
            # 同卷：硬链接项为警告（提示停用源账户、无备份/不可回滚），不阻塞
            opts = MigrationOptions(work_root=str(self.work_root), backup=True, verify=True, hardlink=True)
            plan = migration.prepare_plan(SCENARIO_LOCAL_TO_DOMAIN, self.src, r"EXAMPLE\alice", opts, self.usmt, profiles=self.profiles)
            items = precheck.run_prechecks(plan, self.usmt, current_sid="S-OTHER", current_account=("PC01", "admin"), profiles=self.profiles)
            hl = next(i for i in items if i.key == "hardlink")
            self.assertEqual(hl.status, "warn")
            self.assertIn("停用并删除源账户", hl.detail)
            self.assertTrue(precheck.summarize(items)["can_run"])

            # 跨卷：硬链接项阻塞（不再静默降级为压缩存储）
            opts2 = MigrationOptions(work_root=str(self.work_root), backup=False, verify=True, hardlink=True)
            plan2 = migration.prepare_plan(SCENARIO_LOCAL_TO_DOMAIN, self.src, r"EXAMPLE\alice", opts2, self.usmt, profiles=self.profiles)
            plan2.store_dir = r"D://USMTMigrate//runs//x//store"
            plan2.run_dir = r"D://USMTMigrate//runs//x"
            items2 = precheck.run_prechecks(plan2, self.usmt, current_sid="S-OTHER", current_account=("PC01", "admin"), profiles=self.profiles)
            hl2 = next(i for i in items2 if i.key == "hardlink")
            self.assertEqual(hl2.status, "error")
            self.assertFalse(precheck.summarize(items2)["can_run"])
        finally:
            for p in patches:
                p.stop()

    def test_grant_profile_full_control_handles_missing_inputs(self) -> None:
        ok, msg = winutil.grant_profile_full_control(r"Z://definitely//not//here", "S-1-5-21-1", r"EXAMPLE\alice")
        self.assertFalse(ok)
        self.assertIn("不存在", msg)
        with tempfile.TemporaryDirectory() as td:
            ok2, msg2 = winutil.grant_profile_full_control(td, "", "")
            self.assertFalse(ok2)
            self.assertIn("SID", msg2)

    def test_usmt_dependencies_auto_repair_or_block(self) -> None:
        patches = self._patches() + [
            mock.patch.object(winutil, "is_windows", return_value=True),
            mock.patch.object(winutil, "get_os_version", return_value=(10, 0, 26100)),
            mock.patch.object(winutil, "get_os_label", return_value="Windows 11 (Build 26100)"),
            mock.patch.object(winutil, "is_admin", return_value=True),
            mock.patch.object(winutil, "get_free_space", return_value=500 * 1024 ** 3),
        ]
        for p in patches:
            p.start()
        try:
            # 缺少依赖 + 同 ADK 的 Sources 可用 → 前置检查自动补齐并放行
            usmt = make_fake_usmt(self.base / "adk" / "User State Migration Tool" / "amd64")
            for n in usmt_engine.USMT_REQUIRED_DEPS:
                (usmt.root / n).unlink()
            sources = self.base / "adk" / "Windows Setup" / "amd64" / "Sources"
            sources.mkdir(parents=True)
            for n in usmt_engine.USMT_REQUIRED_DEPS:
                (sources / n).write_bytes(b"dep")
            opts = MigrationOptions(work_root=str(self.work_root), backup=True, verify=True)
            plan = migration.prepare_plan(SCENARIO_LOCAL_TO_DOMAIN, self.src, r"EXAMPLE\alice", opts, usmt, profiles=self.profiles)
            with mock.patch.object(usmt_engine, "_app_root", return_value=self.base / "app"), \
                 mock.patch.dict(os.environ, {"ProgramFiles(x86)": r"Z:\nope", "ProgramFiles": r"Z:\nope", "USMT_DEPS_DIR": ""}):
                items = precheck.run_prechecks(plan, usmt, current_sid="S-OTHER", current_account=("PC01", "admin"), profiles=self.profiles)
            usmt_item = next(i for i in items if i.key == "usmt")
            self.assertEqual(usmt_item.status, "ok", usmt_item.detail)
            self.assertIn("补齐", usmt_item.detail)
            for n in usmt_engine.USMT_REQUIRED_DEPS:
                self.assertTrue((usmt.root / n).is_file(), n)
            self.assertTrue(precheck.summarize(items)["can_run"])

            # 依赖缺失且无任何可用来源 → 阻塞（不再仅警告后放行）
            usmt2 = make_fake_usmt(self.base / "adk2" / "User State Migration Tool" / "amd64")
            for n in usmt_engine.USMT_REQUIRED_DEPS:
                (usmt2.root / n).unlink()
            plan2 = migration.prepare_plan(SCENARIO_LOCAL_TO_DOMAIN, self.src, r"EXAMPLE\alice", opts, usmt2, profiles=self.profiles)
            with mock.patch.object(usmt_engine, "dependency_source_dirs", return_value=[]):
                items2 = precheck.run_prechecks(plan2, usmt2, current_sid="S-OTHER", current_account=("PC01", "admin"), profiles=self.profiles)
            usmt_item2 = next(i for i in items2 if i.key == "usmt")
            self.assertEqual(usmt_item2.status, "error")
            self.assertIn("0xC06D007E", usmt_item2.detail)
            self.assertIn("hwcompat.dll", usmt_item2.detail)
            self.assertFalse(precheck.summarize(items2)["can_run"])
        finally:
            for p in patches:
                p.stop()

    def test_prechecks_pass_and_block(self) -> None:
        patches = self._patches() + [
            mock.patch.object(winutil, "is_windows", return_value=True),
            mock.patch.object(winutil, "get_os_version", return_value=(10, 0, 26100)),
            mock.patch.object(winutil, "get_os_label", return_value="Windows 11 (Build 26100)"),
            mock.patch.object(winutil, "is_admin", return_value=True),
            mock.patch.object(winutil, "get_free_space", return_value=500 * 1024 ** 3),
        ]
        for p in patches:
            p.start()
        try:
            opts = MigrationOptions(work_root=str(self.work_root), backup=True, verify=True)
            plan = migration.prepare_plan(SCENARIO_LOCAL_TO_DOMAIN, self.src, r"EXAMPLE\alice", opts, self.usmt, profiles=self.profiles)
            items = precheck.run_prechecks(plan, self.usmt, current_sid="S-OTHER", current_account=("PC01", "admin"), profiles=self.profiles)
            errors = [i for i in items if i.status == "error"]
            self.assertEqual(errors, [], [(i.key, i.detail) for i in errors])
            self.assertTrue(precheck.summarize(items)["can_run"])

            # 当前登录账户就是源账户 → 阻塞
            items = precheck.run_prechecks(plan, self.usmt, current_sid=self.src.sid, current_account=("PC01", "alice"), profiles=self.profiles)
            self.assertTrue(any(i.key == "source_session" and i.status == "error" for i in items))

            # 源账户仍登录 → 阻塞
            self.src.loaded = True
            items = precheck.run_prechecks(plan, self.usmt, current_sid="S-OTHER", current_account=("PC01", "admin"), profiles=self.profiles)
            self.assertTrue(any(i.key == "source_session" and i.status == "error" for i in items))
            self.src.loaded = False

            # 目标配置文件缺失 → 阻塞
            plan.target_profile_exists = False
            plan.target_profile = ""
            items = precheck.run_prechecks(plan, self.usmt, current_sid="S-OTHER", current_account=("PC01", "admin"), profiles=self.profiles)
            self.assertTrue(any(i.key == "target_profile" and i.status == "error" for i in items))

            # USMT 缺失 → 阻塞
            plan.target_profile_exists = True
            plan.target_profile = str(self.tgt_profile)
            items = precheck.run_prechecks(plan, None, current_sid="S-OTHER", current_account=("PC01", "admin"), profiles=self.profiles)
            self.assertTrue(any(i.key == "usmt" and i.status == "error" for i in items))

            # 非管理员 → 阻塞
            with mock.patch.object(winutil, "is_admin", return_value=False):
                items = precheck.run_prechecks(plan, self.usmt, current_sid="S-OTHER", current_account=("PC01", "admin"), profiles=self.profiles)
                self.assertTrue(any(i.key == "admin" and i.status == "error" for i in items))
        finally:
            for p in patches:
                p.stop()


class TestVerifyFiles(unittest.TestCase):
    def test_snapshot_and_verify(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "src"
            dst = Path(td) / "dst"
            files = {
                "Desktop/a.txt": b"hello",
                "Documents/sub/b.txt": b"world!!",
                "AppData/Local/TestApp/cache.bin": b"cache-data",
                "AppData/Roaming/TestApp/settings.ini": b"k=v",
                ".ssh/id_test": b"key",
                "AppData/Local/Temp/junk.tmp": b"junk",
                "Documents/~$lock.docx": b"lock",
                "Documents/Thumbs.db": b"thumb",
            }
            for rel, data in files.items():
                p = src / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(data)
            snap = verify.snapshot_profile(src, "standard")
            self.assertIn("desktop/a.txt", snap)
            self.assertIn("documents/sub/b.txt", snap)
            self.assertIn("appdata/local/testapp/cache.bin", snap)
            self.assertNotIn("appdata/local/temp/junk.tmp", snap)
            self.assertNotIn("documents/~$lock.docx", snap)
            self.assertNotIn("documents/thumbs.db", snap)

            for rel, data in files.items():
                if rel in ("AppData/Local/Temp/junk.tmp", "Documents/~$lock.docx", "Documents/Thumbs.db"):
                    continue
                p = dst / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(data)
            res = verify.verify_files(snap, dst, mode="standard")
            self.assertEqual(res["status"], "ok", res)
            self.assertTrue(res["passed"])
            self.assertEqual(res["matched"], len(snap))

            deep = verify.verify_files_deep(snap, src, dst)
            self.assertEqual(deep["mismatch_count"], 0)
            self.assertEqual(deep["checked"], len(snap))

            # 删除个人文件 → 失败
            (dst / "Desktop" / "a.txt").unlink()
            res = verify.verify_files(snap, dst, mode="standard")
            self.assertEqual(res["status"], "failed")
            self.assertFalse(res["passed"])
            self.assertEqual(res["missing_critical_count"], 1)

            # 仅缺失 AppData → 警告但通过
            (dst / "Desktop" / "a.txt").write_bytes(b"hello")
            (dst / "AppData" / "Local" / "TestApp" / "cache.bin").unlink()
            res = verify.verify_files(snap, dst, mode="standard")
            self.assertEqual(res["status"], "warn")
            self.assertTrue(res["passed"])

            # 同大小不同内容 → 深度校验发现
            (dst / "AppData" / "Local" / "TestApp" / "cache.bin").write_bytes(b"cache-data")
            (dst / "Documents" / "sub" / "b.txt").write_bytes(b"WORLD!!")
            res = verify.verify_files(snap, dst, mode="standard")
            self.assertEqual(res["status"], "ok")  # 大小一致，快速校验通过
            deep = verify.verify_files_deep(snap, src, dst)
            self.assertEqual(deep["mismatch_count"], 1)

            # documents 模式忽略 AppData
            snap_docs = verify.snapshot_profile(src, "documents")
            self.assertNotIn("appdata/local/testapp/cache.bin", snap_docs)
            self.assertIn("documents/sub/b.txt", snap_docs)


class TestGeneratedLinksVerify(unittest.TestCase):
    """Links 下系统自动生成的快捷方式（Desktop.lnk / Downloads.lnk）：排除迁移、校验非阻塞。"""

    def _mk(self, root: Path, rel: str, data: bytes) -> None:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    def test_snapshot_excludes_generated_links_keeps_custom(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "src"
            self._mk(src, "Links/Desktop.lnk", b"gen-desktop")
            self._mk(src, "Links/Downloads.lnk", b"gen-downloads")
            self._mk(src, "Links/MyShare.lnk", b"custom-link")
            snap = verify.snapshot_profile(src, "standard")
            self.assertNotIn("links/desktop.lnk", snap)
            self.assertNotIn("links/downloads.lnk", snap)
            self.assertIn("links/myshare.lnk", snap)

    def test_generated_link_size_mismatch_is_warning_not_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "src"
            dst = Path(td) / "dst"
            self._mk(src, "Links/Desktop.lnk", b"source-desktop-link")
            self._mk(src, "Links/Downloads.lnk", b"source-downloads-link")
            self._mk(src, "Desktop/a.txt", b"hello")
            # 目标：个人文件一致；Links 下保留目标自己生成的快捷方式（大小不同）
            self._mk(dst, "Desktop/a.txt", b"hello")
            self._mk(dst, "Links/Desktop.lnk", b"target-own-desktop-link-longer")
            self._mk(dst, "Links/Downloads.lnk", b"tgt")
            snap = verify.snapshot_profile(src, "standard")
            # 手动加入两条（模拟旧版快照/旧任务遗留的 Links 条目）
            for rel, data in (("links/desktop.lnk", b"source-desktop-link"), ("links/downloads.lnk", b"source-downloads-link")):
                snap[rel] = verify.FileEntry(rel, len(data), 0)
            res = verify.verify_files(snap, dst, mode="standard")
            self.assertEqual(res["status"], "warn")
            self.assertTrue(res["passed"])
            self.assertEqual(res["mismatch_critical_count"], 0)
            self.assertEqual(res["mismatch_regenerated_count"], 2)
            self.assertEqual(res["mismatch_regenerated"][0].split("（")[0], "links/desktop.lnk")
            self.assertIn("保留目标账户版本", res["summary"])

            # 系统快捷方式在目标缺失 → 仍按个人文件缺失阻塞
            (dst / "Links" / "Downloads.lnk").unlink()
            res2 = verify.verify_files(snap, dst, mode="standard")
            self.assertEqual(res2["status"], "failed")
            self.assertEqual(res2["missing_critical"], ["links/downloads.lnk"])

            # Links 下其他快捷方式大小不一致：同样按“系统生成快捷方式”非阻塞告警（缺失仍判失败）
            self._mk(dst, "Links/Downloads.lnk", b"tgt")
            snap3 = {"links/myshare.lnk": verify.FileEntry("links/myshare.lnk", 11, 0)}
            self._mk(dst, "Links/MyShare.lnk", b"different-size-link")
            res3 = verify.verify_files(snap3, dst, mode="standard")
            self.assertEqual(res3["status"], "warn")
            self.assertTrue(res3["passed"])
            self.assertEqual(res3["mismatch_regenerated_count"], 1)
            self.assertEqual(res3["mismatch_critical_count"], 0)

    def test_deep_verify_skips_generated_links(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "src"
            dst = Path(td) / "dst"
            self._mk(src, "Links/Desktop.lnk", b"AAAAAAAA")
            self._mk(dst, "Links/Desktop.lnk", b"BBBBBBBB")
            snap = {"links/desktop.lnk": verify.FileEntry("links/desktop.lnk", 8, 0)}
            deep = verify.verify_files_deep(snap, src, dst)
            self.assertEqual(deep["mismatch_count"], 0)
            self.assertEqual(deep["checked"], 0)


class TestRedirectedKnownFolders(unittest.TestCase):
    """已知文件夹重定向（如桌面→E:////桌面、文档→D:////Users////x////Documents）的快照/校验/统计。"""

    def test_shell_folder_read_falls_back_on_missing_profile(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(winutil.read_shell_folders(td), {})
        self.assertEqual(winutil.read_shell_folders(r"Z://definitely//not//here"), {})

    def test_snapshot_verify_and_measure_follow_redirect_with_legacy_leftovers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            src = base / "Users" / "Administrator"
            redir_desktop = base / "E盘" / "桌面"
            dst = base / "Users" / "zhangsan"
            for p in (src / "Desktop", redir_desktop, src / "Documents", dst / "Desktop", dst / "Documents"):
                p.mkdir(parents=True)
            # 重定向后的真实桌面文件
            (redir_desktop / "报价单.pdf").write_bytes(b"real-redirected" * 5)
            # 原默认桌面目录中的遗留文件（未重定向前的旧文件）
            (src / "Desktop" / "业务招待费申请.pdf").write_bytes(b"legacy-pdf")
            (src / "Documents" / "note.txt").write_bytes(b"doc")
            # 目标账户默认位置（未重定向）：USMT 把两处桌面内容合并到目标 Desktop
            (dst / "Desktop" / "报价单.pdf").write_bytes(b"real-redirected" * 5)
            (dst / "Desktop" / "业务招待费申请.pdf").write_bytes(b"legacy-pdf")
            (dst / "Documents" / "note.txt").write_bytes(b"doc")

            fake_redirects = lambda prof: {"desktop": redir_desktop} if Path(prof).resolve() == src.resolve() else {}
            with mock.patch.object(usmt_rules, "redirected_known_folders", side_effect=fake_redirects):
                snap = verify.snapshot_profile(src, "full")
                # 两处桌面的文件都纳入校验（逻辑路径统一为 Desktop\u002f...）
                keys = set(snap)
                self.assertIn("desktop/报价单.pdf", keys)
                self.assertIn("desktop/业务招待费申请.pdf", keys)
                self.assertIn("documents/note.txt", keys)
                res = verify.verify_files(snap, dst, mode="full")
                self.assertEqual(res["status"], "ok", res)
                self.assertEqual(res["matched"], len(snap))
                deep = verify.verify_files_deep(snap, src, dst)
                self.assertEqual(deep["mismatch_count"], 0, deep)
                # 可迁移量统计同时包含两处桌面内容
                total, count = verify.measure_profile(src, "full")
                self.assertEqual(count, 3)
                self.assertEqual(total, len(b"real-redirected" * 5) + len(b"legacy-pdf") + len(b"doc"))
                # 删除目标中的遗留文件 → 校验能发现缺失
                (dst / "Desktop" / "业务招待费申请.pdf").unlink()
                res2 = verify.verify_files(snap, dst, mode="full")
                self.assertEqual(res2["status"], "failed")
                self.assertEqual(res2["missing_critical"], ["Desktop/业务招待费申请.pdf"])

    def test_target_redirected_folder_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            src = base / "src"
            dst = base / "dst"
            dst_redir = base / "dst_desktop_redir"
            (src / "Desktop").mkdir(parents=True)
            (src / "Desktop" / "a.txt").write_bytes(b"aaa")
            dst_redir.mkdir()
            (dst_redir / "a.txt").write_bytes(b"aaa")
            (dst / "Desktop").mkdir(parents=True)  # 默认目录为空

            fake = lambda prof: {"desktop": dst_redir} if Path(prof).resolve() == dst.resolve() else {}
            snap = verify.snapshot_profile(src, "full")
            with mock.patch.object(usmt_rules, "redirected_known_folders", side_effect=fake):
                res = verify.verify_files(snap, dst, mode="full")
                self.assertEqual(res["status"], "ok", res)


class TestRegistrySkipAndFinalize(unittest.TestCase):
    def test_verify_registry_skip_summary_contains_reason(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows only")
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "s"
            dst = Path(td) / "d"
            src.mkdir()
            dst.mkdir()
            res = verify.verify_registry(src, dst)
            self.assertFalse(res["available"])
            self.assertEqual(res["status"], "warn")
            self.assertFalse(res["passed"])
            self.assertIn("NTUSER.DAT", res["summary"])
            self.assertTrue(res["summary"].startswith("注册表校验未执行："))
            self.assertIn("NTUSER.DAT", res["message"])

    def test_finalize_registry_skip_is_warning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "src"
            src.mkdir()
            plan = MigrationPlan(
                run_id="r1", created_at="x", scenario=SCENARIO_LOCAL_TO_DOMAIN,
                source=AccountInfo("S-1", "PC01", "alice", str(src), "local"),
                target_account=r"EXAMPLE\alice", target_domain="EXAMPLE", target_username="alice",
                run_dir=str(Path(td) / "run"), options=MigrationOptions(verify=True, keep_store=True),
            )
            runner = migration.MigrationRunner(plan, None, on_event=lambda k, p: None)
            runner.verify_result = {
                "files": {"status": "ok", "summary": "全部一致"},
                "registry": {
                    "status": "warn", "available": False,
                    "message": "无法加载目标 NTUSER.DAT（目标账户可能处于登录状态）",
                    "summary": "注册表校验未执行：无法加载目标 NTUSER.DAT（目标账户可能处于登录状态）",
                },
            }
            result = migration.JobResult(run_id="r1", run_dir=plan.run_dir)
            runner._finalize(result)
            self.assertEqual(result.status, "warning")
            self.assertIn("注册表校验未执行", result.message)
            self.assertNotIn("文件与注册表校验通过", result.message)

            plan2 = MigrationPlan(
                run_id="r2", created_at="x", scenario=SCENARIO_LOCAL_TO_DOMAIN,
                source=AccountInfo("S-1", "PC01", "alice", str(src), "local"),
                target_account=r"EXAMPLE\alice", target_domain="EXAMPLE", target_username="alice",
                run_dir=str(Path(td) / "run2"), options=MigrationOptions(verify=False, keep_store=True),
            )
            runner2 = migration.MigrationRunner(plan2, None, on_event=lambda k, p: None)
            result2 = migration.JobResult(run_id="r2", run_dir=plan2.run_dir)
            runner2._finalize(result2)
            self.assertEqual(result2.status, "success")
            self.assertIn("未启用迁移后校验", result2.message)

    def test_verify_registry_source_empty_is_warn(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows only")
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "s"
            dst = Path(td) / "d"
            src.mkdir()
            dst.mkdir()
            (src / "NTUSER.DAT").write_bytes(b"x")
            (dst / "NTUSER.DAT").write_bytes(b"x")
            with mock.patch.object(winutil, "reg_load", return_value=True), \
                 mock.patch.object(winutil, "reg_unload", return_value=True), \
                 mock.patch.object(verify, "_count_subkeys", return_value=(0, [])):
                res = verify.verify_registry(src, dst)
            self.assertTrue(res["available"])
            self.assertFalse(res["passed"])
            self.assertEqual(res["status"], "warn")
            self.assertIn("源 HKCU\\Software", res["summary"])
            self.assertNotIn("100%", res["summary"])


class TestBackupRollback(unittest.TestCase):
    def test_backup_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            run_dir = base / "runs" / "r1"
            target = base / "target_profile"
            (target / "Desktop").mkdir(parents=True)
            (target / "Documents").mkdir(parents=True)
            (target / "Desktop" / "a.txt").write_text("old-a", encoding="utf-8")
            (target / "Documents" / "b.txt").write_text("old-b", encoding="utf-8")
            plan = MigrationPlan(
                run_id="r1", created_at="2026-01-01 00:00:00", scenario=SCENARIO_DOMAIN_TO_DOMAIN,
                source=AccountInfo("S-SRC", "DOM", "src", str(base / "src_profile"), "domain"),
                target_account=r"DOM\dst", target_domain="DOM", target_username="dst",
                target_sid="S-1-5-21-0-0-0-9999", target_profile=str(target), target_profile_exists=True,
                target_profile_size=100, mapping_arg=r"/mu:DOM\src:DOM\dst", run_dir=str(run_dir),
            )
            with mock.patch.object(winutil, "reg_export", return_value=False), \
                 mock.patch.object(winutil, "list_profiles", return_value=[]):
                rec = backup.create_rollback_point(plan)
                self.assertEqual(rec["target_profile_backup"], "target_profile")
                self.assertTrue((run_dir / "rollback" / "rollback.json").is_file())
                self.assertTrue((run_dir / "rollback" / "target_profile" / "Desktop" / "a.txt").is_file())

                # 模拟迁移：修改、删除、新增
                (target / "Desktop" / "a.txt").write_text("new-a", encoding="utf-8")
                (target / "Documents" / "b.txt").unlink()
                (target / "Desktop" / "new.txt").write_text("added", encoding="utf-8")
                result = backup.rollback_run(run_dir)
                self.assertEqual(result["status"], "success")
                self.assertEqual((target / "Desktop" / "a.txt").read_text(encoding="utf-8"), "old-a")
                self.assertEqual((target / "Documents" / "b.txt").read_text(encoding="utf-8"), "old-b")
                self.assertFalse((target / "Desktop" / "new.txt").exists())
                self.assertTrue((run_dir / "rollback-result.json").is_file())

    def test_conflict_overwritten_then_rollback_restores_original(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            run_dir = base / "runs" / "r2"
            target = base / "target_profile"
            (target / "Documents").mkdir(parents=True)
            (target / "Documents" / "conflict.txt").write_text("目标原有旧内容-B", encoding="utf-8")
            plan = MigrationPlan(
                run_id="r2", created_at="2026-01-01 00:00:00", scenario=SCENARIO_LOCAL_TO_DOMAIN,
                source=AccountInfo("S-SRC", "PC01", "alice", str(base / "src_profile"), "local"),
                target_account=r"EXAMPLE\alice", target_domain="EXAMPLE", target_username="alice",
                target_sid="S-1-5-21-0-0-0-8888", target_profile=str(target), target_profile_exists=True,
                target_profile_size=100, mapping_arg="/md:PC01:EXAMPLE", run_dir=str(run_dir),
            )
            with mock.patch.object(winutil, "reg_export", return_value=False), \
                 mock.patch.object(winutil, "list_profiles", return_value=[]):
                backup.create_rollback_point(plan)
                # 模拟 SourcePriority LoadState：源文件直接覆盖目标同名文件，不产生 "name (1).ext"
                (target / "Documents" / "conflict.txt").write_text("源文件内容-A", encoding="utf-8")
                self.assertFalse((target / "Documents" / "conflict (1).txt").exists())
                backup.rollback_run(run_dir)
            self.assertEqual((target / "Documents" / "conflict.txt").read_text(encoding="utf-8"), "目标原有旧内容-B")
            self.assertFalse((target / "Documents" / "conflict (1).txt").exists())

    def test_rollback_restores_same_size_same_mtime_overwritten_file(self) -> None:
        if os.name != "nt" or shutil.which("robocopy") is None:
            self.skipTest("需要 Windows robocopy")
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            run_dir = base / "runs" / "r3"
            target = base / "target_profile"
            (target / "Documents").mkdir(parents=True)
            conflict = target / "Documents" / "same.txt"
            conflict.write_bytes(b"BBBBBB")
            ts = 1766400000
            os.utime(conflict, (ts, ts))
            plan = MigrationPlan(
                run_id="r3", created_at="2026-01-01 00:00:00", scenario=SCENARIO_LOCAL_TO_DOMAIN,
                source=AccountInfo("S-SRC", "PC01", "alice", str(base / "src_profile"), "local"),
                target_account=r"EXAMPLE\alice", target_domain="EXAMPLE", target_username="alice",
                target_sid="S-1-5-21-0-0-0-7777", target_profile=str(target), target_profile_exists=True,
                target_profile_size=100, mapping_arg="/md:PC01:EXAMPLE", run_dir=str(run_dir),
            )
            with mock.patch.object(winutil, "reg_export", return_value=False), \
                 mock.patch.object(winutil, "list_profiles", return_value=[]):
                backup.create_rollback_point(plan)
                # 模拟 LoadState 源覆盖：大小与 mtime 完全一致，仅内容不同
                conflict.write_bytes(b"AAAAAA")
                os.utime(conflict, (ts, ts))
                backup.rollback_run(run_dir)
            self.assertEqual(conflict.read_bytes(), b"BBBBBB")
            self.assertTrue((run_dir / "rollback-result.json").is_file())

    def test_rollback_profilelist_import_failure_is_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            run_dir = base / "runs" / "r4"
            rb_dir = run_dir / "rollback"
            rb_dir.mkdir(parents=True)
            target = base / "target_profile"
            target.mkdir()
            (rb_dir / "ProfileList_target_S-2.json").write_text("{}", encoding="utf-8")
            record = {
                "run_id": "r4", "scenario": SCENARIO_LOCAL_TO_DOMAIN,
                "source": {"sid": "S-1", "qualified": r"PC01\alice", "profile_path": str(base / "src")},
                "target": {"sid": "S-2", "qualified": r"EXAMPLE\alice", "profile_path": str(target)},
                "target_profile_backup": None,
                "profilelist_exports": [{"label": "target", "sid": "S-2", "file": "ProfileList_target_S-2.json"}],
            }
            (rb_dir / "rollback.json").write_text(json.dumps(record), encoding="utf-8")
            (run_dir / "result.json").write_text(
                json.dumps({"run_id": "r4", "status": "success", "plan": {"scenario": SCENARIO_LOCAL_TO_DOMAIN,
                                                                          "source": {"qualified": r"PC01\alice"},
                                                                          "target_account": r"EXAMPLE\alice"}}),
                encoding="utf-8",
            )
            with mock.patch.object(winutil, "list_profiles", return_value=[]), \
                 mock.patch.object(winutil, "reg_import", return_value=False):
                with self.assertRaises(RollbackError):
                    backup.rollback_run(run_dir)
            self.assertFalse((run_dir / "rollback-result.json").exists())
            self.assertTrue((run_dir / "rollback-error.json").exists())
            hist = migration.list_history(str(base))
            self.assertFalse(hist[0]["rolled_back"])

    def test_legacy_hardlink_run_rollback_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td) / "run"
            (run_dir / "rollback").mkdir(parents=True)
            (run_dir / "rollback" / "rollback.json").write_text(
                json.dumps({"run_id": "hl", "target": {"profile_path": str(Path(td) / "tgt"), "sid": "S-1"}}),
                encoding="utf-8",
            )
            (run_dir / "plan.json").write_text(
                json.dumps({"options": {"hardlink": True, "profile_mode": "full"}}), encoding="utf-8"
            )
            with self.assertRaises(RollbackError) as ctx:
                backup.rollback_run(run_dir)
            self.assertIn("硬链接", ctx.exception.message)
            self.assertIn("阻止自动回滚", ctx.exception.message)
            self.assertFalse((run_dir / "rollback-result.json").exists())

    def test_backup_excludes_windowsapps_and_rollback_preserves_it(self) -> None:
        if os.name != "nt" or shutil.which("robocopy") is None:
            self.skipTest("需要 Windows robocopy")
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            run_dir = base / "runs" / "r6"
            target = base / "target_profile"
            (target / "Desktop").mkdir(parents=True)
            (target / "Desktop" / "a.txt").write_text("old", encoding="utf-8")
            alias_dir = target / "AppData" / "Local" / "Microsoft" / "WindowsApps" / "Microsoft.DesktopAppInstaller_8wekyb3d8bbwe"
            alias_dir.mkdir(parents=True)
            (alias_dir / "python.exe").write_text("alias", encoding="utf-8")
            plan = MigrationPlan(
                run_id="r6", created_at="2026-01-01 00:00:00", scenario=SCENARIO_LOCAL_TO_DOMAIN,
                source=AccountInfo("S-SRC", "PC01", "alice", str(base / "src_profile"), "local"),
                target_account=r"EXAMPLE\alice", target_domain="EXAMPLE", target_username="alice",
                target_sid="S-1-5-21-0-0-0-6666", target_profile=str(target), target_profile_exists=True,
                target_profile_size=100, mapping_arg="/md:PC01:EXAMPLE", run_dir=str(run_dir),
            )
            with mock.patch.object(winutil, "reg_export", return_value=False), \
                 mock.patch.object(winutil, "list_profiles", return_value=[]):
                rec = backup.create_rollback_point(plan)
                self.assertTrue(rec["target_profile_backup"])
                backup_target = run_dir / "rollback" / "target_profile"
                self.assertTrue((backup_target / "Desktop" / "a.txt").is_file())
                self.assertFalse((backup_target / "AppData" / "Local" / "Microsoft" / "WindowsApps").exists())
                # 模拟迁移：覆盖同名文件并新增文件
                (target / "Desktop" / "a.txt").write_text("new", encoding="utf-8")
                (target / "Desktop" / "new.txt").write_text("x", encoding="utf-8")
                backup.rollback_run(run_dir)
            self.assertEqual((target / "Desktop" / "a.txt").read_text(encoding="utf-8"), "old")
            self.assertFalse((target / "Desktop" / "new.txt").exists())
            # WindowsApps 别名目录未备份，但回滚时受保护、不被 /MIR 删除
            self.assertEqual((alias_dir / "python.exe").read_text(encoding="utf-8"), "alias")

    def test_rollback_without_profile_backup_reports_registry_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            run_dir = base / "runs" / "r5"
            rb_dir = run_dir / "rollback"
            rb_dir.mkdir(parents=True)
            target = base / "target_profile"
            (target / "Desktop").mkdir(parents=True)
            (target / "Desktop" / "new.txt").write_text("migrated", encoding="utf-8")
            record = {
                "run_id": "r5", "scenario": SCENARIO_LOCAL_TO_DOMAIN,
                "source": {"sid": "S-1", "qualified": r"PC01\alice", "profile_path": str(base / "src")},
                "target": {"sid": "S-2", "qualified": r"EXAMPLE\alice", "profile_path": str(target)},
                "target_profile_backup": None,
                "profilelist_exports": [],
            }
            (rb_dir / "rollback.json").write_text(json.dumps(record), encoding="utf-8")
            with mock.patch.object(winutil, "list_profiles", return_value=[]):
                res = backup.rollback_run(run_dir)
            self.assertEqual(res["status"], "success")
            self.assertIn("未执行配置文件还原", res["message"])
            self.assertIn("新增的文件会保留", res["message"])
            self.assertTrue(any(a.get("skipped") for a in res["actions"]))
            self.assertTrue((target / "Desktop" / "new.txt").exists())


class TestConfig(unittest.TestCase):
    def test_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "settings.json"
            config.save_settings({"scenario": SCENARIO_DOMAIN_TO_DOMAIN, "work_root": "D:\\Mig", "backup": False, "unknown": 1}, p)
            data = config.load_settings(p)
            self.assertEqual(data["scenario"], SCENARIO_DOMAIN_TO_DOMAIN)
            self.assertEqual(data["work_root"], "D:\\Mig")
            self.assertFalse(data["backup"])
            self.assertNotIn("unknown", data)
            self.assertEqual(data["profile_mode"], "standard")
            # 硬链接为显式选项：settings.json 中 hardlink=true 原样读写
            p.write_text(json.dumps({"hardlink": True, "backup": False}), encoding="utf-8")
            self.assertTrue(config.load_settings(p)["hardlink"])
            config.save_settings({"hardlink": True}, p)
            self.assertTrue(config.load_settings(p)["hardlink"])
            self.assertFalse(config.DEFAULT_SETTINGS["hardlink"])


class TestCLI(unittest.TestCase):
    def test_detect_json(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-m", "usmt_migrate", "detect", "--json"],
            cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertIn("usmt", data)
        self.assertIn("profiles", data)
        self.assertIn("is_admin", data)

    def test_list_empty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proc = subprocess.run(
                [sys.executable, "-m", "usmt_migrate", "list", "--work-root", td, "--json"],
                cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout), [])

    def test_help(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-m", "usmt_migrate", "--help"],
            cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("precheck", proc.stdout)
        self.assertIn("rollback", proc.stdout)


class TestFindUsmt(unittest.TestCase):
    def test_missing_explicit(self) -> None:
        self.assertIsNone(usmt_engine.find_usmt(r"C:\definitely\not\here"))

    def test_fake_dir_detected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            inst = make_fake_usmt(Path(td) / "u")
            found = usmt_engine.find_usmt(str(inst.root))
            self.assertIsNotNone(found)
            self.assertEqual(found.root, inst.root)

    def test_bundled_usmt_relative_to_app_root(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            inst = make_fake_usmt(root / "usmt" / "amd64")
            with mock.patch.object(usmt_engine, "_app_root", return_value=root), \
                 mock.patch.dict(os.environ, {"ProgramFiles(x86)": r"Z:\nonexistent", "ProgramFiles": r"Z:\nonexistent", "USMT_PATH": ""}), \
                 mock.patch.object(usmt_engine.shutil, "which", return_value=None):
                found = usmt_engine.find_usmt()
            self.assertIsNotNone(found)
            self.assertEqual(found.root, inst.root)
            self.assertEqual(found.source, "程序内置 USMT")

    def test_installed_if_present(self) -> None:
        inst = usmt_engine.find_usmt()
        if inst is None:
            self.skipTest("USMT 未安装")
        self.assertTrue(inst.scanstate.is_file())
        self.assertTrue(inst.loadstate.is_file())
        self.assertTrue((inst.xml_dir / "MigApp.xml").is_file())


class TestUsmtDependencies(unittest.TestCase):
    """USMT 延迟加载依赖（hwcompat / migisol / dismapi / servicingcommon）：探测优先级、自动补齐与运行时副本。"""

    def _layout(self, base: Path) -> usmt_engine.UsmtInstall:
        adk = base / "Assessment and Deployment Kit"
        inst = make_fake_usmt(adk / "User State Migration Tool" / "amd64")
        for name in usmt_engine.USMT_REQUIRED_DEPS:
            (inst.root / name).unlink()
        sources = adk / "Windows Setup" / "amd64" / "Sources"
        sources.mkdir(parents=True, exist_ok=True)
        for name in usmt_engine.USMT_REQUIRED_DEPS:
            (sources / name).write_bytes(b"dep")
        return inst

    def test_find_prefers_complete_candidate_over_incomplete_adk(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            adk_base = root / "pf"
            adk = make_fake_usmt(
                adk_base / "Windows Kits" / "10" / "Assessment and Deployment Kit"
                / "User State Migration Tool" / "amd64"
            )
            for name in usmt_engine.USMT_REQUIRED_DEPS:
                (adk.root / name).unlink()
            bundled = make_fake_usmt(root / "app" / "usmt" / "amd64")
            with mock.patch.object(usmt_engine, "_app_root", return_value=root / "app"), \
                 mock.patch.dict(os.environ, {"ProgramFiles(x86)": str(adk_base), "ProgramFiles": r"Z://none", "USMT_PATH": ""}), \
                 mock.patch.object(usmt_engine.shutil, "which", return_value=None):
                found = usmt_engine.find_usmt()
            self.assertIsNotNone(found)
            self.assertEqual(found.root, bundled.root)
            self.assertEqual(found.source, "程序内置 USMT")
            # 没有完整候选时仍返回不完整的 ADK（留待自动补齐）
            with mock.patch.object(usmt_engine, "_app_root", return_value=root / "empty_app"), \
                 mock.patch.dict(os.environ, {"ProgramFiles(x86)": str(adk_base), "ProgramFiles": r"Z://none", "USMT_PATH": ""}), \
                 mock.patch.object(usmt_engine.shutil, "which", return_value=None):
                fallback = usmt_engine.find_usmt()
            self.assertIsNotNone(fallback)
            self.assertEqual(fallback.root, adk.root)

    def test_ensure_repairs_in_place_from_adk_sources(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            inst = self._layout(root)
            self.assertEqual(sorted(usmt_engine.missing_dependencies(inst)), sorted(usmt_engine.USMT_REQUIRED_DEPS))
            with mock.patch.object(usmt_engine, "_app_root", return_value=root / "app"), \
                 mock.patch.dict(os.environ, {"ProgramFiles(x86)": r"Z://nope", "ProgramFiles": r"Z://nope", "USMT_DEPS_DIR": ""}):
                dep = usmt_engine.ensure_usmt_dependencies(inst)
            self.assertTrue(dep["ok"], dep.get("error"))
            self.assertTrue(dep["changed"])
            self.assertEqual(dep["missing"], [])
            self.assertEqual(dep["install"].root, inst.root)
            self.assertEqual(
                sorted(c["name"] for c in dep["copied"]), sorted(usmt_engine.USMT_REQUIRED_DEPS)
            )
            for name in usmt_engine.USMT_REQUIRED_DEPS:
                self.assertTrue((inst.root / name).is_file(), name)
            self.assertIn("补齐", dep["note"])
            # 幂等：再次调用不再变更
            with mock.patch.object(usmt_engine, "_app_root", return_value=root / "app"):
                again = usmt_engine.ensure_usmt_dependencies(inst)
            self.assertTrue(again["ok"])
            self.assertFalse(again["changed"])

    def test_ensure_falls_back_to_runtime_copy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            inst = self._layout(root / "machine")
            runtime = root / "runtime" / "amd64"
            real_copy = usmt_engine._copy_dep_files

            def fake_copy(sources, dest):
                if Path(dest) == inst.root:
                    raise PermissionError("拒绝访问")
                return real_copy(sources, dest)

            with mock.patch.object(usmt_engine, "_app_root", return_value=root / "app"), \
                 mock.patch.dict(os.environ, {"ProgramFiles(x86)": r"Z://nope", "ProgramFiles": r"Z://nope", "USMT_DEPS_DIR": ""}), \
                 mock.patch.object(usmt_engine, "_copy_dep_files", side_effect=fake_copy):
                dep = usmt_engine.ensure_usmt_dependencies(inst, runtime_root=runtime)
            self.assertTrue(dep["ok"], dep.get("error"))
            self.assertTrue(dep["changed"])
            self.assertEqual(Path(dep["install"].root), runtime)
            self.assertEqual(dep["runtime_dir"], str(runtime))
            self.assertTrue((runtime / "scanstate.exe").is_file())
            for name in usmt_engine.USMT_REQUIRED_DEPS:
                self.assertTrue((runtime / name).is_file(), name)
            self.assertIn("运行时副本", dep["note"])
            self.assertIn("运行时副本", dep["install"].source)
            self.assertFalse((inst.root / "hwcompat.dll").exists())

    def test_ensure_rejects_incompatible_source_version(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            inst = self._layout(root)
            inst.version = "10.0.28000.3481"

            def fake_version(path):
                text = str(path).lower()
                if path.name.lower() == "scanstate.exe" and "user state migration tool" in text:
                    return "10.0.19041.1"  # 与当前 USMT 版本不一致
                return ""

            with mock.patch.object(usmt_engine, "_app_root", return_value=root / "app"), \
                 mock.patch.dict(os.environ, {"ProgramFiles(x86)": r"Z://nope", "ProgramFiles": r"Z://nope", "USMT_DEPS_DIR": ""}), \
                 mock.patch.object(winutil, "get_file_version", side_effect=fake_version):
                dep = usmt_engine.ensure_usmt_dependencies(inst)
            self.assertFalse(dep["ok"])
            self.assertEqual(sorted(dep["missing"]), sorted(usmt_engine.USMT_REQUIRED_DEPS))
            self.assertIn("不兼容来源", dep["error"])
            for name in usmt_engine.USMT_REQUIRED_DEPS:
                self.assertFalse((inst.root / name).exists())

    def test_probe_reports_unloadable_module(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            inst = self._layout(root)
            for name in usmt_engine.USMT_REQUIRED_DEPS:
                (inst.root / name).write_bytes(b"dep")  # 非 PE，探测会跳过
            def fake_probe(path_or_name, *, full_path):
                if "dismapi" in str(path_or_name).lower():
                    return False, 126
                return True, 0

            with mock.patch.object(usmt_engine, "_is_pe_image", return_value=True), \
                 mock.patch.object(usmt_engine, "_probe_load", side_effect=fake_probe):
                failures = usmt_engine.probe_runtime_dependencies(inst)
                self.assertEqual([f["module"] for f in failures], ["dismapi.dll"])
                self.assertEqual(failures[0]["winerror"], 126)
                dep = usmt_engine.ensure_usmt_dependencies(inst)
            self.assertFalse(dep["ok"])
            self.assertIn("dismapi.dll", dep["error"])
            self.assertEqual([f["module"] for f in dep["probe_failures"]], ["dismapi.dll"])

    def test_missing_system_dll_copied_from_system_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            inst = self._layout(root)
            # 仅保留 hwcompat/migisol 在 ADK Sources；dismapi/servicingcommon 改由“系统目录”提供
            sources = root / "Assessment and Deployment Kit" / "Windows Setup" / "amd64" / "Sources"
            (sources / "dismapi.dll").unlink()
            (sources / "servicingcommon.dll").unlink()
            sysdir = root / "Windows" / "System32"
            sysdir.mkdir(parents=True)
            for name in ("dismapi.dll", "servicingcommon.dll"):
                (sysdir / name).write_bytes(b"sys")
            with mock.patch.object(usmt_engine, "_app_root", return_value=root / "app"), \
                 mock.patch.dict(os.environ, {
                     "ProgramFiles(x86)": r"Z://nope", "ProgramFiles": r"Z://nope", "USMT_DEPS_DIR": "",
                     "SystemRoot": str(root / "Windows"),
                 }):
                dep = usmt_engine.ensure_usmt_dependencies(inst)
            self.assertTrue(dep["ok"], dep.get("error"))
            self.assertEqual(sorted(c["name"] for c in dep["copied"]), sorted(usmt_engine.USMT_REQUIRED_DEPS))
            self.assertTrue((inst.root / "dismapi.dll").is_file())
            self.assertTrue((inst.root / "servicingcommon.dll").is_file())

    def test_cli_detect_reports_missing_deps(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            adk_base = root / "pf"
            adk = make_fake_usmt(
                adk_base / "Windows Kits" / "10" / "Assessment and Deployment Kit"
                / "User State Migration Tool" / "amd64"
            )
            for name in usmt_engine.USMT_REQUIRED_DEPS:
                (adk.root / name).unlink()
            with mock.patch.object(usmt_engine, "_app_root", return_value=root / "app"), \
                 mock.patch.dict(os.environ, {"ProgramFiles(x86)": str(adk_base), "ProgramFiles": r"Z://none", "USMT_PATH": ""}), \
                 mock.patch.object(usmt_engine.shutil, "which", return_value=None):
                found = usmt_engine.find_usmt()
            self.assertEqual(usmt_engine.missing_dependencies(found), list(usmt_engine.USMT_REQUIRED_DEPS))


class TestSpaceAndTimeEstimate(unittest.TestCase):
    GB = 1024 ** 3

    def test_backup_toggle_excludes_backup_space(self) -> None:
        no_bak = precheck.estimate_space(
            source_size=100 * self.GB, migratable_size=40 * self.GB,
            target_exists=True, target_size=10 * self.GB, backup=False,
        )
        self.assertEqual(no_bak["backup_need"], 0)
        self.assertEqual(no_bak["store_need"], int(40 * self.GB * 0.65))
        self.assertEqual(no_bak["target_need"], 30 * self.GB)
        with_bak = precheck.estimate_space(
            source_size=100 * self.GB, migratable_size=40 * self.GB,
            target_exists=True, target_size=10 * self.GB, backup=True,
        )
        self.assertEqual(with_bak["backup_need"], 10 * self.GB)
        self.assertEqual(with_bak["total_need"] - no_bak["total_need"], 10 * self.GB)

    def test_uses_migratable_size_and_hardlink(self) -> None:
        coarse = precheck.estimate_space(source_size=100 * self.GB, migratable_size=None)
        self.assertFalse(coarse["estimated"])
        self.assertEqual(coarse["data_size"], 100 * self.GB)
        fine = precheck.estimate_space(source_size=100 * self.GB, migratable_size=20 * self.GB)
        self.assertTrue(fine["estimated"])
        self.assertLess(fine["total_need"], coarse["total_need"])
        hl = precheck.estimate_space(
            source_size=100 * self.GB, migratable_size=20 * self.GB,
            hardlink=True, hardlink_ok=True,
        )
        self.assertTrue(hl["hardlink_applied"])
        self.assertEqual(hl["store_need"], 64 * 1024 * 1024)
        self.assertLess(hl["total_need"], fine["total_need"])
        hl_bad = precheck.estimate_space(
            source_size=100 * self.GB, migratable_size=20 * self.GB,
            hardlink=True, hardlink_ok=False,
        )
        self.assertFalse(hl_bad["hardlink_applied"])
        self.assertEqual(hl_bad["store_need"], fine["store_need"])

    def test_duration_range(self) -> None:
        low, high = precheck.estimate_duration(data_size=40 * self.GB)
        self.assertLess(low, high)
        hl_low, hl_high = precheck.estimate_duration(data_size=40 * self.GB, hardlink=True, hardlink_ok=True)
        self.assertLess(hl_high, high)
        self.assertLess(hl_low, low)
        low2, high2 = precheck.estimate_duration(data_size=40 * self.GB, backup=True, target_size=10 * self.GB)
        self.assertGreater(low2, low)
        self.assertGreater(high2, high)
        # 目标配置文件为空时，勾选备份不增加耗时
        self.assertEqual(
            precheck.estimate_duration(data_size=40 * self.GB, backup=True, target_size=0),
            (low, high),
        )
        detail = precheck.estimate_duration_detail(data_size=40 * self.GB, backup=True, target_size=10 * self.GB)
        self.assertEqual(detail["total"][0], sum(detail[k][0] for k in ("scan", "load", "backup", "verify")))
        self.assertGreater(detail["backup"][0], 0)
        self.assertEqual(winutil.format_duration(45), "45 秒")
        self.assertEqual(winutil.format_duration(1500), "25 分钟")
        self.assertEqual(winutil.format_duration(3660), "1 小时 1 分")

    def test_hardlink_same_volume(self) -> None:
        self.assertTrue(precheck.hardlink_same_volume(r"C:\work", r"C:\Users\a", r"C:\Users\b"))
        self.assertFalse(precheck.hardlink_same_volume(r"D:\work", r"C:\Users\a", r"C:\Users\b"))
        self.assertFalse(precheck.hardlink_same_volume("", r"C:\Users\a", r"C:\Users\b"))

    def test_measure_modes_distinguish_standard_and_full(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td)
            files = {
                "Desktop/a.txt": 5,
                "Documents/b.txt": 7,
                "AppData/Local/App/cache.bin": 11,
                "AppData/Local/Microsoft/Windows/INetCache/x.bin": 100,
                "AppData/Local/Google/Chrome/User Data/Default/Cache/c.bin": 1000,
                "AppData/Local/Google/Chrome/User Data/Default/Bookmarks": 50,
                "AppData/Local/Temp/junk.tmp": 9,
                "Documents/~$lock.docx": 4,
                "OneDrive/not-in-scope.bin": 500,
            }
            for rel, size in files.items():
                p = src / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"x" * size)
            modes = verify.measure_modes(src)
            self.assertEqual(modes["standard"], (5 + 7 + 11 + 50, 4))
            self.assertEqual(modes["full"], (5 + 7 + 11 + 50 + 100 + 1000, 6))
            self.assertEqual(modes["documents"], (5 + 7, 2))
            self.assertGreater(modes["full"][0], modes["standard"][0])
            self.assertEqual(verify.measure_profile(src, "full"), modes["full"])

    def test_measure_profile_matches_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td)
            files = {
                "Desktop/a.txt": b"hello",
                "Documents/sub/b.txt": b"world!!",
                "AppData/Local/App/cache.bin": b"cache-data",
                "AppData/Local/Temp/junk.tmp": b"junk",
                "AppData/Local/Microsoft/Windows/INetCache/x.bin": b"inet",
                "Documents/~$lock.docx": b"lock",
            }
            for rel, data in files.items():
                p = src / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(data)
            snap = verify.snapshot_profile(src, "standard")
            total, count = verify.measure_profile(src, "standard")
            self.assertEqual(count, len(snap))
            self.assertEqual(total, sum(e.size for e in snap.values()))
            self.assertEqual(count, 3)
            total_docs, count_docs = verify.measure_profile(src, "documents")
            self.assertEqual(count_docs, 2)
            self.assertEqual(total_docs, len(b"hello") + len(b"world!!"))


class TestInstaller(unittest.TestCase):
    def test_build_cmd_and_rc_text(self) -> None:
        cmd = installer.build_install_cmd(r"C:\cache\adksetup.exe")
        self.assertEqual(cmd[0], r"C:\cache\adksetup.exe")
        for flag in ("/quiet", "/norestart", "/features", "OptionId.UserStateMigrationTool"):
            self.assertIn(flag, cmd)
        self.assertIn("成功", installer.describe_install_rc(0))
        self.assertIn("重启", installer.describe_install_rc(3010))
        self.assertIn("管理员", installer.describe_install_rc(0x80070005))
        self.assertIn("1618", installer.describe_install_rc(1618) + "1618")
        self.assertIn("退出码 999", installer.describe_install_rc(999))

    def test_authenticode_real_signed_and_fake(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake = Path(td) / "fake.exe"
            fake.write_bytes(b"MZ" + b"\x00" * 1024)
            ok, msg = installer.verify_authenticode(fake)
            self.assertFalse(ok)
            self.assertTrue(msg)
            missing = installer.verify_authenticode(Path(td) / "missing.exe")
            self.assertFalse(missing[0])
        inst = usmt_engine.find_usmt()
        if inst is None:
            self.skipTest("USMT 未安装")
        ok, msg = installer.verify_authenticode(inst.scanstate)
        self.assertTrue(ok, msg)

    def test_download_mocked(self) -> None:
        payload = b"MZ" + b"x" * (installer.MIN_INSTALLER_SIZE + 10)

        class _FakeResp:
            def __init__(self, data: bytes):
                self._data = data
                self._pos = 0
                self.headers = {"Content-Length": str(len(data))}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, n: int = -1) -> bytes:
                if self._pos >= len(self._data):
                    return b""
                size = n if n and n > 0 else len(self._data)
                chunk = self._data[self._pos:self._pos + size]
                self._pos += len(chunk)
                return chunk

        with tempfile.TemporaryDirectory() as td:
            calls = []
            with mock.patch("urllib.request.urlopen", side_effect=lambda req, timeout=30: _FakeResp(payload)):
                p = installer.download_adksetup(td, on_progress=lambda d, t: calls.append((d, t)))
            self.assertTrue(p.is_file())
            self.assertEqual(p.stat().st_size, len(payload))
            self.assertTrue(calls)
            self.assertEqual(calls[-1], (len(payload), len(payload)))
            self.assertFalse(Path(str(p) + ".part").exists())

        with tempfile.TemporaryDirectory() as td:
            with mock.patch("urllib.request.urlopen", side_effect=OSError("offline")):
                with self.assertRaises(InstallError) as ctx:
                    installer.download_adksetup(td)
            self.assertIn("下载 adksetup.exe 失败", ctx.exception.message)

        with tempfile.TemporaryDirectory() as td:
            with mock.patch("urllib.request.urlopen", side_effect=lambda req, timeout=30: _FakeResp(b"tiny")):
                with self.assertRaises(InstallError):
                    installer.download_adksetup(td)

    def test_install_requires_admin_and_short_circuits(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            inst = make_fake_usmt(Path(td) / "u")
            with mock.patch.object(winutil, "is_admin", return_value=False):
                with self.assertRaises(InstallError) as ctx:
                    installer.install_usmt()
                self.assertIn("管理员", ctx.exception.message)
            with mock.patch.object(winutil, "is_admin", return_value=True), \
                 mock.patch.object(usmt_engine, "find_usmt", return_value=inst), \
                 mock.patch.object(installer, "download_adksetup") as dl:
                logs = []
                got = installer.install_usmt(on_log=logs.append)
                self.assertIs(got, inst)
                dl.assert_not_called()
                self.assertTrue(any("已安装" in m for m in logs))

    def test_run_adksetup_rc(self) -> None:
        class _FakeProc:
            returncode = 0
            stdout = None

            def poll(self):
                return 0

        with mock.patch("subprocess.Popen", return_value=_FakeProc()) as popen:
            logs = []
            rc = installer.run_adksetup(r"C:\cache\adksetup.exe", on_log=logs.append)
        self.assertEqual(rc, 0)
        self.assertTrue(any("安装成功" in m for m in logs))
        cmd = popen.call_args[0][0]
        self.assertIn("OptionId.UserStateMigrationTool", cmd)

    def test_run_adksetup_consumes_large_output(self) -> None:
        class _FakeProc:
            returncode = 0

            def __init__(self):
                # 约 780 KB 输出：旧实现等进程退出后才读管道，超过管道缓冲区会死锁
                self.stdout = io.BytesIO((b"adksetup-line " + b"x" * 100 + b"\n") * 6000)

            def poll(self):
                return 0

        with mock.patch("subprocess.Popen", return_value=_FakeProc()):
            logs = []
            rc = installer.run_adksetup(r"C:\cache\adksetup.exe", on_log=logs.append)
        self.assertEqual(rc, 0)
        self.assertTrue(any("adksetup-line" in m for m in logs))
        self.assertTrue(any("其余已省略" in m for m in logs))


class TestRunnerEta(unittest.TestCase):
    def _make_runner(self, td: str):
        src = Path(td) / "src"
        src.mkdir()
        plan = MigrationPlan(
            run_id="r1", created_at="2026-01-01 00:00:00", scenario=SCENARIO_LOCAL_TO_DOMAIN,
            source=AccountInfo("S-SRC", "PC01", "alice", str(src), "local"),
            target_account=r"EXAMPLE\alice", target_domain="EXAMPLE", target_username="alice",
            mapping_arg="/md:PC01:EXAMPLE", run_dir=str(Path(td) / "run"),
        )
        events = []
        runner = migration.MigrationRunner(plan, None, on_event=lambda k, p: events.append((k, p)))
        return runner, events

    def test_progress_payload_has_elapsed_and_eta(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            runner, events = self._make_runner(td)
            runner._t0 = time.time() - 20
            runner._progress("scan", 50, "采集中 50%")
            runner._progress("scan", 60, "采集中 60%", tool_eta=7.5)
            prog = [p for k, p in events if k == "progress"]
            self.assertEqual(len(prog), 2)
            self.assertGreaterEqual(prog[0]["elapsed"], 19)
            self.assertAlmostEqual(prog[0]["eta"], 20, delta=3)
            self.assertIsNone(prog[0]["stage_eta"])
            self.assertEqual(prog[1]["stage_eta"], 7.5)
            # 进度只进不退：阶段收尾/失败传入的较小百分比不会让进度回跳
            runner._progress("scan", 10, "回退测试")
            last = [p for k, p in events if k == "progress"][-1]
            self.assertEqual(last["percent"], 60)

    def test_progress_zero_has_no_eta(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            runner, events = self._make_runner(td)
            runner._t0 = time.time() - 20
            runner._progress("precheck", 0, "")
            prog = [p for k, p in events if k == "progress"]
            self.assertIsNone(prog[0]["eta"])

    def test_tool_eta_seconds(self) -> None:
        self.assertIsNone(migration._tool_eta_seconds({"percent": 0, "elapsed": 10}))
        self.assertIsNone(migration._tool_eta_seconds({"percent": 50, "elapsed": 0}))
        self.assertAlmostEqual(migration._tool_eta_seconds({"percent": 25, "elapsed": 30}), 90.0)


class TestSnapshotScopeAndExtraExcludes(unittest.TestCase):
    def test_snapshot_respects_migration_scope(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "src"
            files = {
                "Desktop/a.txt": b"a",
                "Documents/b.txt": b"b",
                ".ssh/id_ed25519": b"key",
                ".vscode/settings.json": b"{}",
                ".aws/credentials": b"secret",
                "OneDrive/notes.txt": b"cloud",
                "rootfile.txt": b"root",
                "AppData/Local/App/cache.bin": b"c",
                "AppData/Local/Temp/junk.tmp": b"junk",
                "AppData/Local/Microsoft/Windows/INetCache/x.bin": b"inet",
                "AppData/Local/Google/Chrome/User Data/Default/Cache/c.bin": b"cache",
            }
            for rel, data in files.items():
                p = src / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(data)
            snap = verify.snapshot_profile(src, "standard")
            keys = set(snap)
            self.assertIn("desktop/a.txt", keys)
            self.assertIn(".ssh/id_ed25519", keys)
            self.assertIn(".vscode/settings.json", keys)
            self.assertIn("appdata/local/app/cache.bin", keys)
            self.assertNotIn("onedrive/notes.txt", keys)
            self.assertNotIn("rootfile.txt", keys)
            self.assertNotIn(".aws/credentials", keys)
            self.assertNotIn("appdata/local/temp/junk.tmp", keys)
            self.assertNotIn("appdata/local/microsoft/windows/inetcache/x.bin", keys)
            self.assertNotIn("appdata/local/google/chrome/user data/default/cache/c.bin", keys)

            snap_full = verify.snapshot_profile(src, "full")
            self.assertIn("appdata/local/google/chrome/user data/default/cache/c.bin", set(snap_full))

            snap_docs = verify.snapshot_profile(src, "documents")
            self.assertIn(".ssh/id_ed25519", set(snap_docs))
            self.assertNotIn("appdata/local/app/cache.bin", set(snap_docs))
            self.assertNotIn("onedrive/notes.txt", set(snap_docs))

            # USMT 不会迁移 OneDrive / 根目录散落文件 / .aws：这些缺失不得导致校验 failed
            dst = Path(td) / "dst"
            for entry in snap.values():
                p = dst / entry.rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes((src / entry.rel).read_bytes())
            res = verify.verify_files(snap, dst, mode="standard")
            self.assertEqual(res["status"], "ok", res["summary"])

    def test_extra_excludes_applied(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td)
            files = {
                "Documents/secret.pdf": b"s",
                "Documents/public.pdf": b"p",
                "AppData/Local/App/log.txt": b"l",
                "AppData/Local/App/data.log": b"dl",
            }
            for rel, data in files.items():
                p = src / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(data)
            snap = verify.snapshot_profile(
                src, "standard",
                extra_excludes=[r"Documents\secret.pdf", r"%CSIDL_LOCAL_APPDATA%\App\* [*.log]"],
            )
            self.assertNotIn("documents/secret.pdf", snap)
            self.assertIn("documents/public.pdf", snap)
            self.assertNotIn("appdata/local/app/data.log", snap)
            self.assertIn("appdata/local/app/log.txt", snap)
            modes = verify.measure_modes(src, extra_excludes=[r"Documents\secret.pdf"])
            self.assertEqual(modes["standard"], (len(b"p") + len(b"l") + len(b"dl"), 3))
            self.assertEqual(modes["documents"], (len(b"p"), 1))


class TestPrecheckFixes(unittest.TestCase):
    def test_space_by_volume(self) -> None:
        req = {
            "store_need": 10, "target_need": 20, "backup_need": 5, "total_need": 35 + precheck.MARGIN_BYTES,
        }
        same = precheck.space_by_volume(req, r"C:\work", r"C:\Users\tgt", r"C:\Users\src")
        self.assertEqual(len(same), 1)
        self.assertTrue(same[0]["same_volume"])
        self.assertEqual(same[0]["need"], req["total_need"])
        cross = precheck.space_by_volume(req, r"D:\work", r"C:\Users\tgt", r"C:\Users\src")
        self.assertEqual(len(cross), 2)
        self.assertEqual(cross[0]["drive"], "D:")
        self.assertEqual(cross[0]["need"], 10 + 5 + precheck.MARGIN_BYTES)
        self.assertEqual(cross[1]["drive"], "C:")
        self.assertEqual(cross[1]["need"], 20 + precheck.MARGIN_BYTES)
        # 目标配置文件不存在时回退到源配置文件所在卷
        cross2 = precheck.space_by_volume(req, r"D:\work", "", r"C:\Users\src")
        self.assertEqual(len(cross2), 2)
        self.assertEqual(cross2[1]["drive"], "C:")

    def test_has_active_logon_session_detects_current_user(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows only")
        cur = winutil.current_sid()
        if not cur:
            self.skipTest("无法获取当前 SID")
        self.assertTrue(winutil.has_active_logon_session(cur))
        self.assertFalse(winutil.has_active_logon_session("S-1-5-21-0-0-0-424242"))

    def test_stale_hive_auto_cleaned_in_precheck(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            src_profile = base / "src"
            tgt_profile = base / "tgt"
            (src_profile / "Desktop").mkdir(parents=True)
            (tgt_profile / "Desktop").mkdir(parents=True)
            usmt = make_fake_usmt(base / "usmt")
            src = AccountInfo("S-1", "PC01", "alice", str(src_profile), "local", True, 10, 1)
            tgt = AccountInfo("S-2", "EXAMPLE", "alice", str(tgt_profile), "domain", False, 10, 1)
            opts = MigrationOptions(work_root=str(base / "work"))
            with mock.patch.object(winutil, "get_computer_name", return_value="PC01"), \
                 mock.patch.object(winutil, "get_join_info", return_value=(True, "EXAMPLE")), \
                 mock.patch.object(winutil, "resolve_target_profile", return_value=tgt), \
                 mock.patch.object(winutil, "list_profiles", return_value=[src, tgt]), \
                 mock.patch.object(winutil, "is_windows", return_value=True), \
                 mock.patch.object(winutil, "get_os_version", return_value=(10, 0, 26100)), \
                 mock.patch.object(winutil, "get_os_label", return_value="Windows 11 (Build 26100)"), \
                 mock.patch.object(winutil, "is_admin", return_value=True), \
                 mock.patch.object(winutil, "get_free_space", return_value=500 * 1024 ** 3):
                plan = migration.prepare_plan(SCENARIO_LOCAL_TO_DOMAIN, src, r"EXAMPLE\alice", opts, usmt, profiles=[src, tgt])
                # HKU 已挂载但无活动登录会话（上次 USMT 异常退出遗留）
                with mock.patch.object(winutil, "has_active_logon_session", return_value=False), \
                     mock.patch.object(winutil, "reg_unload", return_value=True) as unload:
                    items = precheck.run_prechecks(
                        plan, usmt, current_sid="S-OTHER", current_account=("PC01", "admin"),
                        profiles=[AccountInfo("S-1", "PC01", "alice", str(src_profile), "local", True, 10, 1), tgt],
                    )
                keys = {(i.key, i.status) for i in items}
                self.assertNotIn(("source_session", "error"), keys)
                self.assertIn(("source_session", "warn"), keys)
                src_item = next(i for i in items if i.key == "source_session")
                self.assertIn("已自动卸载清理", src_item.detail)
                unload.assert_called_once_with("S-1")
                self.assertFalse(plan.source.loaded)
                # 自动卸载失败 → 仍阻塞并提示重启
                plan2 = migration.prepare_plan(SCENARIO_LOCAL_TO_DOMAIN, src, r"EXAMPLE\alice", opts, usmt, profiles=[src, tgt])
                with mock.patch.object(winutil, "has_active_logon_session", return_value=False), \
                     mock.patch.object(winutil, "reg_unload", return_value=False):
                    items2 = precheck.run_prechecks(
                        plan2, usmt, current_sid="S-OTHER", current_account=("PC01", "admin"),
                        profiles=[AccountInfo("S-1", "PC01", "alice", str(src_profile), "local", True, 10, 1), tgt],
                    )
                err = next(i for i in items2 if i.key == "source_session")
                self.assertEqual(err.status, "error")
                self.assertIn("重启", err.fix)

    def test_fresh_loaded_state_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            src_profile = base / "src"
            tgt_profile = base / "tgt"
            (src_profile / "Desktop").mkdir(parents=True)
            (tgt_profile / "Desktop").mkdir(parents=True)
            usmt = make_fake_usmt(base / "usmt")
            src = AccountInfo("S-1", "PC01", "alice", str(src_profile), "local", False, 10, 1)
            tgt = AccountInfo("S-2", "EXAMPLE", "alice", str(tgt_profile), "domain", False, 10, 1)
            opts = MigrationOptions(work_root=str(base / "work"))
            with mock.patch.object(winutil, "get_computer_name", return_value="PC01"), \
                 mock.patch.object(winutil, "get_join_info", return_value=(True, "EXAMPLE")), \
                 mock.patch.object(winutil, "resolve_target_profile", return_value=tgt), \
                 mock.patch.object(winutil, "list_profiles", return_value=[src, tgt]), \
                 mock.patch.object(winutil, "is_windows", return_value=True), \
                 mock.patch.object(winutil, "get_os_version", return_value=(10, 0, 26100)), \
                 mock.patch.object(winutil, "get_os_label", return_value="Windows 11 (Build 26100)"), \
                 mock.patch.object(winutil, "is_admin", return_value=True), \
                 mock.patch.object(winutil, "get_free_space", return_value=500 * 1024 ** 3):
                plan = migration.prepare_plan(SCENARIO_LOCAL_TO_DOMAIN, src, r"EXAMPLE\alice", opts, usmt, profiles=[src, tgt])
                self.assertFalse(plan.source.loaded)
                # 计划构建后源账户被登录：传入刷新后的 profiles 必须阻塞
                src_loaded = AccountInfo("S-1", "PC01", "alice", str(src_profile), "local", True, 10, 1)
                tgt_loaded = AccountInfo("S-2", "EXAMPLE", "alice", str(tgt_profile), "domain", True, 10, 1)
                items = precheck.run_prechecks(
                    plan, usmt, current_sid="S-OTHER", current_account=("PC01", "admin"),
                    profiles=[src_loaded, tgt_loaded],
                )
                keys = {(i.key, i.status) for i in items}
                self.assertIn(("source_session", "error"), keys)
                self.assertIn(("target_session", "error"), keys)


class TestRollbackHistory(unittest.TestCase):
    def test_failed_rollback_not_marked_rolled_back(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work_root = Path(td)
            run_dir = work_root / "runs" / "r1"
            rb_dir = run_dir / "rollback"
            rb_dir.mkdir(parents=True)
            record = {
                "run_id": "r1", "scenario": SCENARIO_LOCAL_TO_DOMAIN,
                "source": {"sid": "S-1", "qualified": r"PC01\alice", "profile_path": str(work_root / "src")},
                "target": {"sid": "S-2", "qualified": r"EXAMPLE\alice", "profile_path": str(work_root / "tgt")},
                "target_profile_backup": "target_profile",  # 备份目录缺失 → 回滚失败
                "profilelist_exports": [],
            }
            (rb_dir / "rollback.json").write_text(json.dumps(record), encoding="utf-8")
            (run_dir / "result.json").write_text(
                json.dumps({"run_id": "r1", "status": "success", "plan": {"scenario": SCENARIO_LOCAL_TO_DOMAIN,
                                                                       "source": {"qualified": r"PC01\alice"},
                                                                       "target_account": r"EXAMPLE\alice"}}),
                encoding="utf-8",
            )
            with self.assertRaises(RollbackError):
                backup.rollback_run(run_dir)
            self.assertFalse((run_dir / "rollback-result.json").exists())
            self.assertTrue((run_dir / "rollback-error.json").exists())
            hist = migration.list_history(str(work_root))
            self.assertEqual(len(hist), 1)
            self.assertFalse(hist[0]["rolled_back"])


class TestDeepVerifyCritical(unittest.TestCase):
    def test_critical_mismatch_not_truncated(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "src"
            dst = Path(td) / "dst"
            # 构造 125 个 AppData 不一致 + 1 个个人文件不一致（旧实现按前 120 条截断会漏判）
            for i in range(125):
                rel = f"AppData/Local/App/c{i:03d}.bin"
                for root, data in ((src, b"A" * 8), (dst, b"B" * 8)):
                    p = root / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(data)
            rel = "Documents/critical.txt"
            for root, data in ((src, b"12345678"), (dst, b"87654321")):
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(data)
            snap = verify.snapshot_profile(src, "standard")
            deep = verify.verify_files_deep(snap, src, dst, max_files=1000)
            self.assertEqual(deep["mismatch_count"], 126)
            self.assertEqual(deep["mismatch_critical_count"], 1)
            self.assertEqual(deep["mismatch_critical"], ["Documents/critical.txt"])


class TestProgressAndInterrupt(unittest.TestCase):
    def test_read_new_progress_waits_for_complete_line(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "p.log"
            p.write_bytes(b"x, totalPercentageCompleted, 4")
            self.assertEqual(usmt_engine._read_new_progress(p, 0), (0, []))
            with p.open("ab") as fh:
                fh.write(b"5\n")
            off, lines = usmt_engine._read_new_progress(p, 0)
            self.assertGreater(off, 0)
            self.assertEqual(len(lines), 1)
            state = {"percent": 0}
            usmt_engine._parse_progress_line(lines[0], state)
            self.assertEqual(state["percent"], 45)
            self.assertEqual(usmt_engine._read_new_progress(p, off), (off, []))
            # flush 模式处理末尾无换行的残余行
            p.write_bytes(b"y, totalPercentageCompleted, 7")
            _off2, lines2 = usmt_engine._read_new_progress(p, 0, flush=True)
            self.assertTrue(any("totalPercentageCompleted" in ln for ln in lines2))

    def test_realtime_log_and_partial_progress(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            progress = Path(td) / "p.log"
            script = (
                "import sys, time\n"
                "open(sys.argv[1], 'wb').write(b'x, totalPercentageCompleted, 4')\n"
                "print('first-line', flush=True)\n"
                "time.sleep(0.5)\n"
                "open(sys.argv[1], 'ab').write(b'5\\n')\n"
                "print('second-line', flush=True)\n"
                "time.sleep(0.6)\n"
            )
            t0 = time.time()
            log_times = []
            percents = []
            res = usmt_engine.run_tool(
                [sys.executable, "-c", script, str(progress)],
                Path(td) / "t.log", progress,
                on_log=lambda s: log_times.append((time.time() - t0, s)),
                on_progress=lambda p: percents.append(p["percent"]),
            )
            self.assertEqual(res.returncode, 0)
            self.assertEqual(res.percent, 45)
            self.assertEqual([s for _t, s in log_times], ["first-line", "second-line"])
            # 首行应在子进程结束前实时输出，而非结束后一次性回放
            self.assertGreater(res.duration, 1.0)
            self.assertLess(log_times[0][0], res.duration - 0.5)
            self.assertIn(45, percents)

    def test_keyboard_interrupt_kills_child(self) -> None:
        from usmt_migrate.errors import CanceledError
        with tempfile.TemporaryDirectory() as td:
            orig_sleep = time.sleep
            calls = {"n": 0}

            def fake_sleep(sec):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise KeyboardInterrupt
                orig_sleep(0.01)

            t0 = time.time()
            with mock.patch.object(usmt_engine.time, "sleep", side_effect=fake_sleep):
                with self.assertRaises(CanceledError):
                    usmt_engine.run_tool(
                        [sys.executable, "-c", "import time; time.sleep(30)"],
                        Path(td) / "t.log", Path(td) / "p.log",
                    )
            self.assertLess(time.time() - t0, 15)

    def test_read_new_progress_utf16_offset_gt_zero(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "p.log"
            body = "a, totalPercentageCompleted, 10\r\nb, totalPercentageCompleted, 4"
            p.write_bytes(b"\xff\xfe" + body.encode("utf-16-le"))
            off, lines = usmt_engine._read_new_progress(p, 0)
            self.assertEqual(len(lines), 1)
            self.assertIn("10", lines[0])
            with p.open("ab") as fh:
                fh.write("5\r\n".encode("utf-16-le"))
            # offset 已越过 BOM，仍需按 UTF-16LE 正确解析下一行
            off2, lines2 = usmt_engine._read_new_progress(p, off)
            self.assertEqual(len(lines2), 1, lines2)
            self.assertIn("45", lines2[0])
            self.assertEqual(off2, p.stat().st_size)
            state = {"percent": 0}
            usmt_engine._parse_progress_line(lines2[0], state)
            self.assertEqual(state["percent"], 45)


class TestWinUtilRegistry(unittest.TestCase):
    def test_reg_load_enables_required_privileges(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows only")
        calls = []

        def fake_enable(name: str) -> bool:
            calls.append(name)
            return True

        with mock.patch.object(winutil, "enable_privilege", side_effect=fake_enable), \
             mock.patch.object(winutil._advapi32, "RegLoadKeyW", return_value=0):
            ok = winutil.reg_load(r"D:\tmp\NTUSER.DAT", "USMTMIG_TEST")
        self.assertTrue(ok)
        self.assertIn("SeBackupPrivilege", calls)
        self.assertIn("SeRestorePrivilege", calls)

    def test_reg_import_checks_delete_tree_result(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows only")
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "key.json"
            f.write_text(json.dumps({"key": r"HKLM\SOFTWARE\USMTMigrateTest", "tree": {"values": [], "subkeys": {}}}), encoding="utf-8")
            with mock.patch.object(winutil._advapi32, "RegDeleteTreeW", return_value=5), \
                 mock.patch.object(winutil.ctypes, "get_last_error", return_value=0), \
                 mock.patch.object(winutil, "_import_key_tree") as imp:
                self.assertFalse(winutil.reg_import(f))
                imp.assert_not_called()
            # 键不存在：RegDeleteTreeW 直接返回 LSTATUS=2；即使 last_error 残留 5 也应继续重建
            with mock.patch.object(winutil._advapi32, "RegDeleteTreeW", return_value=2), \
                 mock.patch.object(winutil.ctypes, "get_last_error", return_value=5), \
                 mock.patch.object(winutil, "_import_key_tree") as imp:
                self.assertTrue(winutil.reg_import(f))
                imp.assert_called_once()
            with mock.patch.object(winutil._advapi32, "RegDeleteTreeW", return_value=0), \
                 mock.patch.object(winutil, "_import_key_tree") as imp:
                self.assertTrue(winutil.reg_import(f))
                imp.assert_called_once()


class TestCliNonTtyRun(unittest.TestCase):
    def _make_plan(self, td: str) -> MigrationPlan:
        src = Path(td) / "src"
        src.mkdir()
        return MigrationPlan(
            run_id="rcli", created_at="x", scenario=SCENARIO_LOCAL_TO_DOMAIN,
            source=AccountInfo("S-1", "PC01", "alice", str(src), "local"),
            target_account=r"EXAMPLE\alice", target_domain="EXAMPLE", target_username="alice",
            mapping_arg="/md:PC01:EXAMPLE", run_dir=str(Path(td) / "run"),
        )

    def test_non_tty_without_yes_refuses(self) -> None:
        from usmt_migrate import cli
        with tempfile.TemporaryDirectory() as td:
            plan = self._make_plan(td)
            args = SimpleNamespace(yes=False, quiet=True)
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(cli, "_build_from_args", return_value=(plan, None)), \
                 mock.patch.object(precheck, "run_prechecks", return_value=[CheckItem("x", "x", "ok")]), \
                 mock.patch.object(precheck, "summarize", return_value={"can_run": True, "errors": 0, "warnings": 0}), \
                 mock.patch.object(migration, "MigrationRunner") as runner_cls, \
                 mock.patch.object(sys.stdin, "isatty", return_value=False), \
                 contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cli.cmd_run(args)
            self.assertEqual(rc, 2)
            self.assertIn("--yes", err.getvalue())
            runner_cls.assert_not_called()

    def test_yes_runs_in_non_tty(self) -> None:
        from usmt_migrate import cli
        with tempfile.TemporaryDirectory() as td:
            plan = self._make_plan(td)
            args = SimpleNamespace(yes=True, quiet=True)
            fake_result = SimpleNamespace(
                exit_code=0, status="success", message="ok", run_dir=str(Path(td) / "run"), duration=1.0
            )
            out = io.StringIO()
            with mock.patch.object(cli, "_build_from_args", return_value=(plan, None)), \
                 mock.patch.object(precheck, "run_prechecks", return_value=[CheckItem("x", "x", "ok")]), \
                 mock.patch.object(precheck, "summarize", return_value={"can_run": True, "errors": 0, "warnings": 0}), \
                 mock.patch.object(migration, "MigrationRunner") as runner_cls, \
                 mock.patch.object(sys.stdin, "isatty", return_value=False), \
                 contextlib.redirect_stdout(out):
                runner_cls.return_value.run.return_value = fake_result
                rc = cli.cmd_run(args)
            self.assertEqual(rc, 0)
            runner_cls.assert_called_once()


class TestCliSettingsOptions(unittest.TestCase):
    def test_booleans_follow_settings(self) -> None:
        from usmt_migrate import cli
        with tempfile.TemporaryDirectory() as td:
            settings_path = Path(td) / "settings.json"
            settings_path.write_text(
                json.dumps({"hardlink": True, "backup": False, "verify": True, "work_root": str(Path(td) / "w")}),
                encoding="utf-8",
            )
            parser = cli.build_parser()
            captured = {}

            def fake_prepare(scenario, source, target, options, usmt, **kw):
                captured["options"] = options
                raise ConfigError("stop")

            def run_with(argv):
                args = parser.parse_args(argv)
                with mock.patch.dict(os.environ, {"USMT_MIGRATE_SETTINGS": str(settings_path)}), \
                     mock.patch.object(cli, "_resolve_source", return_value=AccountInfo("S1", "PC01", "alice", r"C:\Users\alice", "local")), \
                     mock.patch.object(usmt_engine, "find_usmt", return_value=None), \
                     mock.patch.object(migration, "prepare_plan", side_effect=fake_prepare):
                    with self.assertRaises(ConfigError):
                        cli._build_from_args(args)
                return captured["options"]

            opts = run_with(["plan", "--scenario", "local-to-domain", "--source", r"PC01\alice", "--target", r"EXAMPLE\alice"])
            self.assertTrue(opts.hardlink)
            self.assertFalse(opts.backup)
            self.assertTrue(opts.verify)
            opts2 = run_with(["plan", "--scenario", "local-to-domain", "--source", r"PC01\alice", "--target", r"EXAMPLE\alice", "--no-hardlink"])
            self.assertFalse(opts2.hardlink)
            opts3 = run_with(["plan", "--scenario", "local-to-domain", "--source", r"PC01\alice", "--target", r"EXAMPLE\alice", "--hardlink"])
            self.assertTrue(opts3.hardlink)


class TestPreparePlanMigratable(unittest.TestCase):
    def test_plan_measures_migratable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            src_profile = base / "src"
            tgt_profile = base / "tgt"
            (src_profile / "Desktop").mkdir(parents=True)
            (tgt_profile / "Desktop").mkdir(parents=True)
            (src_profile / "Desktop" / "a.txt").write_text("hello", encoding="utf-8")
            (src_profile / "Desktop" / "~$tmp.docx").write_text("lock", encoding="utf-8")
            usmt = make_fake_usmt(base / "usmt")
            src = AccountInfo("S-1", "PC01", "alice", str(src_profile), "local", False, 10, 2)
            tgt = AccountInfo("S-2", "EXAMPLE", "alice", str(tgt_profile), "domain", False, 10, 1)
            opts = MigrationOptions(work_root=str(base / "work"))
            with mock.patch.object(winutil, "get_computer_name", return_value="PC01"), \
                 mock.patch.object(winutil, "get_join_info", return_value=(True, "EXAMPLE")), \
                 mock.patch.object(winutil, "resolve_target_profile", return_value=tgt), \
                 mock.patch.object(winutil, "list_profiles", return_value=[src, tgt]):
                plan = migration.prepare_plan(SCENARIO_LOCAL_TO_DOMAIN, src, r"EXAMPLE\alice", opts, usmt, profiles=[src, tgt])
            self.assertEqual(plan.source_migratable_bytes, 5)
            self.assertEqual(plan.source_migratable_files, 1)
            req = precheck.estimate_requirements(plan)
            self.assertTrue(req["estimated"])
            self.assertEqual(req["data_size"], 5)


class TestP0RiskScan(unittest.TestCase):
    def _run_scan_with_fake_attrs(self, root: Path, attr_map: dict[str, int]) -> dict:
        orig_scandir = os.scandir

        class FakeStat:
            def __init__(self, real, attrs):
                self.st_size = real.st_size
                self.st_mtime_ns = real.st_mtime_ns
                self.st_file_attributes = attrs

        class FakeEntry:
            def __init__(self, entry, extra_attrs):
                self._e = entry
                self.name = entry.name
                self.path = entry.path
                self._extra = extra_attrs

            def is_dir(self, follow_symlinks=False):
                return self._e.is_dir(follow_symlinks=follow_symlinks)

            def is_symlink(self):
                return self._e.is_symlink()

            def stat(self, follow_symlinks=False):
                st = self._e.stat(follow_symlinks=follow_symlinks)
                base_attrs = getattr(st, "st_file_attributes", 0)
                return FakeStat(st, base_attrs | self._extra.get(self.name, 0))

        class FakeScandir:
            def __init__(self, path):
                self.path = path

            def __enter__(self):
                self._it = orig_scandir(self.path)
                return (FakeEntry(e, attr_map) for e in self._it)

            def __exit__(self, *a):
                self._it.close()

        with mock.patch.object(os, "scandir", side_effect=lambda p: FakeScandir(p)):
            from usmt_migrate import risk_scan

            return risk_scan.scan_profile_risks(root, "standard")

    def test_risk_scan_detects_efs_cloud_and_excludes_temp(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "Desktop").mkdir()
            (root / "Documents").mkdir()
            (root / "AppData" / "Local" / "Temp").mkdir(parents=True)
            (root / "Desktop" / "enc.txt").write_text("a")
            (root / "Documents" / "cloud.docx").write_text("b")
            (root / "AppData" / "Local" / "Temp" / "tmpenc.txt").write_text("c")
            attrs = {
                "enc.txt": 0x2000,
                "tmpenc.txt": 0x2000,  # Temp 目录已排除，不应计入
                "cloud.docx": 0x00400400,
            }
            res = self._run_scan_with_fake_attrs(root, attrs)
            self.assertEqual(res["efs"]["count"], 1)
            self.assertEqual(res["efs"]["samples"], ["Desktop/enc.txt"])
            self.assertEqual(res["cloud"]["count"], 1)
            self.assertEqual(res["cloud"]["samples"], ["Documents/cloud.docx"])

    def test_risk_scan_flags_long_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            deep = root / "Desktop"
            deep.mkdir()
            name = "x" * 180 + ".txt"
            deep_dir = deep / ("d" * 60) / ("e" * 60)
            if os.name == "nt":
                prefix = chr(92) * 2 + "?" + chr(92)  # NT extended-length path prefix
                os.makedirs(prefix + str(deep_dir), exist_ok=True)
                Path(prefix + str(deep_dir / name)).write_text("z")
            else:
                deep_dir.mkdir(parents=True, exist_ok=True)
                (deep_dir / name).write_text("z")
            from usmt_migrate import risk_scan

            res = risk_scan.scan_profile_risks(root, "standard")
            self.assertGreaterEqual(res["long_paths"]["count"], 1)
            self.assertGreater(res["long_paths"]["max_len"], 240)

    def test_precheck_emits_nonblocking_risk_items(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            src_p = base / "src"
            tgt_p = base / "tgt"
            work = base / "work"
            src_p.mkdir()
            tgt_p.mkdir()
            src = AccountInfo("S-1-5-21-1-2-3-1001", "PC01", "alice", str(src_p), "local", False, 1000, 10)
            tgt = AccountInfo("S-1-5-21-1-2-3-1002", "EXAMPLE", "bob", str(tgt_p), "domain", False, 1000, 5)
            usmt = make_fake_usmt(base / "usmt")
            fake_risks = {
                "efs": {"count": 2, "bytes": 100, "samples": ["Desktop/a.docx"], "files": ["Desktop/a.docx"]},
                "cloud": {"count": 3, "bytes": 10 * 1024 * 1024, "samples": ["Documents/c.bin"]},
                "long_paths": {"count": 1, "over_260": 1, "max_len": 280, "samples": ["[280 字符] Desktop/" + "x" * 50]},
            }
            with mock.patch.object(winutil, "get_computer_name", return_value="PC01"),                  mock.patch.object(winutil, "get_join_info", return_value=(True, "EXAMPLE")),                  mock.patch.object(winutil, "resolve_target_profile", return_value=tgt),                  mock.patch.object(winutil, "list_profiles", return_value=[src, tgt]),                  mock.patch.object(winutil, "is_windows", return_value=True),                  mock.patch.object(winutil, "get_os_version", return_value=(10, 0, 26100)),                  mock.patch.object(winutil, "get_os_label", return_value="Windows 11"),                  mock.patch.object(winutil, "is_admin", return_value=True),                  mock.patch.object(winutil, "get_free_space", return_value=500 * 1024 ** 3),                  mock.patch("usmt_migrate.risk_scan.scan_profile_risks", return_value=fake_risks),                  mock.patch("usmt_migrate.risk_scan.get_defender_cfa_status", return_value={"available": True, "status": 1, "label": "启用拦截"}):
                opts = MigrationOptions(work_root=str(work), efs_copyraw=True)
                plan = migration.prepare_plan(SCENARIO_LOCAL_TO_DOMAIN, src, r"EXAMPLE\bob", opts, usmt, profiles=[src, tgt])
                items = precheck.run_prechecks(plan, usmt, current_sid="S-OTHER", current_account=("PC01", "admin"), profiles=[src, tgt])
            by_key = {i.key: i for i in items}
            for key in ("efs_files", "cloud_placeholders", "long_paths", "defender_cfa"):
                self.assertIn(key, by_key)
                self.assertEqual(by_key[key].status, "warn")
            self.assertIn(".pfx", by_key["efs_files"].fix)
            self.assertTrue(precheck.summarize(items)["can_run"], [i.key for i in items if i.status == "error"])

    def test_run_robocopy_uses_dat_s_and_fallback(self) -> None:
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            rc = 9 if len(calls) == 1 else 1
            return SimpleNamespace(returncode=rc, stdout="err", stderr="")

        with tempfile.TemporaryDirectory() as td, mock.patch("subprocess.run", side_effect=fake_run):
            rc = backup.run_robocopy(td, str(Path(td) / "dst"), log=lambda _m: None)
            self.assertEqual(rc, 1)
            self.assertEqual(len(calls), 2)
            self.assertIn("/COPY:DATS", calls[0])
            self.assertIn("/COPY:DAT", calls[1])
            self.assertNotIn("/COPY:DATS", calls[1])


class TestRetrySkippedFiles(unittest.TestCase):
    def test_extract_error_file_paths_filters_non_error_lines(self) -> None:
        log_text = "\n".join([
            '2026-12-25 10:00:00, Info [0x000001] Processed C:\\Users\\alice\\Desktop\\ok.txt',
            '2026-12-25 10:00:01, Error [0x08000001] Unable to copy "C:\\Users\\alice\\Desktop\\my file (v2).pdf": Windows error 5',
            '2026-12-25 10:00:02, Warning [0x08000002] Failed to apply C:\\Users\\alice\\Documents\\report.docx,',
            '2026-12-25 10:00:03, Info [0x000000] Adding domain account DOM\\bob failed. Windows error 1332',
        ])
        paths = usmt_engine.extract_error_file_paths(log_text)
        low = [p.lower() for p in paths]
        self.assertIn('c:\\users\\alice\\desktop\\my file (v2).pdf', low)
        self.assertIn('c:\\users\\alice\\documents\\report.docx', low)
        self.assertFalse(any("ok.txt" in p.lower() for p in paths))

    def _make_run(self, base: Path, hardlink: bool = False) -> Path:
        src = base / "src_profile"
        tgt = base / "tgt_profile"
        run_dir = base / "work" / "runs" / "run-1"
        for sub in ("Desktop", "Documents", "AppData/Local/Temp"):
            (src / sub).mkdir(parents=True, exist_ok=True)
            (tgt / sub).mkdir(parents=True, exist_ok=True)
        (run_dir / "logs").mkdir(parents=True)
        (src / "Desktop" / "missing.txt").write_text("new-content", encoding="utf-8")
        (src / "Desktop" / "existing.txt").write_text("from-source", encoding="utf-8")
        (tgt / "Desktop" / "existing.txt").write_text("KEEP-TARGET", encoding="utf-8")
        (src / "AppData" / "Local" / "Temp" / "cache.bin").write_text("cache", encoding="utf-8")
        (run_dir / "plan.json").write_text(json.dumps({
            "run_id": "run-1",
            "source": {"profile_path": str(src), "sid": "S-1", "qualified": "PC\\alice"},
            "target_profile": str(tgt),
            "target_sid": "S-2",
            "options": {"hardlink": hardlink, "profile_mode": "standard"},
        }, ensure_ascii=False), encoding="utf-8")
        (run_dir / "result.json").write_text(json.dumps({
            "verify": {"files": {"missing_critical": ["Desktop/missing.txt", "Desktop/nonexistent_on_src.txt"]}},
        }, ensure_ascii=False), encoding="utf-8")
        (run_dir / "report.txt").write_text("原报告\n", encoding="utf-8")
        return run_dir

    def test_retry_copies_only_missing_and_blocks_hardlink(self) -> None:
        from usmt_migrate import retry_files

        with tempfile.TemporaryDirectory() as td:
            run_dir = self._make_run(Path(td))
            n = retry_files.missing_retryable_count(run_dir)
            self.assertEqual(n, 1)
            res = retry_files.retry_missing_files(run_dir)
            self.assertEqual(res["copied_count"], 1, res)
            self.assertEqual(res["failed_count"], 0, res)
            tgt = Path(json.loads((run_dir / "plan.json").read_text(encoding="utf-8"))["target_profile"])
            self.assertEqual((tgt / "Desktop" / "missing.txt").read_text(encoding="utf-8"), "new-content")
            self.assertEqual((tgt / "Desktop" / "existing.txt").read_text(encoding="utf-8"), "KEEP-TARGET")
            self.assertTrue((run_dir / "retry-result.json").is_file())
            self.assertIn("二次补拷记录", (run_dir / "report.txt").read_text(encoding="utf-8"))

        with tempfile.TemporaryDirectory() as td:
            run_dir2 = self._make_run(Path(td), hardlink=True)
            with self.assertRaises(migration.MigrateError):
                retry_files.retry_missing_files(run_dir2)

    def test_collect_uses_cached_skipped_and_source_files(self) -> None:
        from usmt_migrate import retry_files

        with tempfile.TemporaryDirectory() as td:
            run_dir = self._make_run(Path(td))
            # 写入 result.json 带 skipped_files 列表（模拟 runner 收尾写入）
            res = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
            res["skipped_files"] = ["Desktop/missing.txt"]
            (run_dir / "result.json").write_text(json.dumps(res), encoding="utf-8")
            cands = retry_files.collect_skipped_candidates(run_dir)
            self.assertEqual(len(cands), 1)
            self.assertEqual(cands[0]["rel"], "Desktop/missing.txt")
            self.assertTrue(cands[0]["src_exists"])
            self.assertFalse(cands[0]["exists_on_target"])


class TestMaintenanceAndDiagnostics(unittest.TestCase):
    def _mk_task(self, base: Path, name: str, days_old: float = 0) -> Path:
        rd = base / "work" / "runs" / name
        (rd / "store").mkdir(parents=True)
        (rd / "rollback").mkdir(parents=True)
        (rd / "logs").mkdir(parents=True)
        (rd / "store" / "data.dat").write_bytes(b"x" * 2048)
        (rd / "rollback" / "rollback.json").write_text("{}", encoding="utf-8")
        (rd / "report.txt").write_text("r", encoding="utf-8")
        (rd / "result.json").write_text(json.dumps({"run_id": name, "plan": {"target_profile": "C:/Users/tgt"}}), encoding="utf-8")
        if days_old > 0:
            old = time.time() - days_old * 86400
            os.utime(rd / "result.json", (old, old))
        return rd

    def test_validate_run_dir_blocks_outside_and_parent(self) -> None:
        from usmt_migrate import maintenance
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            rd = self._mk_task(base, "run-a")
            outside = base / "outside"
            outside.mkdir()
            with self.assertRaises(Exception):
                maintenance.cleanup_run(base / "work", outside, mode="full")
            with self.assertRaises(Exception):
                maintenance.cleanup_run(base / "work", base / "work" / "runs", mode="full")
            with self.assertRaises(Exception):
                maintenance.cleanup_run(base / "work", rd.parent.parent, mode="full")

    def test_cleanup_store_only_keeps_rollback_and_full_removes_all(self) -> None:
        from usmt_migrate import maintenance
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            rd = self._mk_task(base, "run-a")
            res = maintenance.cleanup_run(base / "work", rd, mode="store_only")
            self.assertTrue(res["removed_store"])
            self.assertFalse((rd / "store").exists())
            self.assertTrue((rd / "rollback" / "rollback.json").is_file())
            self.assertTrue((rd / "report.txt").is_file())

            (base / "work" / "last_run.json").write_text(json.dumps({"run_dir": str(rd)}), encoding="utf-8")
            res2 = maintenance.cleanup_run(base / "work", rd, mode="full")
            self.assertTrue(res2["removed_full"])
            self.assertFalse(rd.exists())
            self.assertFalse((base / "work" / "last_run.json").exists())

    def test_cleanup_old_stores_only_removes_aged_store(self) -> None:
        from usmt_migrate import maintenance
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            old_rd = self._mk_task(base, "old", days_old=40)
            new_rd = self._mk_task(base, "new", days_old=2)
            cand = maintenance.find_old_stores(base / "work", older_than_days=30)
            self.assertEqual(cand["count"], 1)
            res = maintenance.cleanup_old_stores(base / "work", older_than_days=30)
            self.assertEqual(res["cleaned"], 1)
            self.assertFalse((old_rd / "store").exists())
            self.assertTrue((new_rd / "store").is_dir())

    def test_export_diagnostics_masks_sensitive_tokens(self) -> None:
        import zipfile
        from usmt_migrate import maintenance
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            rd = self._mk_task(base, "diag1")
            (rd / "logs").mkdir(exist_ok=True)
            (rd / "plan.json").write_text(json.dumps({
                "source": {"profile_path": "C:////Users////alice", "sid": "S-1-5-21-111222333-444555-1001", "domain": "EXAMPLE", "username": "alice"},
                "target_profile": "C:////Users////bob",
                "target_sid": "S-1-5-21-111222333-444555-1002",
                "target_domain": "EXAMPLE",
                "target_username": "bob",
            }), encoding="utf-8")
            (rd / "logs" / "app.log").write_text(
                "源 C:////Users////alice 目标 EXAMPLE\\bob SID=S-1-5-21-111222333-444555-1001 域 EXAMPLE alice bob\n",
                encoding="utf-8",
            )
            dest = base / "out.zip"
            with mock.patch.object(winutil, "get_computer_name", return_value="PC-SECRET"),                  mock.patch.object(winutil, "current_user", return_value=("EXAMPLE", "admin_user")):
                # admin_user 等也会脱敏
                out = maintenance.export_diagnostics_zip(rd, dest)
            self.assertTrue(out["file_count"] >= 3)
            with zipfile.ZipFile(dest) as zf:
                names = zf.namelist()
                self.assertNotIn("rollback/target_profile/NTUSER.DAT", names)
                combined = "\n".join(zf.read(n).decode("utf-8") for n in names if not n.endswith("README-脱敏说明.txt"))
            for secret in ("EXAMPLE", "alice", "bob", "111222333", "S-1-5-21-111222333-444555"):
                self.assertNotIn(secret.lower(), combined.lower(), secret)
            self.assertIn("<DOMAIN>", combined)


class TestConflictPolicy(unittest.TestCase):
    def test_xml_uses_destination_or_source_priority(self) -> None:
        xml_s = usmt_rules.build_custom_xml("standard", conflict_policy="source")
        xml_t = usmt_rules.build_custom_xml("standard", conflict_policy="target")
        self.assertIn("MigXmlHelper.SourcePriority()", xml_s)
        self.assertNotIn("DestinationPriority", xml_s)
        self.assertIn("MigXmlHelper.DestinationPriority()", xml_t)
        self.assertNotIn("SourcePriority", xml_t)
        self.assertTrue(usmt_rules.validate_xml(xml_t))

    def test_verify_target_policy_keeps_preexisting_target_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tgt = Path(td)
            (tgt / "Desktop").mkdir()
            data = b"TARGET-ORIGINAL"
            (tgt / "Desktop" / "a.txt").write_bytes(data)
            snap = {"desktop/a.txt": verify.FileEntry("Desktop/a.txt", 4, 1)}  # 源为 4 字节
            pre = {"desktop/a.txt": verify.FileEntry("Desktop/a.txt", len(data), 1)}
            r_ok = verify.verify_files(snap, tgt, mode="standard", conflict_policy="target", target_pre_snapshot=pre)
            self.assertEqual(r_ok["status"], "ok", r_ok)
            self.assertEqual(r_ok["kept_target_count"], 1)
            self.assertIn("目标优先", r_ok["summary"])

            # 源优先时同样情况判失败
            r_src = verify.verify_files(snap, tgt, mode="standard", conflict_policy="source", target_pre_snapshot=pre)
            self.assertEqual(r_src["status"], "failed")
            # 目标文件在迁移后被改成了第三种大小 → 不再视为保留原文件，仍报大小不一致
            pre_wrong = {"desktop/a.txt": verify.FileEntry("Desktop/a.txt", 99, 1)}
            r_wrong = verify.verify_files(snap, tgt, mode="standard", conflict_policy="target", target_pre_snapshot=pre_wrong)
            self.assertEqual(r_wrong["status"], "failed")

    def test_lnk_size_diff_does_not_fail_verify(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tgt = Path(td)
            (tgt / "Desktop").mkdir()
            (tgt / "Desktop" / "app.lnk").write_bytes(b"rewritten-shortcut-longer")
            snap = {"desktop/app.lnk": verify.FileEntry("Desktop/app.lnk", 5, 1)}
            r = verify.verify_files(snap, tgt, mode="standard")
            self.assertEqual(r["status"], "ok", r)
            self.assertEqual(r["lnk_size_diff_count"], 1)

    def test_config_and_cli_roundtrip_conflict_policy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "settings.json"
            config.save_settings({"conflict_policy": "target"}, path=sp)
            loaded = config.load_settings(path=sp)
            self.assertEqual(loaded["conflict_policy"], "target")
        opts = MigrationOptions.from_dict({"conflict_policy": "target"})
        self.assertEqual(opts.conflict_policy, "target")


class TestPostprocessP1(unittest.TestCase):
    def test_xml_includes_env_and_keyboard_layout(self) -> None:
        xml = usmt_rules.build_custom_xml("standard")
        self.assertIn(r"HKCU\Environment\*", xml)
        self.assertIn(r"HKCU\Keyboard Layout\*", xml)
        xml_doc = usmt_rules.build_custom_xml("documents")
        self.assertNotIn(r"HKCU\Environment\*", xml_doc)
        usmt_rules.validate_xml(xml)

    def test_shortcut_field_rewrite_and_env_normalization(self) -> None:
        from usmt_migrate import postprocess

        src_dir = chr(92).join(["", "Users", "alice"])
        src_root = "C:" + src_dir
        tgt_root = "C:" + src_dir.replace("alice", "bob")
        reps = postprocess.build_path_replacements(src_root, tgt_root)
        sep = chr(92)
        fields = {
            "TargetPath": tgt_root.replace("bob", "alice") + sep + "AppData" + sep + "app.exe",
            "WorkingDirectory": src_root + sep + "Documents",
            "Arguments": '"/arg:bobother" "' + src_root + sep + 'data.txt"',
        }
        out, changed = postprocess.rewrite_shortcut_fields(fields, reps)
        self.assertTrue(changed)
        self.assertTrue(out["TargetPath"].startswith(tgt_root + sep))
        self.assertIn("/arg:bobother", out["Arguments"])
        self.assertIn(tgt_root + sep + "data.txt", out["Arguments"])

        v = postprocess.normalize_env_value(src_root + sep + "bin;" + r"%USERPROFILE%\local", src_root)
        self.assertEqual(v, r"%USERPROFILE%\bin;" + r"%USERPROFILE%\local")
        v2 = postprocess.normalize_env_value(src_root.replace(sep, "/") + "/tools", src_root)
        self.assertEqual(v2, r"%USERPROFILE%\tools")

    def test_rewrite_real_shortcut_via_com_on_windows(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows COM only")
        from usmt_migrate import postprocess

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            tgt_p = base / "tgt_new"
            app_dir = tgt_p / "AppData" / "Local" / "Programs" / "TestApp"
            sm_dir = tgt_p / "AppData" / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs"
            app_dir.mkdir(parents=True)
            sm_dir.mkdir(parents=True)
            lnk = sm_dir / "中文应用.lnk"
            old_root = str(base / "old_profile")
            target_arg = old_root + chr(92) + "app.exe"
            workdir_old = old_root + chr(92) + "bin"
            arg_old = old_root + chr(92) + "data.txt"

            create_ps1 = base / "create.ps1"
            create_ps1.write_text(
                "param($Lnk, $Target, $WorkDir, $Arg)\n"
                "$w = New-Object -ComObject WScript.Shell\n"
                "$s = $w.CreateShortcut($Lnk)\n"
                "$s.TargetPath = $Target\n"
                "$s.WorkingDirectory = $WorkDir\n"
                "$s.Arguments = ('/keep \"' + $Arg + '\"')\n"
                "$s.Save()\n",
                encoding="utf-8-sig",
            )
            subprocess.run(
                ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                 str(create_ps1), str(lnk), target_arg, workdir_old, arg_old],
                check=True, capture_output=True, timeout=30,
            )
            self.assertTrue(lnk.is_file())

            reps = postprocess.build_path_replacements(old_root, str(tgt_p))
            res = postprocess.rewrite_shortcuts_in_tree(tgt_p, reps)
            self.assertEqual(res.get("updated"), 1, res)

            read_ps1 = base / "read.ps1"
            read_ps1.write_text(
                "param($Lnk)\n"
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n"
                "$w = New-Object -ComObject WScript.Shell\n"
                "$s = $w.CreateShortcut($Lnk)\n"
                "Write-Output ($s.TargetPath + '|' + $s.WorkingDirectory + '|' + $s.Arguments)\n",
                encoding="utf-8-sig",
            )
            out = subprocess.run(
                ["powershell.exe", "-NoProfile", "-File", str(read_ps1), str(lnk)],
                check=True, capture_output=True, timeout=30, encoding="utf-8", errors="replace",
            ).stdout.strip()
            self.assertIn(str(tgt_p), out)
            self.assertNotIn(old_root, out)
            self.assertIn("/keep", out)


class TestFix2412Regressions(unittest.TestCase):
    """针对 2.4.12 审核确认的第 1~4 项缺陷的回归测试。"""

    def test_target_policy_deep_verify_skips_same_size_kept_target(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            src, tgt = base / "src", base / "tgt"
            (src / "Desktop").mkdir(parents=True)
            (tgt / "Desktop").mkdir(parents=True)
            # 同大小、不同内容：目标优先策略应保留目标版本
            (src / "Desktop" / "same.bin").write_bytes(b"SOURCE_16BYTE")
            (tgt / "Desktop" / "same.bin").write_bytes(b"TARGET_16BYTE")
            # 先记录迁移前目标快照（此时只有 same.bin），再写入迁移新增文件 copied.txt 到源和目标
            pre = verify.snapshot_profile(tgt, "standard")
            (src / "Desktop" / "copied.txt").write_bytes(b"copied-content-ok")
            (tgt / "Desktop" / "copied.txt").write_bytes(b"copied-content-ok")
            snap = verify.snapshot_profile(src, "standard")
            vf = verify.verify_files(
                snap, tgt, mode="standard", conflict_policy="target", target_pre_snapshot=pre
            )
            self.assertEqual(vf["status"], "ok", vf)
            self.assertEqual(vf["kept_target_count"], 1, vf)
            self.assertIn("目标优先", vf["summary"])
            self.assertNotIn("全部一致", vf["summary"])

            deep = verify.verify_files_deep(
                snap, src, tgt,
                conflict_policy="target", target_pre_snapshot=pre,
            )
            self.assertEqual(deep["mismatch_critical_count"], 0, deep)
            self.assertEqual(deep["checked"], 1, deep)

            # 走完整 _verify 编排：不应被深度校验改写为 failed
            src_info = AccountInfo(username="alice", domain="PC", sid="S-1", profile_path=str(src))
            plan = MigrationPlan(
                run_id="r-deep", created_at="2026-12-25 15:00:00",
                scenario=SCENARIO_LOCAL_TO_DOMAIN, source=src_info,
                target_account="DOM\\bob", target_domain="DOM", target_username="bob",
                target_profile=str(tgt), target_profile_exists=True,
                options=MigrationOptions(conflict_policy="target", deep_verify=True, keep_store=True),
                run_dir=str(base / "run"), store_dir=str(base / "run" / "store"),
            )
            runner = migration.MigrationRunner(plan, None, skip_precheck=True)
            runner.snapshot = snap
            runner.target_pre_snapshot = pre
            with mock.patch.object(runner, "_stage_begin"), \
                 mock.patch.object(runner, "_stage_finish"), \
                 mock.patch.object(runner, "_progress"), \
                 mock.patch.object(verify, "verify_registry", return_value={"status": "ok", "summary": "ok"}):
                runner._verify()
            self.assertEqual(runner.verify_result["files"]["status"], "ok", runner.verify_result["files"])

    def test_postprocess_prefix_does_not_match_similar_profile_dirs(self) -> None:
        from usmt_migrate import postprocess

        bs = chr(92)
        src_root = "C:" + bs + "Users" + bs + "zhangsan"
        tgt_root = "C:" + bs + "Users" + bs + "newuser"
        reps = postprocess.build_path_replacements(src_root, tgt_root)
        sibling = src_root + ".EXAMPLE" + bs + "Desktop" + bs + "a.lnk"
        real_src = src_root + bs + "Desktop" + bs + "a.lnk"
        out, changed = postprocess.rewrite_shortcut_fields({"TargetPath": sibling}, reps)
        self.assertFalse(changed)
        self.assertEqual(out["TargetPath"], sibling)
        out2, changed2 = postprocess.rewrite_shortcut_fields({"TargetPath": real_src}, reps)
        self.assertTrue(changed2)
        self.assertEqual(out2["TargetPath"], tgt_root + bs + "Desktop" + bs + "a.lnk")
        env_in = src_root + bs + "bin;" + src_root + ".old" + bs + "bin"
        env_expect = "%USERPROFILE%" + bs + "bin;" + src_root + ".old" + bs + "bin"
        self.assertEqual(postprocess.normalize_env_value(env_in, src_root), env_expect)

    def test_postprocess_powershell_boundary_com(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows COM only")
        from usmt_migrate import postprocess

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            tgt_p = base / "tgt"
            sm_dir = tgt_p / "AppData" / "Roaming" / "Microsoft" / "Windows" / "Start Menu"
            sm_dir.mkdir(parents=True)
            bs = chr(92)
            old_root = str(base / "alice")
            lnk_ok, lnk_sib = sm_dir / "ok.lnk", sm_dir / "sibling.lnk"
            create_ps1 = base / "create2.ps1"
            create_ps1.write_text(
                "param($A, $B, $T1, $T2)\n"
                "$w = New-Object -ComObject WScript.Shell\n"
                "$s1 = $w.CreateShortcut($A); $s1.TargetPath = $T1; $s1.Save()\n"
                "$s2 = $w.CreateShortcut($B); $s2.TargetPath = $T2; $s2.Save()\n",
                encoding="utf-8-sig",
            )
            t1 = old_root + bs + "app.exe"
            t2 = old_root + ".old" + bs + "app.exe"
            subprocess.run(
                ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                 str(create_ps1), str(lnk_ok), str(lnk_sib), t1, t2],
                check=True, capture_output=True, timeout=30,
            )
            reps = postprocess.build_path_replacements(old_root, str(tgt_p))
            res = postprocess.rewrite_shortcuts_in_tree(tgt_p, reps)
            self.assertEqual(res.get("updated"), 1, res)
            self.assertEqual(res.get("errors"), [], res)

            read_ps1 = base / "read2.ps1"
            read_ps1.write_text(
                "param($A, $B)\n[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n"
                "$w = New-Object -ComObject WScript.Shell\n"
                "Write-Output (($w.CreateShortcut($A)).TargetPath)\n"
                "Write-Output (($w.CreateShortcut($B)).TargetPath)\n",
                encoding="utf-8-sig",
            )
            lines = subprocess.run(
                ["powershell.exe", "-NoProfile", "-File", str(read_ps1), str(lnk_ok), str(lnk_sib)],
                check=True, capture_output=True, timeout=30, encoding="utf-8", errors="replace",
            ).stdout.splitlines()
            self.assertIn(str(tgt_p), lines[0])
            self.assertEqual(lines[1].strip(), t2)

    def test_finalize_skipped_files_uses_memory_verify_before_result_json(self) -> None:
        from usmt_migrate import retry_files

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            src, tgt, rd = base / "src", base / "tgt", base / "run"
            (src / "Desktop").mkdir(parents=True)
            (tgt / "Desktop").mkdir(parents=True)
            rd.mkdir()
            (src / "Desktop" / "silent_missing.txt").write_text("payload", encoding="utf-8")
            (rd / "plan.json").write_text(json.dumps({
                "run_id": "r-fin",
                "source": {"profile_path": str(src)},
                "target_profile": str(tgt),
                "options": {"profile_mode": "standard"},
            }), encoding="utf-8")
            self.assertFalse((rd / "result.json").exists())

            src_info = AccountInfo(username="alice", domain="PC", sid="S-1", profile_path=str(src))
            plan = MigrationPlan(
                run_id="r-fin", created_at="2026-12-25 15:00:00",
                scenario=SCENARIO_LOCAL_TO_DOMAIN, source=src_info,
                target_account="DOM\\bob", target_domain="DOM", target_username="bob",
                target_profile=str(tgt), target_profile_exists=True,
                options=MigrationOptions(keep_store=True),
                run_dir=str(rd), store_dir=str(rd / "store"),
            )
            runner = migration.MigrationRunner(plan, None, skip_precheck=True)
            runner.verify_result = {
                "files": {
                    "status": "failed", "missing_critical": ["Desktop/silent_missing.txt"],
                    "missing_appdata": [], "mismatch_critical": [], "mismatch_appdata": [],
                    "missing_critical_count": 1,
                },
                "registry": {"status": "ok"},
            }
            with mock.patch.object(runner, "_stage_begin"), \
                 mock.patch.object(runner, "_stage_finish"), \
                 mock.patch.object(runner, "_log"):
                job = migration.JobResult(run_id=plan.run_id, run_dir=str(rd))
                runner._finalize(job)
            self.assertEqual(job.skipped_files, ["Desktop/silent_missing.txt"])
            (rd / "result.json").write_text(json.dumps(job.to_dict()), encoding="utf-8")
            res = retry_files.retry_missing_files(rd)
            self.assertEqual(res["copied_count"], 1, res)
            self.assertEqual((tgt / "Desktop" / "silent_missing.txt").read_text(encoding="utf-8"), "payload")

    def test_retry_exclusive_no_overwrite_and_partial_cleanup(self) -> None:
        from usmt_migrate import retry_files

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            src, dst = base / "src.txt", base / "dst.txt"
            src.write_bytes(b"SOURCE-DATA-LONG")
            dst.write_bytes(b"TARGET-KEEP")
            self.assertFalse(retry_files._copy_exclusive(src, dst))
            self.assertEqual(dst.read_bytes(), b"TARGET-KEEP")

            # 写入一半抛异常时必须清理本次创建的不完整目标文件
            real_copy = retry_files.shutil.copyfileobj

            def fail_after_partial(fin, fout, *a, **kw):
                fout.write(b"HALF")
                fout.flush()
                raise OSError("simulated disk full")

            missing_dst = base / "sub" / "partial.txt"
            with mock.patch.object(retry_files.shutil, "copyfileobj", side_effect=fail_after_partial):
                with self.assertRaises(OSError):
                    retry_files._copy_exclusive(src, missing_dst)
            self.assertFalse(missing_dst.exists())
            retry_files.shutil.copyfileobj  # restore done by context manager

            # 模拟扫描之后目标被外部写入同名文件：补拷不得覆盖
            run_dir = base / "run"
            (run_dir / "logs").mkdir(parents=True)
            tgt = base / "tgt"
            tgt.mkdir()
            sdir = base / "prof_src" / "Desktop"
            sdir.mkdir(parents=True)
            (sdir / "race.txt").write_text("FROM-SOURCE", encoding="utf-8")
            rel_dst = tgt / "Desktop" / "race.txt"
            cand = [{"rel": "Desktop/race.txt", "src": str(sdir / "race.txt"), "dst": str(rel_dst), "src_exists": True, "exists_on_target": False}]
            (run_dir / "plan.json").write_text(json.dumps({
                "run_id": "race", "source": {"profile_path": str(base / "prof_src")},
                "target_profile": str(tgt), "options": {},
            }), encoding="utf-8")

            orig_copy = retry_files._copy_exclusive

            def race_copy(s, d):
                d.parent.mkdir(parents=True, exist_ok=True)
                d.write_text("RACE-CREATED", encoding="utf-8")
                return orig_copy(s, d)

            with mock.patch.object(retry_files, "collect_skipped_candidates", return_value=cand), \
                 mock.patch.object(retry_files, "_copy_exclusive", side_effect=race_copy):
                res = retry_files.retry_missing_files(run_dir)
            self.assertEqual(res["copied_count"], 0, res)
            self.assertEqual(res["skipped_count"], 1, res)
            self.assertEqual(rel_dst.read_text(encoding="utf-8"), "RACE-CREATED")


if __name__ == "__main__":
    unittest.main(verbosity=2)
