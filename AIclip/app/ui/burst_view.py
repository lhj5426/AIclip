"""大爆炸选词面板。

自绘词块（不用一堆 QPushButton）：几百上千个词块也能秒开、滚动不卡。
用法对齐锤子 Big Bang：
  单击词块 = 选中/取消
  Shift + 单击 = 选一段
  双击词块 = 拆成单字（二次爆炸）
底部实时显示拼出来的内容，点「确定」就复制 + 存进历史。
"""
from __future__ import annotations

import logging

from PySide6.QtCore import QRect, Qt, Signal
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPainter, QPen, QTextCursor
from PySide6.QtWidgets import (
    QButtonGroup, QDialog, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton,
    QScrollArea, QSplitter, QVBoxLayout, QWidget,
)

from ..burst import split_words

MIN_FONT_PX, MAX_FONT_PX = 6, 200     # 字号范围：4K 100% 下也能放到很大


class ZoomTextEdit(QPlainTextEdit):
    """可编辑文本框，支持 Ctrl+滚轮调字号（字号不能写在样式表里，否则盖掉 setFont）。"""

    zoomed = Signal(int)

    def __init__(self, font_px: int = 11, parent=None):
        super().__init__(parent)
        self._font_px = max(MIN_FONT_PX, min(MAX_FONT_PX, int(font_px)))
        self._apply_font()

    def _apply_font(self) -> None:
        f = QFont("Microsoft YaHei UI")
        f.setPointSize(self._font_px)
        self.setFont(f)

    def set_font_size(self, px: int) -> None:
        self._font_px = max(MIN_FONT_PX, min(MAX_FONT_PX, int(px)))
        self._apply_font()

    def wheelEvent(self, e) -> None:
        if e.modifiers() & Qt.ControlModifier:
            step = 1 if e.angleDelta().y() > 0 else -1
            # 字号小时一次 1pt，字大了按 10% 跳，不然从 11 调到 200 得滚两百下
            jump = max(1, int(round(self._font_px * 0.1)))
            new = max(MIN_FONT_PX, min(MAX_FONT_PX, self._font_px + step * jump))
            if new != self._font_px:
                self.set_font_size(new)
                self.zoomed.emit(new)
            e.accept()
            return
        super().wheelEvent(e)


GAP_X, GAP_Y = 4, 4
PAD_X, PAD_Y = 7, 3
FONT_PX = 11


class TokenCanvas(QWidget):
    """词块画布：负责布局、绘制、点选命中。"""

    changed = Signal()
    zoomed = Signal(int)         # Ctrl+滚轮换了字号，把新字号发出去
    toggled = Signal(str, bool)  # 单点了某个词块：(词块文本, 是不是刚选中)

    def __init__(self, tokens: list[str], font_px: int = FONT_PX, parent=None):
        super().__init__(parent)
        self.tokens = list(tokens)
        self.selected = [False] * len(self.tokens)
        self._rects: list[QRect] = []
        self._anchor = -1
        self._drag_anchor = -1
        self._drag_target = True
        self._drag_before: list[bool] = []
        self._min_h = 0
        self.set_font_size(font_px)
        self.setCursor(Qt.PointingHandCursor)
        self._layout_words()

    def set_font_size(self, px: int) -> None:
        self._font_px = max(MIN_FONT_PX, min(MAX_FONT_PX, int(px)))
        f = QFont("Microsoft YaHei UI")
        f.setPointSize(self._font_px)
        self.setFont(f)
        if self._rects:
            self._layout_words()
            self.update()

    def wheelEvent(self, e) -> None:
        """Ctrl+滚轮调字号；不按 Ctrl 就交给外层滚动区滚动。"""
        if e.modifiers() & Qt.ControlModifier:
            step = 1 if e.angleDelta().y() > 0 else -1
            # 字号小时一次 1pt，字大了按 10% 跳，不然从 11 调到 200 得滚两百下
            jump = max(1, int(round(self._font_px * 0.1)))
            new = max(MIN_FONT_PX, min(MAX_FONT_PX, self._font_px + step * jump))
            if new != self._font_px:
                self.set_font_size(new)
                self.zoomed.emit(new)
            e.accept()
            return
        e.ignore()

    # ---------------------------------------------------------------- 布局
    def _shown(self, token: str) -> str:
        """空白块要有可见的形：换行画成 ⏎，空格画成细点。"""
        if token == "\n":
            return "⏎"
        if token.strip() == "":
            return "·" * max(1, min(len(token), 4))
        return token

    def _layout_words(self) -> None:
        fm = self.fontMetrics()
        row_h = fm.height() + PAD_Y * 2
        width = max(240, self.width())
        x, y = PAD_X, PAD_Y
        rects: list[QRect] = []
        for token in self.tokens:
            tw = fm.horizontalAdvance(self._shown(token)) + PAD_X * 2
            if x > PAD_X and x + tw > width - PAD_X:
                x = PAD_X
                y += row_h + GAP_Y
            rects.append(QRect(x, y, tw, row_h))
            x += tw + GAP_X
        self._rects = rects
        need = y + row_h + PAD_Y
        if need != self._min_h:
            self._min_h = need
            self.setMinimumHeight(need)

    def set_tokens(self, tokens: list[str]) -> None:
        """换一批词块（切换「按词 / 按单字」时用），选择状态一起清掉。"""
        self.tokens = list(tokens)
        self.selected = [False] * len(self.tokens)
        self._anchor = -1
        self._layout_words()
        self.update()
        self.changed.emit()

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self._layout_words()

    # ---------------------------------------------------------------- 绘制
    def paintEvent(self, e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        vis = e.rect()
        p.setBrush(QColor("#EFF3F7"))
        for i, r in enumerate(self._rects):
            if not r.intersects(vis):
                continue
            if self.selected[i]:
                p.setBrush(QColor("#5B9BD5"))
                p.setPen(Qt.NoPen)
            else:
                p.setBrush(QColor("#EFF3F7"))
                p.setPen(QPen(QColor("#D8E0E8"), 1))
            p.drawRoundedRect(r, 3, 3)
            p.setPen(QColor("#FFFFFF") if self.selected[i] else QColor("#1A1A1A"))
            p.drawText(r, Qt.AlignCenter, self._shown(self.tokens[i]))

    # ---------------------------------------------------------------- 交互
    def _hit(self, pos) -> int:
        for i, r in enumerate(self._rects):
            if r.contains(pos):
                return i
        return -1

    def mousePressEvent(self, e) -> None:
        if e.button() != Qt.LeftButton:
            return
        idx = self._hit(e.position().toPoint())
        if idx < 0:
            return
        if (e.modifiers() & Qt.ShiftModifier) and self._anchor >= 0:
            self._drag_before = self.selected[:]
            self._apply_range(self._anchor, idx, True)
            added = self._added_text(self._anchor, idx)
            self.update()
            if added:
                self.toggled.emit(added, True)
            self.changed.emit()
            return
        # 按下开始一次拖动：先记住范围，松手时统一把新选的词插进文本框
        # （拖动过程中每移动一格都插的话会插成一堆重复词）
        self._drag_anchor = idx
        self._drag_target = not self.selected[idx]
        self._drag_before = self.selected[:]
        self._anchor = idx
        self.selected[idx] = self._drag_target
        self.update()

    def mouseMoveEvent(self, e) -> None:
        if self._drag_anchor < 0 or not (e.buttons() & Qt.LeftButton):
            return
        idx = self._hit(e.position().toPoint())
        if idx < 0:
            return
        self._apply_range(self._drag_anchor, idx, self._drag_target)
        self.update()

    def mouseReleaseEvent(self, e) -> None:
        if e.button() != Qt.LeftButton or self._drag_anchor < 0:
            return
        a = self._drag_anchor
        self._drag_anchor = -1
        added = "".join(t for i, t in enumerate(self.tokens)
                        if self.selected[i] and not self._drag_before[i])
        removed = "".join(t for i, t in enumerate(self.tokens)
                          if self._drag_before[i] and not self.selected[i])
        self.update()
        if self._drag_target and added:
            self.toggled.emit(added, True)
        elif (not self._drag_target) and removed:
            self.toggled.emit(removed, False)
        self.changed.emit()
        self._anchor = a

    def _apply_range(self, i1: int, i2: int, state: bool) -> None:
        a, b = sorted((i1, i2))
        for i in range(a, b + 1):
            self.selected[i] = state

    def _added_text(self, i1: int, i2: int) -> str:
        """这一段里相对按下之前「新选中」的词，按原文顺序拼起来。"""
        a, b = sorted((i1, i2))
        return "".join(self.tokens[i] for i in range(a, b + 1)
                       if self.selected[i] and not self._drag_before[i])

    def mouseDoubleClickEvent(self, e) -> None:
        """二次爆炸：把一个词拆成单字。"""
        idx = self._hit(e.position().toPoint())
        if idx < 0:
            return
        token = self.tokens[idx]
        if len(token) < 2 or token.strip() == "":
            return
        chars = list(token)
        was = self.selected[idx]
        self.tokens[idx:idx + 1] = chars
        self.selected[idx:idx + 1] = [was] * len(chars)
        self._layout_words()
        self.update()
        self.changed.emit()

    # ---------------------------------------------------------------- 结果
    def text(self) -> str:
        return "".join(t for i, t in enumerate(self.tokens) if self.selected[i])

    def clear(self) -> None:
        self.selected = [False] * len(self.tokens)
        self._anchor = -1
        self.update()
        self.changed.emit()


class BurstDialog(QDialog):
    """选词对话框。确定后 result_text 就是拼出来的内容。

    「复制」只写剪贴板、窗口不关，方便接着改；「确定」才收摊。
    """

    copy_requested = Signal(str)

    def __init__(self, text: str, cfg=None, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.setWindowTitle("大爆炸")
        # QDialog 默认只有关闭按钮，加上最小化（和最大化），不然只能关掉重开
        self.setWindowFlag(Qt.WindowMinimizeButtonHint, True)
        self.setWindowFlag(Qt.WindowMaximizeButtonHint, True)
        self.resize(720, 560)
        self._restore_geometry()
        self.setStyleSheet("background:#FFFFFF;")
        self.result_text = ""
        # 嵌入到悬浮窗里当普通控件用时置 True：确定/取消不再把自己藏起来
        self.embedded = False

        tokens = split_words(text)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 10, 10, 8)
        lay.setSpacing(6)

        head_row = QHBoxLayout()
        head_row.setSpacing(6)
        head = QLabel("单击选词 · Shift+单击选一段 · 双击拆单字 · Ctrl+滚轮调字号")
        head.setStyleSheet("color:#6A7A8A;font-size:9pt;")
        head_row.addWidget(head, 1)

        # 模式切换：按词炸 / 按单字炸
        self._text = text
        seg_style = (
            "QPushButton{padding:3px 12px;border:1px solid #C8C8C8;background:#FFF;"
            "border-radius:3px;color:#444;}"
            "QPushButton:checked{background:#5B9BD5;color:#FFF;border-color:#4A8AC4;}"
            "QPushButton:hover:!checked{background:#EEF4FB;border-color:#5B9BD5;}"
        )
        self.btn_word = QPushButton("按词")
        self.btn_char = QPushButton("按单字")
        for b in (self.btn_word, self.btn_char):
            b.setCheckable(True)
            b.setStyleSheet(seg_style)
            head_row.addWidget(b)
        self.btn_word.setChecked(True)
        # 反向模式：正向是「选中的留下」，反向是「选中的删掉」
        self.btn_reverse = QPushButton("反向")
        self.btn_reverse.setCheckable(True)
        self.btn_reverse.setToolTip("反向模式：点词块等于把词块从文本里删掉（选中 = 删除）")
        self.btn_reverse.setStyleSheet(seg_style)
        head_row.addWidget(self.btn_reverse)
        group = QButtonGroup(self)
        group.setExclusive(True)
        group.addButton(self.btn_word)
        group.addButton(self.btn_char)
        self.btn_word.clicked.connect(lambda: self._set_mode(False))
        self.btn_char.clicked.connect(lambda: self._set_mode(True))
        self.btn_reverse.toggled.connect(self._set_reverse)
        lay.addLayout(head_row)

        try:
            font_px = int((self.cfg or {}).get("burst_font_size", FONT_PX))
        except Exception:
            font_px = FONT_PX
        self.canvas = TokenCanvas(tokens, font_px=font_px)
        self.canvas.changed.connect(self._update_count)
        self.canvas.toggled.connect(self._on_token_toggled)
        self.canvas.zoomed.connect(self._save_font_size)
        area = QScrollArea()
        area.setWidget(self.canvas)
        area.setWidgetResizable(True)
        area.setStyleSheet(
            "QScrollArea{background:#FFFFFF;border:1px solid #D6DEE6;}"
            "QScrollBar:vertical{background:#F5F5F5;width:12px;margin:0;}"
            "QScrollBar::handle:vertical{background:#C8C8C8;border-radius:6px;min-height:30px;}"
            "QScrollBar::add-line,QScrollBar::sub-line{height:0;}"
        )
        self._syncing = False     # setPlainText 期间不算用户改动
        self._reverse = False     # 反向模式：选中 = 从文本里删除

        try:
            text_px = int((self.cfg or {}).get("burst_text_font_size", 11))
        except Exception:
            text_px = 11
        self.preview = ZoomTextEdit(text_px)
        # 不再是只读：选完词还能直接改，改完点确定就按改后的内容走
        self.preview.setMinimumHeight(48)
        self.preview.setStyleSheet(
            "QPlainTextEdit{background:#FBFCFD;border:1px solid #D6DEE6;"
            "border-radius:3px;padding:5px;}")
        self.preview.zoomed.connect(self._save_text_font_size)
        self.preview.textChanged.connect(self._update_count)

        # 词块区 / 文本区之间可拖拽：长文本想多看几行就往下拉
        self.split = QSplitter(Qt.Vertical)
        self.split.addWidget(area)
        self.split.addWidget(self.preview)
        self.split.setChildrenCollapsible(False)
        self.split.setHandleWidth(6)
        self.split.setStretchFactor(0, 3)
        self.split.setStretchFactor(1, 1)
        self.split.setSizes([380, 120])
        self.split.setStyleSheet(
            "QSplitter::handle{background:#E3E8EE;}"
            "QSplitter::handle:hover{background:#5B9BD5;}")
        lay.addWidget(self.split, 1)

        row = QHBoxLayout()
        row.setSpacing(6)
        self.count = QLabel("已选 0 个词块")
        self.count.setStyleSheet("color:#8A8A8A;font-size:9pt;")
        row.addWidget(self.count, 1)
        btn_clr = QPushButton("清空")
        btn_copy = QPushButton("复制")
        btn_ok = QPushButton("确定")
        btn_cancel = QPushButton("取消")
        for b in (btn_clr, btn_copy, btn_cancel):
            b.setStyleSheet(
                "QPushButton{padding:4px 12px;border:1px solid #C8C8C8;"
                "border-radius:3px;background:#FFF;}"
                "QPushButton:hover{background:#EEF4FB;border-color:#5B9BD5;}")
        btn_ok.setStyleSheet(
            "QPushButton{padding:4px 16px;border:1px solid #4A8AC4;border-radius:3px;"
            "background:#5B9BD5;color:#FFF;}"
            "QPushButton:hover{background:#4A8AC4;}")
        btn_clr.clicked.connect(self._on_clear)
        btn_copy.clicked.connect(self._on_copy)
        btn_ok.clicked.connect(self._on_ok)
        btn_cancel.clicked.connect(self.reject)
        row.addWidget(btn_clr)
        row.addWidget(btn_copy)
        row.addWidget(btn_cancel)
        row.addWidget(btn_ok)
        lay.addLayout(row)

        self._set_preview("")
        self._update_count()

    def set_text(self, text: str) -> None:
        """换一条文本重新炸（悬浮窗复用同一个大爆炸面板时调用）。"""
        self._text = text or ""
        self.result_text = ""
        self.btn_word.setChecked(True)
        self.btn_char.setChecked(False)
        self.canvas.set_tokens(split_words(self._text) if self._text.strip() else [])
        self._set_preview(self._text if self._reverse else "")
        self._update_count()

    def _set_reverse(self, on: bool) -> None:
        """切换正向/反向：正向文本框从空开始（选中的拼进去），反向从原文开始（选中的删掉）。"""
        self._reverse = bool(on)
        self.canvas.clear()
        self._set_preview(self._text if self._reverse else "")
        self._update_count()

    def _restore_geometry(self) -> None:
        """恢复上次的位置和大小。窗口跑到屏幕外（换过显示器）就忽略。"""
        try:
            raw = str((self.cfg or {}).get("burst_geometry", "") or "")
            x, y, w, h = (int(v) for v in raw.split(","))
        except Exception:
            return
        if w < 320 or h < 240:
            return
        r = QRect(x, y, w, h)
        for scr in QGuiApplication.screens():
            if scr.availableGeometry().intersects(r):
                self.setGeometry(r)
                return

    def _save_geometry(self) -> None:
        if self.cfg is None:
            return
        g = self.geometry()
        if self.isMinimized() or self.isMaximized():
            return
        try:
            self.cfg["burst_geometry"] = f"{g.x()},{g.y()},{g.width()},{g.height()}"
        except Exception:
            logging.exception("记住大爆炸窗口位置失败")

    def done(self, r: int) -> None:
        # accept / reject / 点关闭 都会走到这里
        self._save_geometry()
        embedded = bool(getattr(self, "embedded", False))
        super().done(r)
        if embedded:
            self.show()      # 嵌入悬浮窗时不能把自己隐藏掉

    def _save_text_font_size(self, px: int) -> None:
        if self.cfg is None:
            return
        try:
            self.cfg["burst_text_font_size"] = int(px)
        except Exception:
            logging.exception("记住大爆炸文本框字号失败")

    def _save_font_size(self, px: int) -> None:
        try:
            self._update_count()      # 左下角「字号 X」立刻跟着变
        except Exception:
            pass
        if self.cfg is None:
            return
        try:
            self.cfg["burst_font_size"] = int(px)   # Config set 时自动落盘
        except Exception:
            logging.exception("记住大爆炸字号失败")

    def _set_mode(self, by_char: bool) -> None:
        """按单字炸 = 每个字一个块（保留空白/换行块），适合逐字挑或重组。"""
        if self._reverse:
            # 反向模式：按当前剩下的文本重新分词，之前删掉的保持删掉
            cur = self.preview.toPlainText()
            self.canvas.set_tokens(list(cur) if by_char else split_words(cur))
            self._update_count()
            return
        if by_char:
            self.canvas.set_tokens(list(self._text))
        else:
            self.canvas.set_tokens(split_words(self._text))
        # 只重排词块，不动文本框：切模式不该把已经拼好的内容清掉
        self._update_count()

    def _set_preview(self, txt: str) -> None:
        self._syncing = True
        try:
            self.preview.setPlainText(txt)
            # 光标放到末尾，不然会跳回开头，接着打字就像"从头输入"
            cur = self.preview.textCursor()
            cur.movePosition(QTextCursor.End)
            self.preview.setTextCursor(cur)
        finally:
            self._syncing = False

    def _on_token_toggled(self, token: str, on: bool) -> None:
        """点词块。正向：选中=插到光标处，取消=删掉；反向：选中=删掉，取消=加回。"""
        if self._reverse:
            if on:
                self._remove_text(token)
            else:
                self._insert_at_caret(token)
        else:
            if on:
                self._insert_at_caret(token)
            else:
                self._remove_text(token)
        self._update_count()

    def _remove_text(self, text: str) -> None:
        """取消选中时把对应的文字从文本框里去掉。

        用「从后往前找最后一个匹配」，不记录精确位置：用户随时可能手动改
        文本，位置早就对不上了；同样的词重复出现时删掉哪一个在视觉上也没区别。
        """
        if not text:
            return
        plain = self.preview.toPlainText()
        pos = plain.rfind(text)
        if pos < 0:
            return
        self._syncing = True
        try:
            cur = self.preview.textCursor()
            cur.setPosition(pos)
            cur.setPosition(pos + len(text), QTextCursor.KeepAnchor)
            cur.removeSelectedText()
            self.preview.setTextCursor(cur)
        finally:
            self._syncing = False

    def _insert_at_caret(self, text: str) -> None:
        self._syncing = True
        try:
            cur = self.preview.textCursor()
            cur.insertText(text)
            self.preview.setTextCursor(cur)
        finally:
            self._syncing = False
        self.preview.setFocus()

    def _update_count(self) -> None:
        n = sum(1 for sel in self.canvas.selected if sel)
        try:
            font_px = int(getattr(self.canvas, "_font_px", FONT_PX))
        except Exception:
            font_px = FONT_PX
        txt = (f"已选 {n} 个词块 · {len(self.preview.toPlainText())} 字"
               f" · 字号 {font_px}")
        if self._reverse:
            txt = "反向（选中=删除） · " + txt
        self.count.setText(txt)

    def _on_clear(self) -> None:
        self.canvas.clear()
        self._set_preview(self._text if self._reverse else "")
        self._update_count()

    def _on_copy(self) -> None:
        txt = self.preview.toPlainText()
        if txt.strip():
            self.copy_requested.emit(txt)

    def _on_ok(self) -> None:
        # 以文本框里的内容为准：用户可能手动改过
        self.result_text = self.preview.toPlainText()
        if not self.result_text.strip():
            self.reject()
            return
        self.accept()
