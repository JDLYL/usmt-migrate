"""图形界面：向导式 USMT 用户状态迁移工具（tkinter / ttk）。"""

from __future__ import annotations

import ctypes
import os
import queue
import sys
import threading
import time
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
import tkinter as tk

from . import APP_NAME, APP_VERSION, backup, config, installer, maintenance, migration, precheck, retry_files, usmt_engine, verify, winutil
from .errors import MigrateError
from .models import (
    AccountInfo,
    CheckItem,
    DEFAULT_WORK_ROOT,
    EXIT_OK,
    MigrationOptions,
    PROFILE_MODE_DESCRIPTIONS,
    PROFILE_MODE_LABELS,
    SCENARIO_DOMAIN_TO_DOMAIN,
    SCENARIO_LABELS,
    SCENARIO_LOCAL_TO_DOMAIN,
    STATUS_CANCELED,
    STATUS_FAILED,
    STATUS_SUCCESS,
    STATUS_WARNING,
)
from .ui_theme import COLORS, Theme

C = COLORS

STAGE_DEFS = [
    ("precheck", "检查"),
    ("prepare", "准备"),
    ("backup", "备份"),
    ("scan", "采集"),
    ("load", "加载"),
    ("verify", "校验"),
]


# ---------------------------------------------------------------------------
# 基础控件
# ---------------------------------------------------------------------------

class ScrollFrame(tk.Frame):
    """带垂直滚动条的容器，内部使用 .inner 放置内容。"""

    def __init__(self, parent, theme: Theme, bg: str = C["card"], height: int = 0, **kw):
        super().__init__(parent, bg=bg, **kw)
        self.theme = theme
        self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0, bd=0, height=height)
        self.vsb = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview, style="Card.Vertical.TScrollbar")
        self.canvas.configure(yscrollcommand=self.vsb.set)
        self.inner = tk.Frame(self.canvas, bg=bg)
        self._win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.vsb.grid(row=0, column=1, sticky="ns")
        self.rowconfigure(0, weight=1)
        self.columnconfigure(0, weight=1)
        self.inner.bind("<Configure>", self._on_inner)
        self.canvas.bind("<Configure>", self._on_canvas)
        self.canvas.bind("<Enter>", self._bind_wheel)
        self.canvas.bind("<Leave>", self._unbind_wheel)

    def _on_inner(self, _event=None) -> None:
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _on_canvas(self, event) -> None:
        self.canvas.itemconfigure(self._win, width=event.width)

    def _bind_wheel(self, _event=None) -> None:
        self.canvas.bind_all("<MouseWheel>", self._on_wheel)

    def _unbind_wheel(self, _event=None) -> None:
        self.canvas.unbind_all("<MouseWheel>")

    def _on_wheel(self, event) -> None:
        if self.inner.winfo_reqheight() > self.canvas.winfo_height():
            self.canvas.yview_scroll(int(-event.delta / 120), "units")

    def scroll_top(self) -> None:
        self.canvas.yview_moveto(0)


class StepItem(tk.Frame):
    """左侧步骤导航项。"""

    def __init__(self, parent, theme: Theme, index: int, title: str, subtitle: str, command):
        super().__init__(parent, bg=C["card"], cursor="hand2")
        self.theme = theme
        self.index = index
        self.command = command
        self.state = "pending"
        self.accent = tk.Frame(self, width=theme.px(4), bg=C["card"])
        self.accent.pack(side="left", fill="y")
        self.body = tk.Frame(self, bg=C["card"])
        self.body.pack(side="left", fill="both", expand=True, padx=(theme.px(10), theme.px(6)), pady=theme.px(9))
        self.dot = tk.Canvas(self.body, width=theme.px(26), height=theme.px(26), bg=C["card"], highlightthickness=0)
        self.dot.pack(side="left", anchor="n")
        self.dot_id_bg = self.dot.create_oval(2, 2, theme.px(26) - 2, theme.px(26) - 2, fill=C["chip_bg"], outline="")
        self.dot_id_tx = self.dot.create_text(theme.px(13), theme.px(13), text=str(index + 1), font=theme.fonts["small_bold"], fill=C["muted"])
        texts = tk.Frame(self.body, bg=C["card"])
        texts.pack(side="left", fill="x", expand=True, padx=(theme.px(9), 0))
        self.lbl_title = tk.Label(texts, text=title, font=theme.fonts["body_bold"], fg=C["muted"], bg=C["card"], anchor="w")
        self.lbl_title.pack(anchor="w")
        self.lbl_sub = tk.Label(texts, text=subtitle, font=theme.fonts["tiny"], fg=C["faint"], bg=C["card"], anchor="w")
        self.lbl_sub.pack(anchor="w")
        self._bind_all(self)

    def _bind_all(self, widget) -> None:
        widget.bind("<Button-1>", self._clicked)
        for child in widget.winfo_children():
            self._bind_all(child)

    def _clicked(self, _event=None) -> None:
        self.command(self.index)

    def set_state(self, state: str) -> None:
        self.state = state
        if state == "active":
            bg = C["primary_soft"]
            self.accent.configure(bg=C["primary"])
            self.dot.configure(bg=bg)
            self.dot.itemconfigure(self.dot_id_bg, fill=C["primary"])
            self.dot.itemconfigure(self.dot_id_tx, text=str(self.index + 1), fill="#FFFFFF")
            self.lbl_title.configure(fg=C["primary"], bg=bg)
            self.lbl_sub.configure(fg=C["primary_hover"], bg=bg)
            for w in (self.body, self.dot, self.lbl_title.master, self.lbl_title, self.lbl_sub):
                w.configure(bg=bg)
        elif state == "done":
            bg = C["card"]
            self.accent.configure(bg=C["card"])
            self.dot.configure(bg=bg)
            self.dot.itemconfigure(self.dot_id_bg, fill=C["success_soft"])
            self.dot.itemconfigure(self.dot_id_tx, text="✓", fill=C["success"])
            self.lbl_title.configure(fg=C["text"], bg=bg)
            self.lbl_sub.configure(fg=C["faint"], bg=bg)
            for w in (self.body, self.dot, self.lbl_title.master, self.lbl_title, self.lbl_sub):
                w.configure(bg=bg)
        else:
            bg = C["card"]
            self.accent.configure(bg=bg)
            self.dot.configure(bg=bg)
            self.dot.itemconfigure(self.dot_id_bg, fill=C["chip_bg"])
            self.dot.itemconfigure(self.dot_id_tx, text=str(self.index + 1), fill=C["muted"])
            self.lbl_title.configure(fg=C["muted"], bg=bg)
            self.lbl_sub.configure(fg=C["faint"], bg=bg)
            for w in (self.body, self.dot, self.lbl_title.master, self.lbl_title, self.lbl_sub):
                w.configure(bg=bg)


class SelectCard(tk.Frame):
    """可选卡片（场景选择 / 迁移模式选择）。"""

    def __init__(self, parent, theme: Theme, title: str, desc: str, *, tag: str = "", command=None, compact: bool = False):
        super().__init__(parent, bg=C["card"], highlightbackground=C["border"], highlightthickness=2, bd=0, cursor="hand2")
        self.theme = theme
        self.command = command
        self.selected = False
        self.compact = compact
        pad = theme.px(12) if compact else theme.px(16)
        inner = tk.Frame(self, bg=C["card"])
        inner.pack(fill="both", expand=True, padx=pad, pady=pad)
        self.inner = inner
        top = tk.Frame(inner, bg=C["card"])
        top.pack(fill="x")
        self.dot = tk.Canvas(top, width=theme.px(18), height=theme.px(18), bg=C["card"], highlightthickness=0)
        self.dot.pack(side="left", anchor="n")
        self.dot_bg = self.dot.create_oval(2, 2, theme.px(18) - 2, theme.px(18) - 2, fill=C["card"], outline=C["border_strong"], width=1.5)
        self.dot_in = self.dot.create_oval(theme.px(5), theme.px(5), theme.px(18) - theme.px(5), theme.px(18) - theme.px(5), fill=C["card"], outline="")
        self.lbl_title = tk.Label(top, text=title, font=theme.fonts["h3" if compact else "h2"], fg=C["text"], bg=C["card"], anchor="w")
        self.lbl_title.pack(side="left", padx=(theme.px(8), 0))
        self.lbl_tag = None
        if tag:
            self.lbl_tag = tk.Label(top, text=tag, font=theme.fonts["tiny"], fg=C["primary"], bg=C["primary_soft"], padx=theme.px(7), pady=theme.px(2))
            self.lbl_tag.pack(side="left", padx=(theme.px(8), 0))
        self.lbl_desc = tk.Label(inner, text=desc, font=theme.fonts["small"], fg=C["muted"], bg=C["card"], anchor="w", justify="left", wraplength=theme.px(300 if compact else 420))
        self.lbl_desc.pack(fill="x", anchor="w", pady=(theme.px(8), 0))
        self._bind_all(self)
        self.bind("<Enter>", self._hover_on)
        self.bind("<Leave>", self._hover_off)

    def _bind_all(self, widget) -> None:
        widget.bind("<Button-1>", self._clicked)
        for child in widget.winfo_children():
            self._bind_all(child)

    def _clicked(self, _event=None) -> None:
        if self.command:
            self.command()

    def _hover_on(self, _event=None) -> None:
        if not self.selected:
            self.configure(highlightbackground=C["primary_soft_border"])

    def _hover_off(self, _event=None) -> None:
        if not self.selected:
            self.configure(highlightbackground=C["border"])

    def set_selected(self, selected: bool) -> None:
        self.selected = selected
        bg = "#F6F9FF" if selected else C["card"]
        border = C["primary"] if selected else C["border"]
        self.configure(bg=bg, highlightbackground=border)
        for w in [self.inner, self.dot, self.lbl_title, self.lbl_desc] + ([self.lbl_tag] if self.lbl_tag else []):
            w.configure(bg=bg)
        # 内部所有 frame/label 同步背景
        for w in self.inner.winfo_children():
            if isinstance(w, tk.Frame):
                w.configure(bg=bg)
                for c in w.winfo_children():
                    try:
                        c.configure(bg=bg)
                    except tk.TclError:
                        pass
        if selected:
            self.dot.itemconfigure(self.dot_bg, fill=C["primary"], outline=C["primary"])
            self.dot.itemconfigure(self.dot_in, fill="#FFFFFF")
            self.lbl_title.configure(fg=C["primary"])
            if self.lbl_tag:
                self.lbl_tag.configure(bg="#DCE8FF", fg=C["primary_hover"])
        else:
            self.dot.itemconfigure(self.dot_bg, fill=C["card"], outline=C["border_strong"])
            self.dot.itemconfigure(self.dot_in, fill=C["card"])
            self.lbl_title.configure(fg=C["text"])
            if self.lbl_tag:
                self.lbl_tag.configure(bg=C["primary_soft"], fg=C["primary"])


class CheckRow(tk.Frame):
    """自绘复选框（✓ 样式，避免 ttk clam 主题的叉号指示器）。"""

    def __init__(self, parent, theme: Theme, var: tk.BooleanVar, text: str, command=None):
        super().__init__(parent, bg=C["card"], cursor="hand2")
        self.theme = theme
        self.var = var
        self.command = command
        self.enabled = True
        self.box = tk.Canvas(self, width=theme.px(18), height=theme.px(18), bg=C["card"], highlightthickness=0)
        self.box.pack(side="left", anchor="n")
        self.lbl = tk.Label(self, text=text, font=theme.fonts["body"], fg=C["text"], bg=C["card"], anchor="w", justify="left")
        self.lbl.pack(side="left", padx=(theme.px(8), 0))
        for w in (self, self.box, self.lbl):
            w.bind("<Button-1>", self._toggle)
        self._trace = var.trace_add("write", lambda *_a: self._paint())
        self.bind("<Destroy>", self._on_destroy)
        self._paint()

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = bool(enabled)
        cursor = "hand2" if self.enabled else "arrow"
        for w in (self, self.box, self.lbl):
            w.configure(cursor=cursor)
        self.lbl.configure(fg=C["text"] if self.enabled else C["muted"])
        self._paint()

    def set_text(self, text: str) -> None:
        self.lbl.configure(text=text)

    def _on_destroy(self, event) -> None:
        if event.widget is self:
            try:
                self.var.trace_remove("write", self._trace)
            except Exception:
                pass

    def _paint(self) -> None:
        s = self.theme.px(18)
        self.box.delete("all")
        if self.var.get() and self.enabled:
            self.box.create_rectangle(1, 1, s - 1, s - 1, fill=C["primary"], outline=C["primary"])
            self.box.create_text(s // 2, s // 2, text="✓", fill="#FFFFFF", font=self.theme.fonts["small_bold"])
        elif self.var.get():
            self.box.create_rectangle(1, 1, s - 1, s - 1, fill=C["chip_bg"], outline=C["border_strong"])
            self.box.create_text(s // 2, s // 2, text="✓", fill=C["muted"], font=self.theme.fonts["small_bold"])
        else:
            self.box.create_rectangle(1, 1, s - 1, s - 1, fill=C["card"], outline=C["border_strong"])

    def _toggle(self, _event=None) -> None:
        if not self.enabled:
            return
        self.var.set(not self.var.get())
        if self.command:
            self.command()


class LogView(tk.Frame):
    """深色日志输出区。"""

    def __init__(self, parent, theme: Theme):
        super().__init__(parent, bg=C["log_bg"], highlightbackground=C["border"], highlightthickness=1)
        self.theme = theme
        self.text = tk.Text(
            self, bg=C["log_bg"], fg=C["log_info"], insertbackground=C["log_fg"], relief="flat", bd=0,
            font=theme.fonts["mono_small"], wrap="word", state="disabled", padx=theme.px(10), pady=theme.px(8),
            selectbackground="#274060", selectforeground="#FFFFFF",
        )
        self.vsb = ttk.Scrollbar(self, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=self.vsb.set)
        self.text.pack(side="left", fill="both", expand=True)
        self.vsb.pack(side="right", fill="y")
        self.text.tag_configure("INFO", foreground=C["log_info"])
        self.text.tag_configure("USMT", foreground=C["log_usmt"])
        self.text.tag_configure("WARN", foreground=C["log_warn"])
        self.text.tag_configure("ERROR", foreground=C["log_error"])
        self.text.tag_configure("SUCCESS", foreground=C["log_success"])
        self.text.tag_configure("time", foreground="#5E7290")

    def append(self, ts: str, level: str, message: str) -> None:
        tag = level if level in ("INFO", "USMT", "WARN", "ERROR", "SUCCESS") else "INFO"
        self.text.configure(state="normal")
        try:
            line_count = int(self.text.index("end-1c").split(".")[0])
            if line_count > 2500:
                self.text.delete("1.0", "500.0")
            self.text.insert("end", f"{ts}  ", ("time",))
            prefix = {"INFO": "· ", "USMT": "  ", "WARN": "! ", "ERROR": "✕ ", "SUCCESS": "✓ "}.get(tag, "")
            self.text.insert("end", prefix + message + "\n", (tag,))
            self.text.see("end")
        finally:
            self.text.configure(state="disabled")

    def clear(self) -> None:
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.configure(state="disabled")


# ---------------------------------------------------------------------------
# 主窗口
# ---------------------------------------------------------------------------

class MigrateApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.theme = Theme(self)
        self.t = self.theme
        self.px = self.theme.px
        self.title(f"{APP_NAME}  v{APP_VERSION}")
        self.configure(bg=C["bg"])
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w = min(self.px(1220), sw - self.px(40))
        h = min(self.px(830), sh - self.px(70))
        self.geometry(f"{w}x{h}+{max(0, (sw - w) // 2)}+{max(0, (sh - h) // 2 - self.px(12))}")
        self.minsize(min(self.px(1060), sw - 30), min(self.px(730), sh - 50))
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self.settings = config.load_settings()
        self.queue: "queue.Queue[tuple]" = queue.Queue()
        self._closing = False
        self._initializing = True
        self._initialized = False

        self.usmt = None
        self._usmt_dep_note = ""
        self._usmt_dep_error = ""
        self._usmt_dep_logged = ""
        self.profiles: list[AccountInfo] = []
        self.source: AccountInfo | None = None
        self.target_profile: AccountInfo | None = None
        self.target_qualified = ""
        self.target_status = "empty"
        self.cur_sid = ""
        self.cur_account = ("", "")
        self.joined = False
        self.join_name = ""
        self.computer = winutil.get_computer_name()

        self.step = 0
        self.plan_obj = None
        self.checks: list[dict] = []
        self.check_summary: dict = {}
        self._precheck_seq = 0
        self._precheck_stale = True
        self._precheck_error = ""
        self._checking = False
        self._start_after_precheck = False
        self._target_seq = 0

        self.running = False
        self._rolling_back = False
        self.cancel_event: threading.Event | None = None
        self.runner: migration.MigrationRunner | None = None
        self.result = None
        self.history_dialog = None
        self.stage_states = {k: "pending" for k, _ in STAGE_DEFS}
        self._size_cache: dict[str, tuple[int, int]] = {}
        self._migratable_cache: dict[str, dict[str, tuple[int, int]]] = {}
        self._migratable_pending: set[str] = set()
        self._installing_usmt = False
        self._usmt_install_cancel: threading.Event | None = None
        self._target_debounce = None

        # 变量
        self.var_scenario = tk.StringVar(value=SCENARIO_LOCAL_TO_DOMAIN)
        self.var_target = tk.StringVar(value="")
        self.var_mode = tk.StringVar(value="standard")
        self.var_conflict_policy = tk.StringVar(value="source")
        self.var_backup = tk.BooleanVar(value=True)
        self._backup_before_hardlink = True  # 硬链接临时关闭备份前的勾选状态（取消硬链接时恢复）
        self.var_verify = tk.BooleanVar(value=True)
        self.var_deep = tk.BooleanVar(value=False)
        self.var_hardlink = tk.BooleanVar(value=False)
        self.var_keep_store = tk.BooleanVar(value=True)
        self.var_efs = tk.BooleanVar(value=True)
        self.var_work_root = tk.StringVar(value=DEFAULT_WORK_ROOT)
        self.var_footer = tk.StringVar(value="")
        self.var_target.trace_add("write", self._on_target_text_changed)
        self.var_work_root.trace_add("write", self._on_work_root_changed)

        self._build_menu()
        self._build_ui()
        self.after(80, self._poll_queue)
        self.after(120, self._initial_load)

    # -- 构建：菜单 -------------------------------------------------------
    def _build_menu(self) -> None:
        menubar = tk.Menu(self, tearoff=False)
        m_file = tk.Menu(menubar, tearoff=False)
        m_file.add_command(label="保存设置", command=self._save_settings)
        m_file.add_separator()
        m_file.add_command(label="退出", command=self._on_close)
        menubar.add_cascade(label="文件", menu=m_file)

        m_tools = tk.Menu(menubar, tearoff=False)
        m_tools.add_command(label="重新检测环境", command=lambda: self._refresh_environment())
        m_tools.add_command(label="历史任务与回滚…", command=self._open_history)
        m_tools.add_separator()
        m_tools.add_command(label="打开工作目录", command=self._open_work_root)
        m_tools.add_command(label="打开最近运行目录", command=self._open_last_run)
        menubar.add_cascade(label="工具", menu=m_tools)

        m_help = tk.Menu(menubar, tearoff=False)
        m_help.add_command(label="使用说明", command=self._show_help)
        m_help.add_command(label="自动安装 Microsoft USMT…", command=self._auto_install_usmt)
        m_help.add_command(label="选择本机 USMT 目录…", command=self._choose_usmt_dir)
        m_help.add_command(label="打开 ADK 下载页", command=lambda: webbrowser.open(usmt_engine.DOWNLOAD_URL))
        m_help.add_separator()
        m_help.add_command(label="关于", command=self._show_about)
        menubar.add_cascade(label="帮助", menu=m_help)
        self.configure(menu=menubar)

    # -- 构建：整体布局 ---------------------------------------------------
    def _build_ui(self) -> None:
        self._build_header()
        self._build_footer()
        body = tk.Frame(self, bg=C["bg"])
        body.pack(fill="both", expand=True)
        self._build_sidebar(body)
        self.content = tk.Frame(body, bg=C["bg"])
        self.content.pack(side="left", fill="both", expand=True)
        self.content.rowconfigure(0, weight=1)
        self.content.columnconfigure(0, weight=1)

        self.pages: list[tk.Frame] = []
        for builder in (self._build_page_scenario, self._build_page_accounts, self._build_page_options, self._build_page_run):
            page = tk.Frame(self.content, bg=C["bg"])
            page.grid(row=0, column=0, sticky="nsew")
            self.pages.append(page)
            builder(page)
        self._go_step(0, force=True)

    def _build_header(self) -> None:
        header = tk.Frame(self, bg=C["primary_dark"], height=self.px(78))
        header.pack(fill="x")
        header.pack_propagate(False)
        left = tk.Frame(header, bg=C["primary_dark"])
        left.pack(side="left", fill="y", padx=(self.px(22), 0))
        mark = tk.Canvas(left, width=self.px(42), height=self.px(42), bg=C["primary_dark"], highlightthickness=0)
        mark.pack(side="left", pady=self.px(18))
        s = self.px(42)
        mark.create_oval(1, 1, s - 1, s - 1, fill=C["primary_dark2"], outline="#3B6CB0", width=1)
        mark.create_text(s // 2, s // 2, text="⇄", font=self.theme.fonts["h2"], fill="#FFFFFF")
        title_box = tk.Frame(left, bg=C["primary_dark"])
        title_box.pack(side="left", padx=(self.px(12), 0), pady=self.px(14))
        tk.Label(title_box, text=APP_NAME, font=self.theme.fonts["h1"], fg=C["header_text"], bg=C["primary_dark"]).pack(anchor="w")
        tk.Label(
            title_box, text="基于 Microsoft USMT 的同机无损迁移 · 本地账户 → 域账户 / 域账户 → 域账户",
            font=self.theme.fonts["small"], fg=C["header_sub"], bg=C["primary_dark"],
        ).pack(anchor="w")

        right = tk.Frame(header, bg=C["primary_dark"])
        right.pack(side="right", fill="y", padx=(0, self.px(20)))
        self.pill_admin = tk.Label(right, text="检测中…", font=self.theme.fonts["small"], fg="#E2ECFF", bg=C["primary_dark2"], padx=self.px(10), pady=self.px(4))
        self.pill_admin.pack(side="left", padx=(0, self.px(8)), pady=self.px(26))
        self.pill_usmt = tk.Label(right, text="USMT", font=self.theme.fonts["small"], fg="#E2ECFF", bg=C["primary_dark2"], padx=self.px(10), pady=self.px(4))
        self.pill_usmt.pack(side="left", padx=(0, self.px(8)), pady=self.px(26))
        self.pill_usmt.bind("<Button-1>", lambda _e: self._on_usmt_pill_click())
        self.pill_domain = tk.Label(right, text="域", font=self.theme.fonts["small"], fg="#E2ECFF", bg=C["primary_dark2"], padx=self.px(10), pady=self.px(4))
        self.pill_domain.pack(side="left", pady=self.px(26))
        self.btn_elevate = tk.Label(
            right, text="以管理员身份重启", font=self.theme.fonts["small_bold"], fg="#1F2937", bg="#FBBF24",
            padx=self.px(10), pady=self.px(4), cursor="hand2",
        )
        self.btn_elevate.bind("<Button-1>", lambda _e: self._restart_as_admin())

    def _build_sidebar(self, parent) -> None:
        side = tk.Frame(parent, bg=C["card"], width=self.px(248), highlightbackground=C["border"], highlightthickness=1)
        side.pack(side="left", fill="y")
        side.pack_propagate(False)
        tk.Label(side, text="迁移向导", font=self.theme.fonts["small_bold"], fg=C["faint"], bg=C["card"]).pack(anchor="w", padx=self.px(18), pady=(self.px(16), self.px(6)))
        self.step_items: list[StepItem] = []
        defs = [
            ("选择场景", "本地 → 域 / 域 → 域"),
            ("源与目标", "选择账户并确认映射"),
            ("迁移内容", "无损范围与高级选项"),
            ("执行迁移", "检查、采集、加载、校验"),
        ]
        for i, (title, sub) in enumerate(defs):
            item = StepItem(side, self.theme, i, title, sub, lambda idx: self._go_step(idx))
            item.pack(fill="x", padx=self.px(6), pady=self.px(2))
            self.step_items.append(item)

        tk.Frame(side, bg=C["border"], height=1).pack(fill="x", padx=self.px(16), pady=self.px(12))
        env = tk.Frame(side, bg="#F7F9FC", highlightbackground=C["border"], highlightthickness=1)
        env.pack(fill="x", padx=self.px(14), pady=(0, self.px(10)))
        tk.Label(env, text="环境状态", font=self.theme.fonts["small_bold"], fg=C["muted"], bg="#F7F9FC").pack(anchor="w", padx=self.px(10), pady=(self.px(8), self.px(4)))
        self.env_rows: dict[str, tk.Label] = {}
        for key, label in (("system", "系统"), ("user", "当前用户"), ("domain", "域状态"), ("usmt", "USMT")):
            row = tk.Frame(env, bg="#F7F9FC")
            row.pack(fill="x", padx=self.px(10), pady=self.px(2))
            tk.Label(row, text=label, font=self.theme.fonts["tiny"], fg=C["faint"], bg="#F7F9FC", width=7, anchor="w").pack(side="left")
            val = tk.Label(row, text="—", font=self.theme.fonts["tiny"], fg=C["text"], bg="#F7F9FC", anchor="w", justify="left", wraplength=self.px(140))
            val.pack(side="left", fill="x", expand=True)
            self.env_rows[key] = val

        # USMT 缺失时显示的自动安装/手动指定入口
        self.usmt_install_bar = tk.Frame(env, bg="#F7F9FC")
        ttk.Button(self.usmt_install_bar, text="自动安装 USMT", style="Small.TButton", command=self._auto_install_usmt).pack(fill="x", pady=(0, self.px(4)))
        ttk.Button(self.usmt_install_bar, text="选择本机 USMT 目录…", style="Small.TButton", command=self._choose_usmt_dir).pack(fill="x")
        self.lbl_usmt_install = tk.Label(
            self.usmt_install_bar, text="", font=self.theme.fonts["tiny"], fg=C["muted"], bg="#F7F9FC",
            anchor="w", justify="left", wraplength=self.px(200),
        )
        self.lbl_usmt_install.pack(fill="x", pady=(self.px(4), 0))
        tk.Frame(env, bg="#F7F9FC", height=self.px(6)).pack()

        bottom = tk.Frame(side, bg=C["card"])
        bottom.pack(side="bottom", fill="x", padx=self.px(12), pady=self.px(12))
        ttk.Button(bottom, text="历史任务与回滚…", style="Small.TButton", command=self._open_history).pack(fill="x", pady=(0, self.px(6)))
        ttk.Button(bottom, text="使用说明", style="Small.TButton", command=self._show_help).pack(fill="x")

    def _build_footer(self) -> None:
        footer = tk.Frame(self, bg=C["card"], highlightbackground=C["border"], highlightthickness=1)
        footer.pack(fill="x", side="bottom")
        inner = tk.Frame(footer, bg=C["card"])
        inner.pack(fill="x", padx=self.px(22), pady=self.px(12))
        self.btn_back = ttk.Button(inner, text="← 上一步", command=self._go_back)
        self.btn_back.pack(side="left")
        self.btn_exit = ttk.Button(inner, text="退出程序", style="Small.TButton", command=self._on_close)
        self.btn_next = ttk.Button(inner, text="下一步 →", style="Primary.TButton", command=self._go_next)
        self.btn_next.pack(side="right")
        self.btn_start = ttk.Button(inner, text="开始迁移", style="Primary.TButton", command=self._on_start_clicked)
        self.btn_cancel = ttk.Button(inner, text="取消迁移", style="Danger.TButton", command=self._on_cancel_clicked)
        tk.Label(inner, textvariable=self.var_footer, font=self.theme.fonts["small"], fg=C["muted"], bg=C["card"]).pack(side="left", expand=True)

    # -- 页面标题辅助 -----------------------------------------------------
    def _page_header(self, page, title: str, subtitle: str) -> None:
        head = tk.Frame(page, bg=C["bg"])
        head.pack(fill="x", padx=self.px(26), pady=(self.px(20), self.px(12)))
        tk.Label(head, text=title, font=self.theme.fonts["title"], fg=C["text"], bg=C["bg"]).pack(anchor="w")
        tk.Label(head, text=subtitle, font=self.theme.fonts["small"], fg=C["muted"], bg=C["bg"]).pack(anchor="w", pady=(self.px(3), 0))

    # -- 页面 1：场景 -----------------------------------------------------
    def _build_page_scenario(self, page) -> None:
        self._page_header(page, "选择迁移场景", "将同一台计算机上的一个用户配置文件无损迁移到另一个账户，程序本身与已安装软件保持不变。")
        wrap = tk.Frame(page, bg=C["bg"])
        wrap.pack(fill="both", expand=True, padx=self.px(26), pady=(0, self.px(14)))
        cards = tk.Frame(wrap, bg=C["bg"])
        cards.pack(fill="x")
        cards.columnconfigure(0, weight=1, uniform="sc")
        cards.columnconfigure(1, weight=1, uniform="sc")
        self.card_l2d = SelectCard(
            cards, self.theme, "本地账户 → 域账户",
            "把本机本地账户（如 PC\\zhangsan）的桌面、文档、AppData 程序数据、用户级程序与注册表设置，完整迁移到域账户（如 EXAMPLE\\zhangsan）。",
            tag="首要场景", command=lambda: self._set_scenario(SCENARIO_LOCAL_TO_DOMAIN),
        )
        self.card_l2d.grid(row=0, column=0, sticky="nsew", padx=(0, self.px(8)))
        self.card_d2d = SelectCard(
            cards, self.theme, "域账户 → 域账户",
            "把本机已有域账户的配置文件迁移到另一个域账户：支持同域改名、跨域同名（/md）与跨域改名（/mu）。",
            tag="同域 / 跨域", command=lambda: self._set_scenario(SCENARIO_DOMAIN_TO_DOMAIN),
        )
        self.card_d2d.grid(row=0, column=1, sticky="nsew", padx=(self.px(8), 0))

        info = tk.Frame(wrap, bg=C["card"], highlightbackground=C["border"], highlightthickness=1)
        info.pack(fill="x", pady=(self.px(14), 0))
        tk.Label(info, text="当前计算机", font=self.theme.fonts["h3"], fg=C["text"], bg=C["card"]).pack(anchor="w", padx=self.px(16), pady=(self.px(12), self.px(6)))
        grid = tk.Frame(info, bg=C["card"])
        grid.pack(fill="x", padx=self.px(16), pady=(0, self.px(10)))
        grid.columnconfigure(1, weight=1)
        grid.columnconfigure(3, weight=1)
        self.info_vars = {}
        rows = [("computer", "计算机名"), ("os", "操作系统"), ("domain", "域状态"), ("user", "当前登录")]
        for i, (key, label) in enumerate(rows):
            r, c = divmod(i, 2)
            tk.Label(grid, text=label, font=self.theme.fonts["small"], fg=C["faint"], bg=C["card"]).grid(row=r, column=c * 2, sticky="w", pady=self.px(3), padx=(0, self.px(8)))
            var = tk.StringVar(value="—")
            self.info_vars[key] = var
            tk.Label(grid, textvariable=var, font=self.theme.fonts["small_bold"], fg=C["text"], bg=C["card"]).grid(row=r, column=c * 2 + 1, sticky="w", pady=self.px(3), padx=(0, self.px(24)))
        self.lbl_scenario_tip = tk.Label(wrap, text="", font=self.theme.fonts["small"], fg=C["muted"], bg=C["bg"], justify="left", anchor="w", wraplength=self.px(880))
        self.lbl_scenario_tip.pack(fill="x", pady=(self.px(10), 0))

    def _set_scenario(self, scenario: str, initial: bool = False) -> None:
        self.var_scenario.set(scenario)
        self.card_l2d.set_selected(scenario == SCENARIO_LOCAL_TO_DOMAIN)
        self.card_d2d.set_selected(scenario == SCENARIO_DOMAIN_TO_DOMAIN)
        if scenario == SCENARIO_LOCAL_TO_DOMAIN:
            self.lbl_scenario_tip.configure(
                text="前提：目标域账户必须已在本机登录过至少一次（用于生成配置文件并缓存凭据）。本机未加域时，请先确认域账户已缓存过凭据，否则无法创建目标配置文件。"
            )
        else:
            self.lbl_scenario_tip.configure(
                text="前提：源域账户与目标域账户都必须已在本机登录过（存在配置文件）。迁移后请注销并重新登录目标账户，使部分系统设置生效。"
            )
        if not initial:
            self._rebuild_source_list(prefer_sid=self.source.sid if self.source else None)
            self._mark_stale()
            self._schedule_target_check()

    # -- 页面 2：源与目标 -------------------------------------------------
    def _build_page_accounts(self, page) -> None:
        self._page_header(page, "选择源与目标账户", "源账户必须已注销（配置文件未被占用）；目标域账户必须已在本机登录过至少一次。")
        wrap = tk.Frame(page, bg=C["bg"])
        wrap.pack(fill="both", expand=True, padx=self.px(26), pady=(0, self.px(12)))
        wrap.columnconfigure(0, weight=1, uniform="acc")
        wrap.columnconfigure(1, weight=1, uniform="acc")
        wrap.rowconfigure(0, weight=1)

        # 源账户卡片
        src = tk.Frame(wrap, bg=C["card"], highlightbackground=C["border"], highlightthickness=1)
        src.grid(row=0, column=0, sticky="nsew", padx=(0, self.px(8)))
        top = tk.Frame(src, bg=C["card"])
        top.pack(fill="x", padx=self.px(16), pady=(self.px(12), self.px(2)))
        tk.Label(top, text="源账户（迁移前）", font=self.theme.fonts["h3"], fg=C["text"], bg=C["card"]).pack(side="left")
        ttk.Button(top, text="刷新", style="Small.TButton", command=lambda: self._refresh_environment()).pack(side="right")
        tk.Label(src, text="选择本机已有配置文件的账户", font=self.theme.fonts["small"], fg=C["muted"], bg=C["card"]).pack(anchor="w", padx=self.px(16), pady=(self.px(4), self.px(4)))
        self.source_combo = ttk.Combobox(src, state="readonly", font=self.theme.fonts["body"], width=36)
        self.source_combo.pack(fill="x", padx=self.px(16), pady=(0, self.px(8)))
        self.source_combo.bind("<<ComboboxSelected>>", self._on_source_selected)
        detail = tk.Frame(src, bg="#F7F9FC", highlightbackground="#E8EDF5", highlightthickness=1)
        detail.pack(fill="both", expand=True, padx=self.px(16), pady=(0, self.px(14)))
        self.src_labels: dict[str, tk.Label] = {}
        for key, label in (("account", "账户"), ("kind", "类型"), ("path", "配置文件"), ("size", "体积"), ("state", "状态")):
            row = tk.Frame(detail, bg="#F7F9FC")
            row.pack(fill="x", padx=self.px(10), pady=self.px(4))
            tk.Label(row, text=label, font=self.theme.fonts["small"], fg=C["faint"], bg="#F7F9FC", width=7, anchor="nw").pack(side="left", anchor="n")
            val = tk.Label(row, text="—", font=self.theme.fonts["small_bold"], fg=C["text"], bg="#F7F9FC", anchor="w", justify="left", wraplength=self.px(330))
            val.pack(side="left", fill="x", expand=True)
            self.src_labels[key] = val
        self.lbl_src_warn = tk.Label(src, text="", font=self.theme.fonts["small"], fg=C["error"], bg=C["card"], anchor="w", justify="left", wraplength=self.px(390))
        self.lbl_src_warn.pack(fill="x", padx=self.px(16), pady=(0, self.px(8)))

        # 目标账户卡片
        tgt = tk.Frame(wrap, bg=C["card"], highlightbackground=C["border"], highlightthickness=1)
        tgt.grid(row=0, column=1, sticky="nsew", padx=(self.px(8), 0))
        top2 = tk.Frame(tgt, bg=C["card"])
        top2.pack(fill="x", padx=self.px(16), pady=(self.px(12), self.px(2)))
        tk.Label(top2, text="目标域账户（迁移后）", font=self.theme.fonts["h3"], fg=C["text"], bg=C["card"]).pack(side="left")
        tk.Label(tgt, text="输入域账户（DOMAIN\\用户名），例如 EXAMPLE\\zhangsan", font=self.theme.fonts["small"], fg=C["muted"], bg=C["card"]).pack(anchor="w", padx=self.px(16), pady=(self.px(4), self.px(4)))
        entry_row = tk.Frame(tgt, bg=C["card"])
        entry_row.pack(fill="x", padx=self.px(16), pady=(0, self.px(6)))
        self.entry_target = ttk.Entry(entry_row, textvariable=self.var_target, font=self.theme.fonts["body"])
        self.entry_target.pack(side="left", fill="x", expand=True)
        ttk.Button(entry_row, text="检测", style="Small.TButton", command=self._schedule_target_check).pack(side="left", padx=(self.px(6), 0))
        pick_row = tk.Frame(tgt, bg=C["card"])
        pick_row.pack(fill="x", padx=self.px(16), pady=(0, self.px(8)))
        tk.Label(pick_row, text="或选择本机已有域账户：", font=self.theme.fonts["small"], fg=C["muted"], bg=C["card"]).pack(side="left")
        self.target_pick = ttk.Combobox(pick_row, state="readonly", font=self.theme.fonts["small"], width=24)
        self.target_pick.pack(side="left", fill="x", expand=True, padx=(self.px(6), 0))
        self.target_pick.bind("<<ComboboxSelected>>", self._on_target_pick)
        self.lbl_target_status = tk.Label(tgt, text="尚未检测", font=self.theme.fonts["small_bold"], fg=C["muted"], bg=C["card"], anchor="w")
        self.lbl_target_status.pack(fill="x", padx=self.px(16), pady=(self.px(2), self.px(2)))
        self.lbl_target_detail = tk.Label(tgt, text="", font=self.theme.fonts["small"], fg=C["muted"], bg=C["card"], anchor="w", justify="left", wraplength=self.px(390))
        self.lbl_target_detail.pack(fill="x", padx=self.px(16), pady=(0, self.px(6)))

        self.target_help = tk.Frame(tgt, bg=C["warn_soft"], highlightbackground=C["warn_border"], highlightthickness=1)
        tk.Label(self.target_help, text="目标账户尚未在本机登录过，无法迁移", font=self.theme.fonts["small_bold"], fg=C["warn"], bg=C["warn_soft"], anchor="w").pack(fill="x", padx=self.px(10), pady=(self.px(8), self.px(2)))
        help_text = (
            "USMT 只能把数据加载到已存在的用户配置文件。请按以下步骤准备：\n"
            "1. 注销当前账户，用目标域账户登录本机一次（首次登录需域控可达或已缓存凭据）；\n"
            "2. 登录成功后立即注销（不要运行程序，避免文件被占用）；\n"
            "3. 用管理员账户重新登录并打开本工具，点击“检测”或“刷新”。"
        )
        tk.Label(self.target_help, text=help_text, font=self.theme.fonts["small"], fg="#7C4A08", bg=C["warn_soft"], anchor="w", justify="left", wraplength=self.px(370)).pack(fill="x", padx=self.px(10), pady=(0, self.px(8)))
        self.target_help.pack(fill="x", padx=self.px(16), pady=(0, self.px(12)))
        self.target_help.pack_forget()

        # 映射预览条
        mapping = tk.Frame(wrap, bg="#F7F9FC", highlightbackground=C["border"], highlightthickness=1)
        mapping.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(self.px(12), 0))
        tk.Label(mapping, text="USMT 映射参数", font=self.theme.fonts["small_bold"], fg=C["muted"], bg="#F7F9FC").pack(side="left", padx=(self.px(14), self.px(8)), pady=self.px(8))
        self.lbl_mapping = tk.Label(mapping, text="—", font=self.theme.fonts["mono"], fg=C["primary"], bg="#F7F9FC")
        self.lbl_mapping.pack(side="left", pady=self.px(8))
        self.lbl_mapping_note = tk.Label(mapping, text="", font=self.theme.fonts["small"], fg=C["faint"], bg="#F7F9FC")
        self.lbl_mapping_note.pack(side="right", padx=self.px(14), pady=self.px(8))

        self.banner_session = tk.Frame(wrap, bg=C["error_soft"], highlightbackground=C["error_border"], highlightthickness=1)
        self.banner_session_label = tk.Label(self.banner_session, text="", font=self.theme.fonts["small"], fg=C["error"], bg=C["error_soft"], anchor="w", justify="left", wraplength=self.px(820))
        self.banner_session_label.pack(fill="x", padx=self.px(12), pady=self.px(8))
        self.banner_session.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(self.px(10), 0))
        self.banner_session.grid_remove()

    def _on_target_text_changed(self, *_args) -> None:
        if self._initializing or not self._initialized:
            return
        self._mark_stale()
        if self._target_debounce is not None:
            try:
                self.after_cancel(self._target_debounce)
            except Exception:
                pass
        self._target_debounce = self.after(500, self._schedule_target_check)

    def _on_work_root_changed(self, *_args) -> None:
        if self._initializing or not self._initialized:
            return
        self._update_estimate()
        self._mark_stale()

    def _on_source_selected(self, _event=None) -> None:
        idx = self.source_combo.current()
        if idx < 0 or idx >= len(self._source_view):
            return
        self.source = self._source_view[idx]
        self._update_source_detail()
        self._update_mapping_preview()
        self._start_migratable_measure()
        self._update_mode_sizes_label()
        self._update_estimate()
        self._update_session_banner()
        self._mark_stale()
        if self.var_scenario.get() == SCENARIO_DOMAIN_TO_DOMAIN:
            self._schedule_target_check()

    def _on_target_pick(self, _event=None) -> None:
        idx = self.target_pick.current()
        if 0 <= idx < len(self._target_pick_profiles):
            prof = self._target_pick_profiles[idx]
            self.var_target.set(prof.qualified)
            self._schedule_target_check()

    def _update_source_detail(self) -> None:
        s = self.source
        if not s:
            for k in self.src_labels:
                self.src_labels[k].configure(text="—")
            self.lbl_src_warn.configure(text="")
            return
        self.src_labels["account"].configure(text=s.qualified)
        self.src_labels["kind"].configure(text=s.kind_label)
        self.src_labels["path"].configure(text=s.profile_path)
        if s.size_bytes is not None:
            size_text = winutil.human_size(s.size_bytes) + (f"（{s.file_count} 个文件）" if s.file_count is not None else "")
        else:
            size_text = "计算中…"
        self.src_labels["size"].configure(text=size_text)
        if self.cur_sid and s.sid == self.cur_sid:
            state, color = "当前登录账户 · 需先注销并改用管理员账户", C["error"]
        elif s.loaded:
            state, color = "已登录 · 配置文件被占用，需注销", C["error"]
        else:
            state, color = "未登录 · 可迁移", C["success"]
        self.src_labels["state"].configure(text=state, fg=color)
        warn = ""
        if self.cur_sid and s.sid == self.cur_sid:
            warn = "当前登录账户就是源账户。请注销后使用管理员账户（非源/目标账户）登录运行本工具。"
        elif s.loaded:
            warn = "源账户仍处于登录状态，配置文件已加载，USMT 无法完整采集。请注销该账户的所有会话。"
        self.lbl_src_warn.configure(text=warn)

    def _update_session_banner(self) -> None:
        msgs = []
        if self.source and self.cur_sid and self.source.sid == self.cur_sid:
            msgs.append(f"当前登录账户（{self.source.qualified}）就是源账户，请先注销并改用管理员账户运行。")
        if self.target_profile and self.cur_sid and self.target_profile.sid == self.cur_sid:
            msgs.append(f"当前登录账户就是目标账户（{self.target_qualified}），请先注销。")
        if not winutil.is_admin():
            msgs.append("当前进程不是以管理员身份运行，USMT 需要管理员权限。请点击右上角“以管理员身份重启”。")
        if msgs:
            self.banner_session_label.configure(text="  ".join(msgs))
            self.banner_session.grid()
        else:
            self.banner_session.grid_remove()

    def _update_mapping_preview(self) -> None:
        s = self.source
        text = self.var_target.get().strip()
        mapping = "—"
        note = ""
        if s and text:
            try:
                fallback = self._target_fallback_domain()
                dom, user = winutil.normalize_account(text, fallback)
                kind, arg = usmt_engine.build_mapping_arg(self.var_scenario.get(), s.domain, s.username, dom, user, self.computer)
                mapping = arg
                if kind == "md":
                    note = "用户名相同、仅域变化 → 使用 /md 域映射"
                else:
                    note = "用户名或域变化 → 使用 /mu 用户映射"
            except ValueError:
                mapping = "—"
        self.lbl_mapping.configure(text=mapping)
        self.lbl_mapping_note.configure(text=note)

    # -- 页面 3：迁移内容与选项 ------------------------------------------
    def _build_page_options(self, page) -> None:
        self._page_header(page, "迁移内容与选项", "默认“标准无损”会迁移个人文件、AppData 程序数据与用户级程序、HKCU 注册表设置，仅排除临时文件、系统缓存与锁文件。")
        wrap = tk.Frame(page, bg=C["bg"])
        wrap.pack(fill="both", expand=True, padx=self.px(26), pady=(0, self.px(12)))
        wrap.columnconfigure(0, weight=1)

        mode_row = tk.Frame(wrap, bg=C["bg"])
        mode_row.pack(fill="x")
        mode_row.columnconfigure(0, weight=1, uniform="mode")
        mode_row.columnconfigure(1, weight=1, uniform="mode")
        mode_row.columnconfigure(2, weight=1, uniform="mode")
        self.mode_cards: dict[str, SelectCard] = {}
        tags = {"standard": "推荐", "full": "最全", "documents": "仅文件"}
        for i, mode in enumerate(("standard", "full", "documents")):
            card = SelectCard(
                mode_row, self.theme, PROFILE_MODE_LABELS[mode], PROFILE_MODE_DESCRIPTIONS[mode],
                tag=tags[mode], compact=True, command=lambda m=mode: self._set_mode(m),
            )
            card.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else self.px(6), 0 if i == 2 else self.px(6)))
            self.mode_cards[mode] = card
        self.mode_cards["standard"].set_selected(True)
        self.lbl_mode_sizes = tk.Label(
            wrap, text="", font=self.theme.fonts["small"], fg=C["muted"], bg=C["bg"],
            anchor="w", justify="left", wraplength=self.px(880),
        )
        self.lbl_mode_sizes.pack(fill="x", pady=(self.px(6), 0))

        # 选项卡片
        opt = tk.Frame(wrap, bg=C["card"], highlightbackground=C["border"], highlightthickness=1)
        opt.pack(fill="x", pady=(self.px(12), 0))
        tk.Label(opt, text="迁移选项", font=self.theme.fonts["h3"], fg=C["text"], bg=C["card"]).pack(anchor="w", padx=self.px(16), pady=(self.px(10), self.px(4)))
        grid = tk.Frame(opt, bg=C["card"])
        grid.pack(fill="x", padx=self.px(16), pady=(0, self.px(8)))
        grid.columnconfigure(0, weight=1)
        grid.columnconfigure(1, weight=1)
        checks = [
            (self.var_backup, "创建回滚备份（迁移前备份目标配置文件与 ProfileList）"),
            (self.var_verify, "迁移后校验（文件清单比对 + HKCU 注册表键比对）"),
            (self.var_deep, "深度校验（对 ≤8MB 文件抽样计算 SHA-256，较慢）"),
            (self.var_keep_store, "保留 USMT 暂存包（用于恢复、审计或重新加载）"),
            (self.var_hardlink, "硬链接加速（省空间；仅限迁移后立即停用源账户；不备份、不可回滚）"),
            (self.var_efs, "EFS 加密文件按原始加密复制（不跳过加密文件）"),
        ]
        self._backup_option_text = checks[0][1]
        self.cb_backup = None
        for i, (var, text) in enumerate(checks):
            cb = CheckRow(grid, self.theme, var, text, command=lambda v=var: self._on_option_changed(v))
            cb.grid(row=i // 2, column=i % 2, sticky="w", padx=(0, self.px(10)), pady=self.px(4))
            if var is self.var_backup:
                self.cb_backup = cb
        self._sync_backup_checkbox()

        conflict_row = tk.Frame(opt, bg=C["card"])
        conflict_row.pack(fill="x", padx=self.px(16), pady=(0, self.px(8)))
        tk.Label(
            conflict_row, text="同名文件冲突策略：", font=self.theme.fonts["body"], fg=C["text"], bg=C["card"],
        ).pack(side="left")
        self._conflict_labels = {
            "source": "源优先：源文件覆盖目标同名文件（SourcePriority）",
            "target": "目标优先：保留目标已有同名文件，仅补充缺失（DestinationPriority）",
        }
        self.var_conflict_label = tk.StringVar(value=self._conflict_labels["source"])
        self.cmb_conflict = ttk.Combobox(
            conflict_row, textvariable=self.var_conflict_label, state="readonly",
            values=list(self._conflict_labels.values()), width=54,
        )
        self.cmb_conflict.pack(side="left", padx=(self.px(6), 0))
        self.cmb_conflict.bind("<<ComboboxSelected>>", self._on_conflict_selected)
        self.lbl_option_hint = tk.Label(
            opt, text="提示：迁移后需注销并重新登录目标账户，壁纸、字体、输入法等部分系统设置才会完全生效。"
                      "勾选“硬链接加速”仅适用于迁移后立即停用并删除源账户的场景：源/目标共享文件对象，"
                      "本模式不创建回滚备份、不可回滚，迁移后切勿再用源账户登录或改文件。",
            font=self.theme.fonts["small"], fg=C["faint"], bg=C["card"], anchor="w",
        )
        self.lbl_option_hint.pack(fill="x", padx=self.px(16), pady=(0, self.px(10)))

        # 工作目录卡片
        work = tk.Frame(wrap, bg=C["card"], highlightbackground=C["border"], highlightthickness=1)
        work.pack(fill="x", pady=(self.px(12), 0))
        tk.Label(work, text="暂存包、日志与回滚点保存位置", font=self.theme.fonts["h3"], fg=C["text"], bg=C["card"]).pack(anchor="w", padx=self.px(16), pady=(self.px(10), self.px(4)))
        row = tk.Frame(work, bg=C["card"])
        row.pack(fill="x", padx=self.px(16), pady=(0, self.px(6)))
        self.entry_work = ttk.Entry(row, textvariable=self.var_work_root, font=self.theme.fonts["body"])
        self.entry_work.pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="浏览…", style="Small.TButton", command=self._browse_work_root).pack(side="left", padx=(self.px(6), 0))
        ttk.Button(row, text="恢复默认", style="Small.TButton", command=self._reset_work_root).pack(side="left", padx=(self.px(6), 0))
        self.lbl_estimate = tk.Label(work, text="", font=self.theme.fonts["small"], fg=C["muted"], bg=C["card"], anchor="w", justify="left", wraplength=self.px(860))
        self.lbl_estimate.pack(fill="x", padx=self.px(16), pady=(0, self.px(10)))
        tk.Label(
            work, text="建议使用短英文路径（如 C:\\ProgramData\\USMTMigrate），避免 USMT 命令行 256 字符限制；该目录需要管理员写权限。",
            font=self.theme.fonts["tiny"], fg=C["faint"], bg=C["card"], anchor="w",
        ).pack(fill="x", padx=self.px(16), pady=(0, self.px(10)))

    def _set_mode(self, mode: str) -> None:
        self.var_mode.set(mode)
        for m, card in self.mode_cards.items():
            card.set_selected(m == mode)
        self._update_mode_sizes_label()
        self._on_option_changed()

    def _on_conflict_selected(self, _event=None) -> None:
        chosen = self.var_conflict_label.get()
        for k, label in getattr(self, "_conflict_labels", {}).items():
            if label == chosen:
                self.var_conflict_policy.set(k)
                break
        self._on_option_changed()

    def _set_conflict_policy(self, value: str) -> None:
        v = value if value in ("source", "target") else "source"
        self.var_conflict_policy.set(v)
        labels = getattr(self, "_conflict_labels", None)
        if labels is None:
            return
        self.var_conflict_label.set(labels.get(v, labels["source"]))
        if hasattr(self, "cmb_conflict"):
            self.cmb_conflict.set(self.var_conflict_label.get())

    def _on_option_changed(self, source_var=None) -> None:
        if self._initializing:
            return
        if source_var is self.var_hardlink:
            if self.var_hardlink.get():
                # 开启硬链接：记住原备份勾选，临时关闭并锁定回滚备份（硬链接不可回滚）
                self._backup_before_hardlink = bool(self.var_backup.get())
                self.var_backup.set(False)
            else:
                # 取消硬链接：恢复原回滚备份勾选，避免用户被静默留在无备份状态
                self.var_backup.set(bool(getattr(self, "_backup_before_hardlink", True)))
        elif source_var is self.var_backup:
            self._backup_before_hardlink = bool(self.var_backup.get())
            if self.var_backup.get() and self.var_hardlink.get():
                # 用户在硬链接开启时明确要求回滚备份：以回滚备份为准，取消硬链接
                self.var_hardlink.set(False)
        self._sync_backup_checkbox()
        self._update_estimate()
        self._mark_stale()

    def _sync_backup_checkbox(self) -> None:
        """保持“创建回滚备份”勾选框与硬链接模式视觉/状态一致，杜绝勾选了却显示未启用。"""
        cb = getattr(self, "cb_backup", None)
        if cb is None:
            return
        if self.var_hardlink.get():
            self.var_backup.set(False)
            cb.set_text("创建回滚备份（硬链接模式不可用，取消后可恢复）")
            cb.set_enabled(False)
        else:
            cb.set_enabled(True)
            cb.set_text(getattr(self, "_backup_option_text", "创建回滚备份（迁移前备份目标配置文件与 ProfileList）"))

    def _browse_work_root(self) -> None:
        initial = self.var_work_root.get().strip() or DEFAULT_WORK_ROOT
        base = initial if Path(initial).exists() else (Path(initial).anchor or "C:\\")
        chosen = filedialog.askdirectory(parent=self, title="选择工作目录", initialdir=base, mustexist=False)
        if chosen:
            self.var_work_root.set(str(Path(chosen)))
            self._update_estimate()
            self._mark_stale()

    def _reset_work_root(self) -> None:
        self.var_work_root.set(DEFAULT_WORK_ROOT)
        self._update_estimate()
        self._mark_stale()

    def _update_estimate(self) -> None:
        if not hasattr(self, "lbl_estimate"):
            return
        try:
            if not self.source:
                self.lbl_estimate.configure(text="选择源账户后显示空间与耗时估算", fg=C["muted"])
                return
            src = self.source.size_bytes or 0
            tgt_exists = bool(self.target_profile and self.target_status == "found")
            tgt_size = (self.target_profile.size_bytes or 0) if (tgt_exists and self.target_profile) else 0
            modes = self._migratable_cache.get(self._source_sid()) if self._source_sid() else None
            migratable = modes.get(self.var_mode.get()) if modes else None
            hardlink = bool(self.var_hardlink.get())
            backup = bool(self.var_backup.get()) and not hardlink
            work_root = self.var_work_root.get().strip() or DEFAULT_WORK_ROOT
            src_path = self.source.profile_path or ""
            tgt_path = (self.target_profile.profile_path if self.target_profile else "") or src_path
            hl_ok = precheck.hardlink_same_volume(work_root, src_path, tgt_path) if (src_path and work_root) else False
            req = precheck.estimate_space(
                source_size=src,
                migratable_size=migratable[0] if migratable else None,
                target_exists=tgt_exists,
                target_size=tgt_size,
                backup=backup,
                hardlink=hardlink,
                hardlink_ok=hl_ok,
            )
            total = req["total_need"]
            data_note = (
                f"可迁移数据 {winutil.human_size(req['data_size'])}"
                if req["estimated"]
                else "可迁移数据统计中，暂按配置文件总大小粗估"
            )
            if backup and req["backup_need"]:
                backup_text = f"回滚备份 {winutil.human_size(req['backup_need'])}"
            elif backup:
                backup_text = "回滚备份无需额外空间（目标配置文件不存在或为空）"
            elif hardlink:
                backup_text = "回滚备份未启用（硬链接模式）"
            else:
                backup_text = "回滚备份未启用"
            detail = [
                f"暂存包 {winutil.human_size(req['store_need'])}",
                f"目标展开 {winutil.human_size(req['target_need'])}" + ("（硬链接共享）" if req["hardlink_applied"] else ""),
                backup_text,
            ]
            parts = [f"预计需要 {winutil.human_size(total)}（{data_note}：{' + '.join(detail)}）"]
            vols = precheck.space_by_volume(req, work_root, tgt_path, src_path)
            for v in vols:
                v["free"] = winutil.get_free_space((v["drive"] + "\\") if v["drive"] else work_root)
            color = C["muted"]
            shortfalls = [v for v in vols if v["free"] and v["free"] < v["need"]]
            tight = [v for v in vols if v["free"] and v["need"] <= v["free"] < v["need"] * 1.25]
            if len(vols) == 1:
                v = vols[0]
                parts.append(f"工作目录卷 {v['drive'] or '?'} 可用 {winutil.human_size(v['free'])}")
            else:
                wv, tv = vols
                parts.append(f"工作目录卷 {wv['drive']} 可用 {winutil.human_size(wv['free'])}（需 {winutil.human_size(wv['need'])}）")
                parts.append(f"目标盘 {tv['drive']} 可用 {winutil.human_size(tv['free'])}（需 {winutil.human_size(tv['need'])}）")
            if shortfalls:
                color = C["error"]
                parts.append("空间不足：" + "、".join(f"{v['label']}（{v['drive'] or '?'}）" for v in shortfalls))
            elif tight:
                color = C["warn"]
                parts.append("空间偏紧：" + "、".join(f"{v['label']}（{v['drive'] or '?'}）" for v in tight))
            if req["data_size"]:
                dur = precheck.estimate_duration_detail(
                    data_size=req["data_size"],
                    target_size=tgt_size,
                    backup=backup,
                    hardlink=hardlink,
                    hardlink_ok=hl_ok,
                    verify=bool(self.var_verify.get()),
                    deep_verify=bool(self.var_deep.get()),
                )
                low, high = dur["total"]
                if backup:
                    backup_note = "含回滚备份" if req["backup_need"] else "回滚备份目标为空，不增加耗时"
                elif hardlink:
                    backup_note = "未启用回滚备份（硬链接模式）"
                else:
                    backup_note = "未启用回滚备份"
                parts.append(
                    f"预计耗时约 {winutil.format_duration(low)} – {winutil.format_duration(high)}"
                    f"（粗估：采集 {winutil.format_duration(dur['scan'][0])}–{winutil.format_duration(dur['scan'][1])}，"
                    f"加载 {winutil.format_duration(dur['load'][0])}–{winutil.format_duration(dur['load'][1])}，"
                    f"校验 {winutil.format_duration(dur['verify'][0])}–{winutil.format_duration(dur['verify'][1])}；"
                    f"{backup_note}；实际以进度为准）"
                )
            if not src and not req["estimated"]:
                parts.append("（源账户体积计算中，估算将自动更新）")
            if shortfalls and backup and req["backup_need"]:
                parts.append(f"提示：取消“创建回滚备份”可减少约 {winutil.human_size(req['backup_need'])} 占用")
            self.lbl_estimate.configure(text="；".join(parts), fg=color)
        except Exception:
            self.lbl_estimate.configure(text="估算失败，请检查工作目录是否有效", fg=C["warn"])

    # -- 页面 4：执行 -----------------------------------------------------
    def _build_page_run(self, page) -> None:
        self._page_header(page, "执行迁移", "请确认前置检查全部通过后再开始。迁移期间请勿注销、重启或运行其他清理工具。")
        body = tk.Frame(page, bg=C["bg"])
        body.pack(fill="both", expand=True)
        body.rowconfigure(4, weight=1)
        body.columnconfigure(0, weight=1)

        # 汇总条
        bar = tk.Frame(body, bg=C["bg"])
        bar.grid(row=1, column=0, sticky="ew", padx=self.px(26), pady=(0, self.px(6)))
        self.lbl_check_summary = tk.Label(bar, text="尚未检查", font=self.theme.fonts["h3"], fg=C["muted"], bg=C["bg"])
        self.lbl_check_summary.pack(side="left")
        self.btn_toggle_checks = ttk.Button(bar, text="查看详情", style="Small.TButton", command=self._toggle_checklist)
        self.btn_toggle_checks.pack(side="right")
        self.btn_recheck = ttk.Button(bar, text="重新检查", style="Small.TButton", command=self._run_precheck_async)
        self.btn_recheck.pack(side="right", padx=(0, self.px(6)))

        # 检查清单
        self.check_card = tk.Frame(body, bg=C["card"], highlightbackground=C["border"], highlightthickness=1)
        self.check_card.grid(row=2, column=0, sticky="ew", padx=self.px(26), pady=(0, self.px(8)))
        self.check_scroll = ScrollFrame(self.check_card, self.theme, bg=C["card"], height=self.px(172))
        self.check_scroll.pack(fill="both", expand=True, padx=self.px(4), pady=self.px(4))
        self.check_inner = self.check_scroll.inner
        self._checklist_visible = True

        # 进度卡片
        prog = tk.Frame(body, bg=C["card"], highlightbackground=C["border"], highlightthickness=1)
        prog.grid(row=3, column=0, sticky="ew", padx=self.px(26), pady=(0, self.px(8)))
        self.stage_chips: dict[str, tk.Label] = {}
        chips = tk.Frame(prog, bg=C["card"])
        chips.pack(fill="x", padx=self.px(14), pady=(self.px(10), self.px(6)))
        for i, (key, label) in enumerate(STAGE_DEFS):
            chip = tk.Label(chips, text=f"● {label}", font=self.theme.fonts["small"], fg=C["muted"], bg=C["chip_bg"], padx=self.px(9), pady=self.px(3))
            chip.pack(side="left", padx=(0, self.px(6)))
            self.stage_chips[key] = chip
        prow = tk.Frame(prog, bg=C["card"])
        prow.pack(fill="x", padx=self.px(14), pady=(0, self.px(8)))
        self.progress = ttk.Progressbar(prow, mode="determinate", maximum=100, style="Horizontal.TProgressbar")
        self.progress.pack(side="left", fill="x", expand=True)
        self.lbl_percent = tk.Label(prow, text="0%", font=self.theme.fonts["small_bold"], fg=C["text"], bg=C["card"], width=5, anchor="e")
        self.lbl_percent.pack(side="left", padx=(self.px(8), 0))
        self.lbl_progress_detail = tk.Label(prog, text="等待开始", font=self.theme.fonts["small"], fg=C["muted"], bg=C["card"], anchor="w")
        self.lbl_progress_detail.pack(fill="x", padx=self.px(14), pady=(0, self.px(8)))

        # 结果卡片（初始隐藏）
        self.result_card = tk.Frame(body, bg=C["card"], highlightbackground=C["border"], highlightthickness=1)
        self.result_accent = tk.Frame(self.result_card, bg=C["success"], width=self.px(4))
        self.result_accent.pack(side="left", fill="y")
        self.result_body = tk.Frame(self.result_card, bg=C["card"])
        self.result_body.pack(side="left", fill="both", expand=True, padx=self.px(12), pady=self.px(8))
        self.lbl_result_title = tk.Label(self.result_body, text="", font=self.theme.fonts["h3"], fg=C["text"], bg=C["card"], anchor="w")
        self.lbl_result_title.pack(fill="x")
        self.lbl_result_msg = tk.Label(self.result_body, text="", font=self.theme.fonts["small"], fg=C["muted"], bg=C["card"], anchor="w", justify="left", wraplength=self.px(820))
        self.lbl_result_msg.pack(fill="x", pady=(self.px(2), self.px(2)))
        self.lbl_result_metrics = tk.Label(self.result_body, text="", font=self.theme.fonts["small"], fg=C["text"], bg=C["card"], anchor="w", justify="left", wraplength=self.px(820))
        self.lbl_result_metrics.pack(fill="x")
        rbtns = tk.Frame(self.result_body, bg=C["card"])
        rbtns.pack(fill="x", pady=(self.px(6), 0))
        self.btn_open_report = ttk.Button(rbtns, text="打开报告", style="Small.TButton", command=self._open_report)
        self.btn_open_report.pack(side="left")
        self.btn_open_rundir = ttk.Button(rbtns, text="打开运行目录", style="Small.TButton", command=self._open_last_run)
        self.btn_open_rundir.pack(side="left", padx=(self.px(6), 0))
        self.btn_rollback_result = ttk.Button(rbtns, text="回滚本次迁移", style="Danger.TButton", command=self._rollback_last_result)
        self.btn_rollback_result.pack(side="left", padx=(self.px(6), 0))
        self.btn_retry_failed = ttk.Button(rbtns, text="补拷漏迁文件", style="Small.TButton", command=self._retry_failed_clicked)
        self.btn_retry_failed.pack(side="left", padx=(self.px(6), 0))
        self.btn_retry_failed.pack_forget()
        self._retrying = False

        # 日志卡片
        log_card = tk.Frame(body, bg=C["card"], highlightbackground=C["border"], highlightthickness=1)
        log_card.grid(row=4, column=0, sticky="nsew", padx=self.px(26), pady=(0, self.px(12)))
        log_card.rowconfigure(1, weight=1)
        log_card.columnconfigure(0, weight=1)
        lhead = tk.Frame(log_card, bg=C["card"])
        lhead.grid(row=0, column=0, sticky="ew", padx=self.px(12), pady=(self.px(8), self.px(4)))
        tk.Label(lhead, text="运行日志", font=self.theme.fonts["h3"], fg=C["text"], bg=C["card"]).pack(side="left")
        ttk.Button(lhead, text="清空", style="Small.TButton", command=lambda: self.log_view.clear()).pack(side="right")
        self.log_view = LogView(log_card, self.theme)
        self.log_view.grid(row=1, column=0, sticky="nsew", padx=self.px(10), pady=(0, self.px(10)))

    def _toggle_checklist(self) -> None:
        self._checklist_visible = not self._checklist_visible
        self._apply_checklist_visibility()

    def _apply_checklist_visibility(self) -> None:
        if self._checklist_visible:
            self.check_card.grid()
            self.btn_toggle_checks.configure(text="收起详情")
        else:
            self.check_card.grid_remove()
            self.btn_toggle_checks.configure(text="查看详情")

    # -- 环境与账户加载 ---------------------------------------------------
    def _initial_load(self) -> None:
        self._initializing = True
        self._set_scenario(self.settings.get("scenario", SCENARIO_LOCAL_TO_DOMAIN), initial=True)
        self.var_target.set(self.settings.get("target", "") or "")
        self._set_mode(self.settings.get("profile_mode", "standard"))
        self._set_conflict_policy(self.settings.get("conflict_policy", "source"))
        self.var_backup.set(bool(self.settings.get("backup", True)))
        self.var_verify.set(bool(self.settings.get("verify", True)))
        self.var_deep.set(bool(self.settings.get("deep_verify", False)))
        self.var_hardlink.set(bool(self.settings.get("hardlink", False)))
        self.var_keep_store.set(bool(self.settings.get("keep_store", True)))
        self.var_efs.set(bool(self.settings.get("efs_copyraw", True)))
        self.var_work_root.set(self.settings.get("work_root") or DEFAULT_WORK_ROOT)
        self._backup_before_hardlink = bool(self.settings.get("backup", True))
        self._initializing = False
        self._sync_backup_checkbox()
        self._initialized = True
        self._refresh_environment(prefer_sid=self.settings.get("source_sid") or "")

    def _refresh_environment(self, prefer_sid: str = "") -> None:
        if self.running:
            return
        self.usmt = usmt_engine.find_usmt(self.settings.get("usmt_path") or None)
        self._usmt_dep_note = ""
        self._usmt_dep_error = ""
        if self.usmt is not None:
            # 补齐 hwcompat.dll / migisol.dll（缺失会导致 ScanState 0xC06D007E）；
            # 目录不可写时改用运行时副本，后续计划与命令均使用返回的 install。
            dep = usmt_engine.ensure_usmt_dependencies(self.usmt)
            if dep.get("ok"):
                self.usmt = dep.get("install") or self.usmt
                if dep.get("changed"):
                    self._usmt_dep_note = dep.get("note") or "已自动补齐 USMT 依赖"
                    if self._usmt_dep_note != self._usmt_dep_logged:
                        self._usmt_dep_logged = self._usmt_dep_note
                        try:
                            self._append_log("INFO", self._usmt_dep_note)
                        except Exception:
                            pass
            else:
                self._usmt_dep_error = dep.get("error") or (
                    "缺少 " + ", ".join(dep.get("missing") or [])
                )

        self.profiles = winutil.list_profiles()
        for p in self.profiles:
            if p.sid in self._size_cache:
                p.size_bytes, p.file_count = self._size_cache[p.sid]
        self.cur_sid = winutil.current_sid()
        self.cur_account = winutil.current_user()
        self.joined, self.join_name = winutil.get_join_info()
        self.computer = winutil.get_computer_name()
        self._update_env_ui()
        self._rebuild_source_list(prefer_sid=prefer_sid or (self.source.sid if self.source else ""))
        self._start_size_worker()
        self._start_migratable_measure()
        self._schedule_target_check()
        self._update_estimate()
        self._mark_stale()

    def _update_env_ui(self) -> None:
        admin = winutil.is_admin()
        self.pill_admin.configure(text="管理员" if admin else "非管理员", bg="#1F5E3A" if admin else "#8A2B2B", fg="#E8FFF1" if admin else "#FFE8E8")
        if self.usmt:
            short = ".".join(self.usmt.version.split(".")[:3]) if self.usmt.version else ""
            self.pill_usmt.configure(text=f"USMT {short}".strip(), bg="#1F4D8A", fg="#EAF3FF", cursor="")
            if self._usmt_dep_error:
                self.env_rows["usmt"].configure(text="缺少依赖，见前置检查", fg=C["error"])
            else:
                suffix = "（依赖已补齐）" if self._usmt_dep_note else ""
                self.env_rows["usmt"].configure(text=(self.usmt.version or "已就绪") + suffix, fg=C["success"])
        else:
            self.pill_usmt.configure(text="USMT 未安装", bg="#8A2B2B", fg="#FFE8E8", cursor="hand2")
            self.env_rows["usmt"].configure(text="未检测到", fg=C["error"])
        if hasattr(self, "usmt_install_bar"):
            if self.usmt is None:
                self.usmt_install_bar.pack(fill="x", padx=self.px(10), pady=(self.px(4), 0))
            else:
                self.usmt_install_bar.pack_forget()
        domain_text = f"已加域 {self.join_name}" if self.joined else f"工作组 {self.join_name or 'WORKGROUP'}"
        self.pill_domain.configure(text=self.join_name or "WORKGROUP", bg=C["primary_dark2"], fg="#E2ECFF")
        self.env_rows["system"].configure(text=winutil.get_os_label())
        self.env_rows["user"].configure(text="\\".join(x for x in self.cur_account if x))
        self.env_rows["domain"].configure(text=domain_text, fg=C["success"] if self.joined else C["muted"])
        self.info_vars["computer"].set(self.computer)
        self.info_vars["os"].set(winutil.get_os_label())
        self.info_vars["domain"].set(domain_text)
        self.info_vars["user"].set("\\".join(x for x in self.cur_account if x) + ("（管理员）" if admin else "（非管理员）"))
        if admin:
            self.btn_elevate.pack_forget()
        else:
            self.btn_elevate.pack(side="left", padx=(self.px(8), 0), pady=self.px(26))

    def _rebuild_source_list(self, prefer_sid: str = "") -> None:
        scenario = self.var_scenario.get()
        want = "local" if scenario == SCENARIO_LOCAL_TO_DOMAIN else "domain"
        profiles = sorted(self.profiles, key=lambda p: (0 if p.kind == want else 1, p.qualified.lower()))
        self._source_view = profiles
        values = []
        for p in profiles:
            size = f"  ·  {winutil.human_size(p.size_bytes)}" if p.size_bytes is not None else ""
            values.append(f"{p.qualified}  ·  {p.kind_label}{size}")
        self.source_combo.configure(values=values)
        idx = -1
        for i, p in enumerate(profiles):
            if prefer_sid and p.sid == prefer_sid:
                idx = i
                break
        if idx < 0:
            for i, p in enumerate(profiles):
                if p.kind == want and not p.loaded:
                    idx = i
                    break
        if idx < 0:
            for i, p in enumerate(profiles):
                if p.kind == want:
                    idx = i
                    break
        if idx < 0 and profiles:
            idx = 0
        if idx >= 0:
            self.source_combo.current(idx)
            self.source = profiles[idx]
        else:
            self.source = None
            self.source_combo.set("")
        self._update_source_detail()
        self._update_mapping_preview()
        self._update_session_banner()

        # 本机已有域账户下拉
        domain_profiles = [p for p in self.profiles if p.kind == "domain"]
        self._target_pick_profiles = domain_profiles
        self.target_pick.configure(values=[p.qualified for p in domain_profiles])
        if not domain_profiles:
            self.target_pick.set("")
            self.target_pick.configure(state="disabled")
        else:
            self.target_pick.configure(state="readonly")
            self.target_pick.set("")

    def _start_size_worker(self) -> None:
        todo = [p for p in self.profiles if p.size_bytes is None and p.sid not in self._size_cache]
        if not todo:
            return
        cur_sid = self.source.sid if self.source else ""
        todo.sort(key=lambda p: (0 if p.sid == cur_sid else 1, p.profile_path.lower()))

        def work():
            for p in todo:
                try:
                    size, count = winutil.profile_stats(p.profile_path)
                except Exception:
                    size, count = 0, 0
                self.queue.put(("sizes", {p.sid: (size, count)}))
        threading.Thread(target=work, daemon=True).start()

    def _on_sizes(self, data: dict) -> None:
        self._size_cache.update(data)
        for p in self.profiles:
            if p.sid in data:
                p.size_bytes, p.file_count = data[p.sid]
        if self.target_profile and self.target_profile.sid in data:
            self.target_profile.size_bytes, self.target_profile.file_count = data[self.target_profile.sid]
        self._rebuild_source_list(prefer_sid=self.source.sid if self.source else "")
        self._update_estimate()
        self._refresh_target_detail_size()

    def _source_sid(self) -> str:
        return self.source.sid if (self.source and self.source.profile_path) else ""

    def _start_migratable_measure(self) -> None:
        """后台一次性统计当前源账户在三种迁移模式下的可迁移数据量（空间/耗时估算用）。"""
        sid = self._source_sid()
        if not sid or sid in self._migratable_cache or sid in self._migratable_pending:
            self._update_mode_sizes_label()
            return
        self._migratable_pending.add(sid)
        self._update_mode_sizes_label()
        profile_path = self.source.profile_path

        def work():
            try:
                modes = verify.measure_modes(profile_path)
            except Exception:
                modes = {m: (0, 0) for m in ("standard", "full", "documents")}
            self.queue.put(("migratable", (sid, modes)))
        threading.Thread(target=work, daemon=True).start()

    def _on_migratable(self, sid: str, modes: dict) -> None:
        self._migratable_pending.discard(sid)
        self._migratable_cache[sid] = modes
        self._update_mode_sizes_label()
        self._update_estimate()

    def _update_mode_sizes_label(self) -> None:
        if not hasattr(self, "lbl_mode_sizes"):
            return
        sid = self._source_sid()
        modes = self._migratable_cache.get(sid) if sid else None
        if not modes:
            text = "正在统计各模式的可迁移数据量（大配置文件约需数十秒）…" if (sid and sid in self._migratable_pending) else ""
            self.lbl_mode_sizes.configure(text=text)
            return
        std = modes.get("standard", (0, 0))[0]
        full = modes.get("full", (0, 0))[0]
        docs = modes.get("documents", (0, 0))[0]
        delta = max(0, full - std)
        if delta >= 1024 * 1024:
            note = f"（完整克隆比标准多保留 {winutil.human_size(delta)} 系统/浏览器缓存）"
        else:
            note = "（该配置文件的系统/浏览器缓存可忽略，标准与完整克隆数据量基本一致）"
        self.lbl_mode_sizes.configure(
            text=(
                f"各模式可迁移数据（已按排除规则统计）：标准无损 {winutil.human_size(std)} · "
                f"完整克隆 {winutil.human_size(full)} · 仅个人文件 {winutil.human_size(docs)}{note}"
            )
        )

    # -- 目标账户检测 -----------------------------------------------------
    def _target_fallback_domain(self) -> str:
        if self.var_scenario.get() == SCENARIO_DOMAIN_TO_DOMAIN:
            return self.source.domain if self.source else ""
        return self.join_name if self.joined else ""

    def _schedule_target_check(self) -> None:
        if not self._initialized or self._initializing:
            return
        self._target_seq += 1
        seq = self._target_seq
        text = self.var_target.get().strip()
        if not text:
            self.target_status = "empty"
            self.target_profile = None
            self.target_qualified = ""
            self.lbl_target_status.configure(text="请输入目标域账户，例如 EXAMPLE\\zhangsan", fg=C["muted"])
            self.lbl_target_detail.configure(text="")
            self.target_help.pack_forget()
            self._update_mapping_preview()
            self._update_session_banner()
            self._update_estimate()
            self._mark_stale()
            return
        self.lbl_target_status.configure(text="正在检测目标账户…", fg=C["muted"])
        fallback = self._target_fallback_domain()
        profiles_snapshot = list(self.profiles)

        def work():
            try:
                dom, user = winutil.normalize_account(text, fallback)
                prof = winutil.resolve_target_profile(dom, user, profiles_snapshot)
                exists = bool(prof and Path(prof.profile_path).is_dir())
                sid = prof.sid if prof else (winutil.account_exists(dom, user) or "")
                payload = {
                    "status": "found" if exists else "missing",
                    "qualified": f"{dom}\\{user}",
                    "profile": prof.to_dict() if prof else None,
                    "sid": sid,
                }
            except ValueError as exc:
                payload = {"status": "invalid", "message": str(exc)}
            except Exception as exc:  # noqa: BLE001
                payload = {"status": "invalid", "message": f"{type(exc).__name__}: {exc}"}
            self.queue.put(("target_checked", (seq, payload)))
        threading.Thread(target=work, daemon=True).start()

    def _on_target_checked(self, seq: int, payload: dict) -> None:
        if seq != self._target_seq:
            return
        status = payload.get("status")
        self.target_status = status
        if status == "found":
            prof_data = payload.get("profile")
            self.target_profile = AccountInfo.from_dict(prof_data) if prof_data else None
            self.target_qualified = payload.get("qualified", "")
            size = ""
            if self.target_profile and self.target_profile.size_bytes is not None:
                size = f"  ·  {winutil.human_size(self.target_profile.size_bytes)}"
            self.lbl_target_status.configure(text=f"✓ 已找到目标配置文件：{self.target_qualified}", fg=C["success"])
            self.lbl_target_detail.configure(text=f"{self.target_profile.profile_path}{size}" if self.target_profile else "")
            self.target_help.pack_forget()
        elif status == "missing":
            self.target_profile = None
            self.target_qualified = payload.get("qualified", "")
            self.lbl_target_status.configure(text=f"! 目标账户 {self.target_qualified} 尚未在本机登录过（无配置文件）", fg=C["warn"])
            self.lbl_target_detail.configure(text="需要先登录一次以生成配置文件，否则 LoadState 无法加载。")
            self.target_help.pack(fill="x", padx=self.px(16), pady=(0, self.px(12)))
        else:
            self.target_profile = None
            self.target_qualified = ""
            self.lbl_target_status.configure(text=f"✕ 账户格式无效：{payload.get('message', '')}", fg=C["error"])
            self.lbl_target_detail.configure(text="请使用 DOMAIN\\用户名 格式（如 EXAMPLE\\zhangsan）。")
            self.target_help.pack_forget()
        self._update_mapping_preview()
        self._update_session_banner()
        self._update_estimate()
        self._mark_stale()

    def _refresh_target_detail_size(self) -> None:
        if self.target_profile and self.target_profile.size_bytes is not None and self.target_status == "found":
            size = f"  ·  {winutil.human_size(self.target_profile.size_bytes)}"
            self.lbl_target_detail.configure(text=f"{self.target_profile.profile_path}{size}")

    # -- 前置检查 ---------------------------------------------------------
    def _collect_options(self) -> MigrationOptions:
        hardlink = bool(self.var_hardlink.get())
        return MigrationOptions(
            profile_mode=self.var_mode.get(),
            conflict_policy=self.var_conflict_policy.get() if self.var_conflict_policy.get() in ("source", "target") else "source",
            backup=bool(self.var_backup.get()) and not hardlink,
            verify=bool(self.var_verify.get()),
            deep_verify=bool(self.var_deep.get()),
            hardlink=hardlink,
            efs_copyraw=bool(self.var_efs.get()),
            keep_store=bool(self.var_keep_store.get()),
            work_root=self.var_work_root.get().strip(),
        )

    def _mark_stale(self) -> None:
        self._precheck_stale = True
        self._precheck_error = ""
        self._update_footer()

    def _run_precheck_async(self) -> None:
        if self.running or self._checking:
            return
        if not self.source:
            self._set_precheck_error("请先选择源账户")
            return
        target_text = self.var_target.get().strip()
        if not target_text:
            self._set_precheck_error("请先输入目标域账户（DOMAIN\\用户名）")
            return
        options = self._collect_options()
        if not options.work_root:
            self._set_precheck_error("请先设置工作目录")
            return
        self._precheck_seq += 1
        seq = self._precheck_seq
        self._checking = True
        self._precheck_error = ""
        self._precheck_stale = False
        self.lbl_check_summary.configure(text="正在检查前置条件…", fg=C["muted"])
        self._update_footer()
        scenario = self.var_scenario.get()
        source = self.source
        fallback = self._target_fallback_domain()
        usmt = self.usmt
        profiles = list(self.profiles)
        cur_sid = self.cur_sid
        cur_account = self.cur_account
        modes = self._migratable_cache.get(self._source_sid()) if self._source_sid() else None
        mig = modes.get(self.var_mode.get()) if modes else None
        mig_bytes = mig[0] if mig else None
        mig_files = mig[1] if mig else None

        def work():
            try:
                try:
                    fresh_profiles = winutil.list_profiles()
                except Exception:
                    fresh_profiles = profiles
                usmt_local = usmt
                dep_note = ""
                if usmt_local is not None:
                    dep = usmt_engine.ensure_usmt_dependencies(usmt_local)
                    if dep.get("ok"):
                        usmt_local = dep.get("install") or usmt_local
                        if dep.get("changed"):
                            dep_note = dep.get("note") or ""
                plan = migration.prepare_plan(
                    scenario, source, target_text, options, usmt_local,
                    fallback_domain=fallback, profiles=fresh_profiles, computer_name=self.computer,
                    migratable_bytes=mig_bytes, migratable_files=mig_files,
                )
                items = precheck.run_prechecks(plan, usmt_local, current_sid=cur_sid, current_account=cur_account, profiles=fresh_profiles)
                self.queue.put(("precheck_done", (seq, {
                    "ok": True, "plan": plan, "items": [i.to_dict() for i in items], "summary": precheck.summarize(items),
                    "usmt": usmt_local.to_dict() if usmt_local else None, "usmt_dep_note": dep_note,
                })))
            except MigrateError as exc:
                self.queue.put(("precheck_done", (seq, {"ok": False, "error": str(exc)})))
            except Exception as exc:  # noqa: BLE001
                self.queue.put(("precheck_done", (seq, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})))
        threading.Thread(target=work, daemon=True).start()

    def _set_precheck_error(self, message: str) -> None:
        self._precheck_error = message
        self.checks = []
        self.check_summary = {}
        self.plan_obj = None
        self.lbl_check_summary.configure(text=f"无法检查：{message}", fg=C["error"])
        self._render_checklist()
        self._update_footer()

    def _on_precheck_done(self, seq: int, data: dict) -> None:
        if seq != self._precheck_seq:
            return
        self._checking = False
        if not data.get("ok"):
            self._set_precheck_error(data.get("error", "未知错误"))
            self._start_after_precheck = False
            return
        self.plan_obj = data["plan"]
        self.checks = data["items"]
        self.check_summary = data["summary"]
        self._precheck_stale = False
        # 预检查可能补齐了 USMT 依赖或改用运行时副本，同步界面使用的 USMT 路径
        usmt_data = data.get("usmt")
        if usmt_data:
            try:
                synced = usmt_engine.UsmtInstall.from_dict(usmt_data)
                if self.usmt is None or Path(synced.root) != Path(self.usmt.root):
                    self.usmt = synced
                    self._update_env_ui()
            except Exception:
                pass
        dep_note = data.get("usmt_dep_note") or ""
        if dep_note and dep_note != self._usmt_dep_logged:
            self._usmt_dep_logged = dep_note
            self._usmt_dep_note = dep_note
            self._append_log("INFO", dep_note)
            self._update_env_ui()
        # 预检查可能已自动清理残留的 HKU 挂载，刷新界面上的“已登录”状态
        try:
            if self.source:
                self.source.loaded = winutil.is_hive_loaded(self.source.sid)
            if self.target_profile:
                self.target_profile.loaded = winutil.is_hive_loaded(self.target_profile.sid)
        except Exception:
            pass
        self._update_source_detail()
        self._update_session_banner()
        self._render_checklist()
        self._update_footer()
        if self._start_after_precheck:
            self._start_after_precheck = False
            if self.check_summary.get("can_run"):
                self._start_migration()
            else:
                messagebox.showwarning("前置检查未通过", "存在阻塞项，请查看检查详情并处理后重试。", parent=self)

    def _render_checklist(self) -> None:
        for child in self.check_inner.winfo_children():
            child.destroy()
        if self._precheck_error:
            tk.Label(self.check_inner, text=self._precheck_error, font=self.theme.fonts["body"], fg=C["error"], bg=C["card"], anchor="w", justify="left", wraplength=self.px(860)).pack(fill="x", padx=self.px(12), pady=self.px(12))
            self.check_scroll.scroll_top()
            return
        if not self.checks:
            tk.Label(self.check_inner, text="进入本页后将自动执行前置检查。", font=self.theme.fonts["small"], fg=C["muted"], bg=C["card"]).pack(anchor="w", padx=self.px(12), pady=self.px(10))
            return
        icons = {"ok": ("✓", C["success"]), "warn": ("!", C["warn"]), "error": ("✕", C["error"]), "info": ("i", C["info"])}
        order = {"error": 0, "warn": 1, "info": 2, "ok": 3}
        ordered = [raw for _i, raw in sorted(enumerate(self.checks), key=lambda t: (order.get(t[1].get("status"), 4), t[0]))]
        for idx, raw in enumerate(ordered):
            item = CheckItem(**raw)
            row = tk.Frame(self.check_inner, bg=C["card"])
            row.pack(fill="x", padx=self.px(10), pady=(self.px(5), self.px(5)))
            icon, color = icons.get(item.status, ("·", C["muted"]))
            tk.Label(row, text=icon, font=self.theme.fonts["body_bold"], fg=color, bg=C["card"], width=2, anchor="n").pack(side="left", anchor="n")
            body = tk.Frame(row, bg=C["card"])
            body.pack(side="left", fill="x", expand=True)
            title_color = C["text"] if item.status != "error" else C["error"]
            tk.Label(body, text=item.title, font=self.theme.fonts["small_bold"], fg=title_color, bg=C["card"], anchor="w").pack(anchor="w")
            if item.detail:
                tk.Label(body, text=item.detail, font=self.theme.fonts["small"], fg=C["muted"], bg=C["card"], anchor="w", justify="left", wraplength=self.px(790)).pack(anchor="w")
            if item.status in ("error", "warn") and item.fix:
                tk.Label(body, text="处理建议：" + item.fix, font=self.theme.fonts["small"], fg=C["error"] if item.status == "error" else "#8A5A12", bg=C["card"], anchor="w", justify="left", wraplength=self.px(790)).pack(anchor="w", pady=(self.px(1), 0))
            if idx < len(self.checks) - 1:
                tk.Frame(self.check_inner, bg="#EEF2F7", height=1).pack(fill="x", padx=self.px(10))
        self.check_scroll.scroll_top()
        s = self.check_summary
        if s:
            errors, warns = s.get("errors", 0), s.get("warnings", 0)
            if errors:
                self.lbl_check_summary.configure(text=f"前置检查：{errors} 项错误，{warns} 项警告，需处理后才能迁移", fg=C["error"])
            elif warns:
                self.lbl_check_summary.configure(text=f"前置检查：通过（{warns} 项警告，可继续迁移）", fg=C["warn"])
            else:
                self.lbl_check_summary.configure(text="前置检查：全部通过，可以开始迁移", fg=C["success"])

    # -- 步骤与底部按钮 ---------------------------------------------------
    def _history_maint_busy(self) -> bool:
        hd = self.history_dialog
        return bool(hd is not None and hd.winfo_exists() and getattr(hd, "_busy", False))

    def _go_step(self, idx: int, force: bool = False) -> None:
        if (self.running or self._retrying) and not force:
            return
        if idx < 0 or idx >= len(self.pages):
            return
        self.step = idx
        self.pages[idx].tkraise()
        self._update_sidebar()
        self._update_footer()
        if idx == 3:
            if self._precheck_stale and not self._checking:
                self._run_precheck_async()
            self._apply_checklist_visibility()
        if self._initialized:
            self._save_settings(silent=True)

    def _update_sidebar(self) -> None:
        for i, item in enumerate(self.step_items):
            if self.running:
                item.set_state("active" if i == self.step else "pending")
            elif i < self.step:
                item.set_state("done")
            elif i == self.step:
                item.set_state("active")
            else:
                item.set_state("pending")

    def _update_footer(self) -> None:
        # 按钮显隐
        for w in (self.btn_back, self.btn_next, self.btn_start, self.btn_cancel, self.btn_exit):
            w.pack_forget()
        if self.step < 3:
            self.btn_back.pack(side="left")
            if not self.running:
                self.btn_exit.pack(side="left", padx=(self.px(6), 0))
                self.btn_exit.configure(state="disabled" if self._retrying else "normal")
            self.btn_next.pack(side="right")
            self.btn_back.configure(state="disabled" if (self.step == 0 or self.running or self._retrying) else "normal")
        else:
            self.btn_back.pack(side="left")
            self.btn_back.configure(state="disabled" if (self.running or self._retrying) else "normal")
            if self.running:
                self.btn_cancel.pack(side="right")
            else:
                self.btn_exit.pack(side="left", padx=(self.px(6), 0))
                self.btn_exit.configure(state="disabled" if self._retrying else "normal")
                self.btn_start.pack(side="right")
                can = (
                    bool(self.check_summary.get("can_run"))
                    and not self._checking
                    and not self._precheck_stale
                    and not self._retrying
                    and not self._history_maint_busy()
                )
                self.btn_start.configure(state="normal" if can else "disabled")
        # 状态文字
        if self.running:
            self.var_footer.set("正在迁移，请勿注销、重启或运行清理工具…")
        elif self.step == 0:
            self.var_footer.set("步骤 1 / 4 · 选择迁移场景")
        elif self.step == 1:
            self.var_footer.set("步骤 2 / 4 · 选择源账户与目标域账户")
        elif self.step == 2:
            self.var_footer.set("步骤 3 / 4 · 选择迁移内容与选项")
        else:
            if self._checking:
                self.var_footer.set("正在执行前置检查…")
            elif self._precheck_error:
                self.var_footer.set("请先完成源/目标/选项设置")
            elif self._precheck_stale:
                self.var_footer.set("配置已变更，将重新执行前置检查")
            elif self.check_summary:
                s = self.check_summary
                self.var_footer.set(f"前置检查：错误 {s.get('errors', 0)} 项 · 警告 {s.get('warnings', 0)} 项")
            else:
                self.var_footer.set("步骤 4 / 4 · 执行迁移")

    def _go_back(self) -> None:
        if self.step > 0 and not self.running:
            self._go_step(self.step - 1)

    def _go_next(self) -> None:
        if self.running:
            return
        if self.step == 1:
            if not self.source:
                messagebox.showwarning("未选择源账户", "请先选择一个本机已有配置文件的源账户。", parent=self)
                return
            if not self.var_target.get().strip():
                messagebox.showwarning("未填写目标账户", "请输入目标域账户（DOMAIN\\用户名）。", parent=self)
                return
            if self.target_status == "invalid":
                messagebox.showwarning("目标账户格式错误", "请使用 DOMAIN\\用户名 格式，例如 EXAMPLE\\zhangsan。", parent=self)
                return
        elif self.step == 2:
            if not self.var_work_root.get().strip():
                messagebox.showwarning("未设置工作目录", "请设置暂存包、日志与回滚点的保存目录。", parent=self)
                return
        if self.step < 3:
            self._go_step(self.step + 1)

    # -- 启动 / 取消 / 完成 -----------------------------------------------
    def _on_start_clicked(self) -> None:
        if self.running:
            return
        if self._retrying or self._history_maint_busy():
            messagebox.showwarning("补拷/清理进行中", "补拷漏迁文件或历史清理正在进行，请等待完成后再开始迁移。", parent=self)
            return
        if self._rolling_back:
            messagebox.showwarning("正在回滚", "正在执行回滚，请等待完成后再开始迁移。", parent=self)
            return
        if self._precheck_stale or not self.checks:
            self._start_after_precheck = True
            self._run_precheck_async()
            return
        if not self.check_summary.get("can_run"):
            first = next((c for c in self.checks if c.get("status") == "error"), None)
            msg = f"前置检查未通过：\n\n{first['title']}：{first['detail']}" if first else "前置检查未通过，请查看检查详情。"
            messagebox.showwarning("无法开始迁移", msg, parent=self)
            return
        self._start_migration()

    def _start_migration(self) -> None:
        if self.running or self._rolling_back or self._retrying or self._history_maint_busy() or not self.plan_obj:
            return
        # 最终确认：迁移会覆盖目标同名文件，避免误点直接开始
        plan = self.plan_obj
        mode_label = PROFILE_MODE_LABELS.get(plan.options.profile_mode, plan.options.profile_mode)
        if not messagebox.askyesno(
            "确认开始迁移",
            f"即将开始迁移：\n\n"
            f"源账户：{plan.source.qualified}\n"
            f"目标账户：{plan.target_qualified}\n"
            f"迁移模式：{mode_label}\n"
            f"同名文件：{'保留目标已有同名文件（DestinationPriority）' if getattr(plan.options, 'conflict_policy', 'source') == 'target' else '源文件覆盖目标（SourcePriority）'}\n"
            f"回滚备份：{'启用' if plan.options.backup else '关闭'}\n"
            + (
                "\n【硬链接模式】源/目标账户共享文件对象：不创建回滚备份、不支持回滚；\n"
                "迁移完成后请立即关机或注销，仅用目标账户登录确认，随后停用并删除源账户，\n"
                "切勿再用源账户登录或修改其文件。\n"
                if plan.options.hardlink
                else ""
            )
            + f"\n迁移期间请勿注销、重启或运行清理工具；迁移完成后需注销并用目标账户登录。\n确认开始？",
            parent=self, icon="warning", default=messagebox.NO,
        ):
            return
        self._save_settings(silent=True)
        self.running = True
        self.cancel_event = threading.Event()
        self.result = None
        self._start_after_precheck = False
        self.log_view.clear()
        self.progress.configure(value=0)
        self.lbl_percent.configure(text="0%")
        self.lbl_progress_detail.configure(text="正在启动…")
        self._reset_stage_chips()
        self.result_card.grid_remove()
        self._checklist_visible = False
        self._apply_checklist_visibility()
        self.btn_recheck.configure(state="disabled")
        self._update_sidebar()
        self._update_footer()
        plan = self.plan_obj
        usmt = self.usmt
        self._append_log("INFO", f"任务 {plan.run_id} 启动：{plan.source.qualified} → {plan.target_qualified}")
        self._append_log("INFO", f"映射参数：{plan.mapping_arg}；工作目录：{plan.run_dir}")

        def on_event(kind: str, payload: dict) -> None:
            self.queue.put(("runner", kind, payload))

        self.runner = migration.MigrationRunner(plan, usmt, on_event=on_event, cancel_event=self.cancel_event)

        def work():
            try:
                result = self.runner.run()
                self.queue.put(("runner_done", result.to_dict()))
            except Exception as exc:  # noqa: BLE001
                self.queue.put(("runner_crash", f"{type(exc).__name__}: {exc}"))
        threading.Thread(target=work, daemon=True).start()

    def _on_cancel_clicked(self) -> None:
        if not self.running or not self.cancel_event:
            return
        if not messagebox.askyesno(
            "取消迁移",
            "确定要取消正在执行的迁移吗？\n\n已写入目标配置文件的少量内容可能不完整；取消后可等待任务结束，再使用“回滚本次迁移”还原目标配置。",
            parent=self, icon="warning",
        ):
            return
        self.cancel_event.set()
        self.btn_cancel.configure(state="disabled")
        self.var_footer.set("正在取消，请稍候…")
        self._append_log("WARN", "用户请求取消迁移，正在终止 USMT 进程…")

    def _reset_stage_chips(self) -> None:
        self.stage_states = {k: "pending" for k, _ in STAGE_DEFS}
        self._paint_stage_chips()

    def _paint_stage_chips(self) -> None:
        styles = {
            "pending": (C["chip_bg"], C["muted"]),
            "running": (C["primary_soft"], C["primary"]),
            "done": (C["success_soft"], C["success"]),
            "warn": (C["warn_soft"], C["warn"]),
            "failed": (C["error_soft"], C["error"]),
            "skipped": (C["chip_bg"], C["faint"]),
            "canceled": (C["chip_bg"], C["muted"]),
        }
        for key, label in STAGE_DEFS:
            st = self.stage_states.get(key, "pending")
            bg, fg = styles.get(st, styles["pending"])
            self.stage_chips[key].configure(bg=bg, fg=fg)

    def _set_stage(self, key: str, status: str) -> None:
        if key == "finalize":
            if self.stage_states.get("verify") not in ("warn", "failed", "canceled", "skipped"):
                self.stage_states["verify"] = "done"
        elif key in self.stage_states:
            self.stage_states[key] = status
        self._paint_stage_chips()

    def _on_runner_event(self, kind: str, payload: dict) -> None:
        if kind == "log":
            level = payload.get("level", "INFO")
            self._append_log(level, payload.get("message", ""))
        elif kind == "stage":
            key, status = payload.get("key", ""), payload.get("status", "")
            self._set_stage(key, status)
            label = payload.get("label", key)
            detail = payload.get("detail", "")
            if status == "running":
                self.lbl_progress_detail.configure(text=f"{label}…")
            elif detail and status in ("done", "warn", "failed", "canceled", "skipped"):
                self.lbl_progress_detail.configure(text=f"{label}：{detail}")
        elif kind == "progress":
            pct = int(payload.get("percent", 0))
            self.progress.configure(value=pct)
            self.lbl_percent.configure(text=f"{pct}%")
            detail = payload.get("detail", "")
            elapsed = payload.get("elapsed")
            eta = payload.get("stage_eta") or payload.get("eta")
            if elapsed is not None:
                suffix = f"已用 {winutil.format_duration(elapsed)}"
                if eta:
                    suffix += f" · 预计剩余约 {winutil.format_duration(eta)}"
                detail = f"{detail}  ·  {suffix}" if detail else suffix
            if detail:
                self.lbl_progress_detail.configure(text=detail)

    def _on_runner_done(self, data: dict) -> None:
        result = migration.JobResult.from_dict(data)
        self.result = result
        self.running = False
        self.cancel_event = None
        if result.exit_code == 0:
            self.progress.configure(value=100)
            self.lbl_percent.configure(text="100%")
        # 校验失败（退出码 1）等失败场景保留当前进度，不显示虚假的 100%
        # 用阶段记录刷新状态芯片
        for key, info in (result.stages or {}).items():
            st = info.get("status", "")
            if key in self.stage_states:
                self.stage_states[key] = {"done": "done", "warn": "warn", "failed": "failed", "canceled": "canceled", "skipped": "skipped"}.get(st, st)
            elif key == "finalize" and st == "done":
                if self.stage_states.get("verify") not in ("warn", "failed", "canceled", "skipped"):
                    self.stage_states["verify"] = "done"
        self._paint_stage_chips()
        self._append_log("SUCCESS" if result.status in (STATUS_SUCCESS, STATUS_WARNING) else ("WARN" if result.status == STATUS_CANCELED else "ERROR"),
                         f"任务结束：{result.message}（退出码 {result.exit_code}，耗时 {result.duration:.1f}s）")
        self._show_result(result)
        self.btn_recheck.configure(state="normal")
        self._precheck_stale = True  # 迁移后环境已变化，需重新检查
        self._update_footer()
        self._update_sidebar()
        # 失败/取消后自动重新执行前置检查：清理可能残留的 HKU 挂载并刷新“开始迁移”可重试状态
        if result.status in (STATUS_FAILED, STATUS_CANCELED) and self.source and self.var_target.get().strip():
            self._run_precheck_async()

    def _on_runner_crash(self, message: str) -> None:
        self.running = False
        self.cancel_event = None
        self._append_log("ERROR", f"执行器异常：{message}")
        self.btn_recheck.configure(state="normal")
        self._checklist_visible = True
        self._apply_checklist_visibility()
        self._precheck_stale = True
        self._update_footer()
        self._update_sidebar()
        messagebox.showerror("执行异常", f"迁移执行器发生未预期异常：\n{message}", parent=self)
        if self.source and self.var_target.get().strip():
            self._run_precheck_async()

    def _append_log(self, level: str, message: str) -> None:
        ts = time.strftime("%H:%M:%S")
        self.log_view.append(ts, level, message)

    def _show_result(self, result: migration.JobResult) -> None:
        if result.status == STATUS_SUCCESS:
            color, title = C["success"], "✓ 迁移完成，校验通过"
        elif result.status == STATUS_WARNING:
            color, title = C["warn"], "! 迁移完成（有警告）"
        elif result.status == STATUS_CANCELED:
            color, title = C["muted"], "迁移已取消"
        else:
            color, title = C["error"], "✕ 迁移未完成"
        self.result_accent.configure(bg=color)
        self.lbl_result_title.configure(text=title, fg=color)
        self.lbl_result_msg.configure(text=result.message)
        metrics = [f"耗时 {result.duration:.1f} 秒"]
        files = (result.verify or {}).get("files") or {}
        reg = (result.verify or {}).get("registry") or {}
        if files:
            metrics.append("文件校验：" + files.get("summary", ""))
        if reg:
            metrics.append("注册表校验：" + (reg.get("summary") or reg.get("message", "")))
        if result.run_dir:
            metrics.append(f"运行目录：{result.run_dir}")
        if result.status in (STATUS_SUCCESS, STATUS_WARNING):
            metrics.append("说明：源账户未被删除，仍可登录；请先验证目标账户使用正常，再按使用说明清理源账户配置文件。")
        self.lbl_result_metrics.configure(text="\n".join(metrics))
        self._result_run_dir = result.run_dir
        rb_ok = False
        if result.run_dir:
            rb_ok = (Path(result.run_dir) / "rollback" / "rollback.json").is_file()
        self.btn_rollback_result.configure(state="normal" if rb_ok else "disabled", text="回滚本次迁移")
        self.btn_rollback_result.pack(side="left", padx=(self.px(6), 0)) if rb_ok else self.btn_rollback_result.pack_forget()
        self.btn_retry_failed.pack_forget()
        skipped = list(getattr(result, "skipped_files", None) or [])
        is_hl = bool(((result.plan or {}).get("options") or {}).get("hardlink"))
        if skipped and result.run_dir and not is_hl:
            metrics.append(f"漏迁/跳过文件：{len(skipped)} 个源仍存在但目标缺失（可点击“补拷漏迁文件”定向补拷，不覆盖目标已有文件）")
            self.lbl_result_metrics.configure(text="\n".join(metrics))
            self.btn_retry_failed.configure(state="normal", text=f"补拷漏迁文件 ({len(skipped)})")
            self.btn_retry_failed.pack(side="left", padx=(self.px(6), 0))
        self.result_card.grid(row=5, column=0, sticky="ew", padx=self.px(26), pady=(0, self.px(10)))

    # -- 结果操作 ---------------------------------------------------------
    def _retry_failed_clicked(self) -> None:
        if not self.result or not self.result.run_dir:
            return
        if self.running or getattr(self, "_rolling_back", False) or self._retrying or self._history_maint_busy():
            messagebox.showwarning("任务进行中", "迁移、回滚、补拷或清理正在进行，请稍候再试。", parent=self)
            return
        if not messagebox.askyesno(
            "补拷漏迁文件",
            "将把源账户仍存在、且目标账户当前仍缺失的文件补拷到目标配置文件。\n\n"
            "安全说明：\n"
            "· 采用原子独占创建，即使扫描后目标新出现同名文件也不会覆盖；\n"
            "· 补拷期间暂不可执行回滚、开始新迁移或退出程序，建议先注销目标账户。\n\n"
            "是否开始补拷？",
            parent=self, icon="question", default=messagebox.YES,
        ):
            return
        run_dir = self.result.run_dir
        self._retrying = True
        self.btn_retry_failed.configure(state="disabled", text="正在补拷…")
        # 补拷与回滚 /MIR 严禁并发写同一目标配置文件
        self.btn_rollback_result.configure(state="disabled")
        self._update_footer()
        self.var_footer.set("正在补拷漏迁文件，请勿回滚、开始新迁移或退出程序…")
        self._append_log("INFO", "开始二次补拷漏迁文件（原子独占创建，不覆盖目标已有文件）…")

        def log_cb(msg, level="INFO"):
            lvl = level if level in ("INFO", "WARN", "ERROR", "SUCCESS") else "INFO"
            self.queue.put(("runner", ("log", {"level": lvl, "message": str(msg)})))

        def work():
            try:
                res = retry_files.retry_missing_files(run_dir, log=log_cb)
                remaining = retry_files.missing_retryable_count(run_dir)
                self.queue.put(("retry_done", {"ok": True, "result": res, "remaining": remaining}))
            except Exception as exc:  # noqa: BLE001
                self.queue.put(("retry_done", {"ok": False, "error": str(exc), "remaining": len(getattr(self.result, "skipped_files", []) or [])}))

        threading.Thread(target=work, daemon=True).start()

    def _on_retry_done(self, data: dict) -> None:
        self._retrying = False
        remaining = int(data.get("remaining") or 0)
        # 恢复回滚按钮可用性（已成功回滚时不恢复）
        run_dir_str = self.result.run_dir if self.result else ""
        rb_dir = Path(run_dir_str) / "rollback" if run_dir_str else None
        can_rb = bool(
            rb_dir is not None
            and (rb_dir / "rollback.json").is_file()
            and not (rb_dir.parent / "rollback-result.json").is_file()
        )
        self.btn_rollback_result.configure(state="normal" if can_rb else "disabled", text="回滚本次迁移")
        if can_rb:
            self.btn_rollback_result.pack(side="left", padx=(self.px(6), 0))
        else:
            self.btn_rollback_result.pack_forget()
        if data.get("ok"):
            msg = (data.get("result") or {}).get("message", "补拷完成")
            self._append_log("WARN" if remaining else "SUCCESS", f"补拷结果：{msg}；剩余可补拷 {remaining} 个")
            if remaining > 0:
                self.btn_retry_failed.configure(state="normal", text=f"再次补拷 ({remaining})")
                self.btn_retry_failed.pack(side="left", padx=(self.px(6), 0))
                messagebox.showinfo("补拷完成", msg + "\n\n提示：源文件若已不存在或仍被占用，剩余文件需手工处理。", parent=self)
            else:
                self.btn_retry_failed.pack_forget()
                messagebox.showinfo("补拷完成", msg, parent=self)
        else:
            err = data.get("error", "未知错误")
            self._append_log("ERROR", f"补拷失败：{err}")
            self.btn_retry_failed.configure(state="normal", text=f"重试补拷 ({remaining})")
            self.btn_retry_failed.pack(side="left", padx=(self.px(6), 0))
            messagebox.showerror("补拷失败", err, parent=self)
        self._update_footer()

    def _open_report(self) -> None:
        if self.result and self.result.run_dir:
            p = Path(self.result.run_dir) / "report.txt"
            if p.is_file():
                try:
                    os.startfile(str(p))  # type: ignore[attr-defined]
                except Exception as exc:
                    messagebox.showinfo("无法打开", f"请手动打开：{p}\n{exc}", parent=self)

    def _open_last_run(self) -> None:
        run_dir = getattr(self, "_result_run_dir", "")
        if run_dir and Path(run_dir).is_dir():
            winutil.open_in_explorer(run_dir)
            return
        last = config.load_settings().get("work_root") or DEFAULT_WORK_ROOT
        runs = Path(last) / "runs"
        if runs.is_dir():
            dirs = sorted([d for d in runs.iterdir() if d.is_dir()], key=lambda d: d.name, reverse=True)
            if dirs:
                winutil.open_in_explorer(dirs[0])
                return
        messagebox.showinfo("暂无运行目录", "还没有可打开的运行目录。", parent=self)

    def _open_work_root(self) -> None:
        root = Path(self.var_work_root.get().strip() or DEFAULT_WORK_ROOT)
        try:
            root.mkdir(parents=True, exist_ok=True)
            winutil.open_in_explorer(root)
        except Exception as exc:
            messagebox.showwarning("无法打开", f"无法创建工作目录：{root}\n{exc}", parent=self)

    def _rollback_last_result(self) -> None:
        if self.running or self._rolling_back or self._retrying or self._history_maint_busy():
            messagebox.showwarning("任务进行中", "迁移、回滚、补拷或清理正在执行，请等待完成后再试。", parent=self)
            return
        if not self.result or not self.result.run_dir:
            return
        run_dir = Path(self.result.run_dir)
        if not (run_dir / "rollback" / "rollback.json").is_file():
            messagebox.showinfo("无法回滚", "本次任务没有可用的回滚点。", parent=self)
            return
        if not messagebox.askyesno(
            "确认回滚",
            "将把目标账户的配置文件还原到本次迁移前的状态。\n\n"
            "注意：\n"
            "· 目标账户必须已注销；\n"
            "· 迁移后在该账户中新建或修改的文件将被删除或还原；\n"
            "· 回滚不会删除 USMT 暂存包与日志。\n\n"
            "是否继续？",
            parent=self, icon="warning",
        ):
            return
        self._rolling_back = True
        self.btn_rollback_result.configure(state="disabled")
        self.var_footer.set("正在回滚，请稍候…")
        self._append_log("WARN", "开始回滚，请稍候…")
        run_id = self.result.run_id

        def work():
            try:
                res = backup.rollback_run(run_dir, log=lambda m: self.queue.put(("runner", "log", {"level": "INFO", "message": "回滚：" + m, "time": time.strftime("%H:%M:%S")})))
                self.queue.put(("rollback_done", {"ok": True, "result": res, "run_id": run_id, "run_dir": str(run_dir)}))
            except Exception as exc:  # noqa: BLE001
                self.queue.put(("rollback_done", {"ok": False, "error": str(exc), "run_id": run_id, "run_dir": str(run_dir)}))
        threading.Thread(target=work, daemon=True).start()

    def _on_rollback_done(self, data: dict) -> None:
        self._rolling_back = False
        if data.get("ok"):
            self._append_log("SUCCESS", f"回滚完成：{data['result'].get('message', '')}")
            messagebox.showinfo("回滚完成", data["result"].get("message", "目标配置已还原。"), parent=self)
            if self.result and data.get("run_id") == self.result.run_id:
                self.btn_rollback_result.configure(state="disabled", text="已回滚")
        else:
            self._append_log("ERROR", f"回滚失败：{data.get('error', '')}")
            messagebox.showerror("回滚失败", data.get("error", "未知错误"), parent=self)
            self.btn_rollback_result.configure(state="normal")
        self._update_footer()
        if self.history_dialog and self.history_dialog.winfo_exists():
            self.history_dialog.refresh()

    # -- 历史记录对话框 ---------------------------------------------------
    def _open_history(self) -> None:
        if self.history_dialog and self.history_dialog.winfo_exists():
            self.history_dialog.lift()
            self.history_dialog.refresh()
            return
        self.history_dialog = HistoryDialog(self)

    # -- 环境操作 ---------------------------------------------------------
    def _on_usmt_pill_click(self) -> None:
        if self.usmt is None:
            self._auto_install_usmt()

    def _auto_install_usmt(self) -> None:
        if self._installing_usmt:
            messagebox.showinfo("正在安装", "USMT 正在安装中，请稍候…", parent=self)
            return
        if self.running:
            messagebox.showwarning("迁移进行中", "迁移正在执行，无法安装 USMT。", parent=self)
            return
        force = self.usmt is not None
        if force and not messagebox.askyesno(
            "USMT 已安装",
            f"已检测到 USMT：\n{self.usmt.root}（v{self.usmt.version or '?'}）\n\n是否重新下载并安装/修复？",
            parent=self,
        ):
            return
        if not winutil.is_admin():
            if messagebox.askyesno(
                "需要管理员权限",
                "自动安装 USMT 需要管理员权限。\n是否以管理员身份重新启动本工具？（重启后请再次点击“自动安装 USMT”）",
                parent=self,
            ):
                self._restart_as_admin()
            return
        if not force and not messagebox.askyesno(
            "自动安装 Microsoft USMT",
            "将从 Microsoft 官方下载地址获取 Windows ADK 安装程序（adksetup.exe，约 2 MB），\n"
            "校验数字签名后静默安装“用户状态迁移工具（USMT）”组件。\n\n"
            "· 需要联网（安装程序需在线下载组件）；\n"
            "· 通常耗时 1–3 分钟，期间请勿关闭本窗口；\n"
            "· 仅安装 USMT 组件，不安装 ADK 的其他组件。\n\n是否继续？",
            parent=self,
        ):
            return
        self._installing_usmt = True
        self._usmt_install_cancel = threading.Event()
        self.lbl_usmt_install.configure(text="正在准备下载…", fg=C["muted"])
        self._append_log("INFO", "开始自动安装 Microsoft USMT（Windows ADK 用户状态迁移工具组件）")

        def on_log(msg: str) -> None:
            self.queue.put(("usmt_install", ("log", msg)))

        def on_progress(done: int, total: int) -> None:
            self.queue.put(("usmt_install", ("progress", (done, total))))

        def work():
            try:
                inst = installer.install_usmt(
                    on_log=on_log, on_progress=on_progress, cancel_event=self._usmt_install_cancel, force=force
                )
                self.queue.put(("usmt_install_done", {"ok": True, "usmt": inst.to_dict()}))
            except Exception as exc:  # noqa: BLE001
                self.queue.put(("usmt_install_done", {"ok": False, "error": str(exc)}))
        threading.Thread(target=work, daemon=True).start()

    def _on_usmt_install(self, kind: str, payload) -> None:
        if kind == "log":
            self._append_log("INFO", payload)
            text = str(payload)
            if "安装" in text or "签名" in text or "下载完成" in text:
                self.lbl_usmt_install.configure(text=text.splitlines()[0][:70], fg=C["muted"])
        elif kind == "progress":
            done, total = payload
            if total:
                pct = int(done * 100 / total)
                self.lbl_usmt_install.configure(
                    text=f"正在下载 adksetup.exe：{pct}%（{done / 1048576:.1f}/{total / 1048576:.1f} MB）", fg=C["muted"]
                )
            else:
                self.lbl_usmt_install.configure(text=f"正在下载 adksetup.exe：{done / 1048576:.1f} MB", fg=C["muted"])

    def _on_usmt_install_done(self, data: dict) -> None:
        self._installing_usmt = False
        self._usmt_install_cancel = None
        if data.get("ok"):
            self.lbl_usmt_install.configure(text="安装完成", fg=C["success"])
            self._append_log("SUCCESS", "Microsoft USMT 自动安装完成")
            self.settings["usmt_path"] = ""
            self._refresh_environment()
            inst = self.usmt
            detail = f"{inst.root}（v{inst.version or '?'}）" if inst else ""
            messagebox.showinfo("USMT 安装完成", f"Microsoft USMT 已就绪：\n{detail}\n\n前置检查将重新执行。", parent=self)
            if self.step == 3 and not self.running:
                self._run_precheck_async()
        else:
            err = data.get("error", "未知错误")
            self.lbl_usmt_install.configure(text="安装失败：" + err.splitlines()[0][:80], fg=C["error"])
            self._append_log("ERROR", f"USMT 自动安装失败：{err}")
            messagebox.showerror(
                "自动安装失败",
                f"{err}\n\n也可手动安装：从 {usmt_engine.DOWNLOAD_URL} 下载 adksetup.exe，"
                f"以管理员身份运行：\nadksetup.exe {usmt_engine.ADK_SETUP_ARGS}\n"
                "安装后点击“刷新”，或通过“选择本机 USMT 目录…”指定。",
                parent=self,
            )

    def _choose_usmt_dir(self) -> None:
        if self._installing_usmt or self.running:
            return
        chosen = filedialog.askdirectory(
            parent=self, title="选择本机 USMT 的 amd64 目录（含 scanstate.exe / loadstate.exe）"
        )
        if not chosen:
            return
        inst = usmt_engine.find_usmt(chosen)
        if inst is None:
            messagebox.showwarning(
                "目录无效",
                "所选目录中未找到 scanstate.exe、loadstate.exe 与 MigApp.xml。\n"
                "请选择 “…\\Windows Kits\\10\\Assessment and Deployment Kit\\User State Migration Tool\\amd64” 目录。",
                parent=self,
            )
            return
        self.settings["usmt_path"] = str(inst.root)
        self._save_settings(silent=True)
        self._refresh_environment()
        messagebox.showinfo("已应用 USMT 目录", f"USMT 已就绪：\n{inst.root}（v{inst.version or '?'}）", parent=self)
        if self.step == 3 and not self.running:
            self._run_precheck_async()

    def _restart_as_admin(self) -> None:
        try:
            if getattr(sys, "frozen", False):
                exe = Path(sys.executable)
                params = ""
                cwd = str(exe.parent)
            else:
                exe = Path(sys.executable)
                if exe.name.lower() == "python.exe":
                    cand = exe.with_name("pythonw.exe")
                    if cand.exists():
                        exe = cand
                params = "-m usmt_migrate.gui"
                cwd = str(config.PROJECT_ROOT)
            rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", str(exe), params, cwd, 1)
            if rc > 32:
                self._save_settings(silent=True)
                self._closing = True
                self.destroy()
            else:
                messagebox.showwarning("提权失败", "未能以管理员身份启动，请手动右键选择“以管理员身份运行”。", parent=self)
        except Exception as exc:  # noqa: BLE001
            messagebox.showwarning("提权失败", f"无法以管理员身份重启：{exc}", parent=self)

    def _collect_settings(self) -> dict:
        return {
            "scenario": self.var_scenario.get(),
            "source_sid": self.source.sid if self.source else "",
            "target": self.var_target.get().strip(),
            "profile_mode": self.var_mode.get(),
            "conflict_policy": self.var_conflict_policy.get() if self.var_conflict_policy.get() in ("source", "target") else "source",
            # 硬链接勾选期间界面上的 var_backup 为 False，持久化时保留用户原本的备份偏好
            "backup": bool(getattr(self, "_backup_before_hardlink", True)) if self.var_hardlink.get() else bool(self.var_backup.get()),
            "verify": bool(self.var_verify.get()),
            "deep_verify": bool(self.var_deep.get()),
            "hardlink": bool(self.var_hardlink.get()),
            "efs_copyraw": bool(self.var_efs.get()),
            "keep_store": bool(self.var_keep_store.get()),
            "work_root": self.var_work_root.get().strip() or DEFAULT_WORK_ROOT,
            "usmt_path": self.settings.get("usmt_path", ""),
        }

    def _save_settings(self, silent: bool = False) -> None:
        try:
            self.settings = self._collect_settings()
            config.save_settings(self.settings)
        except Exception:
            if not silent:
                messagebox.showwarning("保存失败", "无法写入设置文件，请检查配置目录权限。", parent=self)

    def _show_help(self) -> None:
        HelpDialog(self)

    def _show_about(self) -> None:
        messagebox.showinfo(
            "关于",
            f"{APP_NAME}  v{APP_VERSION}\n\n"
            "基于 Microsoft USMT（ScanState / LoadState）的同机用户状态迁移工具。\n"
            "支持：本地账户 → 域账户、域账户 → 域账户（同名换域 / 改名 / 跨域）。\n"
            "迁移范围：个人文件、AppData 程序数据与缓存、用户级程序、HKCU 注册表设置。\n\n"
            "界面与命令行共用同一迁移内核；仅使用 Python 标准库。",
            parent=self,
        )

    # -- 队列与关闭 -------------------------------------------------------
    def _poll_queue(self) -> None:
        try:
            while True:
                item = self.queue.get_nowait()
                kind = item[0]
                if kind == "sizes":
                    self._on_sizes(item[1])
                elif kind == "migratable":
                    self._on_migratable(item[1][0], item[1][1])
                elif kind == "usmt_install":
                    self._on_usmt_install(item[1][0], item[1][1])
                elif kind == "usmt_install_done":
                    self._on_usmt_install_done(item[1])
                elif kind == "target_checked":
                    self._on_target_checked(item[1][0], item[1][1])
                elif kind == "precheck_done":
                    self._on_precheck_done(item[1][0], item[1][1])
                elif kind == "runner":
                    self._on_runner_event(item[1], item[2])
                elif kind == "runner_done":
                    self._on_runner_done(item[1])
                elif kind == "runner_crash":
                    self._on_runner_crash(item[1])
                elif kind == "rollback_done":
                    self._on_rollback_done(item[1])
                elif kind == "retry_done":
                    self._on_retry_done(item[1])
                elif kind == "maintenance_done":
                    if self.history_dialog and self.history_dialog.winfo_exists():
                        self.history_dialog._on_maintenance_done(item[1])
        except queue.Empty:
            pass
        if not self._closing:
            self.after(80, self._poll_queue)

    def _on_close(self) -> None:
        if self.running:
            messagebox.showwarning("迁移进行中", "迁移正在执行，请等待完成或先点击“取消迁移”。", parent=self)
            return
        if self._rolling_back:
            messagebox.showwarning("回滚进行中", "回滚正在执行，请等待完成后再关闭。", parent=self)
            return
        if self._retrying:
            messagebox.showwarning("补拷进行中", "补拷漏迁文件正在执行，请等待完成后再关闭。", parent=self)
            return
        if self._history_maint_busy():
            messagebox.showwarning("清理进行中", "历史任务清理/诊断导出正在执行，请等待完成后再关闭。", parent=self)
            return
        self._save_settings(silent=True)
        self._closing = True
        self.destroy()


# ---------------------------------------------------------------------------
# 历史与回滚对话框
# ---------------------------------------------------------------------------

class HistoryDialog(tk.Toplevel):
    def __init__(self, app: MigrateApp):
        super().__init__(app)
        self.app = app
        self.theme = app.theme
        self.px = app.theme.px
        self.title("历史任务与回滚")
        self.configure(bg=C["bg"])
        w, h = self.px(960), self.px(540)
        self.geometry(f"{w}x{h}+{app.winfo_rootx() + self.px(80)}+{app.winfo_rooty() + self.px(70)}")
        self.minsize(self.px(760), self.px(420))
        self.transient(app)
        self._rows: list[dict] = []
        self._busy = False
        self._build()
        self.protocol("WM_DELETE_WINDOW", self._close_requested)
        self.refresh()

    def _close_requested(self) -> None:
        if self._busy:
            messagebox.showwarning("操作进行中", "清理或诊断包导出正在执行，请等待完成后再关闭窗口。", parent=self)
            return
        self.destroy()

    def _build(self) -> None:
        tk.Label(self, text="历史任务与回滚", font=self.theme.fonts["title"], fg=C["text"], bg=C["bg"]).pack(anchor="w", padx=self.px(18), pady=(self.px(14), self.px(2)))
        tk.Label(self, text="选择一次已完成的任务，可将其目标配置文件还原到迁移前状态（目标账户必须已注销）。", font=self.theme.fonts["small"], fg=C["muted"], bg=C["bg"]).pack(anchor="w", padx=self.px(18), pady=(0, self.px(8)))
        frame = tk.Frame(self, bg=C["card"], highlightbackground=C["border"], highlightthickness=1)
        frame.pack(fill="both", expand=True, padx=self.px(18), pady=(0, self.px(10)))
        columns = ("time", "route", "scenario", "status", "run_id")
        self.tree = ttk.Treeview(frame, columns=columns, show="headings", selectmode="browse")
        headings = {"time": ("完成时间", 140), "route": ("源 → 目标", 275), "scenario": ("场景", 105), "status": ("状态", 80), "run_id": ("任务编号", 295)}
        for col, (text, width) in headings.items():
            self.tree.heading(col, text=text)
            self.tree.column(col, width=self.px(width), anchor="w", stretch=(col in ("route", "run_id")))
        vsb = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="both", expand=True, padx=self.px(6), pady=self.px(6))
        vsb.pack(side="right", fill="y", pady=self.px(6))
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._update_buttons())

        bar = tk.Frame(self, bg=C["bg"])
        bar.pack(fill="x", padx=self.px(18), pady=(0, self.px(6)))
        self.btn_rollback = ttk.Button(bar, text="回滚选中任务", style="Danger.TButton", command=self._rollback_selected, state="disabled")
        self.btn_rollback.pack(side="left")
        self.btn_open = ttk.Button(bar, text="打开运行目录", style="Small.TButton", command=self._open_selected, state="disabled")
        self.btn_open.pack(side="left", padx=(self.px(8), 0))
        ttk.Button(bar, text="关闭", style="Small.TButton", command=self._close_requested).pack(side="right")
        ttk.Button(bar, text="刷新", style="Small.TButton", command=self.refresh).pack(side="right", padx=(0, self.px(8)))

        bar2 = tk.Frame(self, bg=C["bg"])
        bar2.pack(fill="x", padx=self.px(18), pady=(0, self.px(14)))
        self.btn_diag = ttk.Button(bar2, text="导出脱敏诊断包", style="Small.TButton", command=self._export_diag, state="disabled")
        self.btn_diag.pack(side="left")
        self.btn_clean_store = ttk.Button(bar2, text="清理暂存包(保留回滚)", style="Small.TButton", command=self._clean_store_selected, state="disabled")
        self.btn_clean_store.pack(side="left", padx=(self.px(8), 0))
        self.btn_clean_full = ttk.Button(bar2, text="删除选中记录(含回滚)", style="Danger.TButton", command=self._clean_full_selected, state="disabled")
        self.btn_clean_full.pack(side="left", padx=(self.px(8), 0))
        self.btn_clean_old = ttk.Button(bar2, text="清理30天前暂存包", style="Small.TButton", command=self._clean_old_stores)
        self.btn_clean_old.pack(side="left", padx=(self.px(8), 0))

    def refresh(self) -> None:
        work_root = self.app.var_work_root.get().strip() or DEFAULT_WORK_ROOT
        self._rows = migration.list_history(work_root)
        for item in self.tree.get_children():
            self.tree.delete(item)
        status_map = {"success": "成功", "warning": "成功(警告)", "failed": "失败", "canceled": "已取消", "interrupted": "中断"}
        for row in self._rows:
            self.tree.insert(
                "", "end", iid=row["run_id"],
                values=(
                    row.get("finished_at") or row.get("started_at") or "—",
                    f"{row.get('source', '')} → {row.get('target', '')}",
                    SCENARIO_LABELS.get(row.get("scenario", ""), row.get("scenario", "")),
                    status_map.get(row.get("status", ""), row.get("status", "")),
                    row["run_id"],
                ),
            )
        self._update_buttons()

    def _selected(self) -> dict | None:
        sel = self.tree.selection()
        if not sel:
            return None
        for row in self._rows:
            if row["run_id"] == sel[0]:
                return row
        return None

    def _update_buttons(self) -> None:
        row = self._selected()
        busy = bool(self._busy or self.app.running or self.app._rolling_back or self.app._retrying)
        can_rb = bool(row and row.get("has_rollback") and not row.get("rolled_back") and row.get("status") != "canceled" and not busy)
        self.btn_rollback.configure(state="normal" if can_rb else "disabled")
        self.btn_open.configure(state="normal" if row else "disabled")
        has_row = bool(row and not busy)
        store_exists = bool(row and Path(row["run_dir"]).joinpath("store").is_dir())
        self.btn_diag.configure(state="normal" if has_row else "disabled")
        self.btn_clean_store.configure(state="normal" if (has_row and store_exists) else "disabled")
        self.btn_clean_full.configure(state="normal" if has_row else "disabled")
        self.btn_clean_old.configure(state="normal" if not busy else "disabled")

    def _work_root(self) -> str:
        return self.app.var_work_root.get().strip() or DEFAULT_WORK_ROOT

    def _run_maint(self, kind: str, fn) -> None:
        if self._busy:
            return
        self._busy = True
        self._update_buttons()
        self.configure(cursor="watch")

        def work():
            try:
                res = fn()
                self.app.queue.put(("maintenance_done", {"kind": kind, "ok": True, "result": res}))
            except Exception as exc:  # noqa: BLE001
                self.app.queue.put(("maintenance_done", {"kind": kind, "ok": False, "error": str(exc)}))

        threading.Thread(target=work, daemon=True).start()

    def _guard_busy(self) -> bool:
        if self._busy or self.app.running or self.app._rolling_back or self.app._retrying:
            messagebox.showwarning("任务进行中", "迁移、回滚、补拷或清理操作正在进行，请等待完成后再试。", parent=self)
            return True
        return False

    def _export_diag(self) -> None:
        if self._guard_busy():
            return
        row = self._selected()
        if not row:
            return
        initial = f"USMTMigrate_diagnostics_{row['run_id']}.zip"
        chosen = filedialog.asksaveasfilename(
            parent=self, title="保存脱敏诊断包", defaultextension=".zip",
            initialfile=initial, filetypes=[("ZIP 压缩包", "*.zip")],
        )
        if not chosen:
            return
        run_dir = row["run_dir"]
        self._run_maint("diag", lambda: maintenance.export_diagnostics_zip(run_dir, chosen))

    def _clean_store_selected(self) -> None:
        if self._guard_busy():
            return
        row = self._selected()
        if not row:
            return
        try:
            summary = maintenance.run_storage_summary(self._work_root(), row["run_dir"])
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("无法读取目录", str(exc), parent=self)
            return
        if not summary["store_exists"]:
            messagebox.showinfo("无需清理", "该任务当前没有暂存包目录。", parent=self)
            return
        if not messagebox.askyesno(
            "清理暂存包",
            f"将删除任务 {row['run_id']} 的 USMT 暂存包（store 目录）：\n"
            f"{row['run_dir']}\n"
            f"目录逻辑大小约：{winutil.human_size(summary['store_size'])}\n\n"
            "· 回滚备份（rollback 目录）、日志和报告会完整保留，不影响后续回滚；\n"
            "· 暂存包删除后不可用于重新 LoadState，直接删除不进回收站。\n\n是否继续？",
            parent=self, icon="warning",
        ):
            return
        run_dir = row["run_dir"]
        wr = self._work_root()
        self._run_maint("clean", lambda: maintenance.cleanup_run(wr, run_dir, mode="store_only"))

    def _clean_full_selected(self) -> None:
        if self._guard_busy():
            return
        row = self._selected()
        if not row:
            return
        try:
            summary = maintenance.run_storage_summary(self._work_root(), row["run_dir"])
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("无法读取目录", str(exc), parent=self)
            return
        if not messagebox.askyesno(
            "删除历史任务记录（危险）",
            f"将永久删除整个任务目录及其全部内容：\n{row['run_dir']}\n"
            f"逻辑大小约：{winutil.human_size(summary['total_size'])}\n\n"
            f"其中包含：暂存包（{winutil.human_size(summary['store_size'])}）与回滚备份（{winutil.human_size(summary['rollback_size'])}）。\n"
            "· 删除后该任务将无法再执行一键回滚；\n"
            "· 仅删除历史任务目录，不影响源/目标账户当前已有的文件；直接删除不进回收站。\n\n"
            "确认删除吗？",
            parent=self, icon="warning", default=messagebox.NO,
        ):
            return
        run_dir = row["run_dir"]
        wr = self._work_root()
        self._run_maint("clean_full", lambda: maintenance.cleanup_run(wr, run_dir, mode="full"))

    def _clean_old_stores(self) -> None:
        if self._guard_busy():
            return
        wr = self._work_root()
        try:
            cand = maintenance.find_old_stores(wr, older_than_days=30)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("扫描失败", str(exc), parent=self)
            return
        if not cand["count"]:
            messagebox.showinfo("无需清理", "没有超过 30 天且仍保留暂存包的历史任务。", parent=self)
            return
        if not messagebox.askyesno(
            "清理 30 天前的暂存包",
            f"找到 {cand['count']} 个超过 30 天的历史任务，其暂存包合计约 {winutil.human_size(cand['bytes'])}。\n\n"
            "将仅删除这些任务的 store 暂存包目录，保留所有回滚备份、日志与报告。\n是否继续？",
            parent=self, icon="warning",
        ):
            return
        self._run_maint("clean_old", lambda: maintenance.cleanup_old_stores(wr, older_than_days=30))

    def _on_maintenance_done(self, data: dict) -> None:
        self._busy = False
        self.configure(cursor="")
        try:
            self.refresh()
        except Exception:
            pass
        if data.get("ok"):
            res = data.get("result") or {}
            kind = data.get("kind")
            if kind == "diag":
                messagebox.showinfo(
                    "诊断包已导出",
                    f"已导出 {res.get('file_count', 0)} 个脱敏文件到：\n{res.get('zip_path', '')}\n"
                    f"压缩包大小：{winutil.human_size(res.get('size_bytes', 0))}",
                    parent=self,
                )
            elif kind == "clean":
                messagebox.showinfo("清理完成", f"暂存包已清理，释放约 {winutil.human_size(res.get('freed_bytes', 0))} 逻辑空间。", parent=self)
            elif kind == "clean_full":
                messagebox.showinfo("删除完成", f"历史任务目录已删除（原逻辑大小约 {winutil.human_size(res.get('freed_bytes', 0))}）。", parent=self)
            elif kind == "clean_old":
                msg = f"已清理 {res.get('cleaned', 0)} 个旧任务的暂存包，释放约 {winutil.human_size(res.get('freed_bytes', 0))} 逻辑空间。"
                if res.get("errors"):
                    msg += f"\n有 {len(res['errors'])} 个目录清理失败（可能被占用），请打开运行目录手工处理。"
                messagebox.showinfo("批量清理完成", msg, parent=self)
        else:
            messagebox.showerror("操作失败", data.get("error", "未知错误"), parent=self)

    def _open_selected(self) -> None:
        row = self._selected()
        if row and Path(row["run_dir"]).is_dir():
            winutil.open_in_explorer(row["run_dir"])

    def _rollback_selected(self) -> None:
        row = self._selected()
        if not row:
            return
        if self.app.running or self.app._rolling_back or getattr(self.app, "_retrying", False) or self._busy:
            messagebox.showwarning("任务进行中", "迁移、回滚、补拷或清理正在执行，请等待完成后再试。", parent=self)
            return
        if not messagebox.askyesno(
            "确认回滚",
            f"将把任务 {row['run_id']} 的目标账户配置还原到迁移前状态。\n\n"
            f"源：{row.get('source', '')}\n目标：{row.get('target', '')}\n\n"
            "注意：\n· 目标账户必须已注销；\n· 迁移后在该账户中新建或修改的文件将被删除或还原；\n· 回滚不会删除 USMT 暂存包。\n\n是否继续？",
            parent=self, icon="warning",
        ):
            return
        self.app._rolling_back = True
        self.btn_rollback.configure(state="disabled")
        self._update_buttons()
        run_dir = Path(row["run_dir"])
        run_id = row["run_id"]

        def work():
            try:
                res = backup.rollback_run(run_dir, log=lambda m: None)
                self.app.queue.put(("rollback_done", {"ok": True, "result": res, "run_id": run_id, "run_dir": str(run_dir)}))
            except Exception as exc:  # noqa: BLE001
                self.app.queue.put(("rollback_done", {"ok": False, "error": str(exc), "run_id": run_id, "run_dir": str(run_dir)}))
        threading.Thread(target=work, daemon=True).start()


# ---------------------------------------------------------------------------
# 使用说明对话框
# ---------------------------------------------------------------------------

class HelpDialog(tk.Toplevel):
    def __init__(self, app: MigrateApp):
        super().__init__(app)
        self.app = app
        self.theme = app.theme
        self.px = app.theme.px
        self.title("使用说明")
        self.configure(bg=C["bg"])
        w, h = self.px(840), self.px(680)
        self.geometry(f"{w}x{h}+{app.winfo_rootx() + self.px(120)}+{app.winfo_rooty() + self.px(40)}")
        self.transient(app)
        tk.Label(self, text="USMT 用户状态迁移工具 · 使用说明", font=self.theme.fonts["title"], fg=C["text"], bg=C["bg"]).pack(anchor="w", padx=self.px(18), pady=(self.px(14), self.px(6)))
        text_wrap = tk.Frame(self, bg=C["card"], highlightbackground=C["border"], highlightthickness=1)
        text_wrap.pack(fill="both", expand=True, padx=self.px(18), pady=(0, self.px(10)))
        text = tk.Text(text_wrap, bg=C["card"], fg=C["text"], font=self.theme.fonts["small"], wrap="word", relief="flat", bd=0, padx=self.px(14), pady=self.px(12), highlightthickness=0)
        vsb = ttk.Scrollbar(text_wrap, orient="vertical", command=text.yview)
        text.configure(yscrollcommand=vsb.set)
        text.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        content = (
            "一、适用场景\n"
            "  · 本地账户 → 域账户：把本机本地账户的桌面、文档、下载、图片、AppData（程序数据与缓存、用户级安装的程序）、\n"
            "    HKCU 注册表设置无损迁移到域账户；已安装的程序本体保持不变，登录域账户后即可继续使用。\n"
            "  · 域账户 → 域账户：同域改名、跨域同名、跨域改名均可（程序自动选择 /md 或 /mu 映射参数）。\n\n"
            "二、执行前必须满足的条件\n"
            "  1. 以管理员身份运行本工具；当前登录账户不能是源账户或目标账户（需第三个管理员账户）。\n"
            "  2. 源账户已注销（配置文件未被加载）；目标账户已在本机登录过至少一次并已注销（生成目标配置文件）。\n"
            "  3. 本机已安装 Microsoft USMT（Windows ADK 的“用户状态迁移工具”组件）；未安装时可在左侧点击“自动安装 USMT”。\n"
            "  4. 磁盘空间按“可迁移数据”估算：暂存包约为可迁移数据的 65%，另加目标展开（目标配置文件已存在时只算差额）；\n"
            "     未勾选“创建回滚备份”时不计备份空间；同卷勾选“硬链接加速”可大幅降低额外占用，\n"
            "     但仅限迁移后立即停用并删除源账户（共享文件对象、不可回滚、不创建回滚备份）。\n\n"
            "三、标准操作流程\n"
            "  1. 用管理员账户登录 → 注销源账户 → 用目标域账户登录一次后注销 → 再用管理员账户登录。\n"
            "  2. 打开本工具，选择场景，确认源账户与目标域账户（目标显示“已找到目标配置文件”）。\n"
            "  3. 选择迁移内容（推荐“标准无损”），确认工作目录与回滚备份。\n"
            "  4. 进入“执行迁移”页，等待前置检查通过后点击“开始迁移”。\n"
            "  5. 完成后注销管理员账户，用目标域账户登录；部分系统设置（壁纸、字体等）在首次登录后生效。\n"
            "     迁移不会删除源账户：原账户仍可登录，确认目标账户正常使用（建议观察 1–2 周）后再删除源账户配置文件。\n\n"
            "四、迁移内容与排除项\n"
            "  · 个人文件夹：桌面、文档、下载、图片、视频、音乐、收藏夹、联系人、链接、搜索、Saved Games。\n"
            "  · 开发配置：.ssh、.gitconfig、.vscode、.config。\n"
            "  · AppData：Local（含 Local\\Programs）、Roaming、LocalLow。\n"
            "  · 注册表：HKCU\\Software（程序设置、启动项、文件关联等）。\n"
            "  · 标准模式排除：Temp、INetCache、Temporary Internet Files、WebCache、CrashDumps、Packages、WER、\n"
            "    UsrClass.dat*、缩略图缓存、Chrome/Edge/Firefox 浏览器 HTTP 缓存、~$* 锁文件、Thumbs.db、*.tmp。\n"
            "    完整克隆模式仅排除 Temp、WebCache、UsrClass.dat*、CrashDumps、WER 与锁文件（保留浏览器缓存等可再生成缓存）。\n\n"
            "五、回滚\n"
            "  · 迁移前自动备份目标配置文件与 ProfileList 注册表项到 运行目录\\rollback。\n"
            "  · 迁移结束后可在结果卡片点击“回滚本次迁移”，或在“历史任务与回滚”中选择任务回滚。\n"
            "  · 回滚要求目标账户已注销；会删除迁移后目标账户中新增的文件并还原被覆盖的文件。\n"
            "  · 回滚不会删除 USMT 暂存包，暂存包默认保留用于恢复与审计。\n\n"
            "六、安装 Microsoft USMT\n"
            "  · 自动安装：图形界面左侧“自动安装 USMT”（或命令行 python -m usmt_migrate install-usmt），\n"
            "    会从 Microsoft 官方地址下载 adksetup.exe、校验数字签名并静默安装 USMT 组件（需管理员权限与联网）。\n"
            "  · 手动安装：打开 https://learn.microsoft.com/windows-hardware/get-started/adk-install 下载 adksetup.exe，\n"
            "    管理员命令行执行：adksetup.exe /quiet /norestart /features OptionId.UserStateMigrationTool\n"
            "  · 离线机器：可把已装机器上 “User State Migration Tool\\amd64” 目录整体复制过来，\n"
            "    通过“选择本机 USMT 目录…”（或 --usmt-path / 环境变量 USMT_PATH）指定。\n\n"
            "七、预计耗时与进度\n"
            "  · 选项页与前置检查会按可迁移数据量给出粗估耗时区间；迁移过程中进度条下方显示已用时间与预计剩余时间。\n"
            "  · 实际耗时受磁盘类型、文件数量与安全软件影响，以实际进度为准。\n\n"
            "八、迁移后：原账户还能登录吗？何时可以删除？\n"
            "  · 能。USMT 只读取源配置文件，不会删除或修改源账户；迁移后原账户仍可正常登录。\n"
            "  · 建议保留 1–2 周作为回退：确认目标账户的桌面/文档/微信/浏览器数据/程序缓存/打印机与网络盘都正常后再删除。\n"
            "  · 删除步骤（管理员账户下）：\n"
            "    1. 确认源账户已注销（任务管理器 → 用户 中无该账户）；\n"
            "    2. 系统属性 → 高级 → 用户配置文件 → 设置 → 选中源账户 → 删除（或 PowerShell：\n"
            "       Get-CimInstance Win32_UserProfile | Where-Object { $_.LocalPath -like '*\\源账户名' } | Remove-CimInstance）；\n"
            "    3. 如需一并删除本地账户：net user 源账户名 /delete（建议保留一个本地应急管理员账户）。\n"
            "  · 删除源配置文件后，回滚点与暂存包仍保留在工作目录中，可按需手动清理。\n\n"
            "九、已知限制\n"
            "  · USMT 不迁移 Microsoft Store 应用设置、开始菜单固定布局（可用 Export-StartLayout / Import-StartLayout）、\n"
            "    本地打印机/硬件驱动、应用二进制本体；同机场景下程序本体无需迁移。\n"
            "  · 部分被占用的缓存/注册表事务文件（如 UsrClass.dat*）无法复制，会在校验中忽略。\n"
            "  · 同名文件冲突默认按“源优先”（SourcePriority）覆盖目标同名文件；也可在迁移选项中切换为“目标优先”（DestinationPriority），\n"
            "    保留目标已有同名文件、仅补充缺失文件（目标原有同名文件在校验中按预期保留处理），\n"
            "    不产生 “name (1).ext” 重命名文件；启用回滚备份可还原迁移前目标配置（含被覆盖的同名文件）。\n"
        )
        text.insert("1.0", content)
        text.configure(state="disabled")
        bar = tk.Frame(self, bg=C["bg"])
        bar.pack(fill="x", padx=self.px(18), pady=(0, self.px(14)))
        ttk.Button(bar, text="打开 ADK 下载页", command=lambda: webbrowser.open(usmt_engine.DOWNLOAD_URL)).pack(side="left")
        ttk.Button(bar, text="关闭", style="Small.TButton", command=self.destroy).pack(side="right")


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def main() -> int:
    try:
        winutil.enable_dpi_awareness()
        app = MigrateApp()
        app.mainloop()
        return 0
    except Exception as exc:  # noqa: BLE001
        try:
            messagebox.showerror("启动失败", f"图形界面启动失败：{exc}")
        except Exception:
            print(f"图形界面启动失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
