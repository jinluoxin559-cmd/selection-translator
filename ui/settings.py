from __future__ import annotations

import os
import subprocess
import threading
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from config import (
    APP_BUILD_DATE,
    APP_CHANGELOG,
    APP_NAME,
    APP_VERSION,
    AppConfig,
    DEFAULT_SYSTEM_PROMPT,
    PROVIDER_PRESETS,
    TARGET_LANGUAGES,
    get_app_dir,
    is_autostart_enabled,
    set_autostart,
)
from translator import test_connection
from updater import (
    UpdateCheckResult,
    UpdateInfo,
    can_self_replace_exe,
    check_for_update,
    download_update,
)


def _create_app_badge_pixmap(size: int = 52) -> QPixmap:
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setBrush(QColor("#4F46E5"))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawRoundedRect(2, 2, size - 4, size - 4, 12, 12)
    painter.setPen(QColor("#FFFFFF"))
    font = QFont("Microsoft YaHei UI", int(size * 0.44), QFont.Weight.Bold)
    painter.setFont(font)
    painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, "译")
    painter.end()
    return pixmap


def _format_size(num_bytes: int) -> str:
    if num_bytes <= 0:
        return "未知大小"
    mb = num_bytes / (1024 * 1024)
    if mb >= 1.0:
        return f"{mb:.1f} MB"
    return f"{num_bytes / 1024:.0f} KB"


class _TestWorker(QObject):
    done = Signal(bool, str)

    def run(self, cfg: AppConfig) -> None:
        threading.Thread(target=self._task, args=(cfg,), daemon=True).start()

    def _task(self, cfg: AppConfig) -> None:
        ok, msg = test_connection(cfg)
        self.done.emit(ok, msg)


class _UpdateCheckWorker(QObject):
    done = Signal(object)  # UpdateCheckResult

    def run(self, source: str) -> None:
        threading.Thread(target=self._task, args=(source,), daemon=True).start()

    def _task(self, source: str) -> None:
        res = check_for_update(source, current_version=APP_VERSION)
        self.done.emit(res)


class _DownloadWorker(QObject):
    progress = Signal(int, int)
    finished = Signal(str)
    failed = Signal(str)

    def run(self, info: UpdateInfo, cancel_event: threading.Event) -> None:
        threading.Thread(target=self._task, args=(info, cancel_event), daemon=True).start()

    def _task(self, info: UpdateInfo, cancel_event: threading.Event) -> None:
        try:
            exe_path = download_update(
                info,
                on_progress=lambda done, total: self.progress.emit(done, total),
                cancel_event=cancel_event,
            )
            self.finished.emit(str(exe_path))
        except Exception as exc:
            self.failed.emit(str(exc))


class SettingsDialog(QDialog):
    TAB_GENERAL = 0
    TAB_MODEL = 1
    TAB_ABOUT = 2

    config_saved = Signal(object)
    restart_watcher_requested = Signal()
    update_ready_to_restart = Signal(str)

    def __init__(
        self,
        config: AppConfig,
        initial_tab: int = TAB_GENERAL,
        pending_update: Optional[UpdateInfo] = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._config = config
        self._latest_update: Optional[UpdateInfo] = None
        self._downloaded_exe_path: Optional[Path] = None
        self._downloading = False
        self._download_cancel_event: Optional[threading.Event] = None

        self._test_worker = _TestWorker(self)
        self._test_worker.done.connect(self._on_test_done)

        self._check_worker = _UpdateCheckWorker(self)
        self._check_worker.done.connect(self._on_update_check_done)

        self._download_worker = _DownloadWorker(self)
        self._download_worker.progress.connect(self._on_download_progress)
        self._download_worker.finished.connect(self._on_download_finished)
        self._download_worker.failed.connect(self._on_download_failed)

        self.setWindowTitle(f"{APP_NAME} - 设置")
        self.setMinimumSize(560, 520)
        self.setWindowFlags(
            Qt.WindowType.Dialog
            | Qt.WindowType.WindowTitleHint
            | Qt.WindowType.WindowSystemMenuHint
            | Qt.WindowType.WindowCloseButtonHint
        )
        self._build_ui()
        self._load_values(config)
        if pending_update is not None:
            self.present_update_info(pending_update)
        self.select_tab(initial_tab)

    def select_tab(self, index: int) -> None:
        if 0 <= index < self._tabs.count():
            self._tabs.setCurrentIndex(index)

    def present_update_info(self, info: UpdateInfo) -> None:
        if self._latest_update is None or self._latest_update.version != info.version:
            self._downloaded_exe_path = None
        self._latest_update = info
        size_txt = f" · {_format_size(info.file_size)}" if info.file_size else ""
        date_txt = f" · {info.published_at}" if info.published_at else ""
        self._update_status_label.setStyleSheet("color: #4F46E5; font-size: 13px; font-weight: 600;")
        self._update_status_label.setText(f"发现新版本 v{info.version}{date_txt}{size_txt}")
        notes = info.release_notes or f"已检测到新版本 v{info.version}，点击下方按钮即可下载并自动更新。"
        self._notes_header_label.setText(f"新版本 v{info.version} 更新内容：")
        self._notes_edit.setPlainText(notes)
        self._download_btn.setVisible(True)
        self._download_btn.setEnabled(True)
        self._download_btn.setText(f"立即下载并更新至 v{info.version}")

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setSpacing(12)
        root.setContentsMargins(16, 14, 16, 14)

        self._tabs = QTabWidget()
        self._tabs.addTab(self._build_general_tab(), "常规与启动")
        self._tabs.addTab(self._build_model_tab(), "模型与翻译")
        self._tabs.addTab(self._build_about_tab(), "关于与更新")
        self._tabs.currentChanged.connect(self._on_tab_changed)
        root.addWidget(self._tabs, 1)

        # Bottom persistent save/cancel bar
        btn_row = QHBoxLayout()
        ver_footer = QLabel(f"当前版本 v{APP_VERSION}")
        ver_footer.setStyleSheet("color: #6B7280; font-size: 12px;")
        btn_row.addWidget(ver_footer)

        btn_row.addStretch()

        cancel_btn = QPushButton("取消")
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)

        save_btn = QPushButton("保存配置")
        save_btn.setDefault(True)
        save_btn.setStyleSheet(
            "QPushButton { background-color: #4F46E5; color: white; padding: 6px 18px; border-radius: 6px; font-weight: 600; }"
            "QPushButton:hover { background-color: #6366F1; }"
        )
        save_btn.clicked.connect(self._on_save_clicked)
        btn_row.addWidget(save_btn)

        root.addLayout(btn_row)

    def _build_general_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(12)
        layout.setContentsMargins(12, 12, 12, 12)

        # Group 1: Startup & auto-update preferences
        startup_group = QGroupBox("开机与启动首选项")
        startup_box = QVBoxLayout(startup_group)
        startup_box.setSpacing(8)

        self._autostart_check = QCheckBox("Windows 开机自动启动（后台托盘静默运行）")
        startup_box.addWidget(self._autostart_check)

        self._auto_check_update_check = QCheckBox("启动时自动检测新版本并弹窗提醒")
        startup_box.addWidget(self._auto_check_update_check)

        layout.addWidget(startup_group)

        # Group 2: Selection & screenshot watching preferences
        watch_group = QGroupBox("划词与截图监听")
        watch_form = QFormLayout(watch_group)
        watch_form.setSpacing(10)
        watch_form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)

        self._enabled_check = QCheckBox("启用划词监听（拖拽选词后在鼠标旁弹出「译」）")
        watch_form.addRow("划词翻译：", self._enabled_check)

        self._double_click_check = QCheckBox("允许双击选词触发（拖拽选词始终可用）")
        watch_form.addRow("双击选词：", self._double_click_check)

        self._skip_spreadsheets_check = QCheckBox(
            "表格窗口自动禁用划词（防止企业微信文档/在线表格/Excel/WPS 残留复制虚线框）"
        )
        watch_form.addRow("表格保护：", self._skip_spreadsheets_check)

        self._screenshot_check = QCheckBox("启用截图自动提示（兼容 Snipaste / 微信 / 企业微信 / 系统截图）")
        watch_form.addRow("截图翻译：", self._screenshot_check)

        self._hide_spin = QSpinBox()
        self._hide_spin.setRange(1500, 15000)
        self._hide_spin.setSingleStep(500)
        self._hide_spin.setSuffix(" ms")
        self._hide_spin.setFixedWidth(130)
        watch_form.addRow("浮标自动隐藏：", self._hide_spin)

        hook_row = QHBoxLayout()
        restart_hook_btn = QPushButton("重启全局监听")
        restart_hook_btn.setFixedWidth(116)
        restart_hook_btn.clicked.connect(self._on_restart_hook_clicked)
        hook_row.addWidget(restart_hook_btn)
        hook_hint = QLabel("若电脑休眠/锁屏后划词无响应，可点此重新挂接鼠键监听")
        hook_hint.setStyleSheet("color: #6B7280; font-size: 12px;")
        hook_row.addWidget(hook_hint, 1)
        watch_form.addRow("监听维护：", hook_row)

        layout.addWidget(watch_group)

        # Group 3: Update source configuration
        update_group = QGroupBox("团队更新源设置（供同事检测并下载新版本）")
        update_box = QVBoxLayout(update_group)
        update_box.setSpacing(8)

        src_row = QHBoxLayout()
        self._update_source_edit = QLineEdit()
        self._update_source_edit.setPlaceholderText(
            r"支持 http(s)://.../version.json、\\服务器\共享目录 或 GitHub/Gitee 仓库地址"
        )
        self._update_source_edit.textChanged.connect(self._refresh_about_source_label)
        src_row.addWidget(self._update_source_edit, 1)

        browse_btn = QPushButton("选择目录…")
        browse_btn.setFixedWidth(90)
        browse_btn.setToolTip("选择局域网共享目录或本地发布目录")
        browse_btn.clicked.connect(self._on_browse_update_dir)
        src_row.addWidget(browse_btn)
        update_box.addLayout(src_row)

        src_tip = QLabel(
            "说明：支持三种更新源自动识别——\n"
            "• 内网 HTTP 服务：填写 version.json 地址（如 http://192.168.2.10/translator/version.json）\n"
            "• 局域网共享盘：填写共享文件夹路径（如 \\\\192.168.2.10\\share\\SelectionTranslator）\n"
            "• GitHub / Gitee：直接填写仓库地址（自动读取最新 Release 中的 .exe 或 .zip）"
        )
        src_tip.setWordWrap(True)
        src_tip.setStyleSheet("color: #6B7280; font-size: 11.5px; line-height: 1.4;")
        update_box.addWidget(src_tip)

        layout.addWidget(update_group)
        layout.addStretch()
        return page

    def _build_model_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(10)
        layout.setContentsMargins(12, 12, 12, 12)

        form = QFormLayout()
        form.setSpacing(9)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)

        self._provider_combo = QComboBox()
        for name in PROVIDER_PRESETS:
            self._provider_combo.addItem(name)
        self._provider_combo.currentTextChanged.connect(self._on_provider_changed)
        form.addRow("服务预设：", self._provider_combo)

        self._api_base_edit = QLineEdit()
        self._api_base_edit.setPlaceholderText("例如：https://api.deepseek.com/v1")
        form.addRow("API Base URL：", self._api_base_edit)

        key_row = QHBoxLayout()
        self._api_key_edit = QLineEdit()
        self._api_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._api_key_edit.setPlaceholderText("sk-...（本地 Ollama 可留空）")
        key_row.addWidget(self._api_key_edit, 1)

        self._toggle_key_btn = QPushButton("显示")
        self._toggle_key_btn.setFixedWidth(54)
        self._toggle_key_btn.setCheckable(True)
        self._toggle_key_btn.toggled.connect(self._on_toggle_key)
        key_row.addWidget(self._toggle_key_btn)
        form.addRow("API Key：", key_row)

        self._model_edit = QLineEdit()
        self._model_edit.setPlaceholderText("例如：glm-4-flash / deepseek-chat / gpt-4o-mini")
        form.addRow("文本模型：", self._model_edit)

        self._vision_model_edit = QLineEdit()
        self._vision_model_edit.setPlaceholderText("例如：glm-4.6v-flash / gemini-3.5-flash-lite / gpt-4o-mini")
        form.addRow("截图视觉模型：", self._vision_model_edit)

        self._lang_combo = QComboBox()
        for code, label in TARGET_LANGUAGES:
            self._lang_combo.addItem(label, code)
        form.addRow("默认目标语言：", self._lang_combo)

        prompt_container = QWidget()
        prompt_box = QVBoxLayout(prompt_container)
        prompt_box.setContentsMargins(0, 0, 0, 0)
        prompt_box.setSpacing(6)
        self._prompt_edit = QPlainTextEdit()
        self._prompt_edit.setMinimumHeight(88)
        self._prompt_edit.setMaximumHeight(115)
        prompt_box.addWidget(self._prompt_edit)

        reset_prompt_btn = QPushButton("恢复默认提示词")
        reset_prompt_btn.setFixedWidth(120)
        reset_prompt_btn.clicked.connect(lambda: self._prompt_edit.setPlainText(DEFAULT_SYSTEM_PROMPT))
        prompt_box.addWidget(reset_prompt_btn, alignment=Qt.AlignmentFlag.AlignRight)
        form.addRow("翻译提示词：", prompt_container)

        layout.addLayout(form)

        test_row = QHBoxLayout()
        self._test_btn = QPushButton("测试模型连接")
        self._test_btn.setFixedWidth(116)
        self._test_btn.clicked.connect(self._on_test_clicked)
        test_row.addWidget(self._test_btn)

        self._status_label = QLabel("")
        self._status_label.setWordWrap(True)
        self._status_label.setStyleSheet("color: #6B7280; font-size: 12px;")
        test_row.addWidget(self._status_label, 1)
        layout.addLayout(test_row)

        layout.addStretch()
        return page

    def _build_about_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(12)
        layout.setContentsMargins(12, 12, 12, 12)

        # App identity card
        hero = QFrame()
        hero.setStyleSheet(
            "QFrame { background-color: #F8FAFC; border: 1px solid #E2E8F0; border-radius: 10px; }"
        )
        hero_row = QHBoxLayout(hero)
        hero_row.setContentsMargins(14, 12, 14, 12)
        hero_row.setSpacing(14)

        icon_label = QLabel()
        icon_label.setPixmap(_create_app_badge_pixmap(52))
        icon_label.setStyleSheet("border: none; background: transparent;")
        hero_row.addWidget(icon_label, alignment=Qt.AlignmentFlag.AlignTop)

        info_col = QVBoxLayout()
        info_col.setSpacing(4)

        title_row = QHBoxLayout()
        name_lbl = QLabel(APP_NAME)
        name_lbl.setStyleSheet("font-size: 16px; font-weight: 700; color: #0F172A; border: none; background: transparent;")
        title_row.addWidget(name_lbl)

        ver_badge = QLabel(f"v{APP_VERSION}")
        ver_badge.setStyleSheet(
            "background-color: #EEF2FF; color: #4338CA; border: 1px solid #C7D2FE;"
            "border-radius: 10px; padding: 1px 8px; font-size: 12px; font-weight: 600;"
        )
        title_row.addWidget(ver_badge)
        title_row.addStretch()
        info_col.addLayout(title_row)

        meta_lbl = QLabel(f"构建日期：{APP_BUILD_DATE}  ·  支持划词翻译 / 截图识别 / 语音朗读 / 在线更新")
        meta_lbl.setStyleSheet("color: #475569; font-size: 12px; border: none; background: transparent;")
        info_col.addWidget(meta_lbl)

        desc_lbl = QLabel("轻量可控的 Windows 本地翻译助手，支持剪贴板原子隔离与快捷键零冲突保护。")
        desc_lbl.setWordWrap(True)
        desc_lbl.setStyleSheet("color: #64748B; font-size: 12px; border: none; background: transparent;")
        info_col.addWidget(desc_lbl)

        hero_row.addLayout(info_col, 1)
        layout.addWidget(hero)

        # Software update panel
        upd_group = QGroupBox("版本检查与在线更新")
        upd_box = QVBoxLayout(upd_group)
        upd_box.setSpacing(8)

        self._about_source_label = QLabel()
        self._about_source_label.setWordWrap(True)
        self._about_source_label.setStyleSheet("color: #475569; font-size: 12px;")
        upd_box.addWidget(self._about_source_label)

        self._update_status_label = QLabel("点击「检查更新」获取最新版本信息。")
        self._update_status_label.setWordWrap(True)
        self._update_status_label.setStyleSheet("color: #334155; font-size: 12.5px;")
        upd_box.addWidget(self._update_status_label)

        self._download_progress = QProgressBar()
        self._download_progress.setRange(0, 100)
        self._download_progress.setValue(0)
        self._download_progress.setVisible(False)
        upd_box.addWidget(self._download_progress)

        upd_btn_row = QHBoxLayout()
        self._check_update_btn = QPushButton("检查更新")
        self._check_update_btn.setFixedWidth(104)
        self._check_update_btn.clicked.connect(self._on_check_update_clicked)
        upd_btn_row.addWidget(self._check_update_btn)

        self._download_btn = QPushButton("立即下载并更新")
        self._download_btn.setVisible(False)
        self._download_btn.setStyleSheet(
            "QPushButton { background-color: #0D9488; color: white; padding: 5px 14px; border-radius: 6px; font-weight: 600; }"
            "QPushButton:hover { background-color: #14B8A6; }"
            "QPushButton:disabled { background-color: #94A3B8; }"
        )
        self._download_btn.clicked.connect(self._on_download_update_clicked)
        upd_btn_row.addWidget(self._download_btn)

        upd_btn_row.addStretch()

        open_dir_btn = QPushButton("打开程序目录")
        open_dir_btn.setToolTip("打开程序所在目录（查看 config.json 或日志）")
        open_dir_btn.clicked.connect(self._on_open_app_dir)
        upd_btn_row.addWidget(open_dir_btn)

        upd_box.addLayout(upd_btn_row)
        layout.addWidget(upd_group)

        # Changelog / Release notes box
        self._notes_header_label = QLabel(f"当前版本 v{APP_VERSION} 更新记录：")
        self._notes_header_label.setStyleSheet("font-weight: 600; color: #334155; font-size: 12.5px;")
        layout.addWidget(self._notes_header_label)

        self._notes_edit = QPlainTextEdit()
        self._notes_edit.setReadOnly(True)
        self._notes_edit.setPlainText(APP_CHANGELOG)
        self._notes_edit.setMinimumHeight(110)
        layout.addWidget(self._notes_edit, 1)

        return page

    def _load_values(self, cfg: AppConfig) -> None:
        self._provider_combo.blockSignals(True)
        idx = self._provider_combo.findText(cfg.provider)
        self._provider_combo.setCurrentIndex(idx if idx >= 0 else self._provider_combo.count() - 1)
        self._provider_combo.blockSignals(False)

        self._api_base_edit.setText(cfg.api_base)
        self._api_key_edit.setText(cfg.api_key)
        self._model_edit.setText(cfg.model)
        self._vision_model_edit.setText(cfg.vision_model)

        lang_idx = self._lang_combo.findData(cfg.target_lang)
        if lang_idx >= 0:
            self._lang_combo.setCurrentIndex(lang_idx)

        self._hide_spin.setValue(cfg.auto_hide_icon_ms)
        self._enabled_check.setChecked(cfg.enabled)
        self._double_click_check.setChecked(cfg.double_click_enabled)
        self._skip_spreadsheets_check.setChecked(cfg.skip_spreadsheets)
        self._screenshot_check.setChecked(cfg.screenshot_watch_enabled)
        self._autostart_check.setChecked(is_autostart_enabled())
        self._auto_check_update_check.setChecked(cfg.auto_check_update)
        self._update_source_edit.setText(cfg.update_source)
        self._prompt_edit.setPlainText(cfg.system_prompt)
        self._refresh_about_source_label()

    def _refresh_about_source_label(self) -> None:
        src = self._update_source_edit.text().strip()
        if src:
            self._about_source_label.setText(f"当前更新源：{src}")
        else:
            self._about_source_label.setText("当前更新源：未配置（请先在「常规与启动」中填写更新地址或共享目录）")

    def _on_tab_changed(self, idx: int) -> None:
        if idx == self.TAB_ABOUT:
            self._refresh_about_source_label()

    def _on_browse_update_dir(self) -> None:
        cur = self._update_source_edit.text().strip()
        start_dir = cur if (cur and os.path.isdir(cur)) else str(get_app_dir())
        chosen = QFileDialog.getExistingDirectory(self, "选择更新发布目录（支持局域网共享文件夹）", start_dir)
        if chosen:
            self._update_source_edit.setText(os.path.normpath(chosen))

    def _on_restart_hook_clicked(self) -> None:
        self.restart_watcher_requested.emit()

    def _on_open_app_dir(self) -> None:
        try:
            os.startfile(str(get_app_dir()))
        except Exception as exc:
            QMessageBox.warning(self, "无法打开目录", str(exc))

    def _collect_config(self) -> AppConfig:
        return AppConfig(
            provider=self._provider_combo.currentText(),
            api_base=self._api_base_edit.text().strip(),
            api_key=self._api_key_edit.text().strip(),
            model=self._model_edit.text().strip(),
            vision_model=self._vision_model_edit.text().strip() or self._model_edit.text().strip(),
            target_lang=self._lang_combo.currentData() or "auto",
            system_prompt=self._prompt_edit.toPlainText().strip() or DEFAULT_SYSTEM_PROMPT,
            enabled=self._enabled_check.isChecked(),
            screenshot_watch_enabled=self._screenshot_check.isChecked(),
            double_click_enabled=self._double_click_check.isChecked(),
            skip_spreadsheets=self._skip_spreadsheets_check.isChecked(),
            auto_hide_icon_ms=self._hide_spin.value(),
            max_chars=self._config.max_chars,
            timeout=self._config.timeout,
            temperature=self._config.temperature,
            popup_width=self._config.popup_width,
            popup_height=self._config.popup_height,
            update_source=self._update_source_edit.text().strip(),
            auto_check_update=self._auto_check_update_check.isChecked(),
            ignored_version=self._config.ignored_version,
        )

    def _on_provider_changed(self, name: str) -> None:
        preset = PROVIDER_PRESETS.get(name)
        if not preset:
            return
        if preset.get("api_base"):
            self._api_base_edit.setText(preset["api_base"])
        if preset.get("model"):
            self._model_edit.setText(preset["model"])
        if preset.get("vision_model"):
            self._vision_model_edit.setText(preset["vision_model"])

    def _on_toggle_key(self, checked: bool) -> None:
        self._api_key_edit.setEchoMode(
            QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password
        )
        self._toggle_key_btn.setText("隐藏" if checked else "显示")

    def _on_test_clicked(self) -> None:
        cfg = self._collect_config()
        self._test_btn.setEnabled(False)
        self._status_label.setStyleSheet("color: #4F46E5; font-size: 12px;")
        self._status_label.setText("正在测试连接...")
        self._test_worker.run(cfg)

    def _on_test_done(self, ok: bool, msg: str) -> None:
        self._test_btn.setEnabled(True)
        color = "#16A34A" if ok else "#DC2626"
        self._status_label.setStyleSheet(f"color: {color}; font-size: 12px;")
        self._status_label.setText(msg)

    # --- Update check & download ---
    def _on_check_update_clicked(self) -> None:
        src = self._update_source_edit.text().strip()
        if not src:
            self._update_status_label.setStyleSheet("color: #D97706; font-size: 12.5px;")
            self._update_status_label.setText("尚未配置更新源，请先在「常规与启动」中填写更新地址或选择局域网共享目录。")
            self._download_btn.setVisible(False)
            return
        self._check_update_btn.setEnabled(False)
        self._download_btn.setVisible(False)
        self._update_status_label.setStyleSheet("color: #4F46E5; font-size: 12.5px;")
        self._update_status_label.setText("正在检查新版本...")
        self._check_worker.run(src)

    def _on_update_check_done(self, result: UpdateCheckResult) -> None:
        self._check_update_btn.setEnabled(True)
        if result.error:
            self._latest_update = None
            self._download_btn.setVisible(False)
            self._update_status_label.setStyleSheet("color: #DC2626; font-size: 12.5px;")
            self._update_status_label.setText(f"检查更新失败：{result.error}")
            return
        if result.has_update and result.latest is not None:
            self.present_update_info(result.latest)
            return

        self._latest_update = None
        self._download_btn.setVisible(False)
        latest_ver = result.latest.version if result.latest else APP_VERSION
        self._update_status_label.setStyleSheet("color: #16A34A; font-size: 12.5px; font-weight: 600;")
        self._update_status_label.setText(f"当前已是最新版本（v{APP_VERSION}，服务端最新 v{latest_ver}）。")
        self._notes_header_label.setText(f"当前版本 v{APP_VERSION} 更新记录：")
        self._notes_edit.setPlainText(APP_CHANGELOG)

    def _on_download_update_clicked(self) -> None:
        if self._downloading:
            if self._download_cancel_event is not None:
                self._download_cancel_event.set()
            self._download_btn.setEnabled(False)
            self._download_btn.setText("正在取消...")
            return

        if self._latest_update is None:
            return

        # If this version was already downloaded and verified, prompt to apply immediately
        if self._downloaded_exe_path is not None and self._downloaded_exe_path.is_file():
            self._prompt_apply_downloaded(str(self._downloaded_exe_path))
            return

        self._downloading = True
        self._download_cancel_event = threading.Event()
        self._check_update_btn.setEnabled(False)
        self._download_btn.setText("取消下载")
        self._download_progress.setVisible(True)
        self._download_progress.setRange(0, 100)
        self._download_progress.setValue(0)
        self._update_status_label.setStyleSheet("color: #4F46E5; font-size: 12.5px;")
        self._update_status_label.setText(f"正在下载 v{self._latest_update.version}...")
        self._download_worker.run(self._latest_update, self._download_cancel_event)

    def _on_download_progress(self, downloaded: int, total: int) -> None:
        if not self._downloading:
            return
        if total > 0:
            pct = max(0, min(100, int(downloaded * 100 / total)))
            self._download_progress.setRange(0, 100)
            self._download_progress.setValue(pct)
            self._update_status_label.setText(
                f"正在下载新版本：{_format_size(downloaded)} / {_format_size(total)} ({pct}%)"
            )
        else:
            self._download_progress.setRange(0, 0)  # Indeterminate progress
            self._update_status_label.setText(f"正在下载新版本：已接收 {_format_size(downloaded)}...")

    def _on_download_finished(self, exe_path_str: str) -> None:
        self._downloading = False
        self._download_cancel_event = None
        self._downloaded_exe_path = Path(exe_path_str)
        self._check_update_btn.setEnabled(True)
        self._download_progress.setRange(0, 100)
        self._download_progress.setValue(100)
        self._download_btn.setEnabled(True)
        ver = self._latest_update.version if self._latest_update else "新版本"
        self._download_btn.setText(f"立即更新并重启至 v{ver}")
        self._update_status_label.setStyleSheet("color: #16A34A; font-size: 12.5px; font-weight: 600;")
        self._update_status_label.setText(f"v{ver} 下载并校验完成！")
        self._prompt_apply_downloaded(exe_path_str)

    def _confirm_cn(
        self,
        title: str,
        text: str,
        accept_text: str,
        reject_text: str,
        icon: QMessageBox.Icon = QMessageBox.Icon.Question,
    ) -> bool:
        box = QMessageBox(self)
        box.setIcon(icon)
        box.setWindowTitle(title)
        box.setText(text)
        accept_btn = box.addButton(accept_text, QMessageBox.ButtonRole.AcceptRole)
        reject_btn = box.addButton(reject_text, QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(accept_btn)
        box.setEscapeButton(reject_btn)
        box.exec()
        return box.clickedButton() == accept_btn

    def _prompt_apply_downloaded(self, exe_path_str: str) -> None:
        ver = self._latest_update.version if self._latest_update else "新版本"
        can_replace, reason = can_self_replace_exe()
        if not can_replace:
            confirmed = self._confirm_cn(
                "新版本已下载",
                f"新版本已下载并校验完成：\n{exe_path_str}\n\n"
                f"说明：{reason}\n是否打开下载文件所在目录？",
                accept_text="打开所在目录",
                reject_text="关闭",
                icon=QMessageBox.Icon.Information,
            )
            if confirmed:
                try:
                    subprocess.Popen(["explorer", "/select,", str(Path(exe_path_str).resolve())])
                except Exception:
                    os.startfile(str(Path(exe_path_str).parent))
            return

        confirmed = self._confirm_cn(
            "准备应用更新",
            f"新版本 v{ver} 已下载并校验通过。\n"
            "点击「立即更新并重启」将关闭当前程序、自动替换为新版本并重新启动。",
            accept_text="立即更新并重启",
            reject_text="稍后再说",
            icon=QMessageBox.Icon.Question,
        )
        if confirmed:
            try:
                cfg = self._collect_config()
                if cfg.api_base and cfg.model:
                    cfg.save()
            except Exception:
                pass
            self.update_ready_to_restart.emit(exe_path_str)
            self.accept()

    def _on_download_failed(self, err: str) -> None:
        self._downloading = False
        self._download_cancel_event = None
        self._check_update_btn.setEnabled(True)
        self._download_progress.setVisible(False)
        if self._latest_update is not None:
            self._download_btn.setVisible(True)
            self._download_btn.setEnabled(True)
            self._download_btn.setText(f"重试下载 v{self._latest_update.version}")
        self._update_status_label.setStyleSheet("color: #DC2626; font-size: 12.5px;")
        self._update_status_label.setText(f"下载失败：{err}")

    def _on_save_clicked(self) -> None:
        cfg = self._collect_config()
        if not cfg.api_base:
            self.select_tab(self.TAB_MODEL)
            QMessageBox.warning(self, "配置不完整", "请填写 API Base URL。")
            return
        if not cfg.model:
            self.select_tab(self.TAB_MODEL)
            QMessageBox.warning(self, "配置不完整", "请填写模型名称。")
            return
        cfg.save()
        ok, err = set_autostart(self._autostart_check.isChecked())
        if not ok:
            QMessageBox.warning(self, "开机启动设置失败", f"无法写入启动项：{err}")
        self._config = cfg
        self.config_saved.emit(cfg)
        self.accept()

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._download_cancel_event is not None:
            self._download_cancel_event.set()
        super().closeEvent(event)

    def reject(self) -> None:
        if self._download_cancel_event is not None:
            self._download_cancel_event.set()
        super().reject()
