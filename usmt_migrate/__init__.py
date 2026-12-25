"""USMT 用户状态迁移工具。

以 Microsoft USMT (ScanState/LoadState) 为迁移引擎，面向 Windows 本地账户 → 域账户、
域账户 → 域账户的同机无损迁移，提供图形界面与命令行两种入口。
"""

from .models import APP_NAME, APP_VERSION

__all__ = ["APP_NAME", "APP_VERSION"]
__version__ = APP_VERSION
