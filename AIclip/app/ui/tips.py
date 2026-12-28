"""悬浮详情气泡。

两个上屏窗口（就地粘贴菜单、快捷选择浮窗）都只放得下一行，标题必然被
截断，所以鼠标停上去要能看全内容。

不用 QToolTip：它的寿命由系统控制，鼠标一动就收，底色/字号也不好调，
用户看到的是「白底很难看 + 闪一下就没了」。这里自己画一个无边框窗口：
白底、11pt、鼠标经过不会把它顶掉（窗口本身对鼠标透明）。
"""
from __future__ import annotations

from html import escape

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QGuiApplication, QTextDocument
from PySide6.QtWidgets import (
    QFrame, QGraphicsDropShadowEffect, QLabel, QVBoxLayout, QWidget,
)

LIMIT = 1200        # 超过就截断，别让气泡变成一整屏
WIDTH = 560         # 内容最大宽度（px）
FONT_PT = 11
SHADOW = 12         # 阴影留白（窗口四周给阴影留的空间）


class HoverTip(QWidget):
    """显示条目完整内容的气泡，位置跟着鼠标所在的那一行走。"""

    def __init__(self):
        super().__init__(None, Qt.ToolTip | Qt.FramelessWindowHint)
        # 不抢焦点、不挡鼠标：否则气泡一出现就把 hover 打断，来回闪
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        # 阴影要画在窗口外，所以窗口本身得透明，白底交给里面的卡片
        self.setAttribute(Qt.WA_TranslucentBackground)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(SHADOW, SHADOW, SHADOW, SHADOW)

        self.card = QFrame()
        self.card.setObjectName("tipCard")
        # 跟主界面悬浮预览（peek）用同一套样式：白底 + 深灰细边框 + 圆角，
        # 阴影参数也照抄，看起来才像同一个程序弹出来的东西
        self.card.setStyleSheet(
            "#tipCard{background:#FFFFFF;border:1px solid #7E8B99;"
            "border-radius:4px;}")
        shadow = QGraphicsDropShadowEffect(self.card)
        shadow.setBlurRadius(20)
        shadow.setColor(QColor(0, 0, 0, 125))
        shadow.setOffset(0, 2)
        self.card.setGraphicsEffect(shadow)

        lay = QVBoxLayout(self.card)
        lay.setContentsMargins(10, 8, 10, 8)
        self.label = QLabel()
        self.label.setWordWrap(True)
        self.label.setTextFormat(Qt.RichText)
        self.label.setMaximumWidth(WIDTH)
        self.label.setStyleSheet(f"color:#1A1A1A;font-size:{FONT_PT}pt;"
                                 "background:transparent;border:none;")
        lay.addWidget(self.label)
        outer.addWidget(self.card)
        self._shown_key = None

    def show_for(self, item, anchor: QRect) -> None:
        """在 anchor（全局坐标里的某一行）旁边显示 item 的内容。"""
        text = ""
        if item is not None:
            text = (item.content or item.title or "").strip()
        if not text:
            self.hide_tip()
            return
        if len(text) > LIMIT:
            text = text[:LIMIT] + "…"
        # 内容没变就不重设文本，免得鼠标一动就重新排版（会闪）
        key = (id(item), len(text), text[:32])
        if key != self._shown_key:
            html = escape(text).replace("\n", "<br>")
            self.label.setText(html)
            self._shown_key = key
            # wordWrap 的 QLabel 自己算高度会大幅多报（两行内容能撑出半屏），
            # 用 QTextDocument 按同样字体量一遍：先取自然宽度（不超过 WIDTH），
            # 再按这个宽度算真实高度
            doc = QTextDocument()
            doc.setDefaultFont(self.label.font())
            doc.setHtml(html)
            need_w = int(doc.idealWidth()) + 2
            # 最小 180px：纯中文短行按自然宽度会窄成一条竖条，很难看
            w = max(180, min(WIDTH, need_w))
            doc.setTextWidth(w)
            h = int(doc.size().height()) + 2
            self.label.setFixedSize(w, h)
            self.card.adjustSize()
            self.adjustSize()

        screen = (QGuiApplication.screenAt(anchor.center())
                  or QGuiApplication.primaryScreen())
        area = screen.availableGeometry()
        w, h = self.width(), self.height()
        # 窗口四周有 SHADOW 的留白，所以贴边距离要把这部分算进去（看着才齐）
        x = anchor.right() - SHADOW + 14
        if x + w > area.right():
            x = anchor.left() - w + SHADOW - 14
        x = max(area.left() + 4, x)
        y = min(max(anchor.top(), area.top() + 8), area.bottom() - h - 8)
        self.move(x, y)
        self.show()

    def hide_tip(self) -> None:
        self._shown_key = None
        self.hide()
