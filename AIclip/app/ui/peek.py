"""选中条目时在旁边弹出的信息预览浮窗。

参考 Clipdiary 的 tooltip：鼠标选中哪条，就在列表侧边显示这条的
缩略图 / 文本摘要 + 来源程序、窗口标题、时间、尺寸等元信息。

现在浮窗可交互：鼠标能从条目移到浮窗上不消失，里面有三个模式——
原文（可拖选复制）、大爆炸（点词块选词复制）、文本（直接编辑保存）。
"""
from __future__ import annotations

import json
import re
import time

from PySide6.QtCore import QEvent, QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor, QCursor, QDesktopServices, QFont, QGuiApplication, QImageReader,
    QPixmap, QTextDocument,
)
from PySide6.QtWidgets import (
    QButtonGroup, QFrame, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton,
    QSizePolicy, QTextBrowser, QVBoxLayout, QWidget,
)

from ..colors import color_of_text
from ..config import CONFIG, Config
from ..db import KIND_FILES, KIND_IMAGE, KIND_TEXT, Item
from ..storage import abs_path
from .editor import ZoomTextEdit

MAX_CARD_W = 420        # 卡片本体宽度（不含投影留白）
MAX_TEXT_CHARS = 900
IMG_SCREEN_RATIO = 0.85   # 原图最多占屏幕可用区域的 85%
PAD_X, PAD_Y = 11, 9     # 卡片内边距（与 QVBoxLayout 里保持一致）
SHADOW = 0               # 不用投影留白：透明窗口才会不刷新（见 __init__）
INNER_SPACING = 7
HEADER_H = 24
BURST_W = 580            # 大爆炸模式卡片宽度（完整 F3 面板，宽一些才不挤）
BURST_H = 430            # 大爆炸模式默认高度
EDIT_H = 240             # 文本编辑模式默认高度


class ItemPeek(QWidget):
    mouse_entered = Signal()
    mouse_left = Signal()
    activated = Signal(object)        # 点浮窗里的图片：打开大图预览
    edited = Signal(object, str)      # 文本模式里保存：条目 + 新正文
    burst_copy = Signal(object, str)  # 大爆炸里点「复制」：条目 + 文本
    burst_ok = Signal(object, str)    # 大爆炸里点「确定」：条目 + 文本

    def __init__(self, cfg: Config = CONFIG):
        # 不用 Qt.ToolTip：那种窗口鼠标穿不过去也点不到；用不抢焦点的置顶小窗
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint
                         | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self._hover_inside = False
        self.cfg = cfg
        self._item: Item | None = None
        self._cache_key: tuple | None = None
        self._cache_pm: QPixmap | None = None
        self._html = ""
        self._mode = "raw"           # raw=原文 burst=大爆炸 edit=文本
        self._cur_anchor: QRect | None = None
        self._cur_host: QRect | None = None
        self._raw_pm: QPixmap | None = None
        self._raw_avail = 0
        self._burst_filled = False
        # 切模式时窗口大小会变，鼠标可能一下落到窗外；给一小段保护期，别立刻收起
        self._grace_until = 0.0

        # 到点自动收起。每次换条目都重新计时；鼠标停在浮窗上时暂停
        self._auto_hide = QTimer(self)
        self._auto_hide.setSingleShot(True)
        self._auto_hide.timeout.connect(self.hide_peek)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(SHADOW, SHADOW, SHADOW, SHADOW)
        outer.setSpacing(0)

        # ---- 卡片本体：白底 + 深灰细边框
        self.card = QFrame()
        self.card.setObjectName("peekCard")
        self.card.setStyleSheet(
            "#peekCard{background:#FFFFFF;border:1px solid #7E8B99;}")
        inner = QVBoxLayout(self.card)
        inner.setContentsMargins(PAD_X, PAD_Y, PAD_X, PAD_Y)
        inner.setSpacing(6)

        # ---- 头部：标题 + 模式按钮（原文 / 大爆炸 / 文本）
        head = QHBoxLayout()
        head.setSpacing(2)
        self.head_label = QLabel("文本预览")
        self.head_label.setStyleSheet(
            "color:#1A1A1A;font-size:9pt;font-weight:600;"
            "background:transparent;border:none;")
        head.addWidget(self.head_label)
        head.addStretch(1)
        seg_style = (
            "QPushButton{border:none;background:transparent;color:#4A5A6A;"
            "padding:2px 8px;border-radius:3px;font-size:9pt;}"
            "QPushButton:hover:!checked{background:#EEF4FB;}"
            "QPushButton:checked{background:#FFFFFF;color:#1A1A1A;"
            "border:1px solid #D6DEE6;}")
        self.btn_raw = QPushButton("原文")
        self.btn_burst = QPushButton("大爆炸")
        self.btn_edit = QPushButton("文本")
        for b in (self.btn_raw, self.btn_burst, self.btn_edit):
            b.setCheckable(True)
            b.setFocusPolicy(Qt.NoFocus)
            b.setStyleSheet(seg_style)
            head.addWidget(b)
        self.btn_raw.setChecked(True)
        grp = QButtonGroup(self)
        grp.setExclusive(True)
        for b in (self.btn_raw, self.btn_burst, self.btn_edit):
            grp.addButton(b)
        self.btn_raw.clicked.connect(lambda: self._set_mode("raw"))
        self.btn_burst.clicked.connect(lambda: self._set_mode("burst"))
        self.btn_edit.clicked.connect(lambda: self._set_mode("edit"))
        inner.addLayout(head)

        # ---- 页面 1：原文（只读可选中复制）
        self.lbl_text = QTextBrowser()
        self.lbl_text.setOpenLinks(False)
        self.lbl_text.setOpenExternalLinks(False)
        # 链接条目：在悬浮窗里直接点开（走系统默认浏览器）
        self.lbl_text.anchorClicked.connect(self._on_anchor_clicked)
        self.lbl_text.setFrameShape(QFrame.NoFrame)
        self.lbl_text.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.lbl_text.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.lbl_text.setTextInteractionFlags(
            Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        self.lbl_text.setFocusPolicy(Qt.ClickFocus)
        self.lbl_text.document().setDocumentMargin(0)
        self.lbl_text.setStyleSheet(
            "QTextBrowser{background:transparent;border:none;}")
        self.lbl_text.setFont(QFont(cfg["font_family"],
                                    max(8, int(cfg["font_size"]) - 1)))
        inner.addWidget(self.lbl_text)

        # ---- 页面 2：大爆炸（直接嵌入 F3 那个完整大爆炸面板）
        self.burst_page = QWidget()
        bv = QVBoxLayout(self.burst_page)
        bv.setContentsMargins(0, 0, 0, 0)
        bv.setSpacing(0)
        self.burst_dlg = None
        self.burst_page.hide()
        inner.addWidget(self.burst_page, 1)

        # ---- 页面 3：文本（直接编辑保存）
        self.edit_page = QWidget()
        ev = QVBoxLayout(self.edit_page)
        ev.setContentsMargins(0, 0, 0, 0)
        ev.setSpacing(4)
        # 用 F2 编辑器那套 ZoomTextEdit：左侧行号 + 每行横线 + Ctrl+滚轮缩放
        self.edit_text = ZoomTextEdit()
        self.edit_text.setFrameShape(QFrame.NoFrame)
        self.edit_text.setStyleSheet(
            "QTextEdit{background:#FFFFFF;border:1px solid #E3E7EB;"
            "border-radius:4px;padding:4px;color:#1A1A1A;}")
        # 字号用上次 Ctrl+滚轮调好的，没有就跟随主设置
        try:
            saved_pt = int(cfg.get("peek_text_font_size", 0) or 0)
        except Exception:
            saved_pt = 0
        if saved_pt <= 0:
            saved_pt = max(8, int(cfg["font_size"]) - 1)
        self.edit_text.setFont(QFont(cfg["font_family"], saved_pt))
        self.edit_text.zoomed.connect(self._on_edit_font_zoomed)
        self.edit_text.installEventFilter(self)
        ev.addWidget(self.edit_text, 1)
        efoot = QHBoxLayout()
        efoot.setSpacing(4)
        self.edit_hint = QLabel(self._edit_hint_text())
        self.edit_hint.setStyleSheet(
            "color:#8A94A0;font-size:8pt;background:transparent;border:none;")
        efoot.addWidget(self.edit_hint)
        efoot.addStretch(1)
        self.btn_save = QPushButton("保存修改")
        self.btn_save.setFocusPolicy(Qt.NoFocus)
        self.btn_save.setStyleSheet(
            "QPushButton{border:1px solid #D6DEE6;background:#FFFFFF;"
            "border-radius:4px;padding:2px 10px;color:#1A1A1A;font-size:9pt;}"
            "QPushButton:hover{background:#EEF4FB;}")
        self.btn_save.clicked.connect(self._save_edit)
        efoot.addWidget(self.btn_save)
        ev.addLayout(efoot)
        self.edit_page.hide()
        inner.addWidget(self.edit_page)

        # ---- 图片（原文模式里跟在元信息下面，点了打开内置大图）
        self.lbl_img = QLabel()
        self.lbl_img.setAlignment(Qt.AlignCenter)
        self.lbl_img.setStyleSheet("background:transparent;border:none;")
        self.lbl_img.setCursor(Qt.PointingHandCursor)
        self.lbl_img.installEventFilter(self)
        self.lbl_img.hide()
        inner.addWidget(self.lbl_img)

        outer.addWidget(self.card)

    # ------------------------------------------------------------ 内容
    def eventFilter(self, obj, ev) -> bool:
        # 构造期间 edit_text 已经装了事件过滤器，但 lbl_img 还没建好，
        # 这里必须用 getattr 兜一下，否则 __init__ 阶段来事件就 AttributeError
        lbl_img = getattr(self, "lbl_img", None)
        if obj is lbl_img and ev.type() == QEvent.MouseButtonRelease:
            if ev.button() == Qt.LeftButton and self._item is not None:
                self.activated.emit(self._item)
                return True
        edit = getattr(self, "edit_text", None)
        if (obj is edit and ev.type() == QEvent.KeyPress
                and ev.key() in (Qt.Key_Return, Qt.Key_Enter)
                and (ev.modifiers() & Qt.ControlModifier)):
            self._save_edit()
            return True
        return super().eventFilter(obj, ev)

    def enterEvent(self, e) -> None:
        self._hover_inside = True
        self._auto_hide.stop()
        self.mouse_entered.emit()
        super().enterEvent(e)

    def leaveEvent(self, e) -> None:
        self._hover_inside = False
        if self.in_grace():
            # 刚切了模式、窗口变了个大小时鼠标会落到窗外：等保护期过了再看
            QTimer.singleShot(850, self._emit_left_if_away)
            super().leaveEvent(e)
            return
        self.mouse_left.emit()
        super().leaveEvent(e)

    def _emit_left_if_away(self) -> None:
        if not self.isVisible():
            return
        if self.frameGeometry().contains(QCursor.pos()):
            return
        self.mouse_left.emit()

    def in_grace(self) -> bool:
        return time.monotonic() < self._grace_until

    def mouse_inside(self) -> bool:
        """鼠标现在是不是停在浮窗上（切模式的保护期内也算，免得被收起）。"""
        if not self.isVisible():
            return False
        if self.frameGeometry().contains(QCursor.pos()):
            return True
        return self.in_grace()

    def _on_anchor_clicked(self, url) -> None:
        try:
            QDesktopServices.openUrl(url)
        except Exception:
            import logging
            logging.exception("打开链接失败: %s", url)

    def _set_html(self, html: str) -> None:
        self._html = html
        self.lbl_text.setHtml(html)

    def _meta_html(self, item: Item) -> str:
        rows = [f"<b>{_esc(item.kind_label)}</b>"
                + (f" &nbsp; {item.img_w}×{item.img_h}" if item.kind == KIND_IMAGE else "")]
        if item.id:
            rows.append(f"ID：<b>{item.id}</b>")
        if item.tag_list():
            rows.append("标签：<b>" + _esc("、".join(item.tag_list())) + "</b>")
        if item.src_app:
            rows.append(f"来源程序：<b>{_esc(item.src_app)}</b>")
        if item.src_title:
            rows.append(f"窗口标题：{_esc(item.src_title[:80])}")
        if item.created > 0:
            rows.append("创建时间：" + time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(item.created)))
        return "<br>".join(rows)

    @staticmethod
    def _screen_area() -> QRect:
        scr = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        return scr.availableGeometry()

    def _avail_width(self, host: QRect | None) -> int:
        area = self._screen_area()
        cap = int(area.width() * IMG_SCREEN_RATIO) - 60
        if host is None:
            return cap
        chrome = 22 + SHADOW * 2
        right_space = area.right() - host.right() - 6 - chrome
        left_space = host.left() - 6 - area.left() - chrome
        best = max(right_space, left_space)
        return max(240, min(best, cap))

    def _load_original(self, item: Item, max_w: int | None = None) -> QPixmap:
        key = (item.id, max_w)
        if key == self._cache_key and self._cache_pm is not None:
            return self._cache_pm
        path = abs_path(item.img_path)
        pm = QPixmap()
        if path.exists():
            area = self._screen_area()
            limit_w = max(200, max_w if max_w else int(area.width() * IMG_SCREEN_RATIO) - 60)
            max_h = max(200, int(area.height() * IMG_SCREEN_RATIO) - 160)
            reader = QImageReader(str(path))
            reader.setAutoTransform(True)
            sz = reader.size()
            if sz.isValid() and (sz.width() > limit_w or sz.height() > max_h):
                reader.setScaledSize(sz.scaled(limit_w, max_h, Qt.KeepAspectRatio))
            img = reader.read()
            if not img.isNull():
                pm = QPixmap.fromImage(img)
        self._cache_key = key
        self._cache_pm = pm
        return pm

    def _ensure_burst_dialog(self) -> None:
        """首次用大爆炸时才建完整的大爆炸面板（和 F3 是同一个类）。"""
        if self.burst_dlg is not None:
            return
        from .burst_view import BurstDialog
        dlg = BurstDialog("", self.cfg, None)
        dlg.embedded = True
        dlg.setWindowFlags(Qt.Widget)     # 从独立对话框变成普通控件
        dlg.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.burst_page.layout().addWidget(dlg)
        dlg.copy_requested.connect(self._on_burst_dlg_copy)
        dlg.accepted.connect(self._on_burst_dlg_accept)
        self.burst_dlg = dlg
        dlg.show()

    def _on_burst_dlg_copy(self, text: str) -> None:
        if self._item is not None and text.strip():
            self.burst_copy.emit(self._item, text)

    def _on_burst_dlg_accept(self) -> None:
        if self._item is None or self.burst_dlg is None:
            return
        text = self.burst_dlg.result_text
        if text.strip():
            self.burst_ok.emit(self._item, text)

    def _fill_pages(self, item: Item) -> None:
        text = item.content or item.title or ""
        if item.kind == KIND_TEXT:
            # 大爆炸页：用完整的 F3 大爆炸面板，换上新文本
            self._ensure_burst_dialog()
            try:
                self.burst_dlg.set_text(text)
            except Exception:
                import logging
                logging.exception("悬浮窗大爆炸设置文本失败")
        # 文本编辑页
        self.edit_text.setPlainText(text if item.kind == KIND_TEXT else (item.content or ""))

    def _edit_hint_text(self) -> str:
        try:
            pt = int(self.edit_text.font().pointSize())
        except Exception:
            pt = 0
        return f"Ctrl+Enter 保存 · 字号 {pt}"

    def _on_edit_font_zoomed(self, pt: int) -> None:
        """悬浮窗文本框 Ctrl+滚轮调了字号：记进配置，重启后还用这个字号。"""
        try:
            self.cfg["peek_text_font_size"] = int(pt)
        except Exception:
            import logging
            logging.exception("保存悬浮窗文本字号失败")
        try:
            self.edit_hint.setText(self._edit_hint_text())
        except Exception:
            pass

    def _save_edit(self) -> None:
        item = self._item
        if item is None or not item.id:
            return
        new = self.edit_text.toPlainText()
        if new == (item.content or item.title or ""):
            return
        self.edited.emit(item, new)

    # ------------------------------------------------------------ 显示/模式
    def show_item(self, item: Item, anchor: QRect, host: QRect | None = None,
                  pixmap: QPixmap | None = None) -> None:
        self._item = item
        self._cur_anchor = anchor
        self._cur_host = host
        meta = self._meta_html(item)

        if item.kind == KIND_IMAGE and (pixmap is not None or item.img_path):
            pm = pixmap if pixmap is not None else self._load_original(
                item, self._avail_width(host))
            if pixmap is not None and not pm.isNull():
                area = self._screen_area()
                limit_w = max(200, self._avail_width(host))
                max_h = max(200, int(area.height() * IMG_SCREEN_RATIO) - 160)
                if pm.width() > limit_w or pm.height() > max_h:
                    pm = pm.scaled(limit_w, max_h, Qt.KeepAspectRatio,
                                   Qt.SmoothTransformation)
            if not pm.isNull():
                self.lbl_img.setPixmap(pm)
                self.lbl_img.setFixedSize(pm.size())
                self.lbl_img.show()
            else:
                pm = QPixmap()
                self.lbl_img.hide()
            body = ""
        else:
            pm = QPixmap()
            self.lbl_img.hide()
            if item.kind == KIND_FILES:
                try:
                    files = json.loads(item.content or "[]")
                except Exception:
                    files = []
                body = "<br>".join(_esc(f) for f in files[:8])
                if len(files) > 8:
                    body += f"<br><i>… 另有 {len(files) - 8} 个</i>"
            else:
                txt = item.content or item.title
                if len(txt) > MAX_TEXT_CHARS:
                    txt = txt[:MAX_TEXT_CHARS] + "…"
                body = _linkify_body(txt)
                # 颜色代码：正文上面放一块实际颜色的色块
                col = color_of_text(txt)
                if col is not None:
                    body = (
                        "<table cellspacing='0' cellpadding='0' border='0'"
                        " style='margin-bottom:6px;'><tr>"
                        f"<td width='56' height='26' bgcolor='{col.name()}'></td>"
                        "</tr></table>" + body)

        sep = "<hr style='border:none;border-top:1px solid #E3E6EA;margin:7px 0;'>"
        if body:
            self._set_html(f"{meta}{sep}{body}")
        elif item.kind == KIND_IMAGE and not pm.isNull():
            self._set_html(f"{meta}{sep}")
        else:
            self._set_html(meta)

        self._raw_pm = pm if item.kind == KIND_IMAGE else None
        self._raw_avail = self._avail_width(host)
        self._fill_pages(item)
        # 头部标题与字数
        if item.kind == KIND_TEXT:
            self.head_label.setText(f"文本预览 · {len(item.content or item.title or '')} 字符")
        elif item.kind == KIND_IMAGE:
            self.head_label.setText(f"图片预览 · {item.img_w}×{item.img_h}")
        else:
            self.head_label.setText(f"{item.kind_label}预览")
        self._apply_mode_visibility()
        self._apply_size()
        self._place(anchor, host)
        self.show()
        self._restart_auto_hide()

    def _apply_mode_visibility(self) -> None:
        m = self._mode
        is_text = self._item is not None and self._item.kind == KIND_TEXT
        if not is_text:
            m = "raw"      # 图片/文件只有原文一页，不给大爆炸和文本编辑
            self._mode = "raw"   # 同步回去，后面 _apply_size 才会按原文尺寸算
        self.lbl_text.setVisible(m == "raw")
        self.burst_page.setVisible(m == "burst")
        self.edit_page.setVisible(m == "edit")
        # 不是纯文本条目就藏掉全部模式按钮（图片只有一个视图，不显示「原文」）
        self.btn_raw.setVisible(is_text)
        self.btn_burst.setVisible(is_text)
        self.btn_edit.setVisible(is_text)
        self.btn_raw.setChecked(m == "raw")
        self.btn_burst.setChecked(m == "burst")
        self.btn_edit.setChecked(m == "edit")

    def _set_mode(self, mode: str) -> None:
        if self._item is None:
            return
        if self._item.kind != KIND_TEXT and mode != "raw":
            self._apply_mode_visibility()
            return
        self._mode = mode
        self._apply_mode_visibility()
        self._auto_hide.stop()
        self._apply_size()
        if self._cur_anchor is not None:
            self._place(self._cur_anchor, self._cur_host)
        # 尺寸/位置变了，鼠标可能已经被甩出窗外，别因此把浮窗收了
        self._grace_until = time.monotonic() + 0.8

    def _card_text_w(self) -> int:
        text_w = MAX_CARD_W - PAD_X * 2
        if self._raw_avail:
            text_w = min(text_w, max(180, self._raw_avail - PAD_X * 2))
        return text_w

    def _apply_size(self) -> None:
        if self._mode == "raw":
            self._resize_to_content(self._raw_pm, self._raw_avail)
            return
        if self._mode == "burst":
            # 完整大爆炸面板：固定给一块够大的地方，里面自带滚动
            self.setFixedSize(
                BURST_W,
                HEADER_H + 6 + BURST_H + PAD_Y * 2 + 2)
            return
        text_w = self._card_text_w()
        card_w = text_w + PAD_X * 2
        self.setFixedSize(card_w, HEADER_H + 6 + EDIT_H + 34 + PAD_Y * 2)

    def _restart_auto_hide(self) -> None:
        try:
            sec = int(self.cfg["preview_auto_hide_sec"] or 0)
        except (TypeError, ValueError):
            sec = 0
        if sec > 0:
            self._auto_hide.start(sec * 1000)
        else:
            self._auto_hide.stop()

    # ------------------------------------------------------------ 定位
    def _text_height(self, width: int) -> int:
        doc = QTextDocument()
        doc.setDocumentMargin(0)
        doc.setDefaultFont(self.lbl_text.font())
        doc.setTextWidth(width)
        doc.setHtml(self._html)
        return int(doc.size().height()) + 6

    def _resize_to_content(self, pm, avail_w: int = 0) -> None:
        text_w = MAX_CARD_W - PAD_X * 2
        if avail_w:
            text_w = min(text_w, max(180, avail_w - PAD_X * 2))
        text_h = self._text_height(text_w)
        self.lbl_text.setFixedSize(text_w, text_h)
        if pm is not None and not pm.isNull():
            content_w = max(pm.width(), text_w)
            content_h = pm.height() + INNER_SPACING + text_h
        else:
            content_w = text_w
            content_h = text_h
        self.setFixedSize(
            content_w + PAD_X * 2 + SHADOW * 2,
            content_h + HEADER_H + 6 + PAD_Y * 2 + SHADOW * 2,
        )

    def _place(self, anchor: QRect, host: QRect | None = None) -> None:
        scr = QGuiApplication.screenAt(anchor.center()) or QGuiApplication.primaryScreen()
        area = scr.availableGeometry()
        card_w = self.width() - SHADOW * 2
        card_h = self.height() - SHADOW * 2
        gap = 6
        x = None
        if host is not None:
            right_x = host.right() + gap
            if right_x + card_w <= area.right():
                x = right_x
            else:
                left_x = host.left() - card_w - gap
                if left_x >= area.left():
                    x = left_x
        if x is None:
            x = anchor.right() + 10
            if x + card_w > area.right():
                x = anchor.left() - card_w - 10
        y = anchor.top()
        if y + card_h > area.bottom():
            y = area.bottom() - card_h - 4
        x = max(area.left() + 2, min(x, area.right() - card_w - 2))
        y = max(area.top() + 2, min(y, area.bottom() - card_h - 2))
        self.move(QPoint(x - SHADOW, y - SHADOW))

    def hide_peek(self) -> None:
        self._item = None
        self._auto_hide.stop()
        self.hide()

    def hideEvent(self, e) -> None:
        super().hideEvent(e)
        self._cache_pm = None
        self._cache_key = None
        self.lbl_img.clear()


def _esc(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


_URL_RE = re.compile(r"https?://[^\s<>\"'，。；）】]+")


def _linkify_body(txt: str) -> str:
    """正文转 HTML：普通文本转义换行，链接包成可点击的 <a>。"""
    txt = txt or ""
    out = []
    pos = 0
    for m in _URL_RE.finditer(txt):
        out.append(_esc(txt[pos:m.start()]).replace("\n", "<br>"))
        url = m.group(0)
        out.append(
            f'<a href="{_esc(url)}" style="color:#0066CC;text-decoration:underline;">'
            f'{_esc(url)}</a>')
        pos = m.end()
    out.append(_esc(txt[pos:]).replace("\n", "<br>"))
    return "".join(out)
