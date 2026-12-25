"""PyInstaller 打包入口：命令行入口（与 python -m usmt_migrate 等价）。"""

from __future__ import annotations

import sys

from usmt_migrate.cli import main

if __name__ == "__main__":
    sys.exit(main())
