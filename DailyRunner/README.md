# DailyRunner — 一键清日常

Windows 下的图形化管理器：按顺序一键启动多个游戏日常脚本，PC 与模拟器分轨并行，
支持自动拉起模拟器、自动点「开始」、以及脚本更新检查 / 一键更新。

## 快速开始

1. 安装 Python 3.11（勾选 tkinter），或用系统已有的 Python。
2. 双击 `启动日常.bat` 打开设置界面（会弹 UAC，点「是」）。
3. 在界面里添加 / 调整脚本顺序、轨道（PC / 模拟器）、路径与参数。
4. 桌面快捷方式 `一键清日常.lnk` 双击后直接进入精简运行窗口，开始清日常。

## 文件说明

| 文件 | 用途 |
| --- | --- |
| `daily_runner.py` | 主程序（设置界面 + 一键运行 + 更新管理） |
| `config.json` | 本机实际配置（含各脚本的安装路径） |
| `config.example.json` | 脱敏示例配置，路径用占位符，供参考 / 分享 |
| `启动日常.bat` | 设置界面入口（自提权打开完整 GUI） |
| `_vendor/` | 内置 Python 依赖（comtypes / uiautomation），无需额外 pip 安装 |

## 已配置的六个脚本

- 原神 → BetterGenshinImpact（BGI）
- 崩坏：星穹铁道 → 三月七小助手
- 绝区零 → 一条龙
- 明日方舟：终末地 → MaaEnd
- 明日方舟（模拟器）→ MAA
- 碧蓝航线（模拟器）→ ALAS

## 更新

设置界面顶部「检查 / 更新」按钮可只读检查六个脚本是否有新版本，并可一键更新：

- BetterGI 调用自带 `BetterGI.update.exe`
- 三月七执行 `m7a.exe app_update`
- 一条龙 / ALAS 用 `git pull --ff-only`（本地有未提交修改会跳过）
- MaaEnd 从官方 Release 下载新包并自动迁移配置
- MAA 调用 `MAA.Updater.exe`

更新期间可以关闭窗口；有本地修改的 git 仓库不会被覆盖。

## 说明

- `_vendor/` 内含 comtypes / uiautomation 的全部文件（含少量 dll / tlb / exe 辅助文件），已完整包含，开箱即用。
- ALAS 是常驻脚本，完成方式设为「一直挂着（不结束脚本）」：清日常结束后不会被关闭，点「停止」也不会关；需要时请在 ALAS 自己的窗口里停下它。
- 换电脑后需在设置界面里把各脚本路径改成新机器上的实际路径。
- `config.json` 含本机安装路径，公开分享时建议改用 `config.example.json`。
