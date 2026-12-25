"""用户设置读写（图形界面与命令行共享的默认值）。"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from .models import DEFAULT_WORK_ROOT, SCENARIO_LOCAL_TO_DOMAIN

if getattr(sys, "frozen", False) and getattr(sys, "executable", ""):
    # PyInstaller 打包后：配置放在 exe 同级的 config 目录（默认 ProgramData 工作目录）
    PROJECT_ROOT = Path(sys.executable).resolve().parent
else:
    PROJECT_ROOT = Path(__file__).resolve().parent.parent
PROJECT_CONFIG_DIR = PROJECT_ROOT / "config"

DEFAULT_SETTINGS: dict = {
    "scenario": SCENARIO_LOCAL_TO_DOMAIN,
    "source_sid": "",
    "target": "",
    "profile_mode": "standard",
    "conflict_policy": "source",
    "backup": True,
    "verify": True,
    "deep_verify": False,
    "hardlink": False,
    "efs_copyraw": True,
    "keep_store": True,
    "work_root": DEFAULT_WORK_ROOT,
    "usmt_path": "",
}


def settings_path() -> Path:
    """优先使用项目 config 目录；可用环境变量 USMT_MIGRATE_SETTINGS 覆盖；不可写时回退到 %LOCALAPPDATA%。"""
    env_path = os.environ.get("USMT_MIGRATE_SETTINGS", "").strip()
    if env_path:
        return Path(env_path)
    project_file = PROJECT_CONFIG_DIR / "settings.json"
    try:
        PROJECT_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        if project_file.exists():
            return project_file
        # 目录可写则使用项目内配置
        probe = PROJECT_CONFIG_DIR / ".write_test"
        probe.write_text("", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return project_file
    except OSError:
        base = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "USMTMigrate"
        base.mkdir(parents=True, exist_ok=True)
        return base / "settings.json"


def load_settings(path: str | os.PathLike | None = None) -> dict:
    settings = dict(DEFAULT_SETTINGS)
    p = Path(path) if path else settings_path()
    try:
        if p.is_file():
            data = json.loads(p.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                for key in settings:
                    if key in data:
                        settings[key] = data[key]
    except Exception:
        pass
    if settings.get("profile_mode") not in ("standard", "full", "documents"):
        settings["profile_mode"] = "standard"
    if settings.get("conflict_policy") not in ("source", "target"):
        settings["conflict_policy"] = "source"
    if not settings.get("work_root"):
        settings["work_root"] = DEFAULT_WORK_ROOT
    return settings


def save_settings(settings: dict, path: str | os.PathLike | None = None) -> Path:
    p = Path(path) if path else settings_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    clean = dict(DEFAULT_SETTINGS)
    for key in clean:
        if key in settings:
            clean[key] = settings[key]
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)
    return p
