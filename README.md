# 划词 & 截图翻译 (Selection Translator)

一个轻量、可控的 Windows 桌面划词翻译 & 截图翻译工具：划词后在鼠标旁弹出不抢焦点的「译」图标，截图时弹出「图译」图标，点击后调用大模型 API 流式展示翻译结果，支持格式保真、语音朗读与一键在线更新。

## 功能特点

- **防误触浮标**：鼠标拖拽划词或双击选词后在鼠标旁显示「译」浮标，4.5 秒无操作自动隐藏；支持 Snipaste / 微信 / 企业微信 / Windows 系统截图自动识别并弹出「图译」。
- **剪贴板隔离 & 快捷键防冲突**：
  - 原子快照 + 清空隔离 + Win10/11 剪贴板历史隐身标记，划词不会误译上次复制的文案，也不会污染 `Win+V` 历史。
  - 轻量级物理键盘感知：划词后快速按下 `Ctrl+C` / `Ctrl+V` / `Ctrl+X` 自动让路，不打断系统复制粘贴快捷键，不覆盖手动复制内容。
- **大模型流式与格式保真翻译**：兼容所有 OpenAI 格式接口，内置智谱 AI、DeepSeek、硅基流动、通义千问、Google Gemini、OpenAI、本地 Ollama 与自定义接口预设；完整保留 WPS/Word/网页表格、标题、列表与多行排版。
- **内置语音朗读（SAPI5 TTS）**：支持原文与译文的中/英/泰语自动选声朗读与随时中断。
- **分页设置中心 & 在线更新**：
  - 集中管理开机自启、划词/截图监听、更新源与模型配置。
  - 内置「关于与更新」，支持 **GitHub / Gitee Releases**、**内网 HTTP 清单（`version.json`）** 和 **局域网共享目录（`\\server\share`）** 自动检测、进度条下载、SHA-256/PE 校验与自动替换重启。

## 下载使用（同事推荐）

1. 前往本仓库右侧 **[Releases](https://github.com/jinluoxin559-cmd/selection-translator/releases/latest)** 页面下载最新的 `SelectionTranslator.exe`（单文件绿色免安装，放到任意非系统盘目录即可）。
2. 双击运行后在右下角系统托盘找到紫色 **「译」** 图标：
   - 首次启动会自动弹出设置窗口，在 **「模型与翻译」** 中选择服务预设并填写 API Key，点击 **测试模型连接** 后保存。
   - 在 **「常规与启动」** 中可开启 **Windows 开机自动启动** 与 **启动时自动检测新版本**（默认已内置本仓库为更新源）。
3. 后续有新版本发布时，软件启动后会自动提醒，或右键托盘选择 **「关于与更新」→「检查更新」→「立即下载并更新」** 即可自动完成升级并重启。

## 从源码运行与打包

```powershell
# 1. 创建虚拟环境并安装依赖
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt

# 2. 启动运行
.\.venv\Scripts\python.exe main.py
```

双击 `build_exe.bat` 即可自动打包 `dist\SelectionTranslator.exe` 并生成对应的 `dist\version.json` 发布清单。
