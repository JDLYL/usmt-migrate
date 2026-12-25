# USMT 用户状态迁移工具

警告：仅供测试使用！

基于 Microsoft USMT（ScanState / LoadState）的 Windows **同机用户配置文件无损迁移**工具，图形界面 + 命令行双入口。

核心场景：

- **本地账户 → 域账户**（首要）：把本地账户的桌面、文档、下载、AppData 程序数据与缓存、用户级安装的程序、HKCU 注册表设置完整迁移到域账户；程序本体不搬家，登录域账户即可继续使用。
- **域账户 → 域账户**：同域改名、跨域同名、跨域改名；程序按微软文档语义自动选择 `/md` 或 `/mu` 映射参数。

## 特性

| 能力 | 说明 |
|---|---|
| 真 USMT 引擎 | 自动探测 Windows ADK 的 USMT（amd64），调用 `scanstate.exe` / `loadstate.exe`；不使用自研文件复制替代注册表迁移 |
| 依赖自愈（hwcompat / migisol / dismapi / servicingcommon） | `scanstate.exe`/`loadstate.exe` 延迟加载 `HWCOMPAT.dll`（其又依赖 `MIGISOL.dll`）与 `DismApi.dll`，`migcore.dll`/`csiagent.dll` 延迟加载 `ServicingCommon.dll`；四个 DLL 均不在 ADK 的 `USMT\amd64` 目录内而在 `Windows Setup\<arch>\Sources`。探测时“依赖完整优先”（ADK 缺依赖时自动选用程序内置的完整 USMT）；USMT 目录缺依赖时自动从同版本 ADK Sources、系统目录（System32/SysWOW64）或程序内置 USMT 补齐，并用 `LoadLibraryEx` 实测能否加载；目录不可写则改用 `%ProgramData%\USMTMigrate\runtime\usmt\<arch>` 运行时副本；无法补齐/无法加载则前置检查直接阻塞并给出 0xC06D007E 说明，不再等运行阶段崩溃 |
| 自动安装依赖 | 未检测到 USMT 时，可一键从 Microsoft 官方地址下载 `adksetup.exe`、校验数字签名并静默安装 USMT 组件（`installer.py`；也支持手动指定本地 USMT 目录） |
| 无损范围 | 个人文件夹 + `.ssh/.gitconfig/.vscode/.config` + `AppData\Local`（含 `Local\Programs` 用户级程序）+ `AppData\Roaming` + `AppData\LocalLow` + `HKCU\Software` |
| 精确规则 | 生成 `Custom_Profile.xml`，配合 `MigApp.xml` 与 `Config_AppsAndSettings.xml`；不用 `MigUser.xml` 的全盘扩展名扫描，避免把其他位置文件卷入；Windows 自动生成的 `Links\Desktop.lnk` / `Links\Downloads.lnk`（内嵌账户自身 SID 与路径）通过 `unconditionalExclude` 全局排除，保留目标账户自动生成的版本 |
| 已知文件夹重定向 | 桌面/文档等被重定向到其他磁盘（如 `E://桌面`、`D://Users//x//Documents`）时：规则 `%CSIDL_DESKTOP%`/`%CSIDL_PERSONAL%` 自动跟随重定向；快照、可迁移量统计与校验按重定向实际目录映射回逻辑 `Desktop`/`Documents`，并额外纳入原默认目录中的遗留文件一并迁移（避免删除源配置文件时丢失） |
| 账户映射 | 同名换域 `/md:<OldDomain>:<NewDomain>`；改名/跨域 `/mu:<OldDomain>\<Old>\<NewDomain>\<New>` |
| 前置检查 | 管理员权限、USMT 可用性、源/目标类型、目标配置文件是否存在、源/目标会话占用、磁盘空间、路径长度、硬链接条件（同卷必需）与模式提醒等 |
| 硬链接加速（可选，默认关闭） | 适用于数据量大（如 100 GB+）、磁盘空间紧张且迁移后立即停用并删除源账户的场景：命令加 `/hardlink /nocompress`，暂存包与目标文件几乎不占额外空间；强制关闭回滚备份（界面自动取消勾选并置灰“创建回滚备份”复选框，取消硬链接后恢复原勾选，不会出现“勾选备份却显示未启用”的冲突）、迁移后由工具为目标配置文件递归授予目标账户完全控制权限，并在结果/报告中强制提醒停用源账户；不可回滚 |
| 同名文件冲突策略（可选） | `source`（默认）源优先覆盖同名文件 / `target` 目标优先保留已有同名文件（DestinationPriority），GUI 下拉与 CLI `--conflict-policy` 同步支持并持久化 |
| 前置特殊文件与路径风险扫描 | 预检只读扫描源 EFS 加密文件（提醒导出/导入 .pfx 证书）、OneDrive 等“仅在线”占位文件（提醒提前下载）、超长路径（>240 字符清单预警）及 Defender 受控文件夹访问（CFA）状态（只读查询，不改安全设置） |
| 漏迁文件清单与定向补拷 | 从 ScanState/LoadState 日志错误/告警行提取路径并结合校验缺失清单生成可补拷清单，结果页显示“补拷漏迁文件 (N)”按钮，以原子独占复制只补目标缺失文件、不覆盖目标已有文件（补拷期间禁止回滚/迁移/退出，硬链接任务禁用） |
| 历史任务清理与脱敏诊断包 | 历史窗口支持清理暂存包（保留回滚点）、删除整个历史记录（含回滚，需确认路径清单）、批量清理 30 天前暂存包，均有 `<work_root>/runs/<直接子目录>` 严格安全校验；支持导出脱敏诊断 zip（替换 SID/域名/账户名/用户目录/计算机名） |
| 回滚保留 ACL | 回滚备份与还原使用 robocopy `/COPY:DATS` 保留文件 NTFS 安全权限（权限/文件系统不支持时自动降级 `/COPY:DAT` 并记录告警） |
| 快捷方式与环境变量后处理 | LoadState 后通过 COM `WScript.Shell` 重写 `.lnk` 中指向源配置路径的 TargetPath/WorkingDirectory/Arguments，并把 `HKCU\Environment` 中的源路径替换为 `%USERPROFILE%`、修正 TEMP/TMP 默认路径（离线 NTUSER.DAT 带重试卸载保护）；XML 新增 `HKCU\Environment` 与 `HKCU\Keyboard Layout` 迁移；`.lnk` 因路径重写产生的大小/哈希变化按预期处理不误报 |
| 空间与耗时估算 | 按迁移规则实际统计“可迁移数据量”（一次遍历同时得出标准 / 完整 / 仅文件三种模式），分项显示暂存包 / 目标展开 / 回滚备份（未勾选备份时明确显示“未启用”且不计入）；耗时按采集 / 加载 / 校验 / 备份分项给出区间 |
| 实时进度与 ETA | 解析 USMT `totalPercentageCompleted`，显示阶段进度、已用时间与预计剩余时间（进度平滑处理） |
| 回滚点 | 迁移前备份目标配置文件（robocopy）+ ProfileList 注册表键（JSON 导出）；一键还原 |
| 结果校验 | 迁移前后文件清单比对（大小 / 可选 SHA-256）+ 加载 NTUSER.DAT 比对 `HKCU\Software` 键数量与关键应用键 |
| 安全 | 暂存包含个人数据，运行目录 ACL 自动收紧为 Administrators + SYSTEM；暂存包默认保留、可选手动删除 |
| 易用 | tkinter 四步向导、阶段状态条、彩色日志、历史任务与回滚、高 DPI 适配 |
| 健壮 | 非致命错误 `/c` 继续；退出码 0/3/2 精确分类；取消时终止进程树；所有阶段失败均落盘 `result.json` / `report.txt` |

## 环境要求

| 项目 | 要求 |
|---|---|
| 操作系统 | Windows 10 / 11（x64），建议 19041 及以上 |
| 权限 | **管理员**；当前登录账户不能是源账户或目标账户 |
| USMT | Windows ADK 的“用户状态迁移工具”组件（`scanstate.exe`、`loadstate.exe`、`MigApp.xml`、`Config_AppsAndSettings.xml`） |
| Python | 3.10+（验证环境 3.13）；图形界面需要 tkinter（完整安装版 Python，`py -3` 可用） |
| 第三方依赖 | 无，全部使用标准库 |

### 安装 USMT（Windows ADK）

**方式 A：自动安装（推荐）**

- 图形界面：USMT 未检测到时，左侧“环境状态”会出现 **自动安装 USMT** 按钮（也可点击顶部“USMT 未安装”标记，或菜单“帮助 → 自动安装 Microsoft USMT…”）。
- 命令行：

  ```bat
  python -m usmt_migrate install-usmt
  python -m usmt_migrate install-usmt --force   :: 已安装时重新安装/修复
  ```

- 流程：从 Microsoft 官方 fwlink 下载 `adksetup.exe`（约 2 MB）→ 校验 Authenticode 数字签名（WinVerifyTrust）→ 静默安装 `OptionId.UserStateMigrationTool` 组件 → 重新探测。需要管理员权限与联网。
- 若直接启动 `adksetup.exe` 被拒绝访问（0x80070005，例如受限会话），会自动尝试以 SYSTEM 计划任务方式运行安装程序。

**方式 B：手动安装**

1. 从 <https://learn.microsoft.com/windows-hardware/get-started/adk-install> 下载 `adksetup.exe`。
2. 以管理员身份执行（只装 USMT 组件）：

   ```bat
   adksetup.exe /quiet /norestart /features OptionId.UserStateMigrationTool
   ```

**方式 C：离线机器（复制绿色工具集）**

把已安装 ADK 的机器上 `User State Migration Tool\amd64` 整个目录复制到目标机，然后通过界面“选择本机 USMT 目录…”或设置 `usmt_path`、环境变量 `USMT_PATH`、命令行 `--usmt-path` 指定。

程序默认自动探测目录：

```
C:\Program Files (x86)\Windows Kits\10\Assessment and Deployment Kit\User State Migration Tool\amd64
```

## 启动

```bat
:: 图形界面（推荐双击 启动迁移工具.bat）
py -3 -m usmt_migrate.gui

:: 命令行
python -m usmt_migrate --help
python -m usmt_migrate detect
```

> 启动脚本 `启动迁移工具.bat` 会优先寻找带 tkinter 的 `py -3`；若当前 PATH 中的 `python` 是不含 tkinter 的精简版（如某些 IDE 托管运行时），请显式使用 `py -3`。

## 免安装便携包（解压即用）

构建产物：**`USMTMigrate_v2.5.0_portable.zip`**（约 33 MB，解压约 80 MB）。

包内结构（解压后目录 `USMTMigrate_v2.5.0\`）：

```
USMTMigrate_v2.5.0\
├── USMTMigrate.exe            图形界面（PyInstaller onedir + --uac-admin，双击请求管理员权限）
├── usmt-migrate-cli.exe       命令行版（onefile，支持 detect/precheck/plan/run/list/rollback/install-usmt）
├── _internal\                 内置 Python 3.13 运行时、tkinter/tcl 与依赖（无需安装 Python）
├── usmt\amd64\                内置 Microsoft USMT 10.1.28000.3481（scanstate/loadstate/规则 XML + 补齐的 hwcompat.dll / migisol.dll / dismapi.dll / servicingcommon.dll）
├── config\config.example.json 设置示例（压缩包不含用户 settings.json 或任何数据）
├── 启动迁移工具.bat           等价于双击 USMTMigrate.exe
├── README-快速开始.txt        目标机快速上手说明
└── README.md                  完整说明
```

- **目标机无需安装 Python / ADK**：USMT 探测顺序为 `--usmt-path`、设置 `usmt_path`、环境变量 `USMT_PATH`、目标机已安装的 Windows ADK、**程序目录 `usmt\amd64`（内置）**、`PATH`。
- **依赖完整优先**：若目标机已装 ADK 但只装了 USMT 组件（`USMT\amd64` 缺少 `hwcompat.dll` / `migisol.dll` / `dismapi.dll` / `servicingcommon.dll`，会导致 ScanState/LoadState 0xC06D007E），程序会自动跳过它改用内置 `usmt\amd64`；两者都缺依赖时先从同版本 ADK `Windows Setup\amd64\Sources`、系统目录补齐，并用 `LoadLibraryEx` 实测加载；仍失败则前置检查阻塞并列出处理方式（含手动放置 DLL 的 `USMT_DEPS_DIR`）。
- **配置持久化**：打包后设置文件写在 exe 同级的 `config\settings.json`（目录不可写时回退 `%LOCALAPPDATA%\USMTMigrate\settings.json`），工作目录默认仍为 `C:\ProgramData\USMTMigrate`。
- **管理员权限**：GUI exe 带 `requireAdministrator` 清单（UAC），双击即提权；“以管理员身份重启”在打包版中直接以 exe 自身重新启动。
- **重新构建**：`py -3 packaging\build_portable.py`（依赖 PyInstaller 6.x）；`--skip-build` 复用 `build_pkg` 产物，`--no-usmt` 生成不内置 USMT 的版本。
- **合规提示**：随包附带的 `usmt\amd64` 来自 Microsoft Windows ADK；如公司许可要求不随包分发 ADK 组件，请删除 `usmt` 目录，首次运行时点击“自动安装 USMT”（联网）或指定本机已安装的 USMT 目录。

## 使用流程（图形界面）

1. **选择场景**：本地账户 → 域账户 / 域账户 → 域账户。
2. **源与目标**：选择本机已有配置文件的源账户；输入目标域账户（`DOMAIN\用户名`）。程序自动检测目标配置文件并预览映射参数。
3. **迁移内容**：选择“标准无损 / 完整克隆 / 仅个人文件”，确认回滚备份、迁移后校验、工作目录。页面底部实时显示：可迁移数据量、预计空间（暂存包 / 目标展开 / 回滚备份，未勾选备份时显示“回滚备份未启用”，勾选硬链接时显示“回滚备份未启用（硬链接模式）”）、工作目录卷与目标配置文件卷的可用空间（跨卷时分别校验）与粗估耗时区间。
4. **执行迁移**：前置检查全部通过后点击“开始迁移”（会弹出最终确认框）；进度区显示阶段、百分比、已用时间与预计剩余时间；完成后可打开报告、打开运行目录或回滚本次迁移。失败/取消后会自动重新执行前置检查并清理残留挂载，可直接重试；底部提供“← 上一步”和“退出程序”按钮。

### 执行前的账户准备（关键）

USMT 只能把数据加载到**已存在的目标配置文件**，且源/目标配置文件不能被占用：

1. 以源账户登录（如尚未登录过），确认数据就绪后**注销**。
2. 用目标域账户登录本机一次（首次登录需域控可达或已缓存凭据），生成 `C:\Users\<目标>` 后**立即注销**。
3. 用**第三个管理员账户**登录（不能是源账户，也不能是目标账户）。
4. 运行本工具 → 开始迁移 → 完成后注销，用目标域账户登录。
5. 部分系统设置（壁纸、字体、输入法等）在目标账户首次登录后生效。

> 本机未加域时无法为域账户生成配置文件，请先加域或确认目标账户已在本机缓存过凭据。

## 迁移范围

| 类别 | 内容 |
|---|---|
| 个人文件夹 | 桌面、文档、下载（默认路径）、图片、视频、音乐、收藏夹、联系人、链接、搜索、Saved Games |
| 开发配置 | `.ssh`、`.gitconfig`、`.vscode`、`.config` |
| AppData | `AppData\Local`（含 `Local\Programs` 用户级安装的程序）、`AppData\Roaming`（含用户级开始菜单快捷方式）、`AppData\LocalLow` |
| 注册表 | `HKCU\Software`（程序设置、启动项、文件关联等） |
| 应用设置 | `MigApp.xml` 覆盖的受支持应用（Office、浏览器等） |
| 系统组件 | `Config_AppsAndSettings.xml` 控制的用户级系统设置（壁纸、任务栏、网络驱动器/打印机映射等） |

### 模式与排除项

| 模式 | 说明 | 排除项 |
|---|---|---|
| 标准无损（默认） | 个人文件 + AppData + HKCU | `Temp`、`INetCache`、`Temporary Internet Files`、`WebCache`、`UsrClass.dat*`、`Packages`、`WER`、`CrashDumps`、`thumbcache_*.db`、Chrome/Edge 的 `Cache` / `Code Cache` / `GPUCache`、Firefox 的 `cache2` / `startupCache`、`~$*`、`Thumbs.db`、`*.tmp` |
| 完整克隆 | 尽量保留可再生成缓存（浏览器缓存、缩略图缓存等） | `Temp`、`WebCache`、`UsrClass.dat*`、`CrashDumps`、`WER`、`~$*`、`Thumbs.db`、`*.tmp` |
| 仅个人文件 | 只迁移个人文件夹与开发配置 | 不迁移 AppData、HKCU 与系统组件 |

> 锁文件与临时文件通过 USMT `<unconditionalExclude>` 全局排除，避免因“目录优先于扩展名”的规则优先级导致排除失效。
>
> 标准模式排除的只是浏览器 **HTTP/代码缓存**（可再生成）；书签、密码、Cookie、历史记录、扩展等位于 `User Data\*\` 下的数据仍会迁移。选项页会同时列出三种模式按规则统计出的可迁移数据量，以及完整克隆比标准多保留的缓存体积；耗时估算按阶段（采集 / 加载 / 校验 / 回滚备份）分项展示。

### 映射参数规则

| 源账户 | 目标账户 | 参数 |
|---|---|---|
| `PC01\alice`（本地） | `EXAMPLE\alice`（同名） | `/md:PC01:EXAMPLE` |
| `PC01\alice`（本地） | `EXAMPLE\bob`（改名） | `/mu:PC01\alice:EXAMPLE\bob` |
| `OLD\alice`（域） | `NEW\alice`（跨域同名） | `/md:OLD:NEW` |
| `OLD\alice`（域） | `NEW\bob`（跨域改名） | `/mu:OLD\alice:NEW\bob` |
| `EXAMPLE\alice`（域） | `EXAMPLE\bob`（同域改名） | `/mu:EXAMPLE\alice:EXAMPLE\bob` |

## 前置检查项

| 检查 | 级别 | 说明 |
|---|---|---|
| 操作系统 | 信息/警告 | Windows 10/11；旧版本警告 |
| 管理员权限 | 错误 | 非管理员阻塞；界面提供“以管理员身份重启” |
| Microsoft USMT | 错误 | 未检测到 `scanstate.exe` / `loadstate.exe` / `MigApp.xml` 时给出安装命令；缺少延迟加载依赖 `hwcompat.dll` / `migisol.dll` / `dismapi.dll` / `servicingcommon.dll` 时先自动补齐（同版本 ADK Sources / 系统目录 / 程序内置 USMT / `USMT_DEPS_DIR`）并实测加载，仍失败则阻塞（避免运行阶段 0xC06D007E） |
| 迁移场景 | 错误 | 源账户类型、目标是否为域账户、源目标是否相同 |
| 域环境 | 警告 | 本地 → 域但本机未加域时提醒 |
| 账户映射 | 信息 | 显示 `/md` 或 `/mu` 参数 |
| 源配置文件 | 错误 | 目录必须存在 |
| 源账户会话 | 错误/警告 | 当前账户等于源账户，或源配置文件已加载 → 阻塞；若 HKU 已挂载但 WTS 无活动登录会话（上次 USMT 异常退出遗留），自动卸载清理并降级为警告 |
| 目标配置文件 | 错误 | 目标账户未在本机登录过 → 阻塞并给出准备步骤 |
| 目标账户会话 | 错误 | 目标账户已登录 → 阻塞 |
| 配置文件独立性 | 错误 | 源与目标是同一配置文件目录 |
| 目标已有数据 | 警告/提示 | 源优先（默认）时提醒源文件将覆盖目标同名文件（SourcePriority）并建议保留回滚备份；目标优先（DestinationPriority）时说明目标已有同名文件将保留 |
| 工作目录与磁盘 | 错误/警告 | 目录不能位于源/目标配置文件内；按“可迁移数据量”估算暂存包、目标展开与回滚备份（未启用备份时不计入）；空间不足时提示关闭备份或改用空间充足的卷 |
| 预计耗时 | 信息 | 按可迁移数据量给出粗估耗时区间（实际以运行进度为准） |
| 运行目录 | 信息 | 本次任务的独立目录，避免覆盖历史 |

## 校验、回滚与产物

每次任务生成独立目录（默认工作目录 `C:\ProgramData\USMTMigrate`）：

```
C:\ProgramData\USMTMigrate\runs\<run_id>\
├── plan.json                    完整计划、命令、账户与选项
├── result.json                  结果（状态、退出码、各阶段耗时、校验详情）
├── report.txt                   可读报告
├── snapshot-stats.json          迁移前源文件清单统计
├── rules\Custom_Profile.xml     本次使用的自定义规则
├── store\USMT\USMT.MIG          USMT 暂存包（默认保留）
├── logs\                        应用日志 + scanstate/loadstate 日志与进度日志
└── rollback\
    ├── rollback.json            回滚清单
    ├── target_profile\          迁移前目标配置文件完整备份
    └── ProfileList_*.json       ProfileList 注册表键导出
```

- **文件校验**：迁移前建立源文件清单（排除规则同步应用），迁移后逐文件比对存在性与大小；个人文件夹缺失/不一致判失败，仅 AppData 缓存差异判警告；`Links\*.lnk` 系统自动生成的文件夹快捷方式若保留目标账户版本（大小不同）仅告警不阻塞（缺失仍判失败）。深度校验可对 ≤8MB 文件抽样计算 SHA-256（跳过 Links 系统快捷方式）。
- **注册表校验**：加载 `NTUSER.DAT` 前自动启用进程令牌的 `SeBackupPrivilege` / `SeRestorePrivilege`（管理员默认处于禁用态，不启用会得到 LSTATUS 1314），随后对比 `HKCU\Software` 键数量、顶层键保留率与关键应用键（Explorer、Run、Office、Chrome、Tencent、WXWork 等）。若 NTUSER.DAT 缺失或无法加载（如目标账户仍登录），或源 `HKCU\Software` 键数量为 0，均标记为警告并在校验摘要与最终结果中写明原因，不会把未执行/空 hive 的校验当作通过。
- **回滚**：还原目标配置文件使用 `robocopy /MIR /IM`（删除迁移后新增文件；`/IM` 确保“大小与时间戳相同但内容被覆盖”的文件也会还原，仅 `/IT` 或 `/IS` 会跳过）并恢复 ProfileList 注册表项（`RegDeleteTreeW` 按返回的 LSTATUS 判断，`0/2/3` 允许重建，其余中止；失败不合并残留值）。备份与还原会跳过 `AppData\Local\Microsoft\WindowsApps`（Windows 应用执行别名 reparse point，robocopy 复制会报错误 1920/退出码 8-9；系统可自动重建、非用户数据）；回滚时先把目标机的该目录临时移出配置文件目录，`/MIR` 完成后再移回，避免别名目录被删除。ProfileList 恢复失败时整体回滚判定为失败（写 `rollback-error.json`、不标记“已回滚”，可重试）；迁移前目标配置文件不存在（无 `target_profile_backup`）时仅恢复 ProfileList，结果说明明确写“未执行配置文件还原、迁移后新增文件保留”。要求目标账户已注销。回滚不删除暂存包。
- **运行目录 ACL**：创建后自动收紧为 `Administrators` 与 `SYSTEM`（非 NTFS 或权限不足时仅记录警告）。

## 命令行

```bat
:: 环境与账户探测
python -m usmt_migrate detect
python -m usmt_migrate detect --json

:: 前置检查（不执行）
python -m usmt_migrate precheck --scenario local-to-domain --source "PC01\alice" --target "EXAMPLE\alice"

:: 查看生成的完整命令（干跑）
python -m usmt_migrate plan --scenario local-to-domain --source "PC01\alice" --target "EXAMPLE\alice" --profile-mode standard

:: 执行迁移（--yes 跳过交互确认）
python -m usmt_migrate run --scenario local-to-domain --source "PC01\alice" --target "EXAMPLE\alice" --yes

:: 域 → 域（同域改名）
python -m usmt_migrate run --scenario domain-to-domain --source "EXAMPLE\alice" --target "EXAMPLE\bob" --yes

:: 历史任务与回滚
python -m usmt_migrate list --work-root C:\ProgramData\USMTMigrate
python -m usmt_migrate rollback --run-id 20261223-163549_alice_to_alice_982f

:: 自动安装 USMT（Windows ADK 的 USMT 组件）
python -m usmt_migrate install-usmt
```

常用参数：`--profile-mode standard|full|documents`、`--work-root`、`--usmt-path`、`--no-backup`、`--no-verify`、`--deep-verify`、`--hardlink`、`--no-hardlink`、`--no-efs-copyraw`、`--delete-store`、`--exclude <USMT 路径模式>`（可重复）。布尔选项在未显式指定时沿用 `config/settings.json`。`--hardlink` 仅限“迁移后立即停用并删除源账户”的场景（同卷必需、强制关闭回滚备份、不可回滚）。

> `run` 未加 `--yes` 时需要交互输入 `y` 确认；在非交互终端（管道、计划任务、重定向）中会直接拒绝执行并返回退出码 2，必须显式加 `--yes`。GUI 点击“开始迁移”后也会弹出最终确认框（列明源/目标账户、模式、同名文件覆盖策略与备份状态）。

### 退出码

| 退出码 | 含义 |
|---|---|
| 0 | 成功（含仅有警告） |
| 1 | 迁移已执行，但校验失败（个人文件缺失/内容不一致） |
| 2 | 配置或前置检查未通过 |
| 3 | 采集（ScanState）失败 |
| 4 | 加载（LoadState）失败 |
| 5 | 回滚、备份或未预期异常 |
| 130 | 用户取消 |

> USMT 自身退出码（如 LoadState 71）会结合日志中的 `USMT ERROR SUMMARY` 段落与 `Windows error N` 行给出具体原因提示。例如 `Windows error 1332` 表示账户名与安全标识无映射（目标域账户无法解析）：请确认本机已加入目标域、域控可达且账户名正确，而不是笼统归因为权限或杀毒软件拦截。

## 测试

```bat
:: 单元测试（标准库 unittest，119 项；无需 tkinter）
python -m unittest discover -s tests -p "test_*.py" -v

:: 图形界面冒烟测试（需带 tkinter 的 Python，断言数随本机账户数量变化）
py -3 tests\gui_smoke.py
```

测试覆盖：规则 XML 结构与排除项（含 Links 系统快捷方式、账户绑定系统状态目录、危险注册表键）、`/md` `/mu` 映射、ScanState/LoadState 命令构造、退出码与日志解析、账户规范化、USMT 依赖探测优先级/自动补齐/版本不兼容拒绝/运行时副本/加载探测/系统目录来源、前置检查阻塞项、空间/耗时估算（备份开关、可迁移数据、硬链接）、硬链接模式计划/同卷阻塞/停用源账户提示/回滚保护/ACL 校正输入校验、已知文件夹重定向（快照/校验/统计/遗留目录规则）、安装器（命令、退出码、签名校验、下载模拟、已安装短路）、进度 ETA、文件校验（快速/深度）、回滚点与还原、配置读写、CLI。

### 验证状态

| 项目 | 状态 |
|---|---|
| 真实 USMT 端到端（Windows 11 Build 26300 + USMT 10.0.28000.3481） | 已验证：ScanState 采集 → LoadState `/mu` 映射（本地账户 → 本地账户改名，与域映射共用同一 `/mu` 机制）→ 文件校验 73/73 → HKCU 注册表键校验 → 回滚还原；GUI 全流程（进度、阶段、日志、结果卡片）在绕过场景类型校验的测试桩下跑通真实迁移 |
| 本地 → 域 `/md`、域 → 域 `/md` `/mu` 命令参数 | 按微软官方文档（LoadState Syntax、Migrate User Accounts）生成，单元测试覆盖；本机为 WORKGROUP，**未在真实 AD 域做端到端验证** |
| 目标账户首次登录、注销占用等流程性前置条件 | 由前置检查强制约束；在真实域环境首次部署时建议先用测试账户演练一遍 |
| 自动安装 USMT | 已验证：官方 fwlink 解析与 `adksetup.exe` 下载（2.0 MB）、Authenticode 签名校验（`adksetup.exe` 10.1.28000.3481 与 `scanstate.exe` 均有效）、已安装短路、下载失败处理；**`adksetup.exe /quiet` 实际安装在本机受限会话中返回 0x80070005，未能完成端到端安装验证**（SYSTEM 计划任务回退分支同样因本机执行策略限制未实测；在正常提升的管理员桌面会话中直接安装应可用） |
| 新增估算/ETA/自动安装界面 | 单元测试 52 项通过；GUI 冒烟通过；估算文本在标准/完整克隆切换、备份开关、硬链接、USMT 缺失状态下实测核对通过（本机 86 GB 配置：标准 72.4 GB、完整 73.9 GB，差值为浏览器/系统缓存 1.5 GB；硬链接估算 1.8 GB） |
| v2.2.0 审核缺陷修复（另一对话审核报告 10 项功能缺陷 + 3 项小项） | 已逐项核对并修复：校验快照范围对齐迁移规则；`--exclude` 传入快照与体积统计；Ctrl+C 终止子进程树；`run_adksetup` 并发读管道防死锁；`run_tool` 日志实时转发；进度日志半行缓冲；进度只进不退与单份 ETA；跨卷磁盘空间分别校验与标签修正；会话占用读取最新 profiles；回滚失败不写成功结果文件；深度校验关键文件不一致不被截断；CLI 布尔选项沿用 settings 并新增 `--no-hardlink`；`reg_unload` 返回值检查。均已补充单元测试 |
| v2.3.0 二次真实测试发现修复（另一对话 3 项新发现） | 同名文件冲突改为源覆盖目标（规则含 `<merge script="MigXmlHelper.SourcePriority()">`，`/genconfig` 由真实 USMT 解析通过；回滚可还原被覆盖的目标原文件）；退出码 71 结合日志 `USMT ERROR SUMMARY` / `Windows error 1332` 给出“域账户无法解析”提示；注册表校验跳过时摘要与最终结果明确写“未执行（原因）”并按警告处理，未启用校验时不再声称“文件与注册表校验通过”。单元测试 58 项 + GUI 冒烟通过 |
| v2.4.0 三次审核修复（高 3 / 中 3 / 低 4） | 回滚 robocopy 加 `/IM`（同大小+同时间戳被覆盖文件可还原，实测验证）；ProfileList 恢复失败判回滚失败、`reg_import` 检查删除旧键结果；注册表加载自动启用 SeBackup/SeRestore 特权（真实 NTUSER.DAT 加载/卸载验证通过，修复 LSTATUS 1314）；CLI 非 TTY 未带 `--yes` 拒绝执行；`explain_exit_code` 优先 ERROR SUMMARY 内错误码、正常日志 “No error” 不误收；GUI 最终确认弹窗、回滚期间锁定关闭/开始、verify skipped 不再显示 done、校验失败不置 100%；源 Software 键为空判警告；UTF-16 进度日志 offset>0 编码修正。单元测试 68 项通过 |
| v2.4.1 回归复测残留 3 项修复 | `reg_import` 改用 `RegDeleteTreeW` 返回的 LSTATUS（`0/2/3` 允许，修复“键不存在误报失败、删除被拒反放行”）；`analyze_log` 适配真实 USMT 横幅/`+---+` 框线/`\|` 正文/`* USMT error code N`/`No error in migration process is recorded.`，成功摘要为空、失败首行取正文（如 `Adding domain account … failed.`）并正确取到 1332；无目标配置备份时回滚文案明确“仅恢复 ProfileList、未执行配置文件还原、新增文件保留”。单元测试 71 项通过 |
| v2.4.2 修复虚拟机实测回滚备份失败（robocopy 错误 1920） | 目标配置文件 `AppData\Local\Microsoft\WindowsApps` 下为 Windows 应用执行别名（reparse point，如 Store 版 python.exe/winget.exe），robocopy 复制报 1920/退出码 9 导致创建回滚点失败。备份用 `/XD` 排除该目录（记录日志说明，非用户数据、系统可重建）；回滚 `/MIR` 前把目标机该目录临时移到配置文件目录之外，还原完成后移回，避免别名目录被删除。新增真实 robocopy 单测（备份不含 WindowsApps、回滚保留别名目录并还原其余文件）。单元测试 73 项通过；重新构建便携包 v2.4.2 |
| v2.4.3 修复虚拟机 ScanState 异常退出 0xC06D007E | 根因：scanstate/loadstate 延迟加载 `HWCOMPAT.dll`（`BuildDriverFilesList`），而 `HWCOMPAT.dll` 依赖 `MIGISOL.dll`；两者不在 `USMT\amd64` 目录，而在 ADK `Windows Setup\amd64\Sources` 下，便携包未携带导致干净虚拟机扫描阶段以 0xC06D007E（模块未找到）崩溃。修复：便携包内置 `hwcompat.dll` + `migisol.dll` 到 `usmt\amd64`；预检查检测 USMT 目录缺少这两个依赖且 ADK Sources 不可用时给出警告与处理建议；退出码解析支持 NTSTATUS/HRESULT 风格异常码（0xC06D007E 等显示十六进制与中文原因）。单元测试 74 项通过；重新构建便携包 v2.4.3 |
| v2.4.4 修复失败后无法重试与残留 HKU 挂载误报登录 | ① 失败后无可操作入口：`_on_runner_done` 先置 stale 再刷新底部栏，失败/取消自动重新执行前置检查并刷新“开始迁移”可重试状态，footer 新增“退出程序”按钮；② 上次 USMT 异常退出会遗留 `HKU\<源SID>` 挂载，`list_profiles` 仅凭 HKU 键存在误判“源账户已登录”只能重启：新增 WTS 会话查询 `winutil.has_active_logon_session`，`precheck` 对无活动会话的残留挂载自动 `reg_unload` 清理（失败则阻塞并提示重启），`MigrationRunner` 结束（含异常）时也自动清理源/目标残留挂载；GUI 预检查后刷新账户占用显示。单测 76 项 + GUI 冒烟通过 |
| v2.4.5 修复 v2.4.4 虚拟机仍报 ScanState 0xC06D007E | 根因：① `find_usmt` 命中本机已安装 ADK 即返回，即使该 ADK 只装了 USMT 组件、`USMT\amd64` 缺 `hwcompat.dll` / `migisol.dll`，而便携包内置的完整 USMT 排在 ADK 之后从未被选中；② v2.4.3 预检查看到 ADK `Windows Setup\amd64\Sources` 存在就判 USMT 正常，实际 scanstate 不会去 Sources 目录找 DLL，检查误放行后运行阶段崩溃。修复：新增 `missing_dependencies` / `dependency_source_dirs` / `ensure_usmt_dependencies`（同版本 ADK Sources → 同 ADK 优先、版本校验防混用 → 程序内置 USMT → `USMT_DEPS_DIR`；原位复制失败时回落 `%ProgramData%\USMTMigrate\runtime\usmt\<arch>` 运行时副本）；`find_usmt` 改为依赖完整优先，不完整候选仅作兜底；`precheck` 先自动补齐、仍缺依赖则阻塞并给出 0xC06D007E 说明（不再误放行）；GUI 启动/预检查/迁移执行器均会补齐并同步计划路径与命令；CLI detect 增加 `usmt_missing_deps`；安装器仅认可依赖完整的 USMT。单测 82 项（新增 6 项）+ GUI 冒烟通过；打包 v2.4.5 并验证无 ADK / 不完整 ADK 两种环境下便携包均选中内置完整 USMT |
| v2.4.6 补齐全部 USMT 延迟加载依赖并实测加载 | 现象：v2.4.5 便携包在测试机仍报 ScanState 0xC06D007E，日志显示已使用内置 `usmt\amd64\scanstate.exe` 但 6.8 秒即崩溃。根因：延迟加载依赖不止 `hwcompat.dll`/`migisol.dll`——重新解析 USMT 顶层二进制（scanstate/loadstate/migcore/csiagent/wdscore/migisol）的导入表并核对 ADK `Windows Setup\amd64\Sources`，`scanstate.exe`/`loadstate.exe` 还延迟加载 `DismApi.dll`，`migcore.dll`/`csiagent.dll` 延迟加载 `ServicingCommon.dll`；v2.4.5 只补齐前两个，测试机系统目录缺这两个或不可用时仍在同一位置以 0xC06D007E 崩溃。修复：`USMT_REQUIRED_DEPS` 扩为四项（hwcompat / migisol / dismapi / servicingcommon）；依赖来源新增系统目录（System32/SysWOW64 及其 `Dism` 子目录）与 ADK `Deployment Tools\<arch>\DISM`；新增 `probe_runtime_dependencies`——用 `LoadLibraryExW`（DLL_LOAD_DIR + DEFAULT_DIRS）实测关键 DLL 能否加载（含传递依赖），文件存在但加载失败同样判失败并点名模块；`ensure_usmt_dependencies` 与 `precheck`/`find_usmt`/打包流程统一走四依赖 + 加载探测；便携包 `usmt\amd64` 内置四个 DLL；0xC06D007E 提示文案同步列出四个 DLL。单测 84 项（新增 2 项：加载探测/系统目录来源）+ GUI 冒烟通过；真实 ADK 目录验证自动补齐 dismapi/servicingcommon 后探测为空；四依赖目录下 ScanState 启动运行 90 秒无崩溃；重新打包 v2.4.6，验证无 ADK/不完整 ADK 两种环境均选中内置完整 USMT |
| v2.4.7 修复校验误报 Links 系统快捷方式不一致 | 现象：v2.4.6 在测试机跑完整迁移（ScanState/LoadState 退出码 0，134s），校验失败：`Links/Desktop.lnk`、`Links/Downloads.lnk` 大小不一致导致退出码 1、界面显示“迁移未完成”。根因：这两个 `.lnk` 是 Windows 为每个配置文件自动生成的文件夹快捷方式，二进制内嵌该账户自身的 SID 与路径（`C://Users//<用户>//Desktop` / `Downloads`）；目标账户已自带指向自身路径的版本，USMT 未用源账户副本覆盖，保留目标版本实际更合理（覆盖后反而指向旧配置文件路径）。修复：`usmt_rules` 新增 `_GENERATED_LINK_EXCLUDES`（`%CSIDL_PROFILE%\Links [Desktop.lnk]` / `[Downloads.lnk]`）加入 `unconditionalExclude`，`is_migration_excluded` 同步排除（快照、可迁移量统计、校验不再纳入）；新增 `is_regenerated_shell_link`，`verify_files` 把 Links 下 `*.lnk` 大小不一致归入 `mismatch_regenerated` 仅警告（缺失仍按个人文件失败），`verify_files_deep` 跳过；`migration` 日志/报告/最终结果说明展示非阻塞原因。单测 87 项（新增 3 项）+ GUI 冒烟通过；重新打包 v2.4.7 |
| v2.4.8 严重缺陷修复：禁用硬链接存储 + 收紧迁移范围 | 现象：v2.4.7 实测迁移后目标账户（EXAMPLE\test）黑屏、壁纸无法调整、程序无法启动、源/目标账户文件无法打开、多项系统功能失效。根因：任务启用了 `/hardlink`（GUI 默认勾选/历史 settings.hardlink=true 沿用）。USMT 硬链接存储仅适用于“删除旧系统重装”的刷新场景；本工具保留源账户，LoadState 以硬链接还原后源/目标配置文件共享同一文件对象与 ACL，两个账户互相影响（写入/权限/占用异常），同时迁移了 `AppData\Local\Packages` 等账户绑定状态与 `HKCU\Software\Classes`/`Shell Folders` 等危险注册表键，进一步放大问题。修复：① 全面禁用硬链接——`prepare_plan` 与 `MigrationRunner` 强制 `hardlink=False`，CLI 忽略 `--hardlink` 并提示，`config.load_settings/save_settings` 清除历史 true，GUI 移除“同机硬链接加速”选项，始终使用压缩暂存包；② `backup.rollback_run` 对 `plan.json` 中 `options.hardlink=true` 的旧任务抛出 RollbackError 阻止自动回滚并给出数据抢救指引；③ 迁移范围收紧：所有模式排除账户绑定的 `AppData\\Local` 系统状态目录（Packages/CloudStore/Caches/Notifications/SNotifications/SettingsSync/ConnectedDevicesPlatform/Comms/TileDataLayer），注册表排除 `HKCU\Software\Classes\\*`、`Explorer\\User Shell Folders\\*`、`Explorer\\Shell Folders\\*`；`is_migration_excluded` 同步。单测 90 项（新增 3 项：硬链接强制禁用、旧硬链接任务回滚阻止、账户状态目录与规则断言）+ GUI 冒烟 17 项通过；重新打包 v2.4.8 |
| v2.4.9 恢复可选硬链接模式（面向 100GB+ 大数据量与停用源账户场景） | 需求：真实设备数据可能超过 100 GB，非硬链接模式需要约 2 倍空间不可行；用户流程为迁移后立即关机/改用域账户登录并停用源账户。实现：① UI/CLI/配置恢复 `hardlink` 为显式可选（默认 false），`prepare_plan` 保留 hardlink 但强制 `backup=False`（硬链接下无回滚、备份占空间）；② 前置检查跨卷硬链接改为 error 阻塞（不再静默降级），同卷给出“停用并删除源账户、不备份、不可回滚”警告；③ LoadState 成功后 `winutil.grant_profile_full_control` 用 icacls 为目标配置文件树递归授予目标账户完整控制（修复硬链接继承源账户 ACL 导致目标账户黑屏/打不开文件的问题）；④ 硬链接成功结果强制为警告状态，界面确认框/报告/日志均提示“立即用目标账户登录、停用并删除源账户、勿再用源账户登录”；⑤ 回滚依旧对硬链接任务强制阻止。单测 92 项（新增硬链接计划/跨卷阻塞/停用源账户提示/ACL 输入校验，改写配置与 CLI 预期）+ GUI 冒烟 17 项通过；重新打包 v2.4.9 |
| v2.4.10 修复已知文件夹重定向导致的校验误报（并补全重定向目录校验/统计） | 实机现象：Administrator → EXAMPLE\\zhangsan（5.3 GB / 20795 文件，硬链接模式）迁移与 ACL 校正成功，仅校验报 `Desktop/业务招待费申请.pdf` 缺失。根因：源账户已知文件夹被重定向（日志 `Known folder CSIDL_DESKTOP: E:////桌面, default location: No`、`CSIDL_PERSONAL: D:////Users////Administrator////Documents`）；USMT 按 `%CSIDL_DESKTOP%`/`%CSIDL_PERSONAL%` 迁移了 E:////桌面 与 D:////...////Documents（LoadState New target 46 个桌面文件落到目标默认 Desktop），但工具快照只扫描 `C:////Users////Administrator` 目录树：把旧默认目录 `C:////Users////Administrator////Desktop` 的遗留 PDF 当作应迁移文件判缺失，同时 E:/D: 重定向目录内容未纳入可迁移量统计与校验。修复：`winutil.read_shell_folders` 离线加载 NTUSER.DAT 读取 `User Shell Folders`；`usmt_rules.redirected_known_folders` 识别重定向；快照/可迁移量统计遍历重定向实际目录并映射逻辑路径，同时保留原默认目录遗留文件；`build_custom_xml(legacy_redirect_dirs=...)` 额外加入 `%CSIDL_PROFILE%\\<Desktop|Documents>\\*` include+merge 规则；`verify_files`/`verify_files_deep` 按源/目标各自已知文件夹解析物理路径；`migration._prepare` 记录重定向映射日志。单测 96 项（新增重定向规则、快照/校验/统计、目标侧重定向 4 项）+ GUI 冒烟通过；重新打包 v2.4.10 |
| v2.4.11 修复“创建回滚备份”勾选与硬链接显示冲突 | 根因：勾选“硬链接加速”时后端强制 `backup=False`（硬链接共享文件对象、不可回滚），但界面“创建回滚备份”复选框仍保持勾选且可点击，导致下方估算显示“回滚备份未启用”，与勾选状态矛盾。修复：① 勾选硬链接时自动取消并置灰“创建回滚备份”（标签注明硬链接模式不可用），并记住原勾选，取消硬链接后自动恢复；② 硬链接开启时若用户主动勾选回滚备份，则反向取消硬链接，二者始终互斥；③ 空间/耗时估算文本在硬链接下明确显示“回滚备份未启用（硬链接模式）”；④ 持久化设置保留用户原备份偏好；⑤ 底层 `prepare_plan` 继续强制 `backup=False` 兜底。 |
| v2.4.12 P0/P1 可靠性加固（不含大文件哈希/注册表值级校验增强） | ① 回滚 robocopy 改 `/COPY:DATS` 保留文件 ACL（失败自动降级并告警）；② 预检新增 EFS 加密文件（提醒证书导入）、OneDrive 占位文件（提示预下载）、超长路径（>240 字符）与 Defender CFA 只读状态检查，完整 EFS 清单写入报告；③ 日志提取跳过文件路径 + 校验缺失汇总为漏迁清单，结果卡片新增“补拷漏迁文件”按钮（robocopy 只补目标缺失、不覆盖已有，兼容重定向路径）；④ 历史窗口新增清理暂存包/删除整记录/清理 30 天前暂存包（严格限制 `<work_root>/runs/` 直接子目录）与脱敏诊断包导出；⑤ 同名冲突策略支持源优先/目标优先（GUI/CLI/settings 持久化，校验联动防误报）；⑥ XML 增加 `HKCU\Environment` 与 `HKCU\Keyboard Layout` 迁移，LoadState 后 COM 重写 `.lnk` 目标路径并离线修正目标环境变量（TEMP/TMP 与源绝对路径替换为 `%USERPROFILE%`，带句柄关闭与多次卸载重试）。测试：单测 119 项 + GUI 冒烟 33 项断言全部通过；两种冲突策略与新增注册表规则均经本机 USMT `/genconfig` 实测解析通过。**审核后加固**：① 目标优先策略与深度哈希校验统一保留目标原有文件判定，同大小保留文件不再误判校验失败；② 快捷方式/环境变量路径替换限定路径分隔边界，不误改 `user.old`/`user.域` 同级目录；③ 首轮漏迁清单直接读取内存校验缺失结果，不再依赖未落盘的 `result.json`；④ 补拷改为 `O_EXCL` 原子独占创建（失败清理残缺文件、竞态同名绝不覆盖），并补全补拷与回滚/新迁移/窗口关闭互斥。 |
| v2.5.0 开源脱敏发布版 | 在 v2.4.12 功能基线（同名冲突策略、EFS/OneDrive/超长路径/CFA 预检、漏迁补拷、历史清理与脱敏诊断包、回滚 ACL 保留、快捷方式与环境变量后处理）之上统一版本号为 `2.5.0`，并完成公开仓库脱敏（域示例统一为 `EXAMPLE`、去除公司名与内部账户/URL 标识、`APP_URLID` 与可执行文件 `CompanyName` 改为中性值）。单元测试全部通过。 |

## 目录结构

```
usmt_migrate\
  gui.py            图形界面（向导、日志、结果、历史与回滚对话框）
  ui_theme.py       配色、字体、ttk 样式、DPI 缩放
  cli.py            命令行入口
  migration.py      计划构建 + 阶段编排（准备/备份/采集/加载/校验/收尾）
  precheck.py       前置检查、空间/耗时估算
  installer.py      自动下载与安装 Microsoft USMT（adksetup.exe 下载、签名校验、静默安装）
  usmt_engine.py    USMT 探测、命令构造、执行、进度解析、日志与退出码
  usmt_rules.py     自定义规则 XML 与 Python 侧排除语义
  verify.py         文件清单/深度哈希/HKCU 注册表校验
  backup.py         回滚点创建与回滚
  winutil.py        Win32 辅助（ProfileList、SID、ACL、注册表加载、磁盘）
  models.py         数据模型与常量
  errors.py         错误码与退出码
  config.py         设置读写
  __main__.py       python -m usmt_migrate 入口
config\
  config.example.json
tests\
  test_core.py
  gui_smoke.py
启动迁移工具.bat
README.md
```

## 已知限制

- USMT 不迁移 Microsoft Store 应用设置、开始菜单固定布局（可另用 `Export-StartLayout` / `Import-StartLayout`）、本地打印机/硬件驱动与应用二进制本体；同机场景程序本体无需迁移。
- `UsrClass.dat*`、`WebCache`、被占用的浏览器/应用缓存可能无法复制，标准模式已排除并在校验时忽略。
- 同名文件冲突策略可选（`conflict_policy`，默认 `source` 源优先）：源优先时 `<merge script="MigXmlHelper.SourcePriority()">` 源文件覆盖目标同名文件；切换为 `target`（GUI 下拉或 CLI `--conflict-policy target`）时使用 `MigXmlHelper.DestinationPriority()` 保留目标已有同名文件、仅补充缺失文件。均不会产生 USMT 默认的 `name (1).ext` 重命名文件；目标优先策略下校验依据迁移前目标文件快照把“保留目标原有版本”识别为预期行为。启用回滚备份可还原迁移前目标配置。
- `MigApp.xml` 对部分应用会产生 “Registry location ... invalid in the current context” 警告，属 USMT 正常噪声，不影响结果。
- `Downloads` 使用 `%CSIDL_PROFILE%\Downloads` 默认路径；若该文件夹被重定向到其他位置，需通过 `--exclude`/自定义规则另行处理。
- 暂存包、目标展开与回滚备份合计通常为可迁移数据体积的 1.5–2 倍（未启用备份时不含备份空间）。数据量大且磁盘空间紧张时请启用硬链接加速（见下文“硬链接模式说明”），普通模式按压缩暂存包预留足够磁盘空间。
- 预计耗时与进度剩余时间均为估算值，受磁盘类型（SSD/HDD）、文件数量、压缩率与安全软件扫描影响，实际以进度为准。
- 自动安装 USMT 依赖联网访问 Microsoft 官方下载地址；受限内网可使用离线复制 USMT 目录的方式（见“安装 USMT”方式 C）。

## 迁移后：源账户如何处理

- **源账户仍可正常登录**：USMT 的 ScanState 只读取源配置文件，不删除、不修改源账户及其数据；迁移完成后原账户与配置文件原样保留。
- **建议保留 1–2 周作为回退**：先用目标域账户登录，确认桌面/文档/微信/浏览器数据、用户级程序、打印机与网络盘映射都正常；期间如发现遗漏，可直接回滚本次迁移或重新登录源账户核对。
- **确认无误后再删除源账户配置文件**（管理员账户下操作）：
  1. 确认源账户已注销（任务管理器 → 用户 中无该账户）；
  2. “系统属性 → 高级 → 用户配置文件 → 设置”选中源账户删除；或 PowerShell：
     ```powershell
     Get-CimInstance Win32_UserProfile | Where-Object { $_.LocalPath -like '*\zhangsan' } | Remove-CimInstance
     ```
  3. 如需一并删除本地账户：`net user zhangsan /delete`（建议保留一个本地应急管理员账户，以防域控不可达时无法登录）。
- 删除源配置文件**不会**删除工作目录中的 USMT 暂存包与回滚点；确认不再需要后可按保留策略手动清理 `runs` 目录。

## 硬链接模式说明（v2.4.9，重要）

硬链接加速为**可选项（默认关闭）**，只适用于**数据量大（如 100 GB+）、磁盘空间不足，且迁移完成后立即停用并删除源账户**的场景（等同微软的“电脑刷新”语义）。它不适用于“保留源账户 1–2 周做回退”的普通用法。

**勾选硬链接加速后工具自动执行的保护措施：**

- `prepare_plan` 保留 `hardlink=True` 并**强制关闭回滚备份**（`backup=False`，硬链接模式下回滚不可用且备份占用大量空间）；命令使用 `/hardlink /nocompress`。
- 前置检查要求**工作目录/存储、源配置文件、目标配置文件在同一磁盘卷**，跨卷直接阻塞（不再静默改成压缩存储）；同卷时给出警告，明示“迁移后必须立即停用并删除源账户、不备份、不可回滚”。
- 目标账户必须在迁移前登录过一次并注销（沿用现有前置检查），迁移时不能处于登录状态。
- LoadState 成功后、校验前，工具用 `icacls "<目标配置文件>" /grant "*<目标SID>:(OI)(CI)F" /T /C /Q` 为目标配置文件树递归授予目标账户完全控制（硬链接对象 ACL 原本属于源账户，不校正会导致目标账户登录后黑屏/打不开文件）；授权失败会中止并提示手动命令。
- 迁移成功的最终结果强制为**警告状态**并在界面/报告/日志中提醒：`立即关机/注销 → 仅用目标账户登录确认 → 停用并删除源账户配置文件；切勿再用源账户登录或修改其文件`。
- `rollback_run` 对 `plan.json` 中 `hardlink=true` 的任务始终**阻止自动回滚**（覆盖共享硬链接会顺手改写源数据）。

**严格要求（用户侧必须遵守）：**

1. 迁移完成后**不要再登录源账户**，不要在源账户下运行任何程序或改文件；确认目标账户正常后立即停用并删除源账户配置文件（系统属性 → 用户配置文件 → 删除；删除源路径只移除硬链接的一个路径，不影响目标账户数据）。
2. 源/目标共享文件期间**不要同时用两个账户**（含远程桌面、服务、计划任务、备份软件扫描后修改文件）。
3. 硬链接模式**没有回滚**；如担心数据，迁移前先把源账户重要资料复制到移动硬盘/其他盘留一份独立副本。
4. 未勾选硬链接（默认）时仍使用压缩暂存包，源/目标完全独立，可保留源账户与回滚能力。

**迁移范围收紧（v2.4.8 起，所有模式生效）：**

- 文件：所有模式排除账户绑定的系统状态目录：`AppData\Local\Packages`（UWP 应用数据）、`Microsoft\Windows\CloudStore`、`Caches`、`Notifications`、`SNotifications`、`SettingsSync`、`ConnectedDevicesPlatform`、`Comms`、`TileDataLayer`，由目标账户自行生成。
- 注册表：`HKCU\Software\*` 中排除 `HKCU\Software\Classes`（用户文件关联）与 `Explorer\User Shell Folders` / `Explorer\Shell Folders`（配置文件路径），保留目标账户自身设置。

## 安全说明

- 迁移过程完全在本机完成，不上传任何数据；仅“自动安装 USMT”会从 Microsoft 官方地址下载 `adksetup.exe`（HTTPS，校验数字签名）。
- 暂存包包含完整的个人文件与注册表数据（未加密），运行目录 ACL 默认仅允许 Administrators 与 SYSTEM 访问；迁移稳定后建议按保留策略清理 `runs` 目录或将其移至受控加密存储。
- 回滚会删除目标账户中迁移后新增的文件，执行前会二次确认。
