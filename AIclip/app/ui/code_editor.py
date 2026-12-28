"""Code editor with line numbers and Python highlighting."""
from __future__ import annotations

import re

from PySide6.QtCore import QRect, QSize, Qt
from PySide6.QtGui import (
    QColor, QFont, QFontDatabase, QPainter, QSyntaxHighlighter, QTextCharFormat,
)
from PySide6.QtWidgets import QPlainTextEdit, QWidget


class PythonHighlighter(QSyntaxHighlighter):
    def __init__(self, doc):
        super().__init__(doc)
        self.rules = []

        kw = QTextCharFormat()
        kw.setForeground(QColor("#0000C0"))
        kw.setFontWeight(QFont.Bold)
        words = ("and as assert break class continue def del elif else except finally "
                 "for from global if import in is lambda nonlocal not or pass raise "
                 "return try while with yield True False None")
        self.rules.append((re.compile(r"\b(?:%s)\b" % words.replace(" ", "|")), kw))

        st = QTextCharFormat()
        st.setForeground(QColor("#A31515"))
        self.rules.append((re.compile(r'"[^"\n]*"|\'[^\'\n]*\''), st))

        cm = QTextCharFormat()
        cm.setForeground(QColor("#008000"))
        self.rules.append((re.compile(r"#.*"), cm))

        num = QTextCharFormat()
        num.setForeground(QColor("#098658"))
        self.rules.append((re.compile(r"\b\d+(?:\.\d+)?\b"), num))

    def highlightBlock(self, text: str) -> None:
        for rx, fmt in self.rules:
            for m in rx.finditer(text):
                self.setFormat(m.start(), m.end() - m.start(), fmt)


class _LineNumberArea(QWidget):
    def __init__(self, edit):
        super().__init__(edit)
        self._edit = edit

    def sizeHint(self):
        return QSize(self._edit.line_area_width(), 0)

    def paintEvent(self, event):
        self._edit.paint_line_area(event)


class PythonCodeEdit(QPlainTextEdit):
    def __init__(self, text: str = "", parent=None):
        super().__init__(parent)
        f = QFontDatabase.systemFont(QFontDatabase.FixedFont)
        f.setPointSize(10)
        self.setFont(f)
        self.setTabStopDistance(f.pointSizeF() * 4 * 1.6)
        self.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.highlighter = PythonHighlighter(self.document())
        self._gutter = _LineNumberArea(self)
        self.blockCountChanged.connect(self._update_margins)
        self.updateRequest.connect(self._on_update_request)
        self.verticalScrollBar().valueChanged.connect(self._gutter.update)
        self._update_margins()
        if text:
            self.setPlainText(text)

    def line_area_width(self) -> int:
        digits = max(2, len(str(max(1, self.blockCount()))))
        return 10 + self.fontMetrics().horizontalAdvance("9") * digits

    def _update_margins(self, _count: int = 0) -> None:
        w = self.line_area_width()
        self.setViewportMargins(w, 0, 0, 0)
        cr = self.contentsRect()
        self._gutter.setGeometry(QRect(cr.left(), cr.top(), w, cr.height()))

    def _on_update_request(self, rect, dy: int) -> None:
        if dy:
            self._gutter.scroll(0, dy)
        else:
            self._gutter.update(0, rect.y(), self._gutter.width(), rect.height())
        if rect.contains(self.viewport().rect()):
            self._update_margins()

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self._update_margins()

    def paint_line_area(self, event) -> None:
        p = QPainter(self._gutter)
        p.fillRect(event.rect(), QColor("#F5F6F8"))
        p.setPen(QColor("#8A94A0"))
        block = self.firstVisibleBlock()
        num = block.blockNumber()
        top = int(self.blockBoundingGeometry(block).translated(self.contentOffset()).top())
        bottom = top + int(self.blockBoundingRect(block).height())
        fm_h = self.fontMetrics().height()
        while block.isValid() and top <= event.rect().bottom():
            if block.isVisible() and bottom >= event.rect().top():
                p.drawText(0, top, self._gutter.width() - 6, fm_h,
                           Qt.AlignRight, str(num + 1))
            block = block.next()
            top = bottom
            bottom = top + int(self.blockBoundingRect(block).height())
            num += 1
