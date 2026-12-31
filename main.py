from __future__ import annotations

import ctypes
import hashlib
import os
import sys
import threading
import time
from pathlib import Path
from typing import Optional

import win32gui
import win32process
from PySide6.QtCore import QBuffer, QIODevice, QObject, QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QCursor, QFont, QIcon, QImage, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QSystemTrayIcon

from config import APP_NAME, APP_VERSION, AppConfig, sync_autostart_path
from selection import (
    SelectionWatcher,
    _log,
    clipboard_has_image_format,
    get_clipboard_content,
    grab_rect_png,
    is_clipboard_excluded_from_monitor,
    is_interactive_screenshot_overlay,
    is_screenshot_tool_foreground,
    send_escape,
)
from ui.floating_icon import FloatingIcon
from ui.popup import TranslationPopup
from ui.settings import SettingsDialog
from updater import UpdateInfo, apply_update_and_restart, check_for_update

_MUTEX_NAME = "Global\\LocalSelectionTranslatorMutex_v1"
_MAX_SCREENSHOT_SIDE = 1600
_GetClipboardSequenceNumber = ctypes.windll.user32.GetClipboardSequenceNumber
_kernel32 = ctypes.windll.kernel32


def _create_tray_icon() -> QIcon:
    pixmap = QPixmap(64, 64)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setBrush(QColor("#4F46E5"))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawRoundedRect(4, 4, 56, 56, 14, 14)

    painter.setPen(QColor("#FFFFFF"))
    font = QFont("Microsoft YaHei UI", 28, QFont.Weight.Bold)
    painter.setFont(font)
    painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, "译")
    painter.end()
    return QIcon(pixmap)


def _acquire_single_instance_mutex(wait_seconds: float = 0.0):
    ERROR_ALREADY_EXISTS = 183
    deadline = time.monotonic() + max(0.0, wait_seconds)
    while True:
        handle = _kernel32.CreateMutexW(None, False, _MUTEX_NAME)
        last_err = _kernel32.GetLastError()
        if last_err != ERROR_ALREADY_EXISTS:
            return handle
        if handle:
            _kernel32.CloseHandle(handle)
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.2)


def _release_mutex(handle) -> None:
    if handle:
        try:
            _kernel32.CloseHandle(handle)
        except Exception:
            pass


def _qimage_to_png_bytes(image: QImage) -> bytes:
    if image.isNull() or image.width() < 20 or image.height() < 20:
        return b""
    if max(image.width(), image.height()) > _MAX_SCREENSHOT_SIDE:
        image = image.scaled(
            _MAX_SCREENSHOT_SIDE,
            _MAX_SCREENSHOT_SIDE,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buf, "PNG")
    return bytes(buf.data())


class _BackgroundUpdateChecker(QObject):
    update_found = Signal(object)  # UpdateInfo

    def check_async(self, source: str) -> None:
        threading.Thread(target=self._run, args=(source,), daemon=True).start()

    def _run(self, source: str) -> None:
        res = check_for_update(source, current_version=APP_VERSION, timeout=10)
        if res.has_update and res.latest is not None:
            self.update_found.emit(res.latest)


class TranslatorApp:
    def __init__(self, qt_app: QApplication, mutex_handle=None, just_updated: bool = False) -> None:
        self._app = qt_app
        self._mutex_handle = mutex_handle
        self._own_pid = os.getpid()
        self._config = AppConfig.load()
        sync_autostart_path()

        self._last_image_hash: str = ""
        self._last_image_seq: int = -1
        self._last_clip_seq: int = int(_GetClipboardSequenceNumber())
        self._icon_shown_at: float = 0.0
        self._region_session_active: bool = False
        self._suppress_post_region_clip_until: float = 0.0
        self._pending_update: Optional[UpdateInfo] = None
        self._tray_msg_action: str = ""

        self._floating_icon = FloatingIcon(is_screenshot_active=is_screenshot_tool_foreground)
        self._popup = TranslationPopup(self._config)
        self._settings_dialog: Optional[SettingsDialog] = None
        self._own_hwnds: list[int] = [int(self._floating_icon.winId()), int(self._popup.winId())]

        self._floating_icon.triggered.connect(self._on_icon_triggered)
        self._floating_icon.lazy_triggered.connect(self._on_lazy_icon_triggered)
        self._floating_icon.image_triggered.connect(self._on_image_icon_triggered)
        self._floating_icon.region_triggered.connect(self._on_region_icon_triggered)
        self._popup.open_settings_requested.connect(
            lambda: self.open_settings(initial_tab=SettingsDialog.TAB_MODEL)
        )

        self._watcher = SelectionWatcher(is_own_point=self._is_own_window_point)
        self._watcher.set_enabled(self._config.enabled)
        self._watcher.set_screenshot_enabled(self._config.screenshot_watch_enabled)
        self._watcher.set_double_click_enabled(self._config.double_click_enabled)
        self._watcher.set_skip_spreadsheets(self._config.skip_spreadsheets)
        self._watcher.text_selected.connect(self._on_text_selected)
        self._watcher.lazy_selection_ready.connect(self._on_lazy_selection_ready)
        self._watcher.lazy_text_captured.connect(self._on_lazy_text_captured)
        self._watcher.screenshot_region_selected.connect(self._on_screenshot_region_selected)
        self._watcher.outside_mouse_down.connect(self._on_outside_mouse_down)

        # Watch clipboard for screenshots from ANY screenshot tool (Snipaste, WeChat, Win+Shift+S, etc.)
        self._clipboard = QApplication.clipboard()
        self._seed_initial_clipboard_image_hash()
        self._clipboard.dataChanged.connect(self._schedule_clipboard_check)

        self._clip_timer = QTimer(self._app)
        self._clip_timer.setInterval(250)
        self._clip_timer.timeout.connect(self._poll_clipboard_sequence)
        self._clip_timer.start()

        self._bg_updater = _BackgroundUpdateChecker(self._app)
        self._bg_updater.update_found.connect(self._on_bg_update_found)

        self._init_tray()
        self._watcher.start()

        # Periodically verify Windows hasn't silently dropped WH_MOUSE_LL / WH_KEYBOARD_LL hooks
        self._hook_watchdog_timer = QTimer(self._app)
        self._hook_watchdog_timer.setInterval(3000)
        self._hook_watchdog_timer.timeout.connect(self._watcher.check_hook_health)
        self._hook_watchdog_timer.start()

        if just_updated:
            self._tray_msg_action = "open_about"
            self._tray.showMessage(
                f"{APP_NAME} 已更新",
                f"更新完成，当前版本 v{APP_VERSION} 已启动并在后台运行。",
                QSystemTrayIcon.MessageIcon.Information,
                4000,
            )

        # Prompt user to configure API Key on first launch (unless local Ollama)
        is_local = "localhost" in self._config.api_base or "127.0.0.1" in self._config.api_base
        if not self._config.api_key and not is_local:
            self._tray_msg_action = "open_model"
            self._tray.showMessage(
                f"{APP_NAME} v{APP_VERSION} 已启动",
                "请先在设置中填写大模型 API Key（或切换为本地 Ollama）。",
                QSystemTrayIcon.MessageIcon.Information,
                4000,
            )
            self.open_settings(initial_tab=SettingsDialog.TAB_MODEL)

        # Silent background update check 5s after startup
        if self._config.auto_check_update and self._config.update_source.strip():
            QTimer.singleShot(5000, self._trigger_bg_update_check)

    def _seed_initial_clipboard_image_hash(self) -> None:
        """Record any pre-existing clipboard image at startup so we don't pop up immediately on launch."""
        try:
            if not clipboard_has_image_format():
                return
            mime = self._clipboard.mimeData()
            if mime and mime.hasImage():
                png = _qimage_to_png_bytes(self._clipboard.image())
                if png:
                    self._last_image_hash = hashlib.md5(png).hexdigest()
                    self._last_image_seq = int(_GetClipboardSequenceNumber())
        except Exception:
            pass

    def _init_tray(self) -> None:
        icon = _create_tray_icon()
        self._app.setWindowIcon(icon)

        self._tray = QSystemTrayIcon(icon, self._app)
        self._tray.setToolTip(f"{APP_NAME} v{APP_VERSION} - 划词点「译」或截图点「图译」")

        menu = QMenu()

        clip_action = QAction("翻译当前剪贴板（文字/截图）", menu)
        clip_action.triggered.connect(self._translate_clipboard)
        menu.addAction(clip_action)

        restart_hook_action = QAction("重启划词监听（修复无响应）", menu)
        restart_hook_action.triggered.connect(self._on_restart_watcher)
        menu.addAction(restart_hook_action)

        menu.addSeparator()

        settings_action = QAction("设置…", menu)
        settings_action.triggered.connect(lambda: self.open_settings(initial_tab=SettingsDialog.TAB_GENERAL))
        menu.addAction(settings_action)

        self._about_action = QAction(f"关于与更新 (v{APP_VERSION})…", menu)
        self._about_action.triggered.connect(lambda: self.open_settings(initial_tab=SettingsDialog.TAB_ABOUT))
        menu.addAction(self._about_action)

        menu.addSeparator()

        quit_action = QAction("退出", menu)
        quit_action.triggered.connect(self._quit)
        menu.addAction(quit_action)

        self._tray.setContextMenu(menu)
        self._tray.activated.connect(self._on_tray_activated)
        self._tray.messageClicked.connect(self._on_tray_message_clicked)
        self._tray.show()

    def _is_own_window_point(self, x: int, y: int) -> bool:
        """Ultra-fast same-process hit test safe to call synchronously inside WH_MOUSE_LL.
        NEVER calls cross-process WindowFromPoint (which sends WM_NCHITTEST and stalls mouse clicks)."""
        for hwnd in list(self._own_hwnds):
            try:
                if not hwnd or not win32gui.IsWindowVisible(hwnd):
                    continue
                left, top, right, bottom = win32gui.GetWindowRect(hwnd)
                if left <= x <= right and top <= y <= bottom:
                    return True
            except Exception:
                continue
        return False

    def _on_text_selected(self, text: str, _x: int, _y: int, is_rich: bool) -> None:
        if not self._config.enabled:
            return
        self._icon_shown_at = time.monotonic()
        self._floating_icon.show_near_cursor(text, auto_hide_ms=self._config.auto_hide_icon_ms, is_rich=is_rich)

    def _on_lazy_selection_ready(self, _x: int, _y: int, target_hwnd: int) -> None:
        if not self._config.enabled:
            return
        self._icon_shown_at = time.monotonic()
        self._floating_icon.show_lazy_near_cursor(
            target_hwnd,
            auto_hide_ms=min(self._config.auto_hide_icon_ms, 3800),
        )

    def _on_lazy_icon_triggered(self, target_hwnd: int, anchor: QPoint) -> None:
        self._watcher.capture_on_demand(target_hwnd, anchor.x(), anchor.y())

    def _on_lazy_text_captured(self, text: str, ax: int, ay: int, is_rich: bool) -> None:
        self._popup.translate_text(text, anchor=QPoint(ax, ay), is_rich=is_rich)

    def _refresh_region_session_state(self, x: Optional[int] = None, y: Optional[int] = None) -> None:
        """Track interactive screenshot highlight-box lifecycle so saving/copying a screenshot
        never pops up a duplicate '图译' icon after the highlight box has already disappeared."""
        now = time.monotonic()
        if is_interactive_screenshot_overlay(x, y):
            self._region_session_active = True
            self._suppress_post_region_clip_until = max(self._suppress_post_region_clip_until, now + 3.0)
            return
        if self._region_session_active or now < self._suppress_post_region_clip_until:
            try:
                fg = win32gui.GetForegroundWindow()
                # Keep suppressing while a Windows Save File Dialog (#32770) launched from screenshot toolbar is open
                if fg and win32gui.GetClassName(fg) == "#32770":
                    self._suppress_post_region_clip_until = max(self._suppress_post_region_clip_until, now + 3.0)
                    return
            except Exception:
                pass
            if self._region_session_active:
                self._region_session_active = False
                self._suppress_post_region_clip_until = max(self._suppress_post_region_clip_until, now + 3.0)

    def _is_post_region_clip_suppressed(self) -> bool:
        self._refresh_region_session_state()
        return self._region_session_active or (time.monotonic() < self._suppress_post_region_clip_until)

    def _poll_clipboard_sequence(self) -> None:
        # Immediately dismiss lazy '译' icon if user starts typing in an online doc / spreadsheet cell
        if (
            self._floating_icon.isVisible()
            and self._floating_icon.current_mode == "lazy_text"
            and self._watcher.last_phys_key_time > self._icon_shown_at
        ):
            self._floating_icon.clear_and_hide()

        if not self._config.screenshot_watch_enabled:
            return
        self._refresh_region_session_state()
        if self._watcher.is_internal_clipboard_busy():
            return
        seq = int(_GetClipboardSequenceNumber())
        if seq == self._last_clip_seq:
            return
        self._last_clip_seq = seq
        # Never treat our own _restore_clipboard() or monitor-excluded writes as a brand-new screenshot
        if seq == self._watcher.last_internal_clip_seq or is_clipboard_excluded_from_monitor():
            return
        # If user just saved/copied from an interactive screenshot highlight box, suppress duplicate '图译'
        if self._is_post_region_clip_suppressed():
            self._last_image_seq = seq
            _log.info("skip_post_region_clipboard_image seq=%d", seq)
            return
        self._schedule_clipboard_check()

    def _schedule_clipboard_check(self) -> None:
        if not self._config.screenshot_watch_enabled:
            return
        if self._watcher.is_internal_clipboard_busy():
            return
        seq = int(_GetClipboardSequenceNumber())
        if seq == self._watcher.last_internal_clip_seq or is_clipboard_excluded_from_monitor():
            self._last_clip_seq = seq
            return
        if self._is_post_region_clip_suppressed():
            self._last_clip_seq = seq
            self._last_image_seq = seq
            _log.info("skip_post_region_clipboard_image seq=%d", seq)
            return
        QTimer.singleShot(120, self._check_clipboard_image)

    def _read_clipboard_png(self) -> bytes:
        try:
            # Lock-free Win32 check first so manual plain-text Ctrl+C never triggers OleGetClipboard()
            if not clipboard_has_image_format():
                return b""
            mime = self._clipboard.mimeData()
            if not mime:
                return b""
            if self._watcher.is_internal_clipboard_busy() and mime.hasText():
                return b""
            if mime.hasImage():
                png = _qimage_to_png_bytes(self._clipboard.image())
                if png:
                    return png
            if mime.hasFormat("image/png"):
                raw = bytes(mime.data("image/png"))
                img = QImage()
                if img.loadFromData(raw, "PNG"):
                    return _qimage_to_png_bytes(img)
        except Exception:
            pass
        return b""

    def _check_clipboard_image(self) -> None:
        if not self._config.screenshot_watch_enabled:
            return
        if self._watcher.is_internal_clipboard_busy():
            return
        cur_seq = int(_GetClipboardSequenceNumber())
        if cur_seq == self._watcher.last_internal_clip_seq or is_clipboard_excluded_from_monitor():
            self._last_clip_seq = cur_seq
            return
        if self._is_post_region_clip_suppressed():
            self._last_clip_seq = cur_seq
            self._last_image_seq = cur_seq
            _log.info("skip_post_region_clipboard_image seq=%d", cur_seq)
            return
        png = self._read_clipboard_png()
        if not png:
            return
        img_hash = hashlib.md5(png).hexdigest()
        if cur_seq == self._last_image_seq:
            return
        if img_hash == self._last_image_hash and (time.monotonic() - self._icon_shown_at < 2.0):
            return
        self._last_image_seq = cur_seq
        self._last_image_hash = img_hash
        self._icon_shown_at = time.monotonic()
        _log.info("clipboard_image_detected seq=%d png_bytes=%d", cur_seq, len(png))
        self._floating_icon.show_image_near_cursor(
            png,
            auto_hide_ms=max(self._config.auto_hide_icon_ms, 5500),
        )

    def _on_outside_mouse_down(self, x: int, y: int) -> None:
        # Don't dismiss popup if user is interacting with a Qt dropdown menu (e.g. language selector)
        if QApplication.activePopupWidget() is not None:
            return
        # Record if the click lands on an active interactive screenshot overlay (e.g. Copy/Save/✓ button)
        # BEFORE the overlay processes mouse-up and writes to clipboard.
        if self._config.screenshot_watch_enabled:
            self._refresh_region_session_state(x, y)
        if self._floating_icon.isVisible():
            if self._floating_icon.current_mode in ("text", "lazy_text", "region"):
                self._floating_icon.clear_and_hide()
            elif time.monotonic() - self._icon_shown_at > 0.35:
                self._floating_icon.clear_and_hide()
        if self._popup.isVisible() and not self._popup.is_pinned:
            self._popup.close_popup()

    def _on_icon_triggered(self, text: str, anchor: QPoint, is_rich: bool) -> None:
        self._popup.translate_text(text, anchor=anchor, is_rich=is_rich)

    def _on_screenshot_region_selected(
        self, left: int, top: int, right: int, bottom: int, x: int, y: int
    ) -> None:
        if not self._config.screenshot_watch_enabled:
            return
        self._refresh_region_session_state(x, y)
        self._icon_shown_at = time.monotonic()
        _log.info("show_region_icon rect=(%d,%d,%d,%d)", left, top, right, bottom)
        self._floating_icon.show_region_near_cursor(
            left,
            top,
            right,
            bottom,
            auto_hide_ms=max(self._config.auto_hide_icon_ms, 6500),
        )

    def _on_region_icon_triggered(
        self, left: int, top: int, right: int, bottom: int, anchor: QPoint
    ) -> None:
        _log.info("region_icon_clicked rect=(%d,%d,%d,%d)", left, top, right, bottom)
        self._watcher.reset_active_shot_rect()
        self._region_session_active = False
        self._suppress_post_region_clip_until = time.monotonic() + 2.0
        cx, cy = (left + right) // 2, (top + bottom) // 2
        if is_screenshot_tool_foreground(cx, cy):
            send_escape()
            QTimer.singleShot(
                130,
                lambda: self._grab_and_translate_region(left, top, right, bottom, anchor),
            )
        else:
            QTimer.singleShot(
                50,
                lambda: self._grab_and_translate_region(left, top, right, bottom, anchor),
            )

    def _grab_and_translate_region(
        self, left: int, top: int, right: int, bottom: int, anchor: QPoint
    ) -> None:
        png = grab_rect_png(left, top, right, bottom)
        _log.info("clean_region_grabbed rect=(%d,%d,%d,%d) png_bytes=%d", left, top, right, bottom, len(png))
        if png:
            self._popup.translate_image(png, anchor=anchor)

    def _on_image_icon_triggered(self, png_bytes: bytes, anchor: QPoint) -> None:
        _log.info("image_icon_clicked png_bytes=%d", len(png_bytes))
        self._watcher.reset_active_shot_rect()
        if is_screenshot_tool_foreground():
            send_escape()
            QTimer.singleShot(80, lambda: self._popup.translate_image(png_bytes, anchor=anchor))
        else:
            self._popup.translate_image(png_bytes, anchor=anchor)

    def _translate_clipboard(self) -> None:
        png = self._read_clipboard_png()
        if png:
            self._popup.translate_image(png, anchor=QCursor.pos())
            return

        text, is_rich = get_clipboard_content()
        if not text.strip():
            self._tray.showMessage(
                "剪贴板为空",
                "当前剪贴板没有可翻译的文字或截图。",
                QSystemTrayIcon.MessageIcon.Warning,
                2500,
            )
            return
        self._popup.translate_text(text, anchor=QCursor.pos(), is_rich=is_rich)

    def _on_restart_watcher(self) -> None:
        self._watcher.restart()
        self._tray.showMessage(
            "划词监听已重启",
            "全局鼠标与键盘监听已重新挂接，现在可以正常划词翻译。",
            QSystemTrayIcon.MessageIcon.Information,
            2500,
        )

    def _trigger_bg_update_check(self) -> None:
        src = self._config.update_source.strip()
        if src:
            self._bg_updater.check_async(src)

    def _on_bg_update_found(self, info: UpdateInfo) -> None:
        self._pending_update = info
        self._about_action.setText(f"关于与更新（发现新版本 v{info.version}）…")
        _log.info("update_found current=%s latest=%s source=%s", APP_VERSION, info.version, info.source_type)

        if self._settings_dialog is not None:
            self._settings_dialog.present_update_info(info)
            return

        self._tray_msg_action = "open_about"
        self._tray.showMessage(
            f"发现新版本 v{info.version}",
            f"当前版本 v{APP_VERSION}，点击此处或托盘菜单「关于与更新」立即下载更新。",
            QSystemTrayIcon.MessageIcon.Information,
            6000,
        )

    def _on_tray_message_clicked(self) -> None:
        action = self._tray_msg_action
        self._tray_msg_action = ""
        if action == "open_about":
            self.open_settings(initial_tab=SettingsDialog.TAB_ABOUT)
        elif action == "open_model":
            self.open_settings(initial_tab=SettingsDialog.TAB_MODEL)

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.open_settings(initial_tab=SettingsDialog.TAB_GENERAL)

    def open_settings(self, initial_tab: int = SettingsDialog.TAB_GENERAL) -> None:
        if self._settings_dialog is None:
            self._settings_dialog = SettingsDialog(
                self._config,
                initial_tab=initial_tab,
                pending_update=self._pending_update,
            )
            self._settings_dialog.config_saved.connect(self._on_config_saved)
            self._settings_dialog.restart_watcher_requested.connect(self._on_restart_watcher)
            self._settings_dialog.update_ready_to_restart.connect(self._on_apply_update)
            self._settings_dialog.finished.connect(self._on_settings_closed)
            dlg_hwnd = int(self._settings_dialog.winId())
            if dlg_hwnd not in self._own_hwnds:
                self._own_hwnds.append(dlg_hwnd)
        else:
            if self._pending_update is not None:
                self._settings_dialog.present_update_info(self._pending_update)
            self._settings_dialog.select_tab(initial_tab)
        self._settings_dialog.show()
        self._settings_dialog.raise_()
        self._settings_dialog.activateWindow()

    def _on_settings_closed(self) -> None:
        if self._settings_dialog is not None:
            try:
                dlg_hwnd = int(self._settings_dialog.winId())
                if dlg_hwnd in self._own_hwnds:
                    self._own_hwnds.remove(dlg_hwnd)
            except Exception:
                pass
        self._settings_dialog = None

    def _on_config_saved(self, new_cfg: AppConfig) -> None:
        old_enabled = self._config.enabled
        old_update_src = self._config.update_source.strip()
        self._config = new_cfg
        self._watcher.set_enabled(new_cfg.enabled)
        self._watcher.set_screenshot_enabled(new_cfg.screenshot_watch_enabled)
        self._watcher.set_double_click_enabled(new_cfg.double_click_enabled)
        self._watcher.set_skip_spreadsheets(new_cfg.skip_spreadsheets)
        if not new_cfg.enabled and not new_cfg.screenshot_watch_enabled:
            self._floating_icon.clear_and_hide()
        elif new_cfg.enabled and not old_enabled:
            self._watcher.restart()
        self._popup.update_config(new_cfg)

        new_src = new_cfg.update_source.strip()
        if new_cfg.auto_check_update and new_src and new_src != old_update_src:
            QTimer.singleShot(800, self._trigger_bg_update_check)

    def _on_apply_update(self, exe_path_str: str) -> None:
        ok, err = apply_update_and_restart(Path(exe_path_str))
        if not ok:
            QMessageBox.warning(None, "无法应用更新", err)
            return
        _log.info("applying_update new_exe=%s", exe_path_str)
        self._quit()

    def _quit(self) -> None:
        self._popup.close_popup()
        self._floating_icon.clear_and_hide()
        self._watcher.stop()
        self._tray.hide()
        _release_mutex(self._mutex_handle)
        self._mutex_handle = None
        self._app.quit()


def main() -> int:
    just_updated = "--updated" in sys.argv
    mutex = _acquire_single_instance_mutex(wait_seconds=4.0 if just_updated else 0.0)
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    if mutex is None:
        box = QMessageBox()
        box.setIcon(QMessageBox.Icon.Information)
        box.setWindowTitle(APP_NAME)
        box.setText(f"{APP_NAME}已经在后台运行，请查看系统托盘图标。")
        box.addButton("确定", QMessageBox.ButtonRole.AcceptRole)
        box.exec()
        return 0

    controller = TranslatorApp(app, mutex_handle=mutex, just_updated=just_updated)
    code = app.exec()
    _release_mutex(controller._mutex_handle)
    controller._mutex_handle = None
    return code


if __name__ == "__main__":
    sys.exit(main())
