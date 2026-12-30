from __future__ import annotations

import threading
from typing import Optional

from PySide6.QtCore import QEvent, QMimeData, QObject, QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QGuiApplication, QKeyEvent, QMouseEvent, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QPushButton,
    QSizePolicy,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from config import AppConfig, TARGET_LANGUAGES
from format_utils import (
    clean_llm_markdown,
    looks_like_rich_markdown,
    markdown_to_clipboard_html,
    markdown_to_display_html,
)
from selection import _log
from translator import stream_translate, stream_translate_image
from tts import SpeechEngine


class _TranslateWorker(QObject):
    chunk_received = Signal(int, str)
    status_updated = Signal(int, str)
    finished = Signal(int)
    failed = Signal(int, str)

    def start_text(
        self,
        job_id: int,
        text: str,
        config: AppConfig,
        target_lang: str,
        cancel_event: threading.Event,
        is_rich: bool = False,
    ) -> None:
        threading.Thread(
            target=self._run_text,
            args=(job_id, text, config, target_lang, cancel_event, is_rich),
            daemon=True,
        ).start()

    def start_image(
        self,
        job_id: int,
        png_bytes: bytes,
        config: AppConfig,
        target_lang: str,
        cancel_event: threading.Event,
    ) -> None:
        threading.Thread(
            target=self._run_image,
            args=(job_id, png_bytes, config, target_lang, cancel_event),
            daemon=True,
        ).start()

    def _run_text(
        self,
        job_id: int,
        text: str,
        config: AppConfig,
        target_lang: str,
        cancel_event: threading.Event,
        is_rich: bool = False,
    ) -> None:
        try:
            for chunk in stream_translate(
                text,
                config,
                target_lang=target_lang,
                cancel_event=cancel_event,
                is_rich=is_rich,
            ):
                if cancel_event.is_set():
                    return
                self.chunk_received.emit(job_id, chunk)
            if not cancel_event.is_set():
                self.finished.emit(job_id)
        except Exception as exc:
            if not cancel_event.is_set():
                self.failed.emit(job_id, str(exc))

    def _run_image(
        self,
        job_id: int,
        png_bytes: bytes,
        config: AppConfig,
        target_lang: str,
        cancel_event: threading.Event,
    ) -> None:
        try:
            for chunk in stream_translate_image(
                png_bytes,
                config,
                target_lang=target_lang,
                cancel_event=cancel_event,
                on_status=lambda msg: self.status_updated.emit(job_id, msg),
            ):
                if cancel_event.is_set():
                    return
                self.chunk_received.emit(job_id, chunk)
            if not cancel_event.is_set():
                self.finished.emit(job_id)
        except Exception as exc:
            if not cancel_event.is_set():
                self.failed.emit(job_id, str(exc))


def _extract_translation_only(full_text: str) -> str:
    """If screenshot output contains 【译文】, extract the translation section for cleaner copy/TTS."""
    marker = "【译文】"
    if marker in full_text:
        return full_text.split(marker, 1)[1].strip()
    return full_text.strip()


class _CornerResizeGrip(QWidget):
    """Visible bottom-right diagonal grip handle for resizing the frameless popup."""

    def __init__(self, target: QWidget, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._target = target
        self._hovered = False
        self._dragging = False
        self._start_global: Optional[QPoint] = None
        self._start_geo: Optional[QRect] = None
        self.setFixedSize(20, 20)
        self.setCursor(Qt.CursorShape.SizeFDiagCursor)
        self.setToolTip("拖动自由调整窗口大小")

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        color = QColor("#D4D4D8") if (self._hovered or self._dragging) else QColor("#71717A")
        pen = QPen(color, 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        w, h = self.width(), self.height()
        # Three crisp diagonal grip lines in the bottom-right corner
        painter.drawLine(w - 4, h - 2, w - 2, h - 4)
        painter.drawLine(w - 9, h - 2, w - 2, h - 9)
        painter.drawLine(w - 14, h - 2, w - 2, h - 14)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._dragging = True
            self._start_global = event.globalPosition().toPoint()
            self._start_geo = QRect(self._target.geometry())
            self.grabMouse()
            self.update()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._dragging and self._start_global is not None and self._start_geo is not None:
            delta = event.globalPosition().toPoint() - self._start_global
            max_w = min(self._target.maximumWidth(), 3840)
            max_h = min(self._target.maximumHeight(), 2160)
            new_w = max(self._target.minimumWidth(), min(max_w, self._start_geo.width() + delta.x()))
            new_h = max(self._target.minimumHeight(), min(max_h, self._start_geo.height() + delta.y()))
            self._target.resize(new_w, new_h)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._dragging and event.button() == Qt.MouseButton.LeftButton:
            self._dragging = False
            self._start_global = None
            self._start_geo = None
            self.releaseMouse()
            self.update()
            if hasattr(self._target, "_save_popup_size"):
                self._target._save_popup_size()
            event.accept()
            return
        super().mouseReleaseEvent(event)


class TranslationPopup(QWidget):
    """Frameless floating card that streams text/screenshot translations with built-in TTS."""

    open_settings_requested = Signal()
    _tts_finished_signal = Signal()

    _RESIZE_MARGIN = 12

    def __init__(self, config: AppConfig, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._config = config
        self._mode: str = "text"  # "text" or "image"
        self._source_text: str = ""
        self._is_rich: bool = False
        self._raw_result_text: str = ""
        self._image_bytes: bytes = b""
        self._pinned = False
        self._normal_geo: Optional[QRect] = None
        self._drag_offset: Optional[QPoint] = None
        self._resize_edges: int = 0  # bitmask: 1=left, 2=right, 4=top, 8=bottom
        self._resize_start_global: Optional[QPoint] = None
        self._resize_start_geo: Optional[QRect] = None
        self._job_id = 0
        self._cancel_event: Optional[threading.Event] = None

        self._speech = SpeechEngine()
        self._speaking_target: Optional[str] = None  # "source" or "result"
        self._tts_finished_signal.connect(self._on_tts_finished)

        self._worker = _TranslateWorker(self)
        self._worker.chunk_received.connect(self._on_chunk)
        self._worker.status_updated.connect(self._on_status)
        self._worker.finished.connect(self._on_finished)
        self._worker.failed.connect(self._on_failed)

        self.setWindowFlags(
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setMouseTracking(True)
        self.setMinimumSize(300, 180)
        init_w = max(300, min(3840, int(getattr(config, "popup_width", 480) or 480)))
        init_h = max(180, min(2160, int(getattr(config, "popup_height", 340) or 340)))
        self.resize(init_w, init_h)

        self._build_ui()

    @property
    def is_pinned(self) -> bool:
        return self._pinned

    def update_config(self, config: AppConfig) -> None:
        self._config = config
        self._sync_lang_combo()
        self._refresh_model_label()

    def _refresh_model_label(self) -> None:
        if self._mode == "image":
            model_name = self._config.vision_model or self._config.model or "未配置视觉模型"
        else:
            model_name = self._config.model or "未配置模型"
        self._model_label.setText(f"{self._config.provider} · {model_name}")

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 6, 6, 6)
        outer.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)

        self._card = QFrame(self)
        self._card.setObjectName("card")
        self._card.setMouseTracking(True)
        self._card.setMinimumSize(0, 0)
        self._card.installEventFilter(self)
        outer.addWidget(self._card)

        layout = QVBoxLayout(self._card)
        layout.setContentsMargins(14, 10, 14, 10)
        layout.setSpacing(8)
        layout.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)

        # Header
        header = QHBoxLayout()
        header.setSpacing(6)

        self._title_label = QLabel("划词翻译")
        self._title_label.setObjectName("titleLabel")
        self._title_label.setMinimumWidth(0)
        self._title_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        header.addWidget(self._title_label, 1)

        self._lang_combo = QComboBox()
        self._lang_combo.setObjectName("langCombo")
        short_labels = {
            "auto": "自动(中↔英)",
            "auto_th": "自动(中↔泰)",
            "zh": "简体中文",
            "th": "泰语",
            "en": "English",
            "ja": "日本語",
            "ko": "한국어",
        }
        for code, label in TARGET_LANGUAGES:
            short = short_labels.get(code, label.split(" ")[0])
            self._lang_combo.addItem(short, code)
        self._sync_lang_combo()
        self._lang_combo.currentIndexChanged.connect(self._on_lang_changed)
        header.addWidget(self._lang_combo)

        self._pin_btn = QPushButton("📌")
        self._pin_btn.setObjectName("iconBtn")
        self._pin_btn.setCheckable(True)
        self._pin_btn.setFixedSize(26, 26)
        self._pin_btn.setToolTip("置顶固定（点击外部不关闭）")
        self._pin_btn.toggled.connect(self._on_pin_toggled)
        header.addWidget(self._pin_btn)

        self._max_btn = QPushButton("⛶")
        self._max_btn.setObjectName("iconBtn")
        self._max_btn.setFixedSize(26, 26)
        self._max_btn.setToolTip("一键铺满屏幕 / 还原大小")
        self._max_btn.clicked.connect(self._toggle_maximize)
        header.addWidget(self._max_btn)

        settings_btn = QPushButton("⚙")
        settings_btn.setObjectName("iconBtn")
        settings_btn.setFixedSize(26, 26)
        settings_btn.setToolTip("设置")
        settings_btn.clicked.connect(self.open_settings_requested.emit)
        header.addWidget(settings_btn)

        close_btn = QPushButton("✕")
        close_btn.setObjectName("iconBtn")
        close_btn.setFixedSize(26, 26)
        close_btn.setToolTip("关闭 (Esc)")
        close_btn.clicked.connect(self.close_popup)
        header.addWidget(close_btn)

        layout.addLayout(header)

        # Source preview bar (text + speaker button, OR screenshot thumbnail)
        self._source_frame = QFrame()
        self._source_frame.setObjectName("sourceFrame")
        source_row = QHBoxLayout(self._source_frame)
        source_row.setContentsMargins(8, 6, 8, 6)
        source_row.setSpacing(8)

        self._thumb_label = QLabel()
        self._thumb_label.setFixedHeight(48)
        self._thumb_label.setVisible(False)
        source_row.addWidget(self._thumb_label)

        self._source_label = QLabel()
        self._source_label.setObjectName("sourceLabel")
        self._source_label.setWordWrap(True)
        self._source_label.setMinimumWidth(0)
        self._source_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._source_label.setMaximumHeight(44)
        source_row.addWidget(self._source_label, 1)

        self._speak_source_btn = QPushButton("🔊")
        self._speak_source_btn.setObjectName("speakIconBtn")
        self._speak_source_btn.setFixedSize(28, 28)
        self._speak_source_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._speak_source_btn.setToolTip("朗读原文（单词 / 短句）")
        self._speak_source_btn.clicked.connect(self._toggle_speak_source)
        source_row.addWidget(self._speak_source_btn, alignment=Qt.AlignmentFlag.AlignTop)

        layout.addWidget(self._source_frame)

        # Result area (expands smoothly as user resizes the popup)
        self._result_edit = QTextEdit()
        self._result_edit.setObjectName("resultEdit")
        self._result_edit.setReadOnly(True)
        self._result_edit.setMinimumSize(100, 60)
        self._result_edit.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._result_edit.setTabStopDistance(28)
        layout.addWidget(self._result_edit, 1)

        # Footer
        footer = QHBoxLayout()
        footer.setSpacing(6)

        self._model_label = QLabel()
        self._model_label.setObjectName("metaLabel")
        self._model_label.setMinimumWidth(0)
        self._model_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._refresh_model_label()
        footer.addWidget(self._model_label, 1)

        self._speak_result_btn = QPushButton("🔊 朗读")
        self._speak_result_btn.setObjectName("secondaryBtn")
        self._speak_result_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._speak_result_btn.setToolTip("朗读译文")
        self._speak_result_btn.clicked.connect(self._toggle_speak_result)
        footer.addWidget(self._speak_result_btn)

        self._retry_btn = QPushButton("重译")
        self._retry_btn.setObjectName("secondaryBtn")
        self._retry_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._retry_btn.clicked.connect(self._retranslate)
        footer.addWidget(self._retry_btn)

        self._copy_btn = QPushButton("复制译文")
        self._copy_btn.setObjectName("primaryBtn")
        self._copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._copy_btn.clicked.connect(self._copy_result)
        footer.addWidget(self._copy_btn)

        self._resize_grip = _CornerResizeGrip(self, self._card)
        footer.addWidget(self._resize_grip, alignment=Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignRight)

        layout.addLayout(footer)

        self.setStyleSheet(
            """
            #card {
                background-color: #18181B;
                border: 1px solid #3F3F46;
                border-radius: 12px;
            }
            #titleLabel {
                color: #F4F4F5;
                font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
                font-size: 13px;
                font-weight: 700;
            }
            #langCombo {
                background-color: #27272A;
                color: #E4E4E7;
                border: 1px solid #3F3F46;
                border-radius: 6px;
                padding: 2px 8px;
                font-size: 12px;
                min-width: 68px;
            }
            #langCombo::drop-down {
                border: none;
            }
            #langCombo QAbstractItemView {
                background-color: #27272A;
                color: #E4E4E7;
                selection-background-color: #4F46E5;
                border: 1px solid #3F3F46;
            }
            #iconBtn {
                background-color: transparent;
                color: #A1A1AA;
                border: none;
                border-radius: 6px;
                font-size: 13px;
            }
            #iconBtn:hover {
                background-color: #27272A;
                color: #FFFFFF;
            }
            #iconBtn:checked {
                background-color: #4F46E5;
                color: #FFFFFF;
            }
            #sourceFrame {
                background-color: #27272A;
                border-radius: 8px;
            }
            #sourceLabel {
                color: #D4D4D8;
                font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
                font-size: 12px;
            }
            #speakIconBtn {
                background-color: #3F3F46;
                color: #F4F4F5;
                border: none;
                border-radius: 6px;
                font-size: 13px;
            }
            #speakIconBtn:hover {
                background-color: #4F46E5;
            }
            #resultEdit {
                background-color: #111114;
                color: #F4F4F5;
                border: 1px solid #27272A;
                border-radius: 8px;
                padding: 8px;
                font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
                font-size: 14px;
                selection-background-color: #4F46E5;
            }
            #metaLabel {
                color: #71717A;
                font-size: 11px;
            }
            #secondaryBtn {
                background-color: #27272A;
                color: #E4E4E7;
                border: 1px solid #3F3F46;
                border-radius: 6px;
                padding: 4px 10px;
                font-size: 12px;
            }
            #secondaryBtn:hover {
                background-color: #3F3F46;
            }
            #primaryBtn {
                background-color: #4F46E5;
                color: #FFFFFF;
                border: none;
                border-radius: 6px;
                padding: 4px 12px;
                font-size: 12px;
                font-weight: 600;
            }
            #primaryBtn:hover {
                background-color: #6366F1;
            }
            """
        )

    def _sync_lang_combo(self) -> None:
        self._lang_combo.blockSignals(True)
        idx = self._lang_combo.findData(self._config.target_lang)
        if idx >= 0:
            self._lang_combo.setCurrentIndex(idx)
        self._lang_combo.blockSignals(False)

    def translate_text(self, text: str, anchor: Optional[QPoint] = None, is_rich: bool = False) -> None:
        self._stop_tts()
        self._mode = "text"
        self._source_text = text.strip("\r\n")
        self._is_rich = is_rich
        self._image_bytes = b""

        self._title_label.setText("划词翻译（保真格式）" if is_rich else "划词翻译")
        self._thumb_label.setVisible(False)
        self._speak_source_btn.setVisible(True)

        preview = self._source_text.replace("\r\n", " ").replace("\n", " ").strip()
        if len(preview) > 100:
            preview = preview[:100] + "…"
        self._source_label.setText(preview)
        self._refresh_model_label()

        if anchor is not None and not (self._pinned and self.isVisible()):
            self._move_near(anchor)

        self.show()
        self.raise_()
        self.activateWindow()
        self._start_translation()

    def translate_image(self, png_bytes: bytes, anchor: Optional[QPoint] = None) -> None:
        self._stop_tts()
        self._mode = "image"
        self._source_text = ""
        self._is_rich = True
        self._image_bytes = png_bytes

        self._title_label.setText("截图翻译")
        self._speak_source_btn.setVisible(False)

        pixmap = QPixmap()
        if pixmap.loadFromData(png_bytes, "PNG"):
            scaled = pixmap.scaled(
                110,
                48,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            self._thumb_label.setPixmap(scaled)
            self._thumb_label.setVisible(True)
            self._source_label.setText(f"截图尺寸 {pixmap.width()} × {pixmap.height()} px")
        else:
            self._thumb_label.setVisible(False)
            self._source_label.setText("正在识别截图文字...")

        self._refresh_model_label()

        if anchor is not None and not (self._pinned and self.isVisible()):
            self._move_near(anchor)

        self.show()
        self.raise_()
        self.activateWindow()
        self._start_translation()

    def _move_near(self, anchor: QPoint) -> None:
        screen = QGuiApplication.screenAt(anchor) or QGuiApplication.primaryScreen()
        avail = screen.availableGeometry()

        w = min(self.width(), avail.width() - 20)
        h = min(self.height(), avail.height() - 20)
        if w != self.width() or h != self.height():
            self.resize(w, h)

        x = anchor.x()
        y = anchor.y() + 8

        if x + w > avail.right() - 10:
            x = avail.right() - w - 10
        if y + h > avail.bottom() - 10:
            y = anchor.y() - h - 12

        x = max(avail.left() + 10, min(x, avail.right() - w - 10))
        y = max(avail.top() + 10, min(y, avail.bottom() - h - 10))
        self.move(x, y)

    def _save_popup_size(self) -> None:
        try:
            self._config.popup_width = self.width()
            self._config.popup_height = self.height()
            self._config.save()
        except Exception:
            pass

    def _hit_test_edges(self, local_pos: QPoint) -> int:
        """Return edge bitmask (1=L, 2=R, 4=T, 8=B) relative to self._card geometry."""
        rect = self._card.geometry()
        m = self._RESIZE_MARGIN
        edges = 0
        if rect.left() - 6 <= local_pos.x() <= rect.left() + m:
            edges |= 1
        elif rect.right() - m <= local_pos.x() <= rect.right() + 6:
            edges |= 2
        if rect.top() - 6 <= local_pos.y() <= rect.top() + m:
            edges |= 4
        elif rect.bottom() - m <= local_pos.y() <= rect.bottom() + 6:
            edges |= 8
        return edges

    def _cursor_for_edges(self, edges: int) -> Qt.CursorShape:
        if edges in (1 | 4, 2 | 8):
            return Qt.CursorShape.SizeFDiagCursor
        if edges in (2 | 4, 1 | 8):
            return Qt.CursorShape.SizeBDiagCursor
        if edges in (1, 2):
            return Qt.CursorShape.SizeHorCursor
        if edges in (4, 8):
            return Qt.CursorShape.SizeVerCursor
        return Qt.CursorShape.ArrowCursor

    def _toggle_maximize(self) -> None:
        screen = QGuiApplication.screenAt(self.geometry().center()) or QGuiApplication.primaryScreen()
        avail = screen.availableGeometry()
        if self._normal_geo is not None:
            self.setGeometry(self._normal_geo)
            self._normal_geo = None
            self._save_popup_size()
        else:
            self._normal_geo = QRect(self.geometry())
            margin = 16
            self.setGeometry(
                avail.left() + margin,
                avail.top() + margin,
                max(300, avail.width() - margin * 2),
                max(180, avail.height() - margin * 2),
            )
            self._save_popup_size()

    def _apply_edge_resize(self, global_pos: QPoint) -> None:
        if self._resize_start_global is None or self._resize_start_geo is None:
            return
        self._normal_geo = None
        delta = global_pos - self._resize_start_global
        geo = QRect(self._resize_start_geo)
        min_w, max_w = self.minimumWidth(), min(self.maximumWidth(), 3840)
        min_h, max_h = self.minimumHeight(), min(self.maximumHeight(), 2160)

        if self._resize_edges & 2:  # Right
            geo.setWidth(max(min_w, min(max_w, self._resize_start_geo.width() + delta.x())))
        elif self._resize_edges & 1:  # Left
            new_w = max(min_w, min(max_w, self._resize_start_geo.width() - delta.x()))
            geo.setLeft(self._resize_start_geo.right() - new_w + 1)

        if self._resize_edges & 8:  # Bottom
            geo.setHeight(max(min_h, min(max_h, self._resize_start_geo.height() + delta.y())))
        elif self._resize_edges & 4:  # Top
            new_h = max(min_h, min(max_h, self._resize_start_geo.height() - delta.y()))
            geo.setTop(self._resize_start_geo.bottom() - new_h + 1)

        self.setGeometry(geo)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802
        if obj is self._card:
            etype = event.type()
            if etype == QEvent.Type.MouseMove and isinstance(event, QMouseEvent):
                local_pos = self._card.mapToParent(event.position().toPoint())
                if self._resize_edges:
                    self._apply_edge_resize(event.globalPosition().toPoint())
                    return True
                if self._drag_offset is not None and event.buttons() & Qt.MouseButton.LeftButton:
                    self.move(event.globalPosition().toPoint() - self._drag_offset)
                    return True
                edges = self._hit_test_edges(local_pos)
                self._card.setCursor(self._cursor_for_edges(edges))
            elif etype == QEvent.Type.MouseButtonPress and isinstance(event, QMouseEvent):
                if event.button() == Qt.MouseButton.LeftButton:
                    local_pos = self._card.mapToParent(event.position().toPoint())
                    edges = self._hit_test_edges(local_pos)
                    if edges:
                        self._resize_edges = edges
                        self._resize_start_global = event.globalPosition().toPoint()
                        self._resize_start_geo = QRect(self.geometry())
                        self._card.grabMouse()
                        return True
                    self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
                    return True
            elif etype == QEvent.Type.MouseButtonRelease and isinstance(event, QMouseEvent):
                if event.button() == Qt.MouseButton.LeftButton:
                    if self._resize_edges:
                        self._resize_edges = 0
                        self._resize_start_global = None
                        self._resize_start_geo = None
                        self._card.releaseMouse()
                        self._save_popup_size()
                        return True
                    if self._drag_offset is not None:
                        self._drag_offset = None
                        return True
            elif etype == QEvent.Type.Leave and not self._resize_edges:
                self._card.setCursor(Qt.CursorShape.ArrowCursor)
        return super().eventFilter(obj, event)

    def _start_translation(self) -> None:
        if self._cancel_event is not None:
            self._cancel_event.set()

        self._job_id += 1
        job_id = self._job_id
        self._cancel_event = threading.Event()
        target_lang = self._lang_combo.currentData() or self._config.target_lang

        self._raw_result_text = ""
        self._result_edit.clear()
        self._copy_btn.setText("复制译文")

        if self._mode == "image":
            self._result_edit.setPlaceholderText("正在识别截图并按原排版翻译...")
            self._worker.start_image(job_id, self._image_bytes, self._config, target_lang, self._cancel_event)
        else:
            self._result_edit.setPlaceholderText("正在调用大模型按原格式翻译...")
            self._worker.start_text(
                job_id,
                self._source_text,
                self._config,
                target_lang,
                self._cancel_event,
                is_rich=self._is_rich,
            )

    def _on_status(self, job_id: int, message: str) -> None:
        if job_id != self._job_id or self._raw_result_text:
            return
        self._result_edit.setPlaceholderText(message)

    def _on_chunk(self, job_id: int, chunk: str) -> None:
        if job_id != self._job_id:
            return
        self._raw_result_text += chunk
        cursor = self._result_edit.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        cursor.insertText(chunk)
        self._result_edit.setTextCursor(cursor)
        self._result_edit.ensureCursorVisible()

    def _on_finished(self, job_id: int) -> None:
        if job_id != self._job_id:
            return
        raw = self._raw_result_text.strip("\r\n")
        if not raw.strip():
            self._result_edit.setPlainText("（模型未返回内容）")
            return
        cleaned = clean_llm_markdown(raw)
        if (self._mode == "image" or self._is_rich) and looks_like_rich_markdown(cleaned):
            self._result_edit.setHtml(markdown_to_display_html(cleaned))
        elif cleaned != raw:
            self._result_edit.setPlainText(cleaned)

    def _on_failed(self, job_id: int, message: str) -> None:
        if job_id != self._job_id:
            return
        self._raw_result_text = ""
        _log.warning("translate_failed mode=%s err=%s", self._mode, message.replace("\n", " "))
        self._result_edit.setPlainText(f"翻译失败：\n{message}")

    def _on_lang_changed(self) -> None:
        if self.isVisible() and (self._source_text or self._image_bytes):
            self._start_translation()

    def _on_pin_toggled(self, checked: bool) -> None:
        self._pinned = checked

    def _retranslate(self) -> None:
        if self._source_text or self._image_bytes:
            self._start_translation()

    def _copy_result(self) -> None:
        raw = clean_llm_markdown(self._raw_result_text.strip("\r\n"))
        plain = self._result_edit.toPlainText().strip("\r\n")
        if not raw.strip() and not plain.strip():
            return

        if (self._mode == "image" or self._is_rich) and looks_like_rich_markdown(raw):
            body_md = _extract_translation_only(raw) if "【译文】" in raw else raw
            mime = QMimeData()
            mime.setHtml(markdown_to_clipboard_html(body_md))
            mime.setText(plain or body_md)
            QApplication.clipboard().setMimeData(mime)
        else:
            text = _extract_translation_only(raw or plain) if "【译文】" in (raw or plain) else (raw or plain)
            QApplication.clipboard().setText(text)

        self._copy_btn.setText("已复制 ✓")
        QTimer.singleShot(1500, lambda: self._copy_btn.setText("复制译文"))

    # --- TTS controls ---
    def _stop_tts(self) -> None:
        self._speech.stop()
        self._speaking_target = None
        self._speak_source_btn.setText("🔊")
        self._speak_result_btn.setText("🔊 朗读")

    def _on_tts_finished(self) -> None:
        self._speaking_target = None
        self._speak_source_btn.setText("🔊")
        self._speak_result_btn.setText("🔊 朗读")

    def _toggle_speak_source(self) -> None:
        if self._speaking_target == "source":
            self._stop_tts()
            return
        if not self._source_text:
            return
        self._stop_tts()
        self._speaking_target = "source"
        self._speak_source_btn.setText("⏹")
        self._speech.speak(self._source_text, on_finished=self._tts_finished_signal.emit)

    def _toggle_speak_result(self) -> None:
        if self._speaking_target == "result":
            self._stop_tts()
            return
        raw = self._result_edit.toPlainText().strip()
        if not raw:
            return
        text = _extract_translation_only(raw) if self._mode == "image" else raw
        self._stop_tts()
        self._speaking_target = "result"
        self._speak_result_btn.setText("⏹ 停止")
        self._speech.speak(text, on_finished=self._tts_finished_signal.emit)

    def close_popup(self) -> None:
        self._stop_tts()
        if self._cancel_event is not None:
            self._cancel_event.set()
        self.hide()

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if event.key() == Qt.Key.Key_Escape:
            self.close_popup()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            edges = self._hit_test_edges(event.position().toPoint())
            if edges:
                self._resize_edges = edges
                self._resize_start_global = event.globalPosition().toPoint()
                self._resize_start_geo = QRect(self.geometry())
                return
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._resize_edges:
            self._apply_edge_resize(event.globalPosition().toPoint())
            return
        if self._drag_offset is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            return
        edges = self._hit_test_edges(event.position().toPoint())
        self.setCursor(self._cursor_for_edges(edges))
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._resize_edges and event.button() == Qt.MouseButton.LeftButton:
            self._resize_edges = 0
            self._resize_start_global = None
            self._resize_start_geo = None
            self._save_popup_size()
            return
        self._drag_offset = None
        super().mouseReleaseEvent(event)
