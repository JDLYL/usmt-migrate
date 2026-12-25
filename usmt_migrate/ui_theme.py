"""界面主题：配色、字体、ttk 样式与 DPI 适配。"""

from __future__ import annotations

import ctypes
import tkinter as tk
from tkinter import font as tkfont
from tkinter import ttk

COLORS = {
    "bg": "#F2F5FA",
    "card": "#FFFFFF",
    "border": "#DCE4EF",
    "border_strong": "#C3CFDF",
    "text": "#152033",
    "muted": "#5F6F86",
    "faint": "#8B98AB",
    "primary": "#2563EB",
    "primary_hover": "#1D4ED8",
    "primary_soft": "#EAF1FF",
    "primary_soft_border": "#BBD0FF",
    "primary_dark": "#0F2B52",
    "primary_dark2": "#184277",
    "header_text": "#FFFFFF",
    "header_sub": "#B7C9E6",
    "success": "#15803D",
    "success_soft": "#E8F7EE",
    "success_border": "#B7E4C7",
    "warn": "#B45309",
    "warn_soft": "#FFF6E5",
    "warn_border": "#F5D08A",
    "error": "#B91C1C",
    "error_soft": "#FDECEC",
    "error_border": "#F3B4B4",
    "info": "#0369A1",
    "info_soft": "#E7F4FB",
    "log_bg": "#0C1626",
    "log_fg": "#D5DEEA",
    "log_warn": "#FBBF24",
    "log_error": "#F87171",
    "log_usmt": "#8FA3BF",
    "log_info": "#C7D2E1",
    "log_success": "#4ADE80",
    "chip_bg": "#EDF1F7",
}

FONT_FAMILY = "Microsoft YaHei UI"
FONT_FALLBACK = "Microsoft YaHei"
MONO_FAMILY = "Consolas"


def get_dpi() -> int:
    try:
        return int(ctypes.windll.user32.GetDpiForSystem())
    except Exception:
        try:
            return int(ctypes.windll.user32.GetDeviceCaps(ctypes.windll.user32.GetDC(0), 90))
        except Exception:
            return 96


class Theme:
    """集中管理字体、缩放与样式。"""

    def __init__(self, root: tk.Tk):
        self.root = root
        self.dpi = get_dpi()
        self.scale = max(1.0, self.dpi / 96.0)
        try:
            root.tk.call("tk", "scaling", self.dpi / 72.0)
        except Exception:
            pass
        family = FONT_FAMILY if FONT_FAMILY in tkfont.families(root) else FONT_FALLBACK
        if family not in tkfont.families(root):
            family = "Segoe UI"
        self.family = family
        self.fonts = {
            "h1": tkfont.Font(root, family=family, size=16, weight="bold"),
            "h2": tkfont.Font(root, family=family, size=12, weight="bold"),
            "h3": tkfont.Font(root, family=family, size=10, weight="bold"),
            "body": tkfont.Font(root, family=family, size=10),
            "body_bold": tkfont.Font(root, family=family, size=10, weight="bold"),
            "small": tkfont.Font(root, family=family, size=9),
            "small_bold": tkfont.Font(root, family=family, size=9, weight="bold"),
            "tiny": tkfont.Font(root, family=family, size=8),
            "button": tkfont.Font(root, family=family, size=10),
            "button_bold": tkfont.Font(root, family=family, size=10, weight="bold"),
            "title": tkfont.Font(root, family=family, size=15, weight="bold"),
            "mono": tkfont.Font(root, family=MONO_FAMILY, size=9),
            "mono_small": tkfont.Font(root, family=MONO_FAMILY, size=8),
        }
        self._setup_styles()

    def px(self, value: float) -> int:
        return int(round(value * self.scale))

    def _setup_styles(self) -> None:
        c = COLORS
        f = self.fonts
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        self.root.configure(bg=c["bg"])

        style.configure(".", font=f["body"], background=c["bg"], foreground=c["text"])
        style.configure("TFrame", background=c["bg"])
        style.configure("Card.TFrame", background=c["card"])
        style.configure("TLabel", background=c["bg"], foreground=c["text"], font=f["body"])
        style.configure("Card.TLabel", background=c["card"], foreground=c["text"], font=f["body"])
        style.configure("Muted.TLabel", background=c["bg"], foreground=c["muted"], font=f["small"])
        style.configure("CardMuted.TLabel", background=c["card"], foreground=c["muted"], font=f["small"])
        style.configure("CardTitle.TLabel", background=c["card"], foreground=c["text"], font=f["h3"])
        style.configure("CardBig.TLabel", background=c["card"], foreground=c["text"], font=f["h2"])

        # 按钮
        style.configure(
            "TButton",
            font=f["button"],
            padding=(self.px(14), self.px(8)),
            background=c["card"],
            foreground=c["text"],
            bordercolor=c["border_strong"],
            lightcolor=c["card"],
            darkcolor=c["card"],
            focuscolor=c["card"],
            relief="flat",
            borderwidth=1,
        )
        style.map(
            "TButton",
            background=[("disabled", "#F3F5F9"), ("active", "#F3F6FB"), ("pressed", "#E8EDF5")],
            foreground=[("disabled", c["faint"])],
            bordercolor=[("disabled", c["border"])],
        )
        style.configure(
            "Primary.TButton",
            font=f["button_bold"],
            padding=(self.px(22), self.px(10)),
            background=c["primary"],
            foreground="#FFFFFF",
            bordercolor=c["primary"],
            lightcolor=c["primary"],
            darkcolor=c["primary"],
            focuscolor=c["primary"],
            borderwidth=1,
            relief="flat",
        )
        style.map(
            "Primary.TButton",
            background=[("disabled", "#AFC2E8"), ("active", c["primary_hover"]), ("pressed", "#1E40AF")],
            foreground=[("disabled", "#F5F8FF")],
            bordercolor=[("disabled", "#AFC2E8"), ("active", c["primary_hover"])],
            lightcolor=[("active", c["primary_hover"])],
            darkcolor=[("active", c["primary_hover"])],
        )
        style.configure(
            "Ghost.TButton",
            font=f["button"],
            padding=(self.px(10), self.px(6)),
            background=c["card"],
            foreground=c["primary"],
            bordercolor=c["card"],
            lightcolor=c["card"],
            darkcolor=c["card"],
            focuscolor=c["card"],
            borderwidth=1,
        )
        style.map(
            "Ghost.TButton",
            background=[("active", c["primary_soft"]), ("disabled", c["card"])],
            foreground=[("disabled", c["faint"])],
            bordercolor=[("active", c["primary_soft"]), ("disabled", c["card"])],
        )
        style.configure(
            "Danger.TButton",
            font=f["button"],
            padding=(self.px(14), self.px(8)),
            background=c["error_soft"],
            foreground=c["error"],
            bordercolor=c["error_border"],
            lightcolor=c["error_soft"],
            darkcolor=c["error_soft"],
            focuscolor=c["error_soft"],
            borderwidth=1,
        )
        style.map(
            "Danger.TButton",
            background=[("active", "#FBDDDD"), ("disabled", "#F6F7F9")],
            foreground=[("disabled", c["faint"])],
        )
        style.configure(
            "Small.TButton",
            font=f["small"],
            padding=(self.px(10), self.px(5)),
        )
        style.configure("Link.TButton", font=f["small"], padding=(0, 0), borderwidth=0, background=c["card"], foreground=c["primary"])

        # 输入框 / 下拉框
        style.configure(
            "TEntry",
            fieldbackground=c["card"],
            foreground=c["text"],
            bordercolor=c["border_strong"],
            lightcolor=c["border_strong"],
            darkcolor=c["border_strong"],
            insertcolor=c["text"],
            padding=(self.px(8), self.px(7)),
            font=f["body"],
        )
        style.map(
            "TEntry",
            bordercolor=[("focus", c["primary"])],
            lightcolor=[("focus", c["primary"])],
            darkcolor=[("focus", c["primary"])],
        )
        style.configure(
            "TCombobox",
            fieldbackground=c["card"],
            background=c["card"],
            foreground=c["text"],
            arrowcolor=c["muted"],
            bordercolor=c["border_strong"],
            lightcolor=c["border_strong"],
            darkcolor=c["border_strong"],
            padding=(self.px(8), self.px(6)),
            font=f["body"],
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", c["card"])],
            foreground=[("readonly", c["text"])],
            bordercolor=[("focus", c["primary"])],
            selectbackground=[("readonly", c["card"])],
            selectforeground=[("readonly", c["text"])],
        )

        # 复选框
        style.configure(
            "TCheckbutton",
            background=c["card"],
            foreground=c["text"],
            font=f["body"],
            focuscolor=c["card"],
            padding=(0, self.px(3)),
        )
        style.map(
            "TCheckbutton",
            background=[("active", c["card"])],
            foreground=[("disabled", c["faint"])],
            indicatorcolor=[("selected", c["primary"]), ("!selected", c["card"])],
        )

        # 滚动条
        style.configure(
            "Vertical.TScrollbar",
            background="#CBD5E1",
            troughcolor=c["bg"],
            bordercolor=c["bg"],
            arrowcolor=c["muted"],
            lightcolor="#CBD5E1",
            darkcolor="#CBD5E1",
            borderwidth=0,
            width=self.px(11),
        )
        style.map("Vertical.TScrollbar", background=[("active", "#94A3B8")])
        style.configure(
            "Card.Vertical.TScrollbar",
            background="#CBD5E1",
            troughcolor=c["card"],
            bordercolor=c["card"],
            arrowcolor=c["muted"],
            lightcolor="#CBD5E1",
            darkcolor="#CBD5E1",
            borderwidth=0,
            width=self.px(10),
        )

        # 进度条
        style.configure(
            "Horizontal.TProgressbar",
            troughcolor="#E3E9F2",
            background=c["primary"],
            bordercolor="#E3E9F2",
            lightcolor=c["primary"],
            darkcolor=c["primary"],
            thickness=self.px(10),
        )

        # Treeview（历史记录）
        style.configure(
            "Treeview",
            background=c["card"],
            fieldbackground=c["card"],
            foreground=c["text"],
            font=f["small"],
            rowheight=self.px(30),
            borderwidth=0,
        )
        style.map("Treeview", background=[("selected", c["primary_soft"])], foreground=[("selected", c["text"])])
        style.configure(
            "Treeview.Heading",
            background="#F1F5FA",
            foreground=c["muted"],
            font=f["small_bold"],
            relief="flat",
            padding=(self.px(6), self.px(6)),
        )
        style.map("Treeview.Heading", background=[("active", "#E8EEF7")])
        style.configure("TSeparator", background=c["border"])
