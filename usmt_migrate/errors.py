"""异常类型与错误码。"""

from __future__ import annotations

from .models import (
    EXIT_CANCELED,
    EXIT_LOAD_FAILED,
    EXIT_PRECHECK_FAILED,
    EXIT_SCAN_FAILED,
    EXIT_UNEXPECTED,
    EXIT_VERIFY_FAILED,
)


class MigrateError(Exception):
    """迁移相关异常基类。"""

    code = "E9000"
    exit_code = EXIT_UNEXPECTED

    def __init__(self, message: str, code: str | None = None, detail: str = ""):
        super().__init__(message)
        self.message = message
        if code:
            self.code = code
        self.detail = detail

    def __str__(self) -> str:
        return f"[{self.code}] {self.message}" if self.message else f"[{self.code}]"


class ConfigError(MigrateError):
    code = "E1000"
    exit_code = EXIT_PRECHECK_FAILED


class PrecheckError(MigrateError):
    code = "E2000"
    exit_code = EXIT_PRECHECK_FAILED


class UsmtNotFoundError(MigrateError):
    code = "E2100"
    exit_code = EXIT_PRECHECK_FAILED


class InstallError(MigrateError):
    """自动下载/安装 USMT（Windows ADK 组件）失败。"""

    code = "E2200"
    exit_code = EXIT_PRECHECK_FAILED


class ScanError(MigrateError):
    code = "E3000"
    exit_code = EXIT_SCAN_FAILED


class LoadError(MigrateError):
    code = "E4000"
    exit_code = EXIT_LOAD_FAILED


class BackupError(MigrateError):
    code = "E5000"
    exit_code = EXIT_UNEXPECTED


class RollbackError(MigrateError):
    code = "E5100"
    exit_code = EXIT_UNEXPECTED


class VerifyError(MigrateError):
    code = "E7000"
    exit_code = EXIT_VERIFY_FAILED


class CanceledError(MigrateError):
    code = "E9001"
    exit_code = EXIT_CANCELED


class UsmtExecutionError(MigrateError):
    """USMT 进程返回非成功退出码。"""

    def __init__(self, message: str, exit_code: int, code: str = "E3900"):
        super().__init__(message, code=code)
        self.usmt_exit_code = exit_code
