"""图形界面冒烟测试（需要带 tkinter 的 Python，例如 py -3 tests/gui_smoke.py）。

不执行真实迁移，仅验证界面构建、场景切换、目标检测、前置检查、历史对话框与结果卡片渲染。
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    import tkinter  # noqa: F401
except Exception as exc:  # pragma: no cover
    print(f"SKIP: 当前 Python 不含 tkinter（{exc}）。请使用完整安装版 Python（如 py -3）。")
    sys.exit(0)

_tmp_settings = Path(tempfile.gettempdir()) / "usmt_gui_smoke_settings.json"
os.environ["USMT_MIGRATE_SETTINGS"] = str(_tmp_settings)

from usmt_migrate import winutil
from usmt_migrate.migration import JobResult
from usmt_migrate.models import SCENARIO_DOMAIN_TO_DOMAIN, SCENARIO_LOCAL_TO_DOMAIN, STATUS_SUCCESS


def pump(app, seconds: float) -> None:
    end = time.time() + seconds
    while time.time() < end:
        app.update_idletasks()
        app.update()
        time.sleep(0.02)


def main() -> int:
    checks = 0
    winutil.enable_dpi_awareness()
    from usmt_migrate.gui import MigrateApp, CheckRow

    app = MigrateApp()
    try:
        pump(app, 2.2)
        assert app.step == 0 and len(app.pages) == 4
        checks += 3
        assert app.source is not None, "应至少发现一个本机配置文件"
        checks += 1

        # 场景切换
        app._set_scenario(SCENARIO_DOMAIN_TO_DOMAIN)
        pump(app, 0.2)
        assert app.card_d2d.selected and not app.card_l2d.selected
        app._set_scenario(SCENARIO_LOCAL_TO_DOMAIN)
        pump(app, 0.2)
        assert app.card_l2d.selected
        checks += 2

        # 源与目标
        app._go_step(1)
        local_profiles = [p for p in app._source_view if p.kind == "local"]
        if local_profiles:
            idx = app._source_view.index(local_profiles[0])
            app.source_combo.current(idx)
            app._on_source_selected()
            pump(app, 0.2)
        other = next((p for p in app.profiles if app.source and p.sid != app.source.sid), None)
        if other is not None:
            app.var_target.set(other.qualified)
            app._schedule_target_check()
            pump(app, 1.2)
            assert app.target_status in ("found", "missing"), app.target_status
            assert "\\" in app.lbl_mapping.cget("text") or app.lbl_mapping.cget("text") == "—"
            checks += 2

        # 迁移内容与选项
        app._go_step(2)
        pump(app, 0.3)
        old = app.var_backup.get()
        app.var_backup.set(not old)
        app._on_option_changed()
        assert app.var_backup.get() != old
        app.var_backup.set(old)
        app._set_mode("full")
        assert app.var_mode.get() == "full" and app.mode_cards["full"].selected
        app._set_mode("standard")
        assert "预计需要" in app.lbl_estimate.cget("text")
        checks += 4

        # 自定义复选框
        row = CheckRow(app, app.theme, app.var_deep, "测试")
        before = app.var_deep.get()
        row._toggle()
        assert app.var_deep.get() != before
        row._toggle()
        row.destroy()
        checks += 2

        # 回滚备份与硬链接互斥（防止勾选“创建回滚备份”但下方显示“回滚备份未启用”）
        app.var_backup.set(True)
        app.var_hardlink.set(False)
        app._on_option_changed(app.var_backup)
        app.cb_backup._toggle()  # 先切到 False
        app.cb_backup._toggle()  # 再切回 True
        assert app.var_backup.get() is True
        app.var_hardlink.set(True)
        app._on_option_changed(app.var_hardlink)
        assert app.var_backup.get() is False and not app.cb_backup.enabled
        assert "回滚备份未启用（硬链接模式）" in app.lbl_estimate.cget("text")
        cb_row = app.cb_backup
        cb_row._toggle()  # 禁用状态下点击不应改变变量
        assert app.var_backup.get() is False
        s = app._collect_settings()
        assert s["backup"] is True and s["hardlink"] is True  # 持久化保留备份偏好
        app.var_hardlink.set(False)
        app._on_option_changed(app.var_hardlink)
        assert app.var_backup.get() is True and app.cb_backup.enabled
        checks += 6

        # 同名冲突策略下拉选择
        app._set_conflict_policy("target")
        assert app.var_conflict_policy.get() == "target" and app._collect_options().conflict_policy == "target"
        app._set_conflict_policy("source")
        checks += 1

        # 执行页前置检查
        app._go_step(3)
        pump(app, 2.0)
        assert app.checks or app._precheck_error, "前置检查应产生结果或错误提示"
        if app.checks:
            assert "can_run" in app.check_summary
            assert app.lbl_check_summary.cget("text")
            checks += 2
        else:
            checks += 1

        # 历史对话框
        app._open_history()
        pump(app, 0.4)
        assert app.history_dialog is not None and app.history_dialog.winfo_exists()
        assert app.history_dialog.btn_diag is not None and app.history_dialog.btn_clean_store is not None
        assert app.history_dialog.btn_clean_full is not None
        checks += 1
        app.history_dialog.destroy()
        checks += 1

        # 结果卡片渲染
        fake = JobResult(
            run_id="smoke-test", status=STATUS_SUCCESS, exit_code=0, message="迁移完成，文件与注册表校验通过",
            duration=12.3, run_dir=str(app.plan_obj.run_dir if app.plan_obj else ROOT),
            verify={"files": {"summary": "全部一致：10 个文件"}, "registry": {"summary": "HKCU\\Software 键数量：源 10 → 目标 10"}},
            stages={"scan": {"status": "done"}, "load": {"status": "done"}, "verify": {"status": "done"}},
        )
        app._on_runner_done(fake.to_dict())
        pump(app, 0.4)
        assert app.result is not None and app.result_card.winfo_ismapped()
        assert "迁移完成" in app.lbl_result_title.cget("text")
        checks += 2

        # 补拷/历史清理期间的并发互斥保护（2.4.12 审核第 4 项）
        from unittest import mock
        from usmt_migrate import gui as gui_mod

        app._retrying = True
        app._update_footer()
        with mock.patch.object(gui_mod.messagebox, "askyesno", return_value=True) as ask_mock, \
             mock.patch.object(gui_mod.messagebox, "showwarning"):
            app._start_migration()
            assert not app.running and ask_mock.call_count == 0
            app._on_close()
            assert app.winfo_exists()
            app._rollback_last_result()
        assert str(app.btn_exit["state"]) == "disabled"
        app._retrying = False
        app._update_footer()
        assert str(app.btn_exit["state"]) == "normal"
        checks += 5

        app.history_dialog = None
        app._open_history()
        pump(app, 0.2)
        hd = app.history_dialog
        hd._busy = True
        with mock.patch.object(gui_mod.messagebox, "showwarning"):
            hd._close_requested()
            assert hd.winfo_exists()
            app._start_migration()
        assert not app.running and hd._busy
        hd._busy = False
        hd._close_requested()
        assert not hd.winfo_exists()
        app.history_dialog = None
        checks += 3

        # 关闭保护：不运行时应能保存设置
        app._save_settings(silent=True)
        checks += 1
        print(f"GUI SMOKE OK：{checks} 项断言通过")
        return 0
    except Exception:
        traceback.print_exc()
        print("GUI SMOKE FAILED")
        return 1
    finally:
        try:
            app._closing = True
            app.destroy()
        except Exception:
            pass
        try:
            _tmp_settings.unlink(missing_ok=True)
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
