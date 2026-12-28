"""快捷选择浮窗。

按热键在光标旁弹出一列最近的剪辑：滚轮或方向键选，回车/点击直接贴到
刚才那个窗口。替代原来「盲选上一条/下一条」的做法。

窗口用 Qt.Popup 而不是 Qt.Tool：Tool 窗口靠 activateWindow() 抢焦点，
在 Windows 前台锁下经常抢不到，结果就是收不到键盘（Esc 无效）、
点不动、focusOut 也不触发，关不掉。Popup 由 Qt 自己 grab，点外面自动关。

每行是一张独立卡片（白底圆角 + 间隙），图片条目在左侧画缩略图 ——
所以用自绘 delegate 而不是 QListWidget::item 样式，否则缩略图和选中
反白没法同时处理。
"""
from __future__ import annotations

from PySide6.QtCore import QEvent, QPoint, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor, QFont, QFontMetrics, QGuiApplication, QPainter, QPen, QPixmap,
)
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QPushButton,
    QSizeGrip, QStyle, QStyledItemDelegate, QStyleOptionViewItem, QVBoxLayout,
    QWidget,
)

from ..db import KIND_FILES, KIND_FOLDER, KIND_IMAGE, Item
from ..storage import abs_path
from . import tips

THUMB_H = 30            # 图片条目左侧缩略图高度
CARD_PAD = 8            # 卡片内左右留白
GAP = 5                 # 卡片之间的缝


class PickerDelegate(QStyledItemDelegate):
    """把每行画成一张圆角卡片：序号 +（缩略图）+ 文字 + 类型。"""

    def __init__(self, cfg=None, parent=None):
        super().__init__(parent)
        fam = str(cfg["font_family"]) if cfg is not None else "Microsoft YaHei UI"
        size = int(cfg["font_size"]) if cfg is not None else 10
        self.font = QFont(fam, max(8, size))
        self.fm = QFontMetrics(self.font)
        self._pix: dict[str, QPixmap] = {}
        self.hover_row = -1          # 鼠标悬浮在哪一行，-1 表示没有
        # 连续粘贴的锚点行：锚点条目的 id 和颜色（后进先出绿 / 先进先出紫）
        self.marked_id = 0
        self.marked_color: QColor | None = None
        # 连续粘贴已贴过的条目 id：整行覆盖成进度色（盖住选中的蓝色）
        self.progress_ids: set[int] = set()

    def sizeHint(self, option, index) -> QSize:
        return QSize(0, self.row_height(index))

    def row_height(self, index) -> int:
        it: Item | None = index.data(Qt.UserRole)
        if it is not None and it.kind == KIND_IMAGE and it.thumb_path:
            return THUMB_H + 12
        return self.fm.height() + 16

    def _thumb(self, it: Item) -> QPixmap | None:
        if not it.thumb_path:
            return None
        hit = self._pix.get(it.thumb_path)
        if hit is not None:
            return hit
        p = abs_path(it.thumb_path)
        if not p.exists():
            return None
        pm = QPixmap(str(p))
        if pm.isNull():
            return None
        pm = pm.scaledToHeight(THUMB_H, Qt.SmoothTransformation)
        self._pix[it.thumb_path] = pm
        return pm

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:
        it: Item | None = index.data(Qt.UserRole)
        if it is None:
            super().paint(painter, option, index)
            return

        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)

        sel = bool(option.state & QStyle.State_Selected)
        hov = (not sel) and index.row() == self.hover_row
        r = option.rect.adjusted(2, 2, -2, -2)

        # 卡片底：进度色 > 锚点色（盖过选中蓝） > 选中深蓝 > 悬浮浅蓝
        iid = int(it.id or 0)
        progressed = bool(iid) and iid in self.progress_ids
        marked = (self.marked_color is not None and iid
                  and iid == int(self.marked_id))
        if progressed:
            edge = fill = QColor("#FF9966")
        elif marked:
            edge, fill = self.marked_color, self.marked_color
        elif sel:
            edge, fill = QColor("#0078D7"), QColor("#0078D7")
        elif hov:
            edge, fill = QColor("#7FB0E8"), QColor("#D8E9FB")
        else:
            edge, fill = QColor("#E3E7EB"), QColor("#FFFFFF")
        painter.setPen(QPen(edge, 1))
        painter.setBrush(fill)
        painter.drawRoundedRect(r, 8, 8)

        fg = QColor("#1A1A1A") if (progressed or marked) else (
            QColor("#FFFFFF") if sel else QColor("#1A1A1A"))
        tag_fg = QColor("#1A1A1A") if progressed else (
            QColor("#DCE8F7") if sel else (QColor("#1A1A1A") if marked else QColor("#9AA5B1")))
        x = r.left() + CARD_PAD
        cy = r.center().y()

        # 序号
        painter.setFont(self.font)
        painter.setPen(fg)
        painter.drawText(QRect(x, r.top(), 30, r.height()),
                         Qt.AlignLeft | Qt.AlignVCenter, f"{index.row() + 1:2d}")
        x += 34

        # 缩略图
        if it.kind == KIND_IMAGE:
            pm = self._thumb(it)
            if pm is not None:
                box = QRect(x, cy - pm.height() // 2, pm.width(), pm.height())
                painter.fillRect(box, QColor("#FFFFFF") if sel else QColor("#F5F5F5"))
                painter.drawPixmap(box, pm)
                x += pm.width() + 8

        # 类型标签（右对齐）
        tag = ""
        if it.kind == KIND_IMAGE:
            tag = "图片"
        elif it.kind == KIND_FILES:
            tag = "文件"
        elif it.kind == KIND_FOLDER:
            tag = "文件夹"
        elif it.is_html:
            tag = "富文本"
        elif it.is_link:
            tag = "链接"

        tag_w = self.fm.horizontalAdvance(tag) + 14 if tag else 0
        if tag:
            painter.setPen(tag_fg)
            painter.drawText(QRect(r.right() - tag_w - CARD_PAD, r.top(), tag_w, r.height()),
                             Qt.AlignRight | Qt.AlignVCenter, tag)

        # 正文
        body = (it.title or it.content or it.kind_label).replace("\n", " ")
        avail = r.right() - CARD_PAD - tag_w - 6 - x
        if avail > 10:
            painter.setPen(fg)
            painter.drawText(QRect(x, r.top(), avail, r.height()),
                             Qt.AlignLeft | Qt.AlignVCenter,
                             self.fm.elidedText(body, Qt.ElideRight, avail))

        painter.restore()


class QuickPicker(QWidget):
    picked = Signal(object)      # 左键/回车选中的 Item（上屏）
    copy_requested = Signal(object)   # 右键点中的 Item（只复制到剪贴板）
    sequence_started = Signal(int, str)   # Ctrl+左键(后进先出 lifo) / Ctrl+右键(先进先出 fifo)
    sequence_stop = Signal()     # 点了「停止连续粘贴」
    closed = Signal()            # 关掉了（Esc / 点外面 / 选完），供外面放引用

    # 连续粘贴锚点颜色 / 已贴进度颜色
    SEQ_LIFO_COLOR = "#84DE02"
    SEQ_FIFO_COLOR = "#9861EB"
    SEQ_PROGRESS_COLOR = "#FF9966"

    WIDTH = 440
    MAX_ROWS = 10
    CHUNK = 60                   # 先建这么多行，滚到底再追加

    def __init__(self, items: list[Item], start: int = 0, cfg=None):
        super().__init__(None, Qt.Popup | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_DeleteOnClose, False)
        self.cfg = cfg
        self._items = items
        self._start = max(0, min(start, max(0, len(items) - 1)))
        self._seq_active = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.card = QFrame()
        self.card.setObjectName("pickerCard")
        self.card.setStyleSheet(
            "#pickerCard{background:#FFFFFF;border:1px solid #C9D0D8;border-radius:8px;}")

        inner = QVBoxLayout(self.card)
        inner.setContentsMargins(0, 0, 0, 0)
        inner.setSpacing(0)

        # ---- 标题栏：可拖动 + 固定按钮（固定后变成常驻小窗口，选完不自动消失）
        self._pinned = False
        self._drag_off = None
        self._switching_flags = False    # 切换窗口类型时 hideEvent 不算关闭
        self.bar = QFrame()
        self.bar.setObjectName("pickerBar")
        self.bar.setFixedHeight(26)
        self.bar.setStyleSheet(
            "#pickerBar{background:#F3F6FA;border:none;"
            "border-bottom:1px solid #E3E7EB;"
            "border-top-left-radius:8px;border-top-right-radius:8px;}")
        bar_lay = QHBoxLayout(self.bar)
        bar_lay.setContentsMargins(9, 0, 4, 0)
        bar_lay.setSpacing(4)
        self.TITLE_DEFAULT = "左键上屏 · 右键复制"
        self.bar_label = QLabel(self.TITLE_DEFAULT)
        self.bar_label.setStyleSheet(
            "color:#6A7A8A;font-size:8pt;background:transparent;border:none;")
        bar_lay.addWidget(self.bar_label)
        bar_lay.addStretch(1)
        btn_style = (
            "QPushButton{border:none;background:transparent;color:#5A6B7C;"
            "padding:1px 7px;border-radius:3px;font-size:8pt;}"
            "QPushButton:hover{background:#E3EAF2;color:#1A1A1A;}"
            "QPushButton:checked{background:#0078D7;color:#FFFFFF;}")
        self.stop_btn = QPushButton("停止连续")
        self.stop_btn.setFocusPolicy(Qt.NoFocus)
        self.stop_btn.setStyleSheet(
            "QPushButton{border:none;background:#E74C3C;color:#FFFFFF;"
            "padding:1px 7px;border-radius:3px;font-size:8pt;}"
            "QPushButton:hover{background:#C0392B;}")
        self.stop_btn.setToolTip("停止连续粘贴")
        self.stop_btn.hide()
        bar_lay.addWidget(self.stop_btn)
        self.pin_btn = QPushButton("固定")
        self.pin_btn.setCheckable(True)
        self.pin_btn.setFocusPolicy(Qt.NoFocus)
        self.pin_btn.setStyleSheet(btn_style)
        self.pin_btn.setToolTip("固定后窗口不自动消失，可连续复制/粘贴")
        self.close_btn = QPushButton("×")
        self.close_btn.setFocusPolicy(Qt.NoFocus)
        self.close_btn.setStyleSheet(btn_style)
        bar_lay.addWidget(self.pin_btn)
        bar_lay.addWidget(self.close_btn)
        self.bar.installEventFilter(self)
        self.bar_label.installEventFilter(self)
        inner.addWidget(self.bar)

        body = QWidget()
        body.setStyleSheet("background:transparent;")
        body_lay = QVBoxLayout(body)
        body_lay.setContentsMargins(5, 5, 5, 5)
        body_lay.setSpacing(0)

        self.list = QListWidget()
        self.list.setFrameShape(QListWidget.NoFrame)
        self.list.setVerticalScrollMode(QListWidget.ScrollPerPixel)
        self.list.setSpacing(GAP)
        self.list.setStyleSheet(
            "QListWidget{background:transparent;border:none;outline:none;}"
            "QScrollBar:vertical{width:8px;background:transparent;margin:0;}"
            "QScrollBar::handle:vertical{background:#C8C8C8;border-radius:4px;min-height:24px;}"
            "QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical{height:0;}"
        )
        self.delegate = PickerDelegate(cfg, self)
        self.list.setItemDelegate(self.delegate)

        body_lay.addWidget(self.list)
        inner.addWidget(body, 1)
        outer.addWidget(self.card)
        self.pin_btn.toggled.connect(self._on_pin_toggled)
        self.close_btn.clicked.connect(self._close_clicked)
        self.stop_btn.clicked.connect(self.sequence_stop.emit)
        # 右下角尺寸拖拽柄：固定后可以拉大看更多行 / 收窄窗口
        self.grip = QSizeGrip(self)
        self.grip.setFixedSize(16, 16)
        self.grip.hide()

        self.list.itemClicked.connect(self._choose)
        self.list.itemActivated.connect(self._choose)
        # 焦点在 QListWidget 上，键盘事件被它自己吃掉，父窗口的 keyPressEvent
        # 根本收不到（所以之前只有鼠标点击能上屏）。装个事件过滤器直接在
        # 列表上拦回车 / Esc。
        self.list.installEventFilter(self)
        # 悬浮高亮：QListWidget 不会自动把 State_MouseOver 交给 delegate，
        # 自己记「鼠标在哪一行」，delegate 画的时候读 hover_row
        self.list.setMouseTracking(True)
        self.list.viewport().setMouseTracking(True)
        self.list.viewport().installEventFilter(self)
        self.list.itemEntered.connect(
            lambda item: self._set_hover(self.list.row(item)))
        # 懒加载：一次塞几千个 QListWidgetItem 要白吃十几兆，而且开窗卡。
        # 先建一屏多，滚到底 / 按到下边界时再追加，滚动体验不变。
        self._rows = 0
        # 悬浮提示：鼠标在某行停一会儿再弹，别划过就闪
        self._tip_timer = QTimer(self)
        self._tip_timer.setSingleShot(True)
        self._tip_timer.setInterval(320)
        self._tip_timer.timeout.connect(self._show_row_tip)
        self._tip = tips.HoverTip()
        self.list.verticalScrollBar().valueChanged.connect(self._maybe_more)
        self._ensure_rows(max(self._start + 1, self.CHUNK))

    def _ensure_rows(self, n: int) -> None:
        n = min(n, len(self._items))
        while self._rows < n:
            it = self._items[self._rows]
            row = QListWidgetItem()
            row.setData(Qt.UserRole, it)
            self.list.addItem(row)
            self._rows += 1

    def refresh_items(self, items: list[Item]) -> None:
        """固定模式下刷新列表内容（新复制的条目会出现在最上面）。"""
        cur = self.list.currentItem()
        cur_it = cur.data(Qt.UserRole) if cur is not None else None
        cur_id = int(getattr(cur_it, "id", 0) or 0)
        self._items = items
        self.list.clear()
        self._rows = 0
        self.delegate.hover_row = -1
        self._tip_timer.stop()
        self._tip.hide_tip()
        self._ensure_rows(max(self._start + 1, self.CHUNK))
        row = -1
        if cur_id:
            for i in range(self._rows):
                it = self.list.item(i).data(Qt.UserRole)
                if it is not None and int(it.id or 0) == cur_id:
                    row = i
                    break
        if row < 0 and self._rows:
            row = min(self._start, self._rows - 1)
        if row >= 0:
            self.list.setCurrentRow(row)
            self.list.scrollToItem(self.list.item(row))

    def _maybe_more(self, value: int) -> None:
        sb = self.list.verticalScrollBar()
        if value >= sb.maximum() - 2 and self._rows < len(self._items):
            self._ensure_rows(self._rows + self.CHUNK)

    # ------------------------------------------------------------ 显示
    def show_at(self, pos: QPoint) -> None:
        rows = min(len(self._items), self.MAX_ROWS)
        # 高度按前 N 行的实际行高累加（图片行比文本行高），外加标题栏
        h = 10 + self.bar.height() + 1
        for i in range(rows):
            h += self.delegate.row_height(self.list.model().index(i, 0)) + GAP
        w = self.WIDTH
        saved = self._saved_size()
        if saved is not None:
            w, h = saved
        scr = QGuiApplication.screenAt(pos) or QGuiApplication.primaryScreen()
        area = scr.availableGeometry()
        x = min(max(area.left() + 4, pos.x()), area.right() - w - 4)
        y = min(max(area.top() + 4, pos.y()), area.bottom() - h - 4)
        self.setGeometry(QRect(x, y, w, h))
        # Popup 由 Qt 自己 grab 键盘鼠标，不需要也不该调 activateWindow()
        self.show()
        self.list.setFocus()
        self.list.setCurrentRow(self._start)
        self.list.scrollToItem(self.list.item(self._start))

    # ------------------------------------------------------------ 尺寸记忆
    def _saved_size(self) -> tuple[int, int] | None:
        try:
            raw = str((self.cfg or {}).get("picker_size", "") or "")
            w, h = (int(v) for v in raw.split(","))
        except Exception:
            return None
        if w < 220 or h < 120:
            return None
        return w, h

    def _save_size(self) -> None:
        if self.cfg is None or not self._pinned:
            return
        try:
            g = self.geometry()
            self.cfg["picker_size"] = f"{g.width()},{g.height()}"
        except Exception:
            pass

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        if hasattr(self, "grip"):
            self.grip.move(self.width() - 18, self.height() - 18)
            self.grip.raise_()

    # ------------------------------------------------------------ 连续粘贴锚点
    def set_sequence_mark(self, row: int, mode: str) -> None:
        if not (0 <= row < len(self._items)):
            return
        it = self._items[row]
        color = self.SEQ_LIFO_COLOR if mode == "lifo" else self.SEQ_FIFO_COLOR
        self.delegate.marked_id = int(it.id or 0)
        self.delegate.marked_color = QColor(color)
        self.delegate.progress_ids.clear()
        self._seq_active = True
        # 按钮直接写明当前模式
        self.stop_btn.setText(("后进先出" if mode == "lifo" else "先进先出") + " · 停止")
        self.stop_btn.show()
        self.bar_label.setText(self.TITLE_DEFAULT)
        self.list.viewport().update()

    def set_sequence_remaining(self, n: int) -> None:
        """标题栏显示连续粘贴剩余条数。"""
        if self._seq_active:
            self.bar_label.setText(f"{self.TITLE_DEFAULT} · 剩余 {max(0, int(n))} 条")

    def advance_sequence_progress(self, item_id: int) -> None:
        """某条已经贴出去了：标成进度色 #FF9966。"""
        iid = int(item_id or 0)
        if iid:
            self.delegate.progress_ids.add(iid)
            self.list.viewport().update()

    def clear_sequence_mark(self) -> None:
        self.delegate.marked_id = 0
        self.delegate.marked_color = None
        self.delegate.progress_ids.clear()
        self._seq_active = False
        self.stop_btn.hide()
        self.stop_btn.setText("停止连续")
        self.bar_label.setText(self.TITLE_DEFAULT)
        self.list.viewport().update()

    # ------------------------------------------------------------ 交互
    def _set_hover(self, row: int) -> None:
        if row != self.delegate.hover_row:
            self.delegate.hover_row = row
            self.list.viewport().update()
            # 换行了就重新计时；鼠标离开就立刻收掉旧提示
            self._tip_timer.stop()
            if row < 0:
                self._tip.hide_tip()
            else:
                self._tip_timer.start()

    def _show_row_tip(self) -> None:
        row = self.delegate.hover_row
        if row < 0:
            return
        it = self.list.item(row)
        if it is None:
            return
        r = self.list.visualItemRect(it)
        anchor = QRect(self.list.viewport().mapToGlobal(r.topLeft()), r.size())
        self._tip.show_for(it.data(Qt.UserRole), anchor)

    # ------------------------------------------------------------ 固定 / 拖动
    def _close_clicked(self) -> None:
        """点标题栏的 ×：隐藏并关闭（固定成 Qt.Window 后单 hide 不可靠）。"""
        self.hide()
        self.close()

    def _on_pin_toggled(self, on: bool) -> None:
        self._pinned = bool(on)
        self.pin_btn.setText("已固定" if on else "固定")
        pos = self.pos()
        self._switching_flags = True
        try:
            self._tip.hide_tip()
            if self._pinned:
                # 不再是 Popup：点外面不会自动关，选完也不消失，可拖动、置顶。
                # 用 Qt.Window 而不是 Qt.Tool：Tool 窗口在程序失焦（粘贴时焦点
                # 去目标窗口）会被系统自动隐藏，连续粘贴就断了
                self.setWindowFlags(Qt.Window | Qt.FramelessWindowHint
                                    | Qt.WindowStaysOnTopHint)
            else:
                self.setWindowFlags(Qt.Popup | Qt.FramelessWindowHint)
            self.move(pos)
            self.show()
        finally:
            self._switching_flags = False
        if self._pinned:
            self.grip.show()
            self.grip.raise_()
            try:
                self.raise_()
                self.activateWindow()
            except Exception:
                pass
        else:
            self.grip.hide()
        self.list.setFocus()

    def eventFilter(self, obj, ev) -> bool:
        """列表上的回车 / Esc 在这里拦，父窗口的 keyPressEvent 收不到。"""
        # 标题栏拖动窗口
        if obj in (getattr(self, "bar", None), getattr(self, "bar_label", None)):
            t = ev.type()
            if t == QEvent.MouseButtonPress and ev.button() == Qt.LeftButton:
                self._drag_off = ev.globalPosition().toPoint() - self.frameGeometry().topLeft()
                return True
            if (t == QEvent.MouseMove and self._drag_off is not None
                    and (ev.buttons() & Qt.LeftButton)):
                self.move(ev.globalPosition().toPoint() - self._drag_off)
                return True
            if t == QEvent.MouseButtonRelease:
                self._drag_off = None
                return True
            return False
        # 悬浮：直接按鼠标坐标算行号，不依赖 QListWidget 的 itemEntered
        # （那个信号要求视口开了鼠标跟踪才发，行为在个别环境下不稳）
        if obj is self.list.viewport():
            t = ev.type()
            if t == QEvent.MouseMove:
                idx = self.list.indexAt(ev.position().toPoint())
                self._set_hover(idx.row() if idx.isValid() else -1)
            elif t == QEvent.Leave:
                self._set_hover(-1)
            elif t == QEvent.MouseButtonPress and ev.button() == Qt.RightButton:
                idx = self.list.indexAt(ev.position().toPoint())
                row = self.list.item(idx.row()) if idx.isValid() else None
                if (ev.modifiers() & Qt.ControlModifier):
                    # Ctrl+右键 = 先进先出（从这条往上到第 1 条），条目变紫
                    if row is not None:
                        self._tip.hide_tip()
                        self.sequence_started.emit(idx.row(), "fifo")
                    return True
                # 右键 = 只复制到剪贴板，不贴出去；没固定时关掉浮窗
                if row is not None:
                    it = row.data(Qt.UserRole)
                    self._tip.hide_tip()
                    if it is not None:
                        self.copy_requested.emit(it)
                    if not self._pinned:
                        self.hide()
                    return True
            elif (t == QEvent.MouseButtonPress and ev.button() == Qt.LeftButton
                    and (ev.modifiers() & Qt.ControlModifier)):
                # Ctrl+左键 = 后进先出（从第 1 条往下到这条），条目变绿
                idx = self.list.indexAt(ev.position().toPoint())
                if idx.isValid():
                    self._tip.hide_tip()
                    self.sequence_started.emit(idx.row(), "lifo")
                    return True
        if obj is self.list and ev.type() == QEvent.KeyPress:
            key = ev.key()
            if key in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
                self._choose(self.list.currentItem())
                return True
            if key == Qt.Key_Escape:
                self.hide()
                return True
            if key == Qt.Key_Down and self.list.currentRow() >= self._rows - 2:
                # 走到还没建出来的行之前先把后面的补上
                self._ensure_rows(self._rows + self.CHUNK)
        return super().eventFilter(obj, ev)

    def keyPressEvent(self, e) -> None:
        if e.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            self._choose(self.list.currentItem())
        elif e.key() == Qt.Key_Escape:
            self.hide()
        elif e.key() == Qt.Key_Down and self.list.currentRow() >= self._rows - 2:
            # 方向键走到还没建出来的行之前，先把后面的补上，
            # 否则滚到底就动不了了
            self._ensure_rows(self._rows + self.CHUNK)
            super().keyPressEvent(e)
        else:
            super().keyPressEvent(e)

    def hideEvent(self, e) -> None:
        super().hideEvent(e)
        self._save_size()
        self._tip.hide_tip()
        self._set_hover(-1)      # 下次打开别留着上次的悬浮高亮
        if not self._switching_flags:
            self.closed.emit()

    def _choose(self, row) -> None:
        if row is None:
            return
        it = row.data(Qt.UserRole)
        # 先发 picked 再 hide：hide 会触发 closed，外面收到就放引用，
        # 引用一放这个对象可能立刻被回收，之后再发信号就不安全了
        if it is not None:
            self.picked.emit(it)
        if not self._pinned:
            self.hide()      # 固定模式下选完保持打开，方便连续复制/粘贴
