"""PyInstaller 打包入口：直接启动图形界面（无需命令行参数）。"""

from __future__ import annotations

import sys

from usmt_migrate.gui import main

if __name__ == "__main__":
    sys.exit(main())
