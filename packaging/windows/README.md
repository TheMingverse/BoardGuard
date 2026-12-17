# Windows 安装与构建

## 安装和启动

在 Windows x64 上运行 `BoardGuard-Setup.exe`。安装使用当前用户权限，默认在开始菜单添加 BoardGuard。需要桌面快捷方式时，在安装向导中勾选对应选项。首次安装请使用默认目录或空目录；若所选目录中已有无关的同名程序文件或 `_internal` 目录，安装程序会拒绝安装并提示更换位置。

更新版本时，先关闭 BoardGuard，双击新版安装包并沿用原安装位置，已有报告、模型设置及安装目录中的用户自建文件都会保留。

工程读取和验收使用本机的嘉立创 EDA 专业版。若 BoardGuard 提示找不到嘉立创 CLI，请检查 `lceda-pro.exe` 是否可从 Windows 的 `PATH` 找到。安装版的验收报告存放在 `%LOCALAPPDATA%\BoardGuard\运行归档`。可从 Windows「已安装的应用」卸载，用户的报告和设置会保留。

## 生成安装包

在仓库根目录运行以下命令。脚本先构建目录版，再用 Inno Setup 7 生成安装包。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File packaging\windows\build_setup.ps1 -ISCCPath 'C:\你的 Inno Setup 安装目录\ISCC.exe'
```

安装包和 SHA-256 校验文件位于 `阶段零技术验证\运行缓存\windows-installer\release`。

## 构建目录版成品

在仓库根目录执行（需本机 Windows x64 Python 3.13，构建缓存与产物均生成在 `阶段零技术验证\运行缓存\windows-portable`）：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File packaging\windows\build_portable.ps1
```

脚本会在独立虚拟环境安装 `PyInstaller==6.22.3`，按 `packaging\windows\BoardGuard.spec` 生成目录版成品：

- 成品目录：`阶段零技术验证\运行缓存\windows-portable\dist\BoardGuard`
- 可执行文件：`BoardGuard.exe`
- 随包资源：`_internal\核心工具\修改原理图属性.js`、`_internal\核心工具\独立验收.py`、`_internal\核心工具\规则样例\U2说明字段验收规则.json`、`_internal\阶段零技术验证\实验脚本\读取嘉立创工程.js`、`_internal\阶段零技术验证\实验脚本\运行变更实验.py`

## 复制与两案复跑

目标机器需已安装并配置好嘉立创EDA专业版（`lceda-pro` 在 `PATH` 中）。复制整个 `BoardGuard` 目录到任意路径（支持中文和空格），双击 `BoardGuard.exe` 启动。打包版的审查报告与任务证据默认保存在 `%LOCALAPPDATA%\BoardGuard\运行归档`。

在主窗口点击 **「审查已有改版」**（无需配置模型或 API 密钥），使用包内 `_internal\核心工具\规则样例\U2说明字段验收规则.json` 与公开电子徽章工程复跑：

1. **合规候选**：原工程 + 原生保存的 U2 合规候选 → 应显示「审查通过」（`PASS`，退出码 `0`），点击「查看验收报告」可打开本次报告，双工程 5 个文件指纹不变。
2. **漏改候选**：原工程 + 未改 U2 说明的独立副本 → 应显示「审查未通过」（`FAIL`，退出码 `1`），窗口列出期望值与实际读回值，双工程 5 个文件指纹不变。
