"""大图预览窗口（空格 / 双击触发）。

Clipdiary 的 F8 预览是独立弹窗，看完要手动关。这里做成
无边框、Esc 即关、滚轮缩放、拖拽移动，看完直接回车粘贴。
"""
from __future__ import annotations

import json

from PySide6.QtCore import QPoint, QRect, Qt, Signal
from PySide6.QtGui import QFont, QGuiApplication, QPainter, QPixmap
from PySide6.QtWidgets import QLabel, QPlainTextEdit, QVBoxLayout, QWidget

from ..db import KIND_FILES, KIND_IMAGE, Item
from ..storage import abs_path


class PreviewWindow(QWidget):
    """无边框预览窗。图片显示图，文本显示文，文件显示清单。"""

    closed = Signal()

    def __init__(self, parent=None):
        super().__init__(None)
        self.setWindowFlags(
            Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WA_DeleteOnClose, False)
        self.setStyleSheet("background:#1E1E1E;")

        self._label = QLabel(self)
        self._label.setAlignment(Qt.AlignCenter)
        self._label.setStyleSheet("color:#DDD; background:transparent;")

        self._text = QPlainTextEdit(self)
        self._text.setReadOnly(True)
        self._text.setFont(QFont("Consolas", 11))
        self._text.setStyleSheet(
            "QPlainTextEdit{background:#1E1E1E;color:#E6E6E6;border:none;padding:10px;}"
        )
        self._text.hide()

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self._label)
        lay.addWidget(self._text)

        self._pix: QPixmap | None = None
        self._zoom = 1.0
        self._drag: QPoint | None = None
        self._item: Item | None = None

    # ------------------------------------------------------------ 展示
    def show_item(self, item: Item) -> None:
        self._item = item
        self._zoom = 1.0
        if item.kind == KIND_IMAGE and item.img_path:
            path = abs_path(item.img_path)
            pm = QPixmap(str(path)) if path.exists() else QPixmap()
            if not pm.isNull():
                self._pix = pm
                self._text.hide()
                self._label.show()
                self._fit_to_screen()
                self.show()
                self.raise_()
                self.activateWindow()
                return
        # 文本 / 文件
        self._pix = None
        self._label.hide()
        self._text.show()
        if item.kind == KIND_FILES:
            try:
                files = json.loads(item.content or "[]")
            except Exception:
                files = []
            body = "\n".join(files)
        else:
            body = item.content
        header = f"{item.title}\n{item.subtitle()}\n{'─' * 40}\n"
        self._text.setPlainText(header + body)
        self._resize_text()
        self.show()
        self.raise_()
        self.activateWindow()

    def _screen_rect(self) -> QRect:
        scr = QGuiApplication.screenAt(self.cursor().pos()) or QGuiApplication.primaryScreen()
        return scr.availableGeometry()

    def _fit_to_screen(self) -> None:
        if self._pix is None:
            return
        scr = self._screen_rect()
        max_w = int(scr.width() * 0.82)
        max_h = int(scr.height() * 0.82)
        w, h = self._pix.width(), self._pix.height()
        if w > max_w or h > max_h:
            pm = self._pix.scaled(max_w, max_h, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        else:
            pm = self._pix
        self._label.setPixmap(pm)
        self.resize(pm.width() + 2, pm.height() + 2)
        self._center_on_cursor()

    def _resize_text(self) -> None:
        scr = self._screen_rect()
        w = min(760, int(scr.width() * 0.6))
        h = min(560, int(scr.height() * 0.6))
        self.resize(w, h)
        self._center_on_cursor()

    def _center_on_cursor(self) -> None:
        scr = self._screen_rect()
        cx, cy = self.cursor().pos().x(), self.cursor().pos().y()
        x = cx - self.width() // 2
        y = cy - self.height() // 2
        x = max(scr.left(), min(x, scr.right() - self.width()))
        y = max(scr.top(), min(y, scr.bottom() - self.height()))
        self.move(x, y)

    # ------------------------------------------------------------ 交互
    def keyPressEvent(self, e) -> None:
        if e.key() in (Qt.Key_Escape, Qt.Key_Return, Qt.Key_Enter):
            self.hide()
            self.closed.emit()
        elif e.key() in (Qt.Key_Plus, Qt.Key_Equal):
            self._apply_zoom(1.2)
        elif e.key() == Qt.Key_Minus:
            self._apply_zoom(1 / 1.2)
        elif e.key() == Qt.Key_0:
            self._fit_to_screen()
        else:
            super().keyPressEvent(e)

    def wheelEvent(self, e) -> None:
        if self._pix is None:
            return
        self._apply_zoom(1.15 if e.angleDelta().y() > 0 else 1 / 1.15)

    def _apply_zoom(self, factor: float) -> None:
        if self._pix is None:
            return
        self._zoom = max(0.15, min(6.0, self._zoom * factor))
        scr = self._screen_rect()
        w = int(self._pix.width() * self._zoom)
        h = int(self._pix.height() * self._zoom)
        w = min(w, scr.width() * 4)
        h = min(h, scr.height() * 4)
        pm = self._pix.scaled(w, h, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self._label.setPixmap(pm)
        self.resize(pm.width() + 2, pm.height() + 2)

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.LeftButton:
            self._drag = e.globalPosition().toPoint()
        elif e.button() == Qt.RightButton:
            self.hide()

    def mouseMoveEvent(self, e) -> None:
        if self._drag is not None:
            delta = e.globalPosition().toPoint() - self._drag
            self.move(self.pos() + delta)
            self._drag = e.globalPosition().toPoint()

    def mouseReleaseEvent(self, e) -> None:
        self._drag = None

    def focusOutEvent(self, e) -> None:
        super().focusOutEvent(e)

    def hideEvent(self, e) -> None:
        super().hideEvent(e)
        # 大图原尺寸动辄几十兆，窗口关了就放掉，
        # 常驻程序不能把上次看过的大图一直揣在内存里
        self._pix = None
        self._item = None
        self._zoom = 1.0
        self._label.clear()
        self._text.clear()
