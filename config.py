from __future__ import annotations

import json
import os
import sys
import winreg
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, Tuple

APP_NAME = "划词 & 截图翻译"
APP_VERSION = "1.1.3"
APP_BUILD_DATE = "2026-12-31"
DEFAULT_UPDATE_SOURCE = "https://github.com/jinluoxin559-cmd/selection-translator"
APP_CHANGELOG = (
    "v1.1.3 (2026-12-31)\n"
    "• 彻底移除全局鼠标钩子中的跨进程 WindowFromPoint 调用并改为无阻塞异步队列，修复偶现鼠标点击卡顿/异常\n"
    "• 优化模拟 Ctrl+C 按键窗口并检测鼠标按键状态，避免与快速点击撞车变成 Ctrl+点击\n"
    "• 提高微抖防误触拖拽阈值（14px），并在企业微信在线文档/表格、Excel、WPS 表格与浏览器在线表格中默认禁用自动划词 Ctrl+C，彻底消除蓝色复制虚线框残留\n"
    "• 设置页新增「允许双击选词触发」与「表格窗口自动禁用划词」开关\n\n"
    "v1.1.2 (2026-12-31)\n"
    "• 修复在线更新确认弹窗按钮显示英文 Yes/No 的问题，统一改为中文按钮「立即更新并重启 / 稍后再说」\n"
    "• 修复点击更新后后台替换脚本未执行、程序未自动替换与重启的问题（修正 Win32 进程创建标志并清理 PyInstaller 环境变量）\n\n"
    "v1.1.1 (2026-12-31)\n"
    "• 修复剪贴板已有旧截图时，在输入框/空白处双击或拖拽会误弹出「图译」的问题\n"
    "• 修复截图工具点击保存/复制关闭高亮框后，仍二次弹出「图译」的问题\n\n"
    "v1.1.0 (2026-12-30)\n"
    "• 修复划词翻译偶发误译上次剪贴板内容的问题（原子隔离 + 历史隐身标记）\n"
    "• 修复划词后快速按 Ctrl+C / Ctrl+V 快捷键偶发失效的问题（物理键盘感知让路）\n"
    "• 全新分页设置中心：集中管理开机启动、划词/截图监听与更新策略\n"
    "• 新增「关于与更新」：支持内网 HTTP / 局域网共享目录 / GitHub·Gitee 一键检测并下载更新\n"
    "• 修复朗读切换按钮状态错乱、语言下拉框误关弹窗与配置原子写入问题"
)

_AUTOSTART_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
_AUTOSTART_VALUE_NAME = "SelectionTranslator"

DEFAULT_SYSTEM_PROMPT = (
    "你是一名专业、准确的翻译助手。请直接输出翻译结果，不要添加任何解释、前缀、引号或多余说明。"
    "你必须严格 1:1 保留原文的排版格式：完整保留换行、空行、缩进、编号与项目符号、表格/列结构、"
    "键值对齐、代码块、URL 与专业术语，不要随意合并或拆分段落。"
)

PROVIDER_PRESETS: Dict[str, Dict[str, str]] = {
    "智谱 AI (GLM-4-Flash 免费)": {
        "api_base": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-4-flash",
        "vision_model": "glm-4.6v-flash",
    },
    "公司内网": {
        "api_base": "http://192.168.2.217:9190/v1",
        "model": "glm-5.3-flash",
        "vision_model": "glm-5.3-flash",
    },
    "DeepSeek": {
        "api_base": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "vision_model": "deepseek-chat",
    },
    "硅基流动 (SiliconFlow)": {
        "api_base": "https://api.siliconflow.cn/v1",
        "model": "Qwen/Qwen2.5-7B-Instruct",
        "vision_model": "Qwen/Qwen2.5-VL-7B-Instruct",
    },
    "通义千问 (阿里云百炼)": {
        "api_base": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-turbo",
        "vision_model": "qwen-vl-plus",
    },
    "Google Gemini": {
        "api_base": "https://generativelanguage.googleapis.com/v1beta/openai",
        "model": "gemini-3.5-flash-lite",
        "vision_model": "gemini-3.5-flash-lite",
    },
    "OpenAI": {
        "api_base": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "vision_model": "gpt-4o-mini",
    },
    "本地 Ollama": {
        "api_base": "http://localhost:11434/v1",
        "model": "qwen2.5:7b",
        "vision_model": "qwen2.5vl:7b",
    },
    "自定义": {
        "api_base": "",
        "model": "",
        "vision_model": "",
    },
}

TARGET_LANGUAGES = [
    ("auto", "自动 (外文→中文 / 中文→英文)"),
    ("auto_th", "自动 (中↔泰)"),
    ("zh", "简体中文"),
    ("th", "泰语 (ภาษาไทย)"),
    ("en", "English"),
    ("ja", "日本語"),
    ("ko", "한국어"),
]


def get_app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def get_config_path() -> Path:
    return get_app_dir() / "config.json"


def _get_autostart_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}"'
    py_exe = Path(sys.executable).resolve()
    pythonw = py_exe.with_name("pythonw.exe")
    runner = pythonw if pythonw.exists() else py_exe
    main_py = get_app_dir() / "main.py"
    return f'"{runner}" "{main_py}"'


def is_autostart_enabled() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _AUTOSTART_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, _AUTOSTART_VALUE_NAME)
            return bool(str(val).strip())
    except OSError:
        return False


def sync_autostart_path() -> None:
    """If autostart is already enabled, ensure registry points to the current executable path."""
    if not is_autostart_enabled():
        return
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _AUTOSTART_REG_PATH, 0, winreg.KEY_READ) as key:
            cur_val, _ = winreg.QueryValueEx(key, _AUTOSTART_VALUE_NAME)
        expected = _get_autostart_command()
        if str(cur_val).strip().lower() != expected.strip().lower():
            set_autostart(True)
    except OSError:
        pass


def set_autostart(enabled: bool) -> Tuple[bool, str]:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _AUTOSTART_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                winreg.SetValueEx(key, _AUTOSTART_VALUE_NAME, 0, winreg.REG_SZ, _get_autostart_command())
            else:
                try:
                    winreg.DeleteValue(key, _AUTOSTART_VALUE_NAME)
                except FileNotFoundError:
                    pass
        return True, ""
    except OSError as exc:
        return False, str(exc)


@dataclass
class AppConfig:
    provider: str = "智谱 AI (GLM-4-Flash 免费)"
    api_base: str = "https://open.bigmodel.cn/api/paas/v4"
    api_key: str = ""
    model: str = "glm-4-flash"
    vision_model: str = "glm-4.6v-flash"
    target_lang: str = "auto"
    system_prompt: str = DEFAULT_SYSTEM_PROMPT
    enabled: bool = True
    screenshot_watch_enabled: bool = True
    double_click_enabled: bool = True
    skip_spreadsheets: bool = True
    auto_hide_icon_ms: int = 4500
    max_chars: int = 4000
    timeout: int = 30
    temperature: float = 0.2
    popup_width: int = 450
    popup_height: int = 320
    update_source: str = DEFAULT_UPDATE_SOURCE
    auto_check_update: bool = True
    ignored_version: str = ""

    def save(self) -> None:
        path = get_config_path()
        tmp_path = path.with_suffix(".json.tmp")
        payload = json.dumps(asdict(self), ensure_ascii=False, indent=2)
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, path)

    @classmethod
    def load(cls) -> "AppConfig":
        path = get_config_path()
        if not path.exists():
            cfg = cls()
            cfg.save()
            return cfg
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            valid_fields = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
            return cls(**valid_fields)
        except Exception:
            return cls()

