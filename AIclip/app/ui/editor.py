"""条目编辑器：标题 + 富文本正文。

旧版 Clipdiary 的编辑窗口是带格式工具栏的富文本编辑器（字体、字号、
加粗、颜色）。只有纯文本框的话，改个颜色都得去别处编辑再复制回来，
这里对齐它。

保存时同时给出纯文本和 HTML：纯文本进 content（搜索、纯文本粘贴都用它），
HTML 进 html 字段（富文本粘贴用）。
"""
from __future__ import annotations

from PySide6.QtCore import QRect, Qt, Signal
from PySide6.QtGui import (
    QColor, QFont, QFontMetrics, QPainter, QPen, QTextCharFormat, QTextCursor,
)
from PySide6.QtWidgets import (
    QColorDialog, QDialog, QDialogButtonBox, QFontComboBox, QHBoxLayout,
    QLabel, QLineEdit, QSpinBox, QTextEdit, QToolButton, QVBoxLayout, QWidget,
)


class _Gutter(QWidget):
    """左侧行号列（自绘，不占正文排版空间）。"""

    def __init__(self, edit: "ZoomTextEdit"):
        super().__init__(edit)
        self.edit = edit
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        # 跟正文一样大：小两号在 4K 屏上根本看不清
        f = QFont(edit.font())
        self.setFont(f)

    def paintEvent(self, e) -> None:
        ed = self.edit
        doc = ed.document()
        layout = doc.documentLayout()
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#FFFFFF"))
        # 跟正文之间的竖分隔线
        p.setPen(QPen(QColor("#D6DEE6"), 1))
        p.drawLine(self.width() - 2, 0, self.width() - 2, self.height())
        p.setPen(QColor("#000000"))
        scroll = ed.verticalScrollBar().value()
        block = doc.begin()
        n = 1
        h = self.height()
        while block.isValid():
            r = layout.blockBoundingRect(block)
            top = int(r.top() - scroll)
            if top + r.height() >= 0 and top <= h:
                p.drawText(QRect(0, top, self.width() - 9, int(r.height())),
                           Qt.AlignRight | Qt.AlignTop, str(n))
            block = block.next()
            n += 1


class _LineOverlay(QWidget):
    """盖在正文上的一层，只画每行的横线（鼠标穿透）。"""

    def __init__(self, edit: "ZoomTextEdit"):
        super().__init__(edit.viewport())
        self.edit = edit
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WA_TranslucentBackground, True)

    def paintEvent(self, e) -> None:
        ed = self.edit
        doc = ed.document()
        layout = doc.documentLayout()
        p = QPainter(self)
        p.setPen(QPen(QColor("#000000"), 1))
        scroll = ed.verticalScrollBar().value()
        w, h = self.width(), self.height()
        # 序号列与正文之间的分区竖线
        p.drawLine(0, 0, 0, h)
        block = doc.begin()
        while block.isValid():
            r = layout.blockBoundingRect(block)
            y = int(r.bottom() - scroll)
            if 0 <= y <= h:
                p.drawLine(0, y, w, y)
            block = block.next()


class ZoomTextEdit(QTextEdit):
    """支持 Ctrl+滚轮 缩放字号的正文框，左侧带行号、每行下面一条横线。

    只动「显示用的基础字号」，不改选中文字的字符格式，所以保存出来的
    内容不会因为你放大看一眼就被改掉。

    行号和横线都是自绘的：行号占 visor 左侧留白（setViewportMargins），
    横线画在一个覆盖层上。字号一变，块的高度跟着变，两边都按实时布局重画。
    """

    zoomed = Signal(int)      # Ctrl+滚轮改完字号后发出，参数是新的字号（pt）

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._gutter = _Gutter(self)
        self._overlay = _LineOverlay(self)
        self._gutter_w = 0
        self.document().contentsChanged.connect(self._sync_gutter)
        self.document().documentLayout().documentSizeChanged.connect(self._sync_gutter)
        self.verticalScrollBar().valueChanged.connect(self._sync_gutter)
        # 不同 PySide6 版本信号不全一样（defaultFontChanged 在 6.12 里没有），
        # 用 getattr 兜住，缺了也不影响：正文改动和滚动都会触发同步
        _sig = getattr(self.document(), "defaultFontChanged", None)
        if _sig is not None:
            _sig.connect(self._sync_gutter)
        self._sync_gutter()

    def _sync_gutter(self, *_a) -> None:
        # 行号字号只在构造时按正文定一次，sync 里不再改它。
        # 之前跟着 document.defaultFont() 反复 setFont，会跟视图边距互相触发，
        # 表现为「越往下行号越大」。序号统一大小，行高由正文自身决定。
        fm = QFontMetrics(self._gutter.font())
        digits = max(2, len(str(max(1, self.document().blockCount()))))
        # 右侧留 9px 空隙，序号别贴着正文
        want = fm.horizontalAdvance("0") * digits + 18
        if want != self._gutter_w:
            self._gutter_w = want
            self.setViewportMargins(want, 0, 0, 0)
        vp = self.viewport().geometry()
        self._gutter.setGeometry(0, vp.top(), self._gutter_w, vp.height())
        self._overlay.setGeometry(0, 0, vp.width(), vp.height())
        self._gutter.raise_()
        self._overlay.raise_()
        self._gutter.update()
        self._overlay.update()

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self._sync_gutter()

    def wheelEvent(self, e) -> None:
        if e.modifiers() & Qt.ControlModifier:
            delta = e.angleDelta().y()
            if delta > 0:
                self.zoomIn(1)
            elif delta < 0:
                self.zoomOut(1)
            e.accept()
            self._sync_gutter()      # 字号变了，行高和横线立刻跟着走
            try:
                self.zoomed.emit(int(self.font().pointSize()))
            except Exception:
                pass
            return
        super().wheelEvent(e)


class RichEditor(QDialog):
    def __init__(self, title: str, text: str, html: str = "", cfg=None, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.setWindowTitle(title or "编辑")
        # QDialog 默认只有关闭按钮，加上最小化/最大化，方便对比别的条目
        self.setWindowFlag(Qt.WindowMinimizeButtonHint, True)
        self.setWindowFlag(Qt.WindowMaximizeButtonHint, True)
        self.resize(660, 540)
        # 有没有用格式：决定保存时写不写 html、要不要标成富文本
        self._formatted = bool(html)

        lay = QVBoxLayout(self)
        lay.addWidget(QLabel("标题"))
        self.title_edit = QLineEdit(title)
        lay.addWidget(self.title_edit)
        lay.addLayout(self._build_toolbar())

        self.edit = ZoomTextEdit()
        self.edit.setAcceptRichText(True)
        # 用上次记住的字体字号做默认：纯文本条目打开就是这套，
        # 富文本条目仍然用它自己存的格式（setHtml 会覆盖）
        fam, size = self._remembered()
        self.edit.setFont(QFont(fam, size))
        if html:
            self.edit.setHtml(html)
        else:
            self.edit.setPlainText(text)
        lay.addWidget(self.edit, 1)

        bb = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Save).setText("保存")
        bb.button(QDialogButtonBox.Cancel).setText("取消")
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

        self.edit.cursorPositionChanged.connect(self._sync_toolbar)
        self.edit.setFocus()

    # ------------------------------------------------------------ 工具栏
    def _tool_button(self, text: str, tip: str, checkable: bool = False,
                     bold: bool = False) -> QToolButton:
        b = QToolButton()
        b.setText(text)
        b.setToolTip(tip)
        b.setCheckable(checkable)
        b.setFixedSize(30, 26)
        f = b.font()
        f.setBold(bold)
        b.setFont(f)
        return b

    def _build_toolbar(self) -> QHBoxLayout:
        bar = QHBoxLayout()
        bar.setSpacing(4)

        fam, size = self._remembered()
        self.cb_font = QFontComboBox()
        self.cb_font.setMinimumWidth(170)
        self.cb_font.setCurrentFont(QFont(fam))
        self.cb_font.currentFontChanged.connect(self._on_font)
        bar.addWidget(self.cb_font)

        self.sp_size = QSpinBox()
        self.sp_size.setRange(6, 96)
        self.sp_size.setValue(size)
        self.sp_size.setSuffix(" pt")
        self.sp_size.valueChanged.connect(self._on_size)
        bar.addWidget(self.sp_size)

        bar.addSpacing(10)
        self.btn_bold = self._tool_button("B", "加粗", True, bold=True)
        self.btn_bold.clicked.connect(self._on_bold)
        bar.addWidget(self.btn_bold)

        self.btn_italic = self._tool_button("I", "斜体", True)
        f = self.btn_italic.font()
        f.setItalic(True)
        self.btn_italic.setFont(f)
        self.btn_italic.clicked.connect(self._on_italic)
        bar.addWidget(self.btn_italic)

        self.btn_under = self._tool_button("U", "下划线", True)
        f = self.btn_under.font()
        f.setUnderline(True)
        self.btn_under.setFont(f)
        self.btn_under.clicked.connect(self._on_underline)
        bar.addWidget(self.btn_under)

        bar.addSpacing(10)
        self.btn_color = self._tool_button("A", "文字颜色")
        self.btn_color.clicked.connect(self._on_color)
        bar.addWidget(self.btn_color)

        self.btn_clear = self._tool_button("×", "清除格式")
        self.btn_clear.clicked.connect(self._on_clear)
        bar.addWidget(self.btn_clear)

        bar.addStretch(1)
        return bar

    def _sync_toolbar(self) -> None:
        """工具栏显示光标处的实际格式，不然改完看着像没生效。"""
        fmt = self.edit.currentCharFormat()
        for w in (self.cb_font, self.sp_size):
            w.blockSignals(True)
        self.cb_font.setCurrentFont(fmt.font())
        size = fmt.fontPointSize()
        self.sp_size.setValue(int(size) if size else 11)
        for w in (self.cb_font, self.sp_size):
            w.blockSignals(False)
        self.btn_bold.setChecked(fmt.fontWeight() >= QFont.Bold)
        self.btn_italic.setChecked(fmt.fontItalic())
        self.btn_under.setChecked(fmt.fontUnderline())
        col = fmt.foreground().color()
        self.btn_color.setStyleSheet(
            f"color:{col.name()};font-weight:bold;" if fmt.foreground().style()
            else "")

    # ------------------------------------------------------------ 格式
    def _merge(self, fmt: QTextCharFormat) -> None:
        """有选区就改选区；没选区就改全文。

        默认行为是「只改接下来输入的格式」，但用户改字号/字体时盯着的是
        已经存在的文字，看到纹丝不动会以为坏了。这里整段套用，
        想只改一部分就先选中再调。
        """
        cur = self.edit.textCursor()
        if not cur.hasSelection():
            cur.select(QTextCursor.Document)
            self.edit.setTextCursor(cur)
        cur.mergeCharFormat(fmt)
        self.edit.mergeCurrentCharFormat(fmt)
        self._formatted = True

    def _remembered(self) -> tuple[str, int]:
        """上次用的字体和字号。配置缺失时退回雅黑 11。"""
        fam, size = "Microsoft YaHei UI", 11
        if self.cfg is not None:
            fam = str(self.cfg["editor_font_family"] or fam)
            try:
                size = int(self.cfg["editor_font_size"] or size)
            except (TypeError, ValueError):
                size = 11
        return fam, max(6, min(96, size))

    def _remember(self, family: str = "", size: int = 0) -> None:
        """把当前字体/字号记进配置，下次打开直接生效。"""
        if self.cfg is None:
            return
        kw = {}
        if family:
            kw["editor_font_family"] = family
        if size:
            kw["editor_font_size"] = int(size)
        if kw:
            self.cfg.update(**kw)

    def _on_font(self, font: QFont) -> None:
        fmt = QTextCharFormat()
        fmt.setFontFamily(font.family())
        self._merge(fmt)
        self._remember(family=font.family())

    def _on_size(self, size: int) -> None:
        fmt = QTextCharFormat()
        fmt.setFontPointSize(float(size))
        self._merge(fmt)
        self._remember(size=size)

    def _on_bold(self) -> None:
        fmt = QTextCharFormat()
        fmt.setFontWeight(QFont.Bold if self.btn_bold.isChecked() else QFont.Normal)
        self._merge(fmt)

    def _on_italic(self) -> None:
        fmt = QTextCharFormat()
        fmt.setFontItalic(self.btn_italic.isChecked())
        self._merge(fmt)

    def _on_underline(self) -> None:
        fmt = QTextCharFormat()
        fmt.setFontUnderline(self.btn_under.isChecked())
        self._merge(fmt)

    def _on_color(self) -> None:
        c = QColorDialog.getColor(QColor("#C00000"), self, "文字颜色")
        if not c.isValid():
            return
        fmt = QTextCharFormat()
        fmt.setForeground(c)
        self._merge(fmt)
        self.btn_color.setStyleSheet(f"color:{c.name()};font-weight:bold;")

    def _on_clear(self) -> None:
        cur = self.edit.textCursor()
        if cur.hasSelection():
            cur.setCharFormat(QTextCharFormat())
            self.edit.setTextCursor(cur)
        self.btn_bold.setChecked(False)
        self.btn_italic.setChecked(False)
        self.btn_under.setChecked(False)
        self.btn_color.setStyleSheet("")

    # ------------------------------------------------------------ 结果
    def values(self) -> tuple[str, str, str]:
        """返回 (标题, 纯文本, HTML)。没用过格式的话 HTML 为空。"""
        title = self.title_edit.text().strip()
        text = self.edit.toPlainText()
        html = self.edit.toHtml() if self._formatted else ""
        return title, text, html
