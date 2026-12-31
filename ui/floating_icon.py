from __future__ import annotations

from typing import Callable, Optional

import win32con
import win32gui
from PySide6.QtCore import QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QCursor, QGuiApplication
from PySide6.QtWidgets import QPushButton, QWidget

_SWP_TOPMOST_FLAGS = (
    win32con.SWP_NOMOVE
    | win32con.SWP_NOSIZE
    | win32con.SWP_NOACTIVATE
    | win32con.SWP_SHOWWINDOW
)

_TEXT_BTN_STYLE = """
QPushButton {
    background-color: #4F46E5;
    color: #FFFFFF;
    border: 1.5px solid #818CF8;
    border-radius: 17px;
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 14px;
    font-weight: 700;
}
QPushButton:hover {
    background-color: #6366F1;
    border-color: #A5B4FC;
}
QPushButton:pressed {
    background-color: #4338CA;
}
"""

_IMAGE_BTN_STYLE = """
QPushButton {
    background-color: #0D9488;
    color: #FFFFFF;
    border: 1.5px solid #2DD4BF;
    border-radius: 16px;
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 12px;
    font-weight: 700;
}
QPushButton:hover {
    background-color: #14B8A6;
    border-color: #5EEAD4;
}
QPushButton:pressed {
    background-color: #0F766E;
}
"""


class FloatingIcon(QWidget):
    """Non-activating floating translate button shown near the cursor for text or screenshots."""

    triggered = Signal(str, QPoint, bool)
    lazy_triggered = Signal(int, QPoint)
    image_triggered = Signal(bytes, QPoint)
    region_triggered = Signal(int, int, int, int, QPoint)

    def __init__(
        self,
        is_screenshot_active: Optional[Callable[[int, int], bool]] = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._is_screenshot_active = is_screenshot_active
        self._mode: str = "text"
        self._selected_text: str = ""
        self._is_rich: bool = False
        self._lazy_target_hwnd: int = 0
        self._image_bytes: bytes = b""
        self._region_rect: tuple[int, int, int, int] | None = None

        self.setWindowFlags(
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFixedSize(38, 38)

        self._btn = QPushButton("译", self)
        self._btn.setGeometry(2, 2, 34, 34)
        self._btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._btn.setStyleSheet(_TEXT_BTN_STYLE)
        self._btn.clicked.connect(self._on_clicked)

        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self.hide)

        # Keep "图译" floating above Snipaste / WXWork / WeChat annotation toolbars & magnifier while visible
        self._topmost_timer = QTimer(self)
        self._topmost_timer.setInterval(100)
        self._topmost_timer.timeout.connect(self._assert_topmost)

    @property
    def current_mode(self) -> str:
        return self._mode

    def clear_and_hide(self) -> None:
        self._hide_timer.stop()
        self._topmost_timer.stop()
        self._selected_text = ""
        self._lazy_target_hwnd = 0
        self._image_bytes = b""
        self._region_rect = None
        self.hide()

    def show_near_cursor(self, text: str, auto_hide_ms: int = 4500, is_rich: bool = False) -> None:
        self._mode = "text"
        self._selected_text = text
        self._is_rich = is_rich
        self._lazy_target_hwnd = 0
        self._image_bytes = b""
        self._region_rect = None

        self.setFixedSize(38, 38)
        self._btn.setGeometry(2, 2, 34, 34)
        self._btn.setText("译")
        self._btn.setToolTip("点击翻译选中文本")
        self._btn.setStyleSheet(_TEXT_BTN_STYLE)

        self._position_and_show(auto_hide_ms)

    def show_lazy_near_cursor(self, target_hwnd: int, auto_hide_ms: int = 3600) -> None:
        """Show '译' without sending Ctrl+C first (used in online docs/spreadsheets so editing
        never triggers a stuck copy border; Ctrl+C runs ONLY if the user clicks '译')."""
        self._mode = "lazy_text"
        self._selected_text = ""
        self._is_rich = False
        self._lazy_target_hwnd = int(target_hwnd)
        self._image_bytes = b""
        self._region_rect = None

        self.setFixedSize(38, 38)
        self._btn.setGeometry(2, 2, 34, 34)
        self._btn.setText("译")
        self._btn.setToolTip("点击复制并翻译当前选中内容（按需取词，不留复制虚线框）")
        self._btn.setStyleSheet(_TEXT_BTN_STYLE)

        self._position_and_show(auto_hide_ms)

    def show_image_near_cursor(self, png_bytes: bytes, auto_hide_ms: int = 5500) -> None:
        self._mode = "image"
        self._selected_text = ""
        self._image_bytes = png_bytes
        self._region_rect = None

        self.setFixedSize(58, 36)
        self._btn.setGeometry(2, 2, 54, 32)
        self._btn.setText("图译")
        self._btn.setToolTip("检测到新截图，点击识别并翻译")
        self._btn.setStyleSheet(_IMAGE_BTN_STYLE)

        self._position_and_show(auto_hide_ms)

    def show_region_near_cursor(
        self, left: int, top: int, right: int, bottom: int, auto_hide_ms: int = 6000
    ) -> None:
        self._mode = "region"
        self._selected_text = ""
        self._image_bytes = b""
        self._region_rect = (left, top, right, bottom)

        self.setFixedSize(58, 36)
        self._btn.setGeometry(2, 2, 54, 32)
        self._btn.setText("图译")
        self._btn.setToolTip("点击退出截图遮罩并翻译选区（自动排除放大镜与工具栏）")
        self._btn.setStyleSheet(_IMAGE_BTN_STYLE)

        self._position_and_show(auto_hide_ms)

    def _assert_topmost(self) -> None:
        if not self.isVisible():
            self._topmost_timer.stop()
            return
        # In "region" mode, auto-hide immediately as soon as the screenshot overlay closes (Esc / right-click / X)
        if self._mode == "region" and self._region_rect and self._is_screenshot_active is not None:
            l, t, r, b = self._region_rect
            cx, cy = (l + r) // 2, (t + b) // 2
            try:
                if not self._is_screenshot_active(cx, cy):
                    self._hide_timer.stop()
                    self._topmost_timer.stop()
                    self.hide()
                    return
            except Exception:
                pass
        try:
            hwnd = int(self.winId())
            # Use win32gui.SetWindowPos so 64-bit HWND_TOPMOST (-1) is passed properly
            # (untyped ctypes.windll.user32.SetWindowPos failed with ERROR_INVALID_WINDOW_HANDLE 1400 on x64!)
            win32gui.SetWindowPos(hwnd, win32con.HWND_TOPMOST, 0, 0, 0, 0, _SWP_TOPMOST_FLAGS)
        except Exception:
            pass

    def _position_and_show(self, auto_hide_ms: int) -> None:
        cursor_pos = QCursor.pos()
        screen = QGuiApplication.screenAt(cursor_pos) or QGuiApplication.primaryScreen()
        avail = screen.availableGeometry()

        target_x = cursor_pos.x() + 14
        if self._mode in ("image", "region"):
            # Place "图译" cleanly above-right of cursor so it avoids Snipaste's bottom toolbar
            target_y = cursor_pos.y() - self.height() - 16
            if target_y < avail.top() + 6:
                target_y = cursor_pos.y() + 16
        else:
            target_y = cursor_pos.y() + 14

        if target_x + self.width() > avail.right() - 6:
            target_x = cursor_pos.x() - self.width() - 14
        if target_y + self.height() > avail.bottom() - 6:
            target_y = cursor_pos.y() - self.height() - 14

        target_x = max(avail.left() + 6, min(target_x, avail.right() - self.width() - 6))
        target_y = max(avail.top() + 6, min(target_y, avail.bottom() - self.height() - 6))

        self.move(target_x, target_y)
        self.show()
        self.raise_()
        self._assert_topmost()
        if self._mode in ("image", "region"):
            # Re-assert topmost right after Snipaste/WeChat finishes WM_LBUTTONUP (35ms) and periodically
            QTimer.singleShot(35, self._assert_topmost)
            QTimer.singleShot(90, self._assert_topmost)
            self._topmost_timer.start()
        else:
            self._topmost_timer.stop()

        if auto_hide_ms > 0:
            self._hide_timer.start(auto_hide_ms)

    def hideEvent(self, event) -> None:  # noqa: N802
        self._topmost_timer.stop()
        super().hideEvent(event)

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hide_timer.stop()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hide_timer.start(2500)
        super().leaveEvent(event)

    def _on_clicked(self) -> None:
        self._hide_timer.stop()
        anchor = QPoint(self.x(), self.y())
        mode = self._mode
        text = self._selected_text
        is_rich = self._is_rich
        lazy_hwnd = self._lazy_target_hwnd
        img = self._image_bytes
        region = self._region_rect
        self.hide()

        if mode == "region" and region:
            l, t, r, b = region
            self.region_triggered.emit(l, t, r, b, anchor)
        elif mode == "image" and img:
            self.image_triggered.emit(img, anchor)
        elif mode == "lazy_text" and lazy_hwnd:
            self.lazy_triggered.emit(lazy_hwnd, anchor)
        elif text:
            self.triggered.emit(text, anchor, is_rich)
