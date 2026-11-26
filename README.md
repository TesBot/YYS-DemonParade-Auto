# 自动砸百鬼 · 发布版

阴阳师「百鬼夜行」自动化工具的**免安装发布包**。本仓库只存放可直接运行的分发产物，源码在
[TesBot/YYS-DemonParade-Bot](https://github.com/TesBot/YYS-DemonParade-Bot)。

## 使用

1. 下载本仓库（`Code → Download ZIP`，或 `git clone`）。
2. 双击 `自动砸百鬼.exe` 启动图形界面。

`自动砸百鬼.exe` 只是 GUI 外壳，实际任务由同目录的 `runtime\python.exe` 子进程执行，
因此 **exe 必须和 `runtime/`、`models/`、`core/`、`config/`、`assets/`、`tools/`、`run.py` 放在一起**，不能单独拷贝 exe。

## 目录

| 路径 | 说明 |
| --- | --- |
| `自动砸百鬼.exe` | GUI 外壳（PyInstaller onefile） |
| `runtime/` | 自带 Python 运行时与依赖（opencv、onnxruntime 等） |
| `models/` | ONNX 模型（`tracker.onnx`、`detect_rarity.onnx`） |
| `core/` | 业务逻辑 |
| `config/` | 默认配置 `default.yaml`、`labels.yaml` |
| `assets/` | 图标等资源 |
| `tools/` | 加速、模型更新等辅助脚本 |
| `run.py` | 命令行入口 |

## 许可

本项目以 **GNU General Public License v3.0** 发布，见 [LICENSE](LICENSE)。
