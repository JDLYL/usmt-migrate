"""数据模型与常量定义。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Optional

APP_NAME = "USMT 用户状态迁移工具"
APP_VERSION = "2.5.0"
APP_URLID = "https://example.org/usmt-migrate/1.0"

SCENARIO_LOCAL_TO_DOMAIN = "local-to-domain"
SCENARIO_DOMAIN_TO_DOMAIN = "domain-to-domain"

SCENARIO_LABELS = {
    SCENARIO_LOCAL_TO_DOMAIN: "本地账户 → 域账户",
    SCENARIO_DOMAIN_TO_DOMAIN: "域账户 → 域账户",
}

KIND_LABELS = {
    "local": "本地账户",
    "domain": "域账户",
    "microsoft": "Microsoft 账户",
    "azure": "Entra ID 账户",
    "other": "其他",
}

PROFILE_MODES = ("standard", "full", "documents")
PROFILE_MODE_LABELS = {
    "standard": "标准无损（推荐）",
    "full": "完整克隆（含全部缓存）",
    "documents": "仅个人文件",
}
PROFILE_MODE_DESCRIPTIONS = {
    "standard": "迁移个人文件、AppData 程序数据与 HKCU 注册表设置；排除临时文件、系统缓存与浏览器 HTTP 缓存。",
    "full": "在标准无损基础上保留系统缓存与浏览器缓存等可再生成缓存，仅排除 Temp 与锁文件；耗时与占用最大。",
    "documents": "仅迁移桌面、文档、下载、图片、视频、音乐、收藏夹等个人文件，不迁移 AppData 与注册表设置。",
}

# 退出码
EXIT_OK = 0
EXIT_VERIFY_FAILED = 1
EXIT_PRECHECK_FAILED = 2
EXIT_SCAN_FAILED = 3
EXIT_LOAD_FAILED = 4
EXIT_UNEXPECTED = 5
EXIT_CANCELED = 130

# 任务状态
STATUS_SUCCESS = "success"
STATUS_WARNING = "warning"
STATUS_FAILED = "failed"
STATUS_CANCELED = "canceled"

DEFAULT_WORK_ROOT = r"C:\ProgramData\USMTMigrate"


@dataclass
class AccountInfo:
    """本机已有配置文件对应的账户。"""

    sid: str
    domain: str
    username: str
    profile_path: str
    kind: str = "other"
    loaded: bool = False
    size_bytes: Optional[int] = None
    file_count: Optional[int] = None

    @property
    def qualified(self) -> str:
        return f"{self.domain}\\{self.username}" if self.domain else self.username

    @property
    def kind_label(self) -> str:
        return KIND_LABELS.get(self.kind, "其他")

    @property
    def display_name(self) -> str:
        return f"{self.qualified}  ·  {self.kind_label}"

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["qualified"] = self.qualified
        data["kind_label"] = self.kind_label
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AccountInfo":
        return cls(
            sid=data.get("sid", ""),
            domain=data.get("domain", ""),
            username=data.get("username", ""),
            profile_path=data.get("profile_path", ""),
            kind=data.get("kind", "other"),
            loaded=bool(data.get("loaded", False)),
            size_bytes=data.get("size_bytes"),
            file_count=data.get("file_count"),
        )


@dataclass
class MigrationOptions:
    """迁移选项。"""

    profile_mode: str = "standard"
    conflict_policy: str = "source"  # source=源优先覆盖同名文件(SourcePriority)；target=目标优先保留已有同名文件(DestinationPriority)
    backup: bool = True
    verify: bool = True
    deep_verify: bool = False
    hardlink: bool = False
    efs_copyraw: bool = True
    keep_store: bool = True
    work_root: str = DEFAULT_WORK_ROOT
    extra_excludes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MigrationOptions":
        allowed = {f for f in cls.__dataclass_fields__}
        clean = {k: v for k, v in (data or {}).items() if k in allowed}
        return cls(**clean)


@dataclass
class CheckItem:
    """单条前置检查结果。"""

    key: str
    title: str
    status: str  # ok | warn | error | info
    detail: str = ""
    fix: str = ""

    @property
    def ok(self) -> bool:
        return self.status in ("ok", "info")

    @property
    def blocking(self) -> bool:
        return self.status == "error"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MigrationPlan:
    """一次迁移的完整计划（可序列化，GUI/CLI 共用）。"""

    run_id: str
    created_at: str
    scenario: str
    source: AccountInfo
    target_account: str
    target_domain: str
    target_username: str
    target_sid: str = ""
    target_profile: str = ""
    target_profile_exists: bool = False
    target_profile_size: Optional[int] = None
    target_profile_loaded: bool = False
    source_migratable_bytes: Optional[int] = None
    source_migratable_files: Optional[int] = None
    mapping_kind: str = "md"  # md | mu
    mapping_arg: str = ""
    options: MigrationOptions = field(default_factory=MigrationOptions)
    usmt_dir: str = ""
    usmt_version: str = ""
    run_dir: str = ""
    store_dir: str = ""
    rules: list[str] = field(default_factory=list)
    config_file: str = ""
    scan_cmd: list[str] = field(default_factory=list)
    load_cmd: list[str] = field(default_factory=list)

    @property
    def scenario_label(self) -> str:
        return SCENARIO_LABELS.get(self.scenario, self.scenario)

    @property
    def target_qualified(self) -> str:
        return f"{self.target_domain}\\{self.target_username}" if self.target_domain else self.target_username

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["source"] = self.source.to_dict()
        data["options"] = self.options.to_dict()
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MigrationPlan":
        src = AccountInfo.from_dict(data.get("source") or {})
        opts = MigrationOptions.from_dict(data.get("options") or {})
        fields = {f for f in cls.__dataclass_fields__}
        clean = {k: v for k, v in data.items() if k in fields and k not in ("source", "options")}
        return cls(source=src, options=opts, **clean)
