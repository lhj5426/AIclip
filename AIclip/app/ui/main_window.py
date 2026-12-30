"""主窗口：横向标签 + 垂直列表 + 底部搜索。

交互完全沿用 Clipdiary 的肌肉记忆：
  打开就能打字搜索 / 上下键选择 / 回车直贴 / Ctrl+C 只复制 / 空格看大图
新增的是：图片真缩略图、缩略图尺寸可调、跨标签一键搜全部。
"""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import replace

from PySide6.QtCore import (
    QAbstractListModel, QEvent, QItemSelectionModel, QMimeData, QModelIndex,
    QPoint, QRect, QSize, Qt, QTimer, Signal,
)
from PySide6.QtGui import (
    QAction, QClipboard, QCursor, QFont, QFontMetrics, QGuiApplication, QIcon,
    QKeyEvent, QKeySequence, QPixmap, QShortcut,
)
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QButtonGroup, QComboBox, QDialog, QFrame, QHBoxLayout,
    QLabel, QLineEdit, QListView,
    QMainWindow, QMenu, QMessageBox, QPushButton, QSizeGrip, QSizePolicy, QStyle,
    QStyleOptionMenuItem, QTabBar, QToolBar, QVBoxLayout, QWidget, QWidgetAction,
)

from .. import storage, winutil
from ..clipboard import ClipboardWatcher, has_content, looks_rich
from ..config import CONFIG, Config
from ..db import (
    KIND_FILES, KIND_FOLDER, KIND_IMAGE, KIND_LABEL, KIND_LINK, KIND_TEXT,
    Database, Item, remove_time_tokens,
)
from ..library import HISTORY, Library
from ..keyhook import LowLevelKeyHook
from ..sound import SoundPlayer
from ..zhconv import to_simplified
from . import tips
from .editor import RichEditor
from .picker import QuickPicker
from .item_delegate import ROLE_ITEM, SLOT_CHARS, ItemDelegate
from .peek import ItemPeek
from .preview import PreviewWindow
from .image_viewer import ImageViewerWindow
from .settings_dialog import SettingsDialog
from .burst_view import BurstDialog
from .time_filter import TimeFilterDialog
from .tag_dialog import TagDialog, normalize_tags

# 类型过滤栏里「星标」那个按钮的标记值。真实的 kind 只到 4，
# 这里用一个不会撞车的数当虚拟类型，_query_args 里翻译成 starred_only
# 就地粘贴菜单的样式：跟快捷选择小窗同一套卡片风（白底圆角条目 + 蓝底选中）
_PASTE_MENU_QSS = (
    "QMenu{background:#FFFFFF;border:1px solid #C9D0D8;border-radius:8px;"
    "padding:0px 3px 4px 3px;}"
    "QMenu::item{background:#FFFFFF;border:1px solid #E3E7EB;border-radius:8px;"
    "padding:6px 24px 6px 12px;margin:3px 4px;"
    "font-family:'Microsoft YaHei UI';font-size:10pt;color:#1A1A1A;}"
    "QMenu::item:selected{background:#0078D7;border-color:#0078D7;color:#FFFFFF;}"
    "QMenu::item:disabled{color:#B0B0B0;border-color:#EEEEEE;}"
    "QMenu::separator{height:1px;background:#E0E0E0;margin:4px 8px;}"
    "QMenu::right-arrow{width:10px;height:10px;margin-right:6px;}"
)

FILTER_STARRED = 100
FILTER_DISK = 101        # 「硬盘」分类：只留本地磁盘路径文本（见 db.py disk_only）

class _PasteMenu(QMenu):
    """就地粘贴菜单：固定后右下角带尺寸拖拽柄，可以拖大/拖窄。

    QMenu 的条目宽度默认按最长那条文字算死，窗口拖窄后条目矩形不会跟着缩，
    右侧子菜单箭头会被裁到窗口外。这里在缩放时按当前宽度重新省略每条文字，
    条目和箭头就跟着宽度走。
    """

    def __init__(self, parent=None, cfg=None):
        super().__init__(parent)
        self.cfg = cfg
        self.grip = QSizeGrip(self)
        self.grip.setFixedSize(16, 16)
        self.grip.hide()
        self._full_texts: dict = {}
        self._fitting = False

    def apply_saved_size(self) -> None:
        """按内容定大小：宽度要能放下标题栏文字和条目，高度贴合条目。"""
        try:
            sh = self.sizeHint()
            natural_w, natural_h = int(sh.width()), int(sh.height())
        except Exception:
            natural_w, natural_h = 0, 120
        hdr_w = 0
        try:
            hdr_w = int(self._hdr.preferred_width())
        except Exception:
            pass
        w = max(natural_w, hdr_w, 180)
        h = max(120, natural_h)
        self.resize(w, h)
        self._place_grip()
        self._fit_texts()

    def save_size(self) -> None:
        if self.cfg is None:
            return
        try:
            g = self.geometry()
            if g.width() >= 180 and g.height() >= 120:
                self.cfg["paste_menu_size"] = f"{g.width()},{g.height()}"
        except Exception:
            pass

    def hideEvent(self, e):
        self.save_size()
        super().hideEvent(e)

    def set_pinned(self, on: bool) -> None:
        self.grip.setVisible(bool(on))
        if on:
            self._place_grip()

    def _place_grip(self) -> None:
        self.grip.move(self.width() - 18, self.height() - 18)
        self.grip.raise_()

    def _fit_texts(self) -> None:
        """按当前宽度把条目文字重新省略（原文存 _full_texts，拖宽能还原）。"""
        w = self.width() - 8      # 左右留白：padding 3px + border 1px
        if w <= 0:
            return
        font = QFont(self.font())
        font.setFamily("Microsoft YaHei UI")
        font.setPointSize(10)
        fm = QFontMetrics(font)
        items = []
        for a in self.actions():
            if a.isSeparator() or not a.text():
                continue
            full = self._full_texts.get(a)
            if full is None:
                full = a.text()
                self._full_texts[a] = full
            opt = QStyleOptionMenuItem()
            opt.initFrom(self)
            opt.text = ""
            opt.font = font
            opt.icon = a.icon()
            opt.menuItemType = QStyleOptionMenuItem.Normal
            base = self.style().sizeFromContents(
                QStyle.CT_MenuItem, opt, QSize(0, 0), self).width()
            items.append((a, full, base))
        if not items:
            return
        self._fitting = True
        try:
            extra = 0
            for _ in range(8):
                for a, full, base in items:
                    avail = max(0, w - base - extra)
                    text = fm.elidedText(full, Qt.ElideRight, avail) if avail > 0 else ""
                    if a.text() != text:
                        a.setText(text)
                # 条目实际宽度跟目标宽度对齐（宽了要收、窄了要放，别留大白边）
                geo = max(self.actionGeometry(a).width() for a, _, _ in items)
                diff = geo - w
                if abs(diff) <= 2:
                    break
                extra += diff
        finally:
            self._fitting = False

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._place_grip()
        if not self._fitting:
            self._fit_texts()

    def showEvent(self, e):
        super().showEvent(e)
        self._place_grip()


class _MenuHeader(QWidget):
    """就地粘贴菜单的标题栏：跟快捷小窗标题栏同款浅灰条（#F3F6FA + 下边框）。"""

    def __init__(self, menu: QMenu, on_pin, parent=None):
        super().__init__(parent)
        self._menu = menu
        self._off = None
        self.setFixedHeight(26)
        # 普通 QWidget 不设这个不会画样式表里的背景色（之前一直是白的）
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setStyleSheet(
            "QWidget{background:#F3F6FA;border:none;"
            "border-bottom:1px solid #E3E7EB;"
            "border-top-left-radius:8px;border-top-right-radius:8px;}")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(9, 0, 4, 0)
        lay.setSpacing(4)
        # 标题栏要完整显示这句提示，宽度由它和按钮一起撑开
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._lbl_full = "左键上屏 · 右键复制"
        self.lbl = QLabel(self._lbl_full)
        self.lbl.setStyleSheet(
            "color:#6A7A8A;font-size:8pt;background:transparent;border:none;")
        lay.addWidget(self.lbl, 1)
        btn_style = (
            "QPushButton{border:none;background:transparent;color:#5A6B7C;"
            "padding:1px 7px;border-radius:3px;font-size:8pt;}"
            "QPushButton:hover{background:#E3EAF2;color:#1A1A1A;}"
            "QPushButton:checked{background:#0078D7;color:#FFFFFF;}")
        self.pin_btn = QPushButton("固定")
        self.pin_btn.setCheckable(True)
        self.pin_btn.setFocusPolicy(Qt.NoFocus)
        self.pin_btn.setStyleSheet(btn_style)
        self.pin_btn.setToolTip("固定后菜单不会自动消失，可连续点击复制/粘贴")
        self.close_btn = QPushButton("×")
        self.close_btn.setFocusPolicy(Qt.NoFocus)
        self.close_btn.setStyleSheet(btn_style)
        lay.addWidget(self.pin_btn)
        lay.addWidget(self.close_btn)
        self.lbl.installEventFilter(self)
        self.pin_btn.toggled.connect(on_pin)
        self.close_btn.clicked.connect(menu.hide)

    def eventFilter(self, obj, ev):
        if obj is self.lbl:
            t = ev.type()
            if t == QEvent.MouseButtonPress and ev.button() == Qt.LeftButton:
                self._start_drag(ev)
                return True
            if (t == QEvent.MouseMove and self._off is not None
                    and (ev.buttons() & Qt.LeftButton)):
                self._drag(ev)
                return True
            if t == QEvent.MouseButtonRelease:
                self._off = None
                return True
        return super().eventFilter(obj, ev)

    def _start_drag(self, ev) -> None:
        self._off = ev.globalPosition().toPoint() - self._menu.frameGeometry().topLeft()

    def _drag(self, ev) -> None:
        self._menu.move(ev.globalPosition().toPoint() - self._off)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._start_drag(e)
            e.accept()
            return
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if self._off is not None and (e.buttons() & Qt.LeftButton):
            self._drag(e)
            e.accept()
            return
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        self._off = None
        super().mouseReleaseEvent(e)

    def preferred_width(self) -> int:
        """标题栏完整显示「左键上屏 · 右键复制」和两个按钮需要的宽度。"""
        fm = self.lbl.fontMetrics()
        text_w = fm.horizontalAdvance(self._lbl_full) + 6
        return (9 + text_w + 4
                + self.pin_btn.sizeHint().width() + 4
                + self.close_btn.sizeHint().width() + 6)



class ItemModel(QAbstractListModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._items: list[Item] = []

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._items)

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):
        if not index.isValid() or not (0 <= index.row() < len(self._items)):
            return None
        if role == ROLE_ITEM:
            return self._items[index.row()]
        if role == Qt.DisplayRole:
            return self._items[index.row()].title
        return None

    def set_items(self, items: list[Item]) -> None:
        self.beginResetModel()
        self._items = items
        self.endResetModel()

    def prepend_item(self, item: Item) -> None:
        """在最上面插一条（捕获新内容时用，避免整表重查重排）。"""
        self.beginInsertRows(QModelIndex(), 0, 0)
        self._items.insert(0, item)
        self.endInsertRows()

    def append_items(self, items: list[Item]) -> None:
        """分页续加载：只插入新增部分，不重置模型（避免滚动条跳动）。"""
        if not items:
            return
        start = len(self._items)
        self.beginInsertRows(QModelIndex(), start, start + len(items) - 1)
        self._items.extend(items)
        self.endInsertRows()

    # ---- 拖拽支持：QListView 起拖要求 model 提供 mimeData
    def flags(self, index):
        base = super().flags(index)
        if index.isValid():
            return base | Qt.ItemIsDragEnabled | Qt.ItemIsDropEnabled
        return base | Qt.ItemIsDropEnabled

    def mimeTypes(self) -> list[str]:
        return ["application/x-clipdesk-item"]

    def mimeData(self, indexes):
        md = QMimeData()
        md.setData("application/x-clipdesk-item", b"1")
        return md

    def item_at(self, row: int) -> Item | None:
        return self._items[row] if 0 <= row < len(self._items) else None

    def row_of(self, item_id: int) -> int:
        for i, it in enumerate(self._items):
            if it.id == item_id:
                return i
        return -1


class ItemListView(QListView):
    """支持拖拽排序的列表。

    QListView 自带的 InternalMove 要走 model.dropMimeData，我们没实现；
    这里直接接管 dropEvent，把「从第几行拖到第几行」抛给窗口去改排序键。
    """

    moved = Signal(int, int)
    # 鼠标划到哪一行。悬浮预览用它：不用先选中也能看那条的信息
    hovered = Signal(QModelIndex)

    def __init__(self, parent=None):
        super().__init__(parent)
        # 按整行滚动：像素滚动会把行切成半截，顶部那条永远只露半个字。
        # 整行滚动后顶端一定对齐到行边界。
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerItem)
        self._hover_row = -1

    def mouseMoveEvent(self, e) -> None:
        super().mouseMoveEvent(e)
        idx = self.indexAt(e.position().toPoint())
        row = idx.row() if idx.isValid() else -1
        if row != self._hover_row:
            self._hover_row = row
            self.hovered.emit(idx)

    def leaveEvent(self, e) -> None:
        super().leaveEvent(e)
        self._hover_row = -1
        self.hovered.emit(QModelIndex())

    def dropEvent(self, e) -> None:
        src = self.currentIndex().row()
        pos = e.position().toPoint()
        idx = self.indexAt(pos)
        dst = idx.row() if idx.isValid() else self.model().rowCount() - 1
        if src >= 0 and dst >= 0 and src != dst:
            self.moved.emit(src, dst)
            e.accept()
            return
        e.ignore()


class ClipStrip(QWidget):
    """窗口顶部那条「当前剪贴板」：只读、单行、超长自动省略。

    它在列表外面，所以切分类（全部/文本/图片…）、切库（pin/历史…）都不动，
    显示的永远是系统剪贴板此刻的内容，不是列表里选中的条目。
    左键点一下就清空系统剪贴板。
    """

    clicked = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(28)
        # 这条绝对不能参与窗口最小尺寸计算：QLabel 会按整段文字算最小宽度，
        # 结果窗口被撑到「最长那行字那么宽」，再也拖不小（实测卡在 832px）
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.setStyleSheet(
            "background:#EAF3FB;border-bottom:1px solid #C7D6E6;")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(9, 0, 9, 0)
        lay.setSpacing(0)

        self.value = QLabel("")
        self.value.setStyleSheet(
            "color:#1A1A1A;font-size:9.5pt;background:transparent;")
        # 宽度完全由父布局决定，文字多长都不影响尺寸；省略号自己算
        self.value.setMinimumWidth(0)
        self.value.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        # 让鼠标事件穿过文字标签落到整条上，这样整条都能触发悬浮预览
        self.value.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        lay.addWidget(self.value, 1)

        self._full = ""
        self._shown = ""

    def set_content(self, text: str, gray: bool = False,
                    rich: bool = False) -> None:
        """gray=True 用于「图片 / 文件 / 空」这种提示，压暗一点。

        rich=True 表示剪贴板里是富文本：用跟列表序号一样的纯蓝，
        这样同样一段文字，能一眼看出它带格式（粘贴出去效果不一样）。
        """
        self._full = text or ""
        if gray:
            color = "#8899AA"
        elif rich:
            color = "#0000FF"
        else:
            color = "#1A1A1A"
        self.value.setStyleSheet(
            "color:%s;font-size:9.5pt;background:transparent;" % color)
        self.value.setToolTip(self._full)
        self._apply_elide()

    def _apply_elide(self) -> None:
        # 用整条自己的宽度算，别用标签宽度：标签宽度要等布局跑完才准，
        # 拿它算会在拖动窗口时反复改文字、反复触发布局，拖起来一顿一顿的
        w = self.width() - 22
        fm = self.value.fontMetrics()
        text = self._full if w <= 0 else fm.elidedText(self._full, Qt.ElideRight, w)
        if text != self._shown:
            self._shown = text
            self.value.setText(text)

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self._apply_elide()

    def mouseReleaseEvent(self, e) -> None:
        # 用松手判断，拖动/划过去不会误触发
        if e.button() == Qt.LeftButton and self.rect().contains(e.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(e)


class MainWindow(QMainWindow):
    def __init__(self, library: Library, cfg: Config, watcher: ClipboardWatcher):
        super().__init__()
        self.library = library
        self.cfg = cfg
        self.watcher = watcher
        self.db = library.db
        self.watcher.captured.connect(self._on_captured)
        self.watcher.capture_pending.connect(self._on_capture_pending)

        # 剪贴板宏（脚本 + 触发器）
        from ..macros import MacroEngine
        self.macros = MacroEngine(write_clipboard=self._macro_write_clipboard,
                                  notify=self._macro_notify,
                                  play_sound=self._macro_play_sound,
                                  adjacent_text=self._adjacent_history_text,
                                  history_has=self._history_has_text,
                                  list_text=self._history_line_text,
                                  item_text=self._item_text_by_id)
        # 给触发器编辑里的「添加前后缀」预览用：返回最近的历史文本（新的在前）
        self.macros.history_recent = self._recent_history_texts
        self.macros.item_text_by_id = self._item_text_by_id
        self.macros.set_enabled(bool(self.cfg["triggers_enabled"]))
        self.watcher.text_captured.connect(self._on_text_captured)

        self._target_hwnd = 0
        self._search_all = False
        self._all_scope = False      # 当前这次查询是不是跨库
        self._paste_menu = None             # 就地粘贴菜单（popup 期间要持有引用）
        self._picker = None                 # 快捷选择浮窗
        self._collapsed: set[int] = set()   # 折叠起来的文件夹 id
        self._roots: list[Item] = []        # 可见的根节点（序号按它编号）
        self._all_items: list[Item] = []    # 本次查询的全部条目（折叠全部要用）
        self._loading = False
        self._suppress_peek = False   # reload 期间不要弹预览浮窗
        self._hover_index = None      # 鼠标当前划过的那一行（悬浮预览用）
        self._jump_id = 0             # 「查看前后历史」要定位到的条目 id
        self._burst_dlg = None        # 大爆炸窗口（非阻塞，留引用防回收）
        self._paste_focus = 0         # 粘贴目标里原本有焦点的控件
        self._img_viewer_hwnd = 0     # 上次打开的看图窗口（F2 复用它切图）
        # 多选合并复制之后，等监听器把合并结果入库，再把它选中。
        # 存的是合并出来的正文——靠内容认条目，比靠 id 稳
        # （去重命中的是旧条目，id 跟新插入的不一样）
        self._await_merge_text = ""
        self._select_text = ""
        self._last_merge_text = ""    # 最近一次多选合并出来的正文
        # 非阻塞编辑框的引用，防止被垃圾回收；关掉时从列表里移除
        self._editors: list = []
        # 上一次响提示音的时间，用来压掉「同一次复制被捕获两次」的重音
        self._last_beep = 0.0
        # 纯文本粘贴热键按住会连发，用这个时间戳去重
        self._plain_paste_ts = 0.0
        # 刚捕获到新条目时，刷新后要回到顶部并选中它（旧版就是这样）
        self._scroll_top = False
        self._new_item_id = 0
        self._seq_items: list[Item] = []   # 连续粘贴序列
        self._seq_pos = 0
        self._seq_mode = "lifo"
        # 连续粘贴用的低级键盘钩子：只在连续粘贴期间启用（不抢注 Ctrl+V 热键）
        self._keyhook = LowLevelKeyHook(self._seq_on_ctrl_v)
        self._args: dict = {}
        self._offset = 0
        self._total = 0
        # 目标窗口追踪：用户切到别的程序时记下来，双击时才有地方可粘。
        # 不能只靠 show_window 那一刻取，从任务栏点回来时前台已经是自己了。
        self._last_external_hwnd = 0
        self.tray_icon = None      # 由 main.py 注入，用于粘贴反馈
        self.sound = SoundPlayer(cfg, self)

        self.setWindowTitle("AIclip")
        self.setWindowIcon(QGuiApplication.windowIcon())
        self.resize(int(cfg["window_w"]), int(cfg["window_h"]))
        self._restore_geometry()

        # 预览浮窗与延迟定时器必须先于 _build_ui 建好：
        # 列表的 currentChanged 在构建过程中就会触发
        self.peek = ItemPeek(self.cfg)
        self._peek_timer = QTimer(self)
        self._peek_timer.setSingleShot(True)
        self._peek_timer.setInterval(int(self.cfg["preview_hover_delay"]))
        self._peek_timer.timeout.connect(self._show_peek)
        # 鼠标从条目移向浮窗的过渡时间：到点还没进浮窗才收起
        self._peek_leave_timer = QTimer(self)
        self._peek_leave_timer.setSingleShot(True)
        self._peek_leave_timer.timeout.connect(self._hide_peek_if_away)
        self.peek.mouse_entered.connect(self._on_peek_mouse_entered)
        self.peek.mouse_left.connect(self._on_peek_mouse_left)
        self.peek.activated.connect(self._on_peek_activated)
        self.peek.edited.connect(self._on_peek_edited)
        self.peek.burst_copy.connect(self._on_peek_burst_copy)
        self.peek.burst_ok.connect(self._on_peek_burst_ok)

        self._build_ui()
        self._build_actions()
        self._build_shortcuts()

        # 大图预览窗按需创建（见 preview_current），启动时不占这 2.3MB
        self.preview: PreviewWindow | None = None
        self.image_viewer: ImageViewerWindow | None = None

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(150)
        self._search_timer.timeout.connect(self.reload)

        self._reload_timer = QTimer(self)
        self._reload_timer.setSingleShot(True)
        self._reload_timer.setInterval(120)
        self._reload_timer.timeout.connect(self.reload)

        self._fg_timer = QTimer(self)
        self._fg_timer.setInterval(400)
        self._fg_timer.timeout.connect(self._track_foreground)
        self._fg_timer.start()

        # 应用级事件过滤器：F2 要抢在 shortcut 之前拦，只能挂在 QApplication 上
        QApplication.instance().installEventFilter(self)

        self.reload_tabs()
        self.apply_thumb_setting()

        # 顶部「当前剪贴板」条：直接盯系统剪贴板，跟捕获开关无关——
        # 监视关掉时用户照样想知道剪贴板里现在是什么。去抖 100ms 是为了
        # 躲开「一次复制连写几种格式」引起的反复读取。
        self._clip_timer = QTimer(self)
        self._clip_timer.setSingleShot(True)
        self._clip_timer.setInterval(100)
        self._clip_timer.timeout.connect(self.refresh_clip_strip)
        # 来源窗口和时刻要在剪贴板刚变的那一瞬间取：等 100ms 去抖结束再取，
        # 用户可能已经切走了，浮窗里就会显示成别的程序
        self._clip_src: tuple[str, str, int] = ("", "", 0)
        self._clip_ts = 0
        QGuiApplication.clipboard().dataChanged.connect(self._on_clip_changed)
        self._clip_src = winutil.foreground_info()
        self._clip_ts = int(time.time())
        self.refresh_clip_strip()

    def _on_clip_changed(self) -> None:
        self._clip_src = winutil.foreground_info()
        self._clip_ts = int(time.time())
        self._clip_timer.start()

    def _clear_clipboard(self) -> None:
        """左键点顶部那条 = 清空系统剪贴板。

        内容已经进过历史（真要紧的话库里还有），所以不弹确认框。
        """
        try:
            QGuiApplication.clipboard().clear()
        except Exception:
            logging.exception("清空剪贴板失败")
        self.peek.hide_peek()
        self.refresh_clip_strip()

    def refresh_clip_strip(self) -> None:
        """把系统剪贴板此刻的内容反映到顶部那条上。

        文本才显示原文（压成一行，超长省略、悬停看全文）；
        图片、文件只显示两个字，别把二进制内容或一长串路径塞进去。
        顺手留一份临时 Item，鼠标移上去时给 peek 显示（跟列表条目同一套浮窗）。
        """
        self._clip_item: Item | None = None
        # 来源程序和时刻跟历史条目一样带上，浮窗里才对得上
        app, title, _hwnd = self._clip_src or ("", "", 0)
        meta = {"src_app": app, "src_title": title,
                "created": self._clip_ts or int(time.time())}
        md = QGuiApplication.clipboard().mimeData()
        if md is None:
            self.clip_strip.set_content("（剪贴板是空的）", gray=True)
            return
        try:
            if md.hasUrls():
                files = [u.toLocalFile() for u in md.urls() if u.toLocalFile()]
                self._clip_item = Item(
                    kind=KIND_FILES,
                    title=f"已复制的文件列表：   {files[0]}" if files else "文件",
                    content=json.dumps(files, ensure_ascii=False), **meta,
                )
                self.clip_strip.set_content("文件", gray=True)
                return
            if md.hasText() and has_content(md.text()):
                text = md.text()
                # 富文本判定跟入库那条路完全一致（clipboard.looks_rich），
                # 否则会出现「顶部条不是蓝字、历史里却带 HTML 标」的自相矛盾
                rich = False
                try:
                    if md.hasHtml():
                        rich = looks_rich(md.html())
                except Exception:
                    rich = False
                flat = " ".join(text.split()) or f"（空白字符 {len(text)} 个）"
                self._clip_item = Item(
                    kind=KIND_TEXT, title=flat[:200],
                    content=text, is_html=1 if rich else 0, **meta,
                )
                self.clip_strip.set_content(flat, rich=rich)
                return
            if md.hasImage():
                img = md.imageData()
                w = h = 0
                if isinstance(img, QPixmap):
                    w, h = img.width(), img.height()
                elif img is not None:
                    w, h = img.width(), img.height()
                self._clip_item = Item(
                    kind=KIND_IMAGE, title="图片", img_w=w, img_h=h, **meta)
                self.clip_strip.set_content("图片", gray=True)
                return
        except Exception:
            logging.exception("读取剪贴板内容失败（顶部条）")
        # 少数程序走延迟渲染/私有格式，Qt 这边取不到文本，用 Win32 兜底
        try:
            t = winutil.clipboard_text()
        except Exception:
            t = ""
        if t and t.strip():
            text = t
            self._clip_item = Item(
                kind=KIND_TEXT, title=" ".join(text.split())[:200], content=text,
                **meta)
            self.clip_strip.set_content(" ".join(text.split()))
            return
        self.clip_strip.set_content("（剪贴板是空的）", gray=True)

    # ================================================================ UI
    def _app_icon(self) -> QIcon:
        ico = self.style().standardIcon(QStyle.SP_FileDialogContentsView)
        return ico

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ---- 工具栏
        self.toolbar = QToolBar()
        self.toolbar.setIconSize(QSize(16, 16))
        self.toolbar.setMovable(False)
        self.toolbar.setStyleSheet(
            "QToolBar{background:#F7F7F7;border-bottom:1px solid #DDD;padding:2px;spacing:2px;}"
            "QToolButton{padding:3px 8px;border:1px solid transparent;border-radius:3px;color:#333;}"
            "QToolButton:hover{background:#E8F0FA;border-color:#C5D9F1;}"
            # 开关类按钮（置顶 / 监视）按下时必须有明显视觉反馈，
            # 否则用户只能靠猜当前是开还是关
            "QToolButton:checked{background:#5B9BD5;color:#FFFFFF;"
            "border:1px solid #3F82BE;font-weight:600;}"
            "QToolButton:checked:hover{background:#4A8AC4;}"
        )
        self.addToolBar(self.toolbar)

        # ---- 第一行：类型过滤（全部 / 文本 / 图片 / 链接 / 文件 / 星标 / 硬盘）
        # 用 QTabBar 而不是按钮排：按钮排的 width 总和会把窗口最小宽度卡住
        # （缩到 314 就拖不动了）；QTabBar 自己会按文字算标签宽，放不下时
        # 原生显示 ◀ ▶ 滚动按钮，缩多窄都行。
        self.kind_bar = QTabBar()
        self.kind_bar.setExpanding(False)
        self.kind_bar.setDrawBase(False)
        self.kind_bar.setStyleSheet(
            "QTabBar{background:#F4F7FA;padding:1px 0;}"
            # 跟下面库标签栏用同一套尺寸：同样的字号（不写 font-size，继承窗口
            # 默认那个）、同样的 padding/margin，这样两排 2 字按钮的留白一样
            "QTabBar::tab{background:transparent;border:1px solid #D3DCE6;"
            "border-radius:4px;padding:4px 7px;margin:5px 2px;"
            "color:#5A6B7C;}"
            "QTabBar::tab:selected{background:#5B9BD5;color:#FFFFFF;"
            "font-weight:600;border-color:#4A8AC4;}"
            "QTabBar::tab:hover:!selected{background:#E8F1FB;color:#2E4A63;}"
        )
        for i, (label, val) in enumerate(
            (("全部", 0), ("文本", KIND_TEXT), ("图片", KIND_IMAGE),
             ("链接", KIND_LINK), ("文件", KIND_FILES), ("星标", FILTER_STARRED),
             ("硬盘", FILTER_DISK))
        ):
            self.kind_bar.addTab(label)
            self.kind_bar.setTabData(i, val)
            if val == FILTER_STARRED:
                self._star_tab_index = i
        self.kind_bar.setCurrentIndex(0)
        self.kind_bar.currentChanged.connect(lambda _: self.reload())
        # 星标过滤的标签：空 = 看全部星标；有值 = 只看星标到该标签的条目
        self._star_filter_tag = ""
        self._star_filter_default = False   # True = 只看「默认星标」（没分类标签的）
        self._star_tab_index = -1
        # 再点一次已选中的「星标」也要弹标签下拉，所以用 tabBarClicked
        self.kind_bar.tabBarClicked.connect(self._on_kind_tab_clicked)
        root.addWidget(self.kind_bar)
        root.addWidget(self._hsep("#CFD9E3"))

        # ---- 第二行：自定义标签（每个库一个）
        # 继续用 QTabBar：标签宽本来就按文字自适应（setExpanding(False)），
        # 之前显宽只是样式表留白太大——把 padding/margin 收紧即可。
        # 溢出的 ◀ ▶ 滚动按钮是 QTabBar 原生绘制的（Windows 11 风格：白/浅底
        # 方块 + 实心三角，只有能翻的方向亮），不用自己仿。
        self.tabbar = QTabBar()
        self.tabbar.setExpanding(False)
        self.tabbar.setDrawBase(False)
        self.tabbar.setStyleSheet(
            "QTabBar{background:#EDEFF2;padding:1px 0;}"
            "QTabBar::tab{background:#E4E8ED;border:1px solid #C9D0D8;border-radius:6px;"
            "padding:4px 7px;margin:5px 2px;color:#4A4A4A;}"
            "QTabBar::tab:selected{background:#FFFFFF;color:#1A1A1A;font-weight:600;"
            "border:1px solid #5B9BD5;}"
            "QTabBar::tab:hover:!selected{background:#D6E6F7;color:#2E4A63;border-color:#9FC0E0;}"
        )
        self.tabbar.currentChanged.connect(self._on_tab_changed)
        self.tabbar.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tabbar.customContextMenuRequested.connect(self._tab_menu)
        root.addWidget(self.tabbar)
        # 标签栏与列表之间的硬分隔线（之前这里没有边界，白底连成一片）
        root.addWidget(self._hsep("#A8B2BD"))

        # ---- 「当前剪贴板」条：常驻，跟列表内容/分类/库都无关
        # 事件过滤器等列表建好再装：装上就会立刻收到 Enter/Show 之类的事件，
        # 而 eventFilter 里要碰 self.view，早装会撞 AttributeError
        self.clip_strip = ClipStrip()
        self.clip_strip.clicked.connect(self._clear_clipboard)
        root.addWidget(self.clip_strip)

        # ---- 列表
        self.model = ItemModel(self)
        self.view = ItemListView()
        self.view.setModel(self.model)
        self.delegate = ItemDelegate(self.cfg, self.view)
        self.view.setItemDelegate(self.delegate)
        self.view.setUniformItemSizes(False)
        self.view.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        # ExtendedSelection：Shift+点击选一段、Ctrl+点击加减单个、Ctrl+A 全选
        self.view.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.view.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.view.setMouseTracking(True)
        # 鼠标事件落在 viewport 上，只开 view 自己的跟踪收不到 move
        self.view.viewport().setMouseTracking(True)
        # 拖拽排序：片段库里允许拖条目调整顺序，历史库不允许（那是流水）
        self.view.setDragEnabled(True)
        self.view.setAcceptDrops(True)
        self.view.setDropIndicatorShown(True)
        self.view.setDragDropMode(QAbstractItemView.DragDrop)
        self.view.moved.connect(self._on_items_moved)
        self.view.setSpacing(0)
        self.view.setFrameShape(QListView.NoFrame)
        # 横向滚动条必须关掉：条目宽度永远不超过视口，本来就不该出现；
        # 一旦冒出来它会吃掉底部一行的高度，最后一条就被截成半个字
        self.view.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.view.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.view.setStyleSheet(
            "QListView{background:#FFFFFF;outline:none;}"
            "QScrollBar:vertical{background:#F5F5F5;width:12px;margin:0;}"
            "QScrollBar::handle:vertical{background:#C8C8C8;border-radius:6px;min-height:30px;}"
            "QScrollBar::handle:vertical:hover{background:#A8A8A8;}"
            "QScrollBar::add-line,QScrollBar::sub-line{height:0;}"
        )
        self.view.doubleClicked.connect(self._on_double_click)
        self.view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.view.customContextMenuRequested.connect(self._view_menu)
        # 选中即预览：延迟一点，避免按住方向键连翻时疯狂弹窗
        self.view.selectionModel().currentChanged.connect(self._on_current_changed)
        # 鼠标划过某一条也预览那一条（不用先选中）。
        # hovered 是我们自己在 mouseMoveEvent 里发的；entered 是 Qt 自带的，
        # 两条路都接上，哪条通都能工作（之前只靠自己那条，实测没触发）
        self.view.hovered.connect(self._on_row_hovered)
        self.view.entered.connect(self._on_row_hovered)
        self.view.viewportEntered.connect(lambda: self._on_row_hovered(QModelIndex()))
        # 多选时状态栏要显示选了几条，否则用户不知道自己选了多少
        self.view.selectionModel().selectionChanged.connect(
            lambda *_: self._update_status()
        )
        self.view.viewport().installEventFilter(self)
        self.view.verticalScrollBar().valueChanged.connect(self._on_scroll)
        self.view.verticalScrollBar().valueChanged.connect(self._on_view_scrolled)
        root.addWidget(self.view, 1)
        # 列表建好了，这时才给顶部那条装事件过滤器（悬浮预览走 eventFilter）
        self.clip_strip.installEventFilter(self)

        # ---- 底部搜索区
        bottom = QWidget()
        bottom.setStyleSheet("background:#F7F7F7;border-top:1px solid #DDD;")
        bl = QHBoxLayout(bottom)
        bl.setContentsMargins(6, 5, 6, 5)
        bl.setSpacing(5)

        self.search = QLineEdit()
        self.search.setPlaceholderText("打字就开始搜，多个词用空格隔开")
        self.search.setClearButtonEnabled(True)
        self.search.setStyleSheet(
            "QLineEdit{background:#FFF;border:1px solid #C8C8C8;border-radius:3px;"
            "padding:5px 7px;font-size:10pt;}"
            "QLineEdit:focus{border-color:#5B9BD5;}"
        )
        self.search.textChanged.connect(lambda: self._search_timer.start())
        self.search.returnPressed.connect(self.activate_current)
        bl.addWidget(self.search, 1)

        self.btn_all = QPushButton("全库")
        self.btn_all.setCheckable(True)
        self.btn_all.setToolTip("按下后搜索会查所有数据库，不只是当前这一个")
        self.btn_all.setStyleSheet(
            "QPushButton{padding:4px 9px;border:1px solid #C8C8C8;border-radius:3px;background:#FFF;}"
            "QPushButton:checked{background:#5B9BD5;color:#FFF;border-color:#4A8AC4;}"
        )
        self.btn_all.toggled.connect(self._on_search_all)
        bl.addWidget(self.btn_all)

        # 时间筛选：懒得记「11-09=11-11 12:-16」这套写法时，点这个选日期/时段
        self.btn_time = QPushButton("时间")
        self.btn_time.setToolTip("按日期、时段筛选（选好直接填进搜索框）")
        self.btn_time.setStyleSheet(
            "QPushButton{padding:4px 9px;border:1px solid #C8C8C8;border-radius:3px;background:#FFF;}"
            "QPushButton:hover{background:#EEF4FB;border-color:#5B9BD5;}"
        )
        self.btn_time.clicked.connect(self.open_time_filter)
        bl.addWidget(self.btn_time)

        root.addWidget(bottom)

        # ---- 状态栏
        self.status = self.statusBar()
        self.status.setStyleSheet("QStatusBar{background:#F7F7F7;color:#777;font-size:9pt;}"
                                  "QStatusBar::item{border:none;}")
        self.status.showMessage("就绪")

    # ================================================================ 动作
    @staticmethod
    def _hsep(color: str) -> QFrame:
        """1px 横向分隔线，用来给各区块划边界。"""
        f = QFrame()
        f.setFixedHeight(1)
        f.setStyleSheet(f"background:{color};border:none;")
        return f

    def _build_actions(self) -> None:
        style = self.style()

        def act(text, slot, shortcut=None, icon=None, tip=None):
            a = QAction(text, self)
            if icon is not None:
                a.setIcon(style.standardIcon(icon))
            if shortcut:
                a.setShortcut(QKeySequence(shortcut))
            a.setToolTip(tip or text)
            a.triggered.connect(slot)
            return a

        self.act_new = act("新建", self.add_item_dialog, "Ctrl+N", QStyle.SP_FileIcon,
                           "新建片段（可以是文件夹）")
        # 不设 shortcut：QAction 的 F2 会把按键事件吞掉却不执行，
        # 菜单里用制表符显示提示，实际拦截交给应用级事件过滤器
        self.act_edit = act("编辑", self.edit_current, None,
                            QStyle.SP_FileDialogDetailedView, "编辑标题/内容 (F2)")
        self.act_edit.setText("编辑\tF2")
        self.act_del = act("删除", self.delete_current, None, QStyle.SP_TrashIcon, "删除选中条目")
        self.act_up = act("上移", lambda: self.move_current(-1), "Ctrl+Up", QStyle.SP_ArrowUp)
        self.act_down = act("下移", lambda: self.move_current(1), "Ctrl+Down", QStyle.SP_ArrowDown)
        self.act_star = act("星标", self.toggle_star, "Ctrl+S", QStyle.SP_DialogApplyButton, "加/去星标")
        self.act_pin = act("置顶", self._toggle_top, None, None, "窗口置顶（按下=已置顶）")
        self.act_pin.setCheckable(True)
        self.act_pin.setChecked(bool(self.cfg["always_on_top"]))
        self.act_set = act("设置", lambda: self.open_settings(), "Ctrl+,", QStyle.SP_FileDialogInfoView)
        self.act_compact = act("精简模式", self._toggle_compact, None, None,
                               "只显示序号和标题/缩略图，不显示图标、来源、时间")
        self.act_compact.setCheckable(True)
        self.act_compact.setChecked(bool(self.cfg["compact_mode"]))
        self.act_macro = act("触发器", self._toggle_macros, None, None,
                             "全局开关触发器（按下=触发器自动生效）")
        self.act_macro.setCheckable(True)
        self.act_macro.setChecked(bool(self.cfg["triggers_enabled"]))
        self.act_monitor = act("监视", self._toggle_monitor, None, None, "开/关剪贴板监视（按下=正在监视）")
        self.act_monitor.setCheckable(True)
        self.act_monitor.setChecked(self.watcher.enabled)

        # 原来这里放的是「编辑」按钮，改成触发器总开关（编辑仍可用 F2 和菜单）
        for a in (self.act_new, self.act_macro, self.act_del):
            self.toolbar.addAction(a)
        self.toolbar.addSeparator()
        for a in (self.act_up, self.act_down, self.act_star):
            self.toolbar.addAction(a)
        self.toolbar.addSeparator()
        self.toolbar.addAction(self.act_monitor)
        self.toolbar.addAction(self.act_pin)
        self.toolbar.addAction(self.act_set)

        # ---- 菜单
        mb = self.menuBar()

        m_file = mb.addMenu("文件(&F)")
        m_file.addAction(self.act_new)
        m_file.addAction(act("从文件导入图片...", self.import_images))
        m_file.addSeparator()
        m_file.addAction(act("清空当前数据库（保留星标）", self.clear_current_tab))
        m_file.addAction(act("压缩数据库", self.vacuum_db))
        self.act_record = act("开关记录", self._toggle_monitor, None, None,
                              "开/关剪贴板监视（按下=正在记录）")
        self.act_record.setCheckable(True)
        self.act_record.setChecked(self.watcher.enabled)
        m_file.addAction(self.act_record)
        m_file.addSeparator()
        m_file.addAction(act("退出", self.quit_app, "Ctrl+Q"))

        m_clip = mb.addMenu("剪辑(&C)")
        m_clip.addAction(act("粘贴到前台窗口", self.paste_current))
        m_clip.addAction(act("粘贴为纯文本", lambda: self.paste_current(plain=True)))
        m_clip.addSeparator()
        m_clip.addAction(act("复制到剪贴板", self.copy_current))
        m_clip.addAction(act("预览大图", self.preview_current, "F8"))
        m_clip.addSeparator()
        m_clip.addAction(self.act_edit)
        m_clip.addAction(self.act_star)
        m_clip.addAction(self.act_del)

        m_view = mb.addMenu("查看(&V)")
        sub = m_view.addMenu("缩略图大小")
        for label, h in (("小  40px", 40), ("中  64px", 64), ("大  96px", 96),
                         ("特大 160px", 160), ("图片墙 240px", 240)):
            a = QAction(label, self)
            a.triggered.connect(lambda _=False, hh=h: self.set_thumb_height(hh))
            sub.addAction(a)
        m_view.addSeparator()
        m_view.addAction(self.act_compact)
        m_view.addSeparator()
        m_view.addAction(self.act_monitor)
        m_view.addAction(self.act_pin)
        m_view.addAction(act("重新载入", self.reload, "F5"))

        m_tab = mb.addMenu("数据库(&D)")
        m_tab.addAction(act("新建片段数据库...", self.add_tab, "Ctrl+T"))
        m_tab.addAction(act("重命名数据库...", self.rename_tab))
        m_tab.addAction(act("删除数据库", self.delete_tab))
        m_tab.addSeparator()
        m_tab.addAction(act("左移", lambda: self.move_tab(-1)))
        m_tab.addAction(act("右移", lambda: self.move_tab(1)))

        m_help = mb.addMenu("帮助(&H)")
        m_help.addAction(self.act_set)
        m_help.addAction(act("剪贴板宏：脚本", lambda: self.open_settings(macro_tab=0)))
        m_help.addAction(act("剪贴板宏：触发器", lambda: self.open_settings(macro_tab=1)))
        m_help.addAction(act("关于", self.about))

    def _build_shortcuts(self) -> None:
        QShortcut(QKeySequence("Escape"), self, activated=self._on_escape)
        QShortcut(QKeySequence("Ctrl+F"), self,
                  activated=lambda: self.search.setFocus())
        # 这几个键只在列表有焦点时生效，否则在搜索框里按 Del 会误删条目、
        # 按 Ctrl+C 会复制条目而不是复制搜索框里的文字
        for keys, slot in (
            (Qt.Key_Return, self.activate_current),
            (Qt.Key_Enter, self.activate_current),
            (Qt.Key_Delete, self.delete_current),
            (Qt.Key_Space, self.preview_current),
            ("Ctrl+C", self.copy_current),
            ("Ctrl+A", self.view.selectAll),
        ):
            sc = QShortcut(QKeySequence(keys), self.view)
            sc.setContext(Qt.WidgetShortcut)
            sc.activated.connect(slot)

        # 序号取用：列表有焦点时按 1~0 / 字母键，直接取对应那一条。
        # 同样挂在 view 上（WidgetShortcut），所以焦点在搜索框时
        # 数字和字母照常输入，不会误触。
        for row, ch in enumerate(SLOT_CHARS):
            sc = QShortcut(QKeySequence(ch), self.view)
            sc.setContext(Qt.WidgetShortcut)
            sc.activated.connect(lambda r=row: self.quick_pick(r))

    def keyPressEvent(self, e) -> None:
        """兜底拦 F2。

        QAction 的 shortcut 在部分焦点状态下收不到（实测直接把 F2 消息
        投给窗口能弹编辑器，真实按键却不行）。这里再拦一道：QAction 生效时
        事件已经被消费，不会走到这；没生效时由这里补上。
        """
        if e.key() == Qt.Key_F2 and e.modifiers() == Qt.NoModifier:
            self.edit_current()
            e.accept()
            return
        if e.key() == Qt.Key_F3 and e.modifiers() == Qt.NoModifier:
            self.burst_current()
            e.accept()
            return
        super().keyPressEvent(e)

    # ================================================================ 数据库标签
    def reload_tabs(self) -> None:
        """按库列表重建标签栏。每个标签就是一个独立的 .db 文件。"""
        self._loading = True
        while self.tabbar.count():
            self.tabbar.removeTab(0)
        names = self.library.names
        for n in names:
            self.tabbar.addTab(n)
        self._loading = False
        if self.tabbar.count():
            self.tabbar.setCurrentIndex(
                max(0, self.library.index_of(self.library.current_name)))
        self.db = self.library.db
        self.reload()

    def _on_tab_changed(self, idx: int) -> None:
        if self._loading:
            return
        self.library.select(idx)
        self.db = self.library.db
        self.reload()

    def _tab_menu(self, pos: QPoint) -> None:
        m = QMenu(self)
        m.addAction("新建片段数据库...", self.add_tab)
        m.addAction("重命名数据库...", self.rename_tab)
        m.addAction("删除数据库", self.delete_tab)
        m.addSeparator()
        m.addAction("左移", lambda: self.move_tab(-1))
        m.addAction("右移", lambda: self.move_tab(1))
        m.exec(self.tabbar.mapToGlobal(pos))

    def add_tab(self) -> None:
        from PySide6.QtWidgets import QInputDialog
        name, ok = QInputDialog.getText(
            self, "新建片段数据库",
            "名称（同时作为 data\\dbs 下的文件名）：")
        if not ok or not name.strip():
            return
        try:
            new = self.library.create(name)
        except ValueError as e:
            QMessageBox.warning(self, "无法新建", str(e))
            return
        self.library.select_name(new)
        self.reload_tabs()
        self.tabbar.setCurrentIndex(self.library.index_of(new))
        self.status.showMessage(f"已创建 {new}.db", 2500)

    def rename_tab(self) -> None:
        from PySide6.QtWidgets import QInputDialog
        idx = self.tabbar.currentIndex()
        names = self.library.names
        if not (0 <= idx < len(names)):
            return
        old = names[idx]
        if old == HISTORY:
            QMessageBox.information(self, "重命名", "历史库的名字固定，改不了。")
            return
        name, ok = QInputDialog.getText(self, "重命名数据库", "名称：", text=old)
        if not ok or not name.strip():
            return
        try:
            self.library.rename(old, name)
        except ValueError as e:
            QMessageBox.warning(self, "无法重命名", str(e))
            return
        self.reload_tabs()

    def delete_tab(self) -> None:
        idx = self.tabbar.currentIndex()
        names = self.library.names
        if not (0 <= idx < len(names)):
            return
        name = names[idx]
        if name == HISTORY:
            QMessageBox.information(self, "删除", "历史库不能删——剪贴板没地方存就废了。")
            return
        if QMessageBox.question(
            self, "删除数据库",
            f"删除「{name}」这个数据库文件，连同里面所有条目？\n"
            f"文件会从 data\\dbs 里删掉，不能恢复。"
        ) != QMessageBox.Yes:
            return
        try:
            paths = self.library.remove(name)
            self._remove_images(paths)
        except ValueError as e:
            QMessageBox.warning(self, "无法删除", str(e))
        self.reload_tabs()

    def move_tab(self, delta: int) -> None:
        idx = self.tabbar.currentIndex()
        names = self.library.names
        if not (0 <= idx < len(names)):
            return
        self.library.move(names[idx], delta)
        self.reload_tabs()
        self.tabbar.setCurrentIndex(max(0, self.library.index_of(names[idx])))

    # ------------------------------------------------------------ 图片清理
    def _remove_images(self, paths: list[str]) -> None:
        """删图片文件前先确认没有别的库还在引用同一张。

        图片是各库共享的（同一个 md5 只存一份），直接删会把别的库的图删没。
        """
        if not paths:
            return
        used = self.library.images_in_use()
        storage.remove_files([p for p in paths if p not in used])

    def _db_for(self, item: Item) -> Database:
        """条目可能来自别的库（跨库搜索时），按 db_file 找回它所属的库。"""
        return self.library.db_of(item.db_file or self.library.current_name)

    # ================================================================ 列表
    def _current_item(self) -> Item | None:
        idx = self.view.currentIndex()
        if not idx.isValid():
            return None
        return self.model.item_at(idx.row())

    def _selected_items(self) -> list[Item]:
        """按列表从上到下的顺序返回选中条目。

        selectedIndexes() 不保证顺序，多选合并复制时必须自己按行号排，
        否则复制出来的内容顺序是乱的。
        """
        rows = []
        for idx in self.view.selectionModel().selectedIndexes():
            it = self.model.item_at(idx.row())
            if it:
                rows.append((idx.row(), it))
        rows.sort(key=lambda x: x[0])
        return [it for _, it in rows]

    def reload(self) -> None:
        # 刷新列表会触发 currentChanged，那不是用户在选条目，
        # 不能因此弹出预览（否则每复制一次就冒一个浮窗）
        self._suppress_peek = True
        # 列表重排后旧的悬停索引会指错行，清掉
        self._hover_index = None
        try:
            self._reload_inner()
        finally:
            self._suppress_peek = False
        # 固定的快捷浮窗开着时，列表变动（删除/编辑/刷新）也跟着更新
        self._refresh_picker_if_open()

    def _query_args(self) -> dict:
        kinds = None
        k = self.kind_bar.tabData(self.kind_bar.currentIndex())
        starred = k == FILTER_STARRED
        disk_only = k == FILTER_DISK
        if k and not starred and not disk_only:
            kinds = [k]
        # 每个库只有一个标签，不再按 tab_id 过滤；跨库搜索由 library 处理
        return {
            "tab_id": None,
            "text": self.search.text(),
            "kinds": kinds,
            "starred_only": starred,
            "disk_only": disk_only,
            "star_tag": (getattr(self, "_star_filter_tag", "") if starred else ""),
            "star_untagged": (bool(getattr(self, "_star_filter_default", False))
                              if starred else False),
            "order_newest": bool(self.cfg["newest_on_top"]),
        }

    def _reload_inner(self) -> None:
        if not self._peek_should_stay():
            self.peek.hide_peek()
        prev = self._current_item()
        prev_id = prev.id if prev else 0

        # 记下「视口顶端现在停在哪一条、差多少像素」，刷新后按它还原。
        # 否则 setCurrentIndex 会为了显示当前项自己滚走，用户明明滚到顶部
        # 看列表，一复制又被拽回下面选中的那条。
        sb = self.view.verticalScrollBar()
        top_item = None
        top_off = 0
        old_val = sb.value()
        try:
            idx = self.view.indexAt(QPoint(0, 0))
            if idx.isValid():
                top_item = self.model.item_at(idx.row())
                top_off = self.view.visualRect(idx).top()
        except Exception:
            top_item = None

        self._args = self._query_args()
        self._all_scope = bool(self._search_all and self.search.text().strip())
        if self._all_scope:
            # 跨库搜索：不同库的 id 会重复，拼树会串，平铺显示
            self._total = self.library.count_all(
                text=self._args["text"], kinds=self._args["kinds"],
                starred_only=self._args["starred_only"],
                disk_only=self._args["disk_only"],
                star_tag=self._args.get("star_tag", ""),
                star_untagged=self._args.get("star_untagged", False))
            items = self.library.query_all(**self._args, limit=10000, offset=0)
            self._all_items = items
            self._roots = items
            for i, it in enumerate(items):
                it.depth = 0
                it.has_children = False
                it.collapsed = False
                it.is_last = True
                it.tree_lines = []
                it.slot = SLOT_CHARS[i] if i < len(SLOT_CHARS) else ""
            visible = items
        else:
            # 树形结构必须一次取全：分页会把父子关系截断
            self._total = self.db.count_filtered(
                text=self._args["text"], kinds=self._args["kinds"],
                starred_only=self._args["starred_only"],
                disk_only=self._args["disk_only"],
                star_tag=self._args.get("star_tag", ""),
                star_untagged=self._args.get("star_untagged", False))
            items = self.db.query(**self._args, limit=10000, offset=0)
            # 单库视图也要打上库名：不同库的 id 会重复，
            # 「刚取用的那条」标红是按 (库, id) 认的，不打就会标错行
            name = self.library.current_name
            for it in items:
                it.db_file = name
            self._all_items = items
            visible = self._build_tree(items)
            # 红标是「用过的都红」的累计标记：从库里的 paste_count 恢复，
            # 重启后依然在。只在历史库做，片段库是收藏，不标红。
            if name == HISTORY:
                self.delegate.mark_copied(
                    [it for it in items if it.paste_count > 0])
        self.model.set_items(visible)
        self._offset = len(visible)

        auto_sel = bool(self.cfg["auto_select_newest"])
        row = self.model.row_of(prev_id) if prev_id else -1
        if row < 0 and visible and (auto_sel or not self._scroll_top):
            row = 0
        if row >= 0:
            self.view.setCurrentIndex(self.model.index(row, 0))

        # 多选合并刚入库的那条：选中并滚到它，让用户看到结果在哪
        if self._select_text:
            want, self._select_text = self._select_text, ""
            hit = next((i for i, it in enumerate(visible)
                        if (it.content or "") == want), -1)
            if hit >= 0:
                idx = self.model.index(hit, 0)
                self.view.selectionModel().select(
                    idx, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)
                self.view.setCurrentIndex(idx)
                self.view.scrollTo(idx)
        elif self._scroll_top:
            # 刚捕获到新条目：滚回顶部；是否自动选中它由「复制后自动选中最新的条目」决定
            if auto_sel:
                row_new = self.model.row_of(self._new_item_id) if self._new_item_id else 0
                if row_new < 0 and visible:
                    row_new = 0
                if row_new >= 0:
                    idx_new = self.model.index(row_new, 0)
                    self.view.selectionModel().select(
                        idx_new, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)
                    self.view.setCurrentIndex(idx_new)
            sb.setValue(0)
        elif top_item is not None:
            if old_val == 0:
                # 本来就在顶部：回到顶部，让新复制的那条直接出现在眼前
                sb.setValue(0)
            else:
                # 用户本来就滚在下面：把同一条重新对回原来的位置，
                # 别让 setCurrentIndex 把他拽到选中项那儿去
                new_row = self.model.row_of(top_item.id)
                if new_row >= 0:
                    rect = self.view.visualRect(self.model.index(new_row, 0))
                    sb.setValue(sb.value() + (rect.top() - top_off))
        # 「查看前后历史」的定位：取消搜索后把目标条目选中并滚到中间，
        # 上下就是它前后的记录
        if self._jump_id:
            jid, self._jump_id = self._jump_id, 0
            row_j = self.model.row_of(jid)
            if row_j >= 0:
                idx_j = self.model.index(row_j, 0)
                self.view.selectionModel().select(
                    idx_j, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)
                self.view.setCurrentIndex(idx_j)
                self.view.scrollTo(idx_j, QAbstractItemView.PositionAtCenter)
        self._scroll_top = False
        self._update_status()

    def _build_tree(self, items: list[Item]) -> list[Item]:
        """按 parent_id 把扁平列表拼成树，返回当前可见的行。

        折叠的文件夹只留它自己；父节点被搜索过滤掉的条目当根处理，
        否则这些条目会整批消失。
        """
        ids = {it.id for it in items}
        by_parent: dict[int, list[Item]] = {}
        for it in items:
            pid = it.parent_id if it.parent_id in ids else 0
            by_parent.setdefault(pid, []).append(it)

        out: list[Item] = []
        self._roots = []

        def walk(pid: int, depth: int, lines: list) -> None:
            siblings = by_parent.get(pid, [])
            for idx, it in enumerate(siblings):
                kids = by_parent.get(it.id, [])
                it.depth = depth
                it.has_children = bool(kids)
                it.collapsed = it.id in self._collapsed
                it.slot = ""
                it.is_last = idx == len(siblings) - 1
                # 每层祖先「后面还有没有兄弟」，决定这一层竖线画不画到底
                it.tree_lines = lines
                if depth == 0:
                    self._roots.append(it)
                out.append(it)
                if kids and not it.collapsed:
                    walk(it.id, depth + 1, lines + [not it.is_last])

        walk(0, 0, [])
        # 序号只给历史库：片段库是手动整理的内容，不靠数字键取用
        if self.library.current_name == HISTORY:
            for i, it in enumerate(self._roots):
                it.slot = SLOT_CHARS[i] if i < len(SLOT_CHARS) else ""
        return out

    def _load_more(self) -> None:
        """树形结构一次取全，不再续页。"""
        return

    # ------------------------------------------------------------ 折叠
    def _on_double_click(self, idx) -> None:
        item = self.model.item_at(idx.row())
        if item is not None and item.has_children:
            self.toggle_collapse(item)
            return
        self.activate_current()

    def toggle_collapse(self, item: Item) -> None:
        if item.id in self._collapsed:
            self._collapsed.discard(item.id)
        else:
            self._collapsed.add(item.id)
        self.reload()

    def collapse_all(self, except_current: bool = False) -> None:
        parents = {it.parent_id for it in self._all_items if it.parent_id}
        keep: set[int] = set()
        if except_current:
            cur = self._current_item()
            by_id = {it.id: it for it in self._all_items}
            pid = cur.id if cur else 0
            while pid and pid in by_id:
                keep.add(pid)
                pid = by_id[pid].parent_id
            if cur:
                keep.add(cur.id)
        self._collapsed = parents - keep
        self.reload()

    def _on_scroll(self, value: int) -> None:
        sb = self.view.verticalScrollBar()
        if sb.maximum() - value < 400:
            self._load_more()

    def _update_status(self) -> None:
        n = self.model.rowCount()
        scope = "全库搜索" if self._all_scope else self.library.current_name
        img = sum(1 for i in range(n) if self.model.item_at(i).kind == KIND_IMAGE)
        tail = f"，已加载 {n:,}/{self._total:,}" if n < self._total else ""
        sel = len(self.view.selectionModel().selectedIndexes())
        sel_txt = f" · 已选 {sel} 条" if sel > 1 else ""
        seq_txt = self._seq_status_text()
        if seq_txt:
            # 连续粘贴进行中：状态行只显示模式和剩余条数，别的都不显示
            self.status.showMessage(seq_txt)
            return
        self.status.showMessage(
            f"{scope} · 共 {self._total:,} 条（图片 {img}）{tail}{sel_txt}")

    def _beep_throttled(self, gap: float, why: str = "") -> None:
        """响一声，带节流。gap 是「距上次响铃至少隔多久」。"""
        now = time.monotonic()
        since = now - self._last_beep
        if since >= gap:
            self._last_beep = now
            logging.info("响铃：%s（距上次 %.2f 秒）", why or "?", since)
            self.sound.play()
        else:
            logging.info("响铃被节流：%s（距上次 %.2f 秒）", why or "?", since)

    def _on_capture_pending(self) -> None:
        """图片刚确认要收的时候先响。

        存 PNG、生成缩略图要花 300ms 左右，等它们做完再响，听感上就是
        「截图后过一会儿才响」——旧版是立刻响的。所以这里提前响一声，
        后面 _on_captured 就不再重复响。
        """
        self._beep_throttled(0.35, "图片预响")

    def _macro_write_clipboard(self, text: str) -> None:
        # 告诉 watcher：这条是宏明确要的结果，放行「同程序 1.2 秒内去重」，
        # 让它正常作为新条目进历史、刷新列表
        self.watcher.note_macro_write(text)
        QGuiApplication.clipboard().setText(text)

    def _macro_notify(self, msg: str) -> None:
        self.status.showMessage(msg, 3000)

    def _current_list_items(self, limit: int = 300) -> list[Item]:
        """按主界面当前分类/搜索/星标等过滤后的列表顺序取条目（和界面一一对应）。"""
        try:
            args = self._query_args()
            if getattr(self, "_search_all", False) and self.search.text().strip():
                return self.library.query_all(**args, limit=limit, offset=0)
            return self.db.query(**args, limit=limit, offset=0)
        except Exception:
            logging.exception("取当前列表条目失败")
            return []

    def _item_text_by_id(self, item_id: int) -> str:
        """按条目 ID 取正文（前后缀里写 #ID 用）；图片/文件/找不到返回空串。"""
        try:
            it = self.db.get_item(int(item_id))
        except Exception:
            logging.exception("按ID取条目失败 id=%s", item_id)
            return ""
        if it is None or it.kind != KIND_TEXT:
            return ""
        return str(it.content or it.title or "")

    def _history_line_text(self, idx: int) -> str:
        """当前列表第 idx 行（1 起）的文本；图片/文件/越界返回空串。"""
        try:
            n = int(idx)
        except (TypeError, ValueError):
            return ""
        if n < 1:
            return ""
        items = self._current_list_items(max(300, n))
        if n > len(items):
            return ""
        it = items[n - 1]
        if it.kind != KIND_TEXT:
            return ""
        return str(it.content or it.title or "")

    def _adjacent_history_text(self, text: str, step: int, item_id: int = 0) -> str:
        """取历史库里与当前条目相邻那条的正文。

        step：0 = 当前条目自己，1 = 上一条（更早/ID更小），2 = 再往前一条…
        优先按 item_id 定位（最稳：刚复制的条目就在最上面）；没有 id 时再按内容找。
        """
        # 相对当前条目的上一条/下一条（{上一条}/{下一条} 用），
        # 取当前分类列表里的文本条目（图片/文件没有正文，跳过）
        rows = [it for it in self._current_list_items(300)
                if it.kind == KIND_TEXT and (it.content or it.title)]
        idx = -1
        if item_id:
            for i, it in enumerate(rows):
                if int(it.id or 0) == int(item_id):
                    idx = i
                    break
        if idx < 0:
            key = (text or "").strip()
            if not key:
                return ""
            for i, it in enumerate(rows):
                if (it.content or it.title or "").strip() == key:
                    idx = i
                    break
        st = int(step or 0)
        if idx < 0:
            # 当前这条不在库里（重复内容被吞 / 被删过）：当成它就在最上面，
            # 第2条(step=1) 就取库里最上面那条
            j = st - 1
        else:
            j = idx + st
        if 0 <= j < len(rows):
            nxt = rows[j]
            return nxt.content or nxt.title or ""
        return ""

    def _recent_history_texts(self, limit: int = 100) -> list[str]:
        """当前界面列表的前 limit 行文本（和界面分类/搜索一致），给前后缀预览用。"""
        items = self._current_list_items(limit)
        # 行号和界面行一一对应：图片/文件占行但不给文本（空串占位）
        return [str(it.content or it.title or "") if it.kind == KIND_TEXT else ""
                for it in items]

    def _history_has_text(self, text: str) -> bool:
        """历史库里是否已有正文正好等于 text 的条目（给宏脚本 in_history 用）。"""
        try:
            return self.library.history.has_content(text)
        except Exception:
            logging.exception("查历史是否存在失败")
            return False

    def _macro_play_sound(self) -> None:
        if self.sound is not None:
            self.sound.play(path=str(self.cfg["sound_file"] or ""), force=True)

    def _on_text_captured(self, text: str, app: str = "", title: str = "",
                          hwnd: int = 0, item_id: int = 0) -> None:
        try:
            self.macros.on_clipboard(text, app, title, hwnd, item_id=item_id)
        except Exception:
            logging.exception("剪贴板宏触发器失败")

    def _on_captured(self, item_id: int, kind: int = 0) -> None:
        # 声音先响：不管列表刷不刷新、用户在不在搜索，复制成功了就该有反馈。
        # 但要节流：截图工具、某些程序会连着写好几次剪贴板（先图后图、
        # 或者同一内容写两遍），去抖窗口刚好错开时会捕获两次、响两声。
        # 图片的响声已经由 _on_capture_pending 提前发过了，这里不再响。
        if kind != KIND_IMAGE:
            # 内容相同（item_id=0）时窗口要更长：截图工具实测两次写入间隔
            # 440ms，用户手动再复制一次同样的内容不可能这么快。
            self._beep_throttled(1.0 if not item_id else 0.35,
                                 "重复内容" if not item_id else "新条目")
        if not item_id:
            # 内容和上一条完全相同，没有入库（也没有可刷新的东西），
            # 只要那声提示音就够了
            return
        # 固定的快捷浮窗开着时，跟着历史一起刷新（新条目要能马上看到）
        self._refresh_picker_if_open()
        # 新条目是进「历史」的。当前要是正在看片段库（pin/标签），
        # 这里刷新只会把人家滚到顶部、还选中一条无关的条目，什么都不用做。
        if self.library.current_name != HISTORY:
            return
        if self._await_merge_text:
            # 多选合并出来的那条：要刷出来并选中
            self._select_text = self._await_merge_text
            self._await_merge_text = ""
        # 快速通道：历史库、没搜索/过滤/折叠时直接把新条目插到最上面，
        # 不整表重查上万条——历史大了以后每次复制都整表重读，肉眼可见要等约 1 秒
        if self._can_prepend_capture():
            self._prepend_captured(item_id)
            return
        # 一律刷新列表。以前「搜索中 / 已经往下翻」就直接 return 不刷新，
        # 结果条目其实已经入库，但列表看不到，用户以为没捕获到。
        # 刷新后滚回顶部并选中刚进来的那条，跟旧版一致。
        self._scroll_top = True
        self._new_item_id = item_id
        self._reload_timer.start()

    def _can_prepend_capture(self) -> bool:
        """捕获的新条目能不能走「只插一行」的快速通道。"""
        if self._all_scope or self.search.text().strip():
            return False
        if not bool(self.cfg["newest_on_top"]):
            return False
        if self.kind_bar.currentIndex() != 0:
            return False
        if self._await_merge_text or self._select_text or self._jump_id:
            return False
        if self._collapsed:
            return False
        if self._offset != self.model.rowCount():
            return False
        return True

    def _prepend_captured(self, item_id: int) -> None:
        """把刚捕获的条目直接插到列表最前面（不重查整张表）。"""
        try:
            item = self.db.get_item(int(item_id))
        except Exception:
            logging.exception("读取新条目失败")
            item = None
        if item is None or item.parent_id:
            # 拿不到或带父子关系（要走树形重排）：退回整表刷新
            self._scroll_top = True
            self._new_item_id = item_id
            self._reload_timer.start()
            return
        item.db_file = HISTORY
        item.depth = 0
        item.has_children = False
        item.collapsed = False
        item.is_last = False
        item.tree_lines = []
        self._reload_timer.stop()
        if not self._peek_should_stay():
            self.peek.hide_peek()
        self._hover_index = None
        self._suppress_peek = True
        try:
            self.model.prepend_item(item)
        finally:
            self._suppress_peek = False
        self._roots.insert(0, item)
        self._all_items.insert(0, item)
        self._total = int(self._total or 0) + 1
        self._offset = self.model.rowCount()
        # 行首序号按位置重新分配：新条目插到最上面后后面每条都要挪一位
        for i in range(min(len(self._roots), len(SLOT_CHARS) + 1)):
            it = self._roots[i]
            new_slot = SLOT_CHARS[i] if i < len(SLOT_CHARS) else ""
            if it.slot != new_slot:
                it.slot = new_slot
                idx = self.model.index(i, 0)
                self.model.dataChanged.emit(idx, idx, [ROLE_ITEM])
        if bool(self.cfg["auto_select_newest"]):
            idx = self.model.index(0, 0)
            self.view.selectionModel().select(
                idx, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)
            self.view.setCurrentIndex(idx)
        self.view.verticalScrollBar().setValue(0)
        self._update_status()

    def _on_search_all(self, on: bool) -> None:
        self._search_all = on
        self.reload()

    def open_time_filter(self) -> None:
        """弹时间筛选窗，把选好的条件填进搜索框。

        只覆盖时间那部分，用户已经打的关键词（程序名、标题片段）保留；
        点两次也不会叠出两组时间条件。
        """
        dlg = TimeFilterDialog(self)
        if dlg.exec() != QDialog.Accepted:
            return
        keep = remove_time_tokens(self.search.text())
        self.search.setText((keep + " " + dlg.cond).strip() if keep else dlg.cond)
        self.reload()

    def apply_thumb_setting(self) -> None:
        self.delegate.clear_cache()
        self.view.doItemsLayout()
        self.view.viewport().update()

    def set_thumb_height(self, h: int) -> None:
        self.cfg["thumb_height"] = h
        self.apply_thumb_setting()
        self.reload()

    # ================================================================ 取用
    def _clipboard_payload(self, item: Item, plain: bool = False) -> bool:
        """把单条内容放进剪贴板。返回是否成功。"""
        cb = QGuiApplication.clipboard()
        if item.kind == KIND_IMAGE and item.img_path:
            pm = QPixmap(str(storage.abs_path(item.img_path)))
            if pm.isNull():
                # 原图丢了（手动清过 data/images、或整个目录搬过家）。
                # 不能接着 setText("")，那等于把剪贴板清空——用户看到
                # 「已复制」的提示，粘出来却是空的
                return False
            cb.setPixmap(pm)
            return True
        if item.kind == KIND_FILES:
            try:
                files = json.loads(item.content or "[]")
            except Exception:
                files = []
            if not files:
                return False
            from PySide6.QtCore import QUrl
            # QClipboard 没有 setUrls（那是 QMimeData 的方法），
            # 直接调会抛 AttributeError，表现为双击文件列表条目毫无反应
            md = QMimeData()
            md.setUrls([QUrl.fromLocalFile(f) for f in files])
            cb.setMimeData(md)
            return True
        if item.is_html and item.html and not plain:
            # 富文本条目按原格式粘贴；plain=True（粘贴为纯文本）时退回纯文本。
            # 注意 QClipboard 没有 setHtml()，只能自己拼一个带 text/html 的
            # QMimeData，否则 AttributeError
            md = QMimeData()
            md.setText(item.content)
            md.setHtml(item.html)
            cb.setMimeData(md)
            return True
        cb.setText(item.content)
        return True

    def _put_to_clipboard(self, items: list[Item], plain: bool = False) -> tuple[int, int]:
        """把条目写进剪贴板，返回 (写入的条数, 跳过的图片数)。

        单条沿用原来的行为（图片走 setPixmap，文件走 setUrls）。
        多选时只能合并成一段文本：剪贴板一次只放得下一张图，
        图片无法参与合并，只能跳过并告知用户。
        """
        if not items:
            return 0, 0
        if len(items) == 1:
            it = items[0]
            if self._clipboard_payload(it, plain):
                return 1, 0
            return 0, 1 if it.kind == KIND_IMAGE else 0

        cb = QGuiApplication.clipboard()
        parts: list[str] = []
        skipped = 0
        # 合并顺序＝先进先出：先复制的排在前面。
        # 不能直接用列表顺序——列表默认新的在上面，那样拼出来是后进先出。
        # sort_key 越小越老，升序正好是「老的在前」。
        for it in sorted(items, key=lambda x: x.sort_key):
            if it.kind == KIND_IMAGE:
                skipped += 1
                continue
            if it.kind == KIND_FILES:
                try:
                    parts.extend(json.loads(it.content or "[]"))
                except Exception:
                    pass
            elif it.content:
                # 去掉每条末尾的换行再拼：很多来源复制出来的内容自带结尾
                # 换行，直接 join 会在每条之间多出一个空行
                parts.append(it.content.rstrip("\r\n"))
        if not parts:
            return 0, skipped
        # 写进剪贴板后不用手动记历史：监听器会照常捕获这一条，
        # 历史顶部自然就出现合并结果（跟从列表里取用一条的行为一致）
        # 条目之间空一行（\n\n），跟旧版一致：F2 里看是一段一段的，
        # 挤成一行看着像一整句。每条先去掉自带结尾换行，
        # 否则 "\n\n" 拼上去会变成两个空行
        self._last_merge_text = "\n\n".join(parts)
        cb.setText(self._last_merge_text)
        return len(items) - skipped, skipped

    @staticmethod
    def _skip_msg(skipped: int, total: int, action: str = "复制") -> str:
        if total == 1:
            return f"这张图片的原文件找不到了，没法{action}"
        return f"选中的 {skipped} 张图片没法一起{action}，请单选一张"

    def _text_only(self, items: list[Item]) -> list[Item]:
        """快速上屏用的列表只留文本（纯文本 + 富文本 + 链接）。

        图片、文件、文件夹塞不进一个光标位置，放在这些弹出窗口里只会碍事。
        """
        return [it for it in items if it.kind == KIND_TEXT]

    def _in_history(self, items: list[Item]) -> bool:
        """这些条目是不是都来自「历史」库。

        只有从历史里取用才不该重复入库；从片段库（pin 等）取用是跨库搬运，
        必须在历史里留一条，否则「复制过什么」就查不到了。
        """
        return all((it.db_file or self.library.current_name) == HISTORY
                   for it in items)

    def _pause_capture(self) -> None:
        """让监听器这一次别记账。

        只盖住去抖那一小段就够了——内容是在调用这里之后立刻写进剪贴板的，
        监听器排的队也就是 debounce 那么久。留 300ms 余量，别盖太长，
        否则用户紧接着做的下一次真实复制会被一起吞掉。
        """
        self.watcher.pause(int(self.cfg["debounce_ms"]) + 300)

    def _beep(self) -> None:
        """取用成功响一声。

        以前这声音是挂在「监听器捕获到新记录」上的：单条复制改成不入库
        （见 copy_current）之后就再没人触发了，于是静音。
        所以取用路径自己负责响；多选合并那种会真的入库，交给 _on_captured
        响，别在这里重复响两遍。
        """
        # 记一下时间：紧接着如果监听器又捕获到一条（比如合并结果入库），
        # 那声就由 _on_captured 的节流挡掉，不会连响两下
        self._last_beep = time.monotonic()
        self.sound.play()

    def copy_current(self, plain: bool = False) -> None:
        items = self._selected_items()
        if not items:
            return
        self._copy_items(items, plain)

    def _copy_items(self, items: list[Item], plain: bool = False) -> None:
        """把指定条目复制到剪贴板（主列表复制、弹窗里右键复制共用）。"""
        # 从历史里取一条，默认不该再记一遍重复记录，所以让监听器别记账。
        # 但开了「取用后在顶部再记一条」时正好相反：旧版 Clipdiary 就是
        # 双击之后原来的条目留在原地变红，顶上多出一条同样的。
        # 多选合并是另一回事——合并结果是新内容，必须照常入库。
        # 条目来自片段库（pin 等）时是跨库取用，也必须在历史里留记录。
        single = len(items) == 1
        in_history = single and self._in_history(items)
        # 按纯文本复制一条带格式的条目 = 产出一条新内容（去掉格式），
        # 不管「取用后在顶部再记一条」开没开，都该在历史里留下它。
        plain_differs = bool(
            single and plain and (items[0].html or items[0].is_html))
        move_top = in_history and (
            bool(self.cfg["move_copied_to_top"]) or plain_differs)
        if in_history:
            # 从历史里取用一律自己记账：要么什么都不记（no_dup），
            # 要么由 _add_history_copy 明确加一条。不能靠监听器去猜——
            # 它会把「和上一条内容相同」当成重复跳过，导致
            # 「按纯文本复制」这种本该产生新条目的操作什么都不留下。
            self._pause_capture()

        n, skipped = self._put_to_clipboard(items, plain)
        if not n:
            if in_history:
                self.watcher.pause(0)
            self.status.showMessage(self._skip_msg(skipped, len(items), "复制"), 2500)
            return
        self._mark_used(items)
        # 单选、多选都要标红：不管你是双击、按 Ctrl+C 还是右键复制，
        # 取用过哪些条目就得看得见
        self._mark_copied(items)
        if single:
            if in_history:
                # 监听器被暂停了，声音得自己响
                self._beep()
                if move_top:
                    self._add_history_copy(items[0], plain)
        else:
            # 合并结果是监听器异步入库的，等它进来之后把它选中。
            # 加个超时兜底：万一这次捕获被跳过（比如内容和上一条完全相同），
            # 别让标记一直挂着，把后面某次无关的复制选中了
            self._await_merge_text = self._last_merge_text
            QTimer.singleShot(2500, self._clear_await_merge)
        self.view.viewport().update()
        if len(items) > 1:
            msg = f"已复制 {n} 条"
            if skipped:
                msg += f"（{skipped} 张图片跳过）"
            self.status.showMessage(msg, 2000)
        else:
            self.status.showMessage("已复制到剪贴板", 1500)

    def _copy_from_popup(self, item: Item) -> None:
        """快捷浮窗 / 就地粘贴菜单里右键：只复制到剪贴板，不往目标窗口贴。"""
        if item is not None:
            self._copy_items([item])

    def _mark_copied(self, items: list[Item]) -> None:
        """把「刚取用的这些」标红，**只对历史库生效**。

        片段库里的条目是固定收藏，不存在「刚用过」这回事（旧版也只标历史）。
        从片段库取用时连标记都不动，让历史里上次那条红标一直留着。

        顺手清掉选中：取用之后那几行本来还是选中的，选中态是蓝底白字，
        红色看不见，用户会以为没生效。清掉选中就能直接看到红字
        （另外每行左边还有一条红杠，选中状态下也认得出）。
        """
        hist = [it for it in items
                if (it.db_file or self.library.current_name) == HISTORY]
        if not hist:
            return
        items = hist
        self.delegate.mark_copied(items)
        self.view.clearSelection()
        self.view.viewport().update()

    def _clear_await_merge(self) -> None:
        self._await_merge_text = ""

    def _add_history_copy(self, item: Item, plain: bool) -> None:
        """在历史顶部再记一条（「取用后在顶部再记一条」的行为）。

        原条目留在原地不动，这里只是复制一份。按纯文本复制时把 html 去掉，
        这样它自己就是一条纯文本条目，粘贴出来也是纯文本。
        """
        new = replace(
            item,
            id=0,
            html="" if plain else item.html,
            is_html=0 if plain else item.is_html,
            created=int(time.time()),
            sort_key=0.0,
            accessed=0,
            paste_count=0,
            macro_generated=0,
            db_file="",
            depth=0,
            has_children=False,
            collapsed=False,
            slot="",
            is_last=False,
            tree_lines=[],
        )
        try:
            new_id = self._db_for(item).add_item(new)
        except Exception:
            logging.exception("复制一份到历史顶部失败")
            return
        self._new_item_id = new_id
        self._scroll_top = True
        self._reload_timer.start()

    def activate_current(self) -> None:
        # 关闭「粘贴为默认动作」时只复制，界面保持原样不消失
        if self.cfg["paste_mode"] == "clipboard":
            self.copy_current()
            return
        self.paste_current()

    def paste_clipboard_plain(self) -> None:
        """把剪贴板里现在的内容当纯文本贴出去（旧版的 Ctrl+Shift+V）。

        跟历史条目无关：只是把当前剪贴板内容去掉格式，再发一次 Ctrl+V。
        """
        # 按住热键会连发（WM_HOTKEY 自动重复），600ms 内只处理一次
        now = time.monotonic()
        if now - self._plain_paste_ts < 0.6:
            return
        self._plain_paste_ts = now

        cb = QGuiApplication.clipboard()
        md = cb.mimeData()
        text = md.text() if md is not None else ""
        if not text.strip():
            self.status.showMessage("剪贴板里没有可粘贴的文本", 2000)
            return
        target = self._paste_target()
        if not target:
            target = winutil.foreground_hwnd()
        if not target or winutil.window_pid(target) == os.getpid():
            self.status.showMessage("没有可粘贴的目标窗口", 2000)
            return
        # 转成纯文本写回剪贴板。这是我们自己的动作，别让监听器再记一条
        self._pause_capture()
        cb.setText(text)
        winutil.set_foreground(target)

        # 热键是 Ctrl+Shift+V，按下那一刻这几个键还按着。这时候发 Ctrl+V，
        # 系统看到的是「Shift 还按着 + V」——于是打出一串大写 V，不是粘贴。
        # 处理办法：立刻补发 Ctrl/Shift/V 的抬起事件，然后马上发 Ctrl+V。
        # （早先的写法是轮询等用户松手，实测拖到 250ms，手不跟手。）
        winutil.release_modifiers()
        winutil.send_key_up(winutil.VK_V)
        QTimer.singleShot(25, lambda: self._send_keys(0))
        self.status.showMessage("已按纯文本粘贴", 1500)

    def paste_current(self, plain: bool = False) -> None:
        items = self._selected_items()
        if not items:
            return
        self._do_paste(items, plain)

    def _restore_topmost(self, hwnd: int) -> None:
        if self.cfg["always_on_top"] and self.isVisible():
            winutil.set_topmost(hwnd, True)

    def _notify_pasted(self, target_title: str, n: int = 1) -> None:
        """只在状态栏写一行。不再弹托盘气泡。

        贴完目标窗口里就有东西了，用户自己看得见；托盘气泡是多余的打扰。
        """
        msg = f"已粘贴 {n} 条到 {target_title}" if n > 1 else f"已粘贴到 {target_title}"
        self.status.showMessage(msg, 2000)

    def _track_foreground(self) -> None:
        """记录最后一个**非本程序**的前台窗口，作为粘贴目标。"""
        h = winutil.foreground_hwnd()
        if not h:
            return
        try:
            if winutil.window_pid(h) == os.getpid():
                return      # 自己的窗口（主窗口 / 预览浮窗）
        except Exception:
            return
        if h != self._last_external_hwnd:
            logging.info("粘贴目标切换 -> 0x%X %r", h, winutil.window_title(h)[:40])
        self._last_external_hwnd = h
        # 顺手记下目标窗口里当前有焦点的控件（比如 DO 的过滤框）。
        # 固定模式的小窗会一直开着，用户可能过了很久才点小窗条目，
        # 只在「呼出小窗那一刻」记一次焦点早就过时了——DO 会把 Ctrl+V
        # 当成往文件列表粘文件，变成多出一个 txt，而不是进过滤框。
        try:
            ctrl = winutil.focused_control(h)
            if ctrl and winutil.belongs_to(ctrl, h):
                self._paste_focus = ctrl
        except Exception:
            pass

    def _paste_target(self) -> int:
        """选出可用的粘贴目标窗口。"""
        # 优先用持续追踪的那个：它反映「你最后一次实际操作的窗口」。
        # 打开窗口时的前台值会过时——比如你先开 ClipDesk 又切去别的程序编辑。
        for h in (self._last_external_hwnd, self._target_hwnd):
            if h and winutil.is_window(h):
                try:
                    if winutil.window_pid(h) != os.getpid():
                        return h
                except Exception:
                    continue
        return 0

    def _capture_paste_target(self) -> int:
        """记下「现在的前台窗口」，顺便记它里面正在打字的控件。

        粘贴菜单/快捷浮窗一弹出来焦点就被我们抢走了，等到真要贴的时候，
        只能靠这里存下的句柄把焦点还回去。返回捕获到的前台窗口句柄。
        """
        fg = winutil.foreground_hwnd()
        if fg and winutil.window_pid(fg) != os.getpid():
            self._target_hwnd = fg
            self._paste_focus = winutil.focused_control(fg)
        return fg

    def _do_paste(self, items: list[Item], plain: bool = False,
                  quiet: bool = False) -> None:
        """贴到目标窗口。

        quiet=True 给快捷窗口（选择浮窗 / 就地粘贴菜单）用：那两个是
        「快速上屏」，点一下就把文字打出去，不该响提示音、也不该在主列表里
        标红或置顶——那些是主界面「复制」动作的反馈，用户明确区分过。
        """
        if not items:
            return
        target = self._paste_target()

        # 没有目标窗口就别隐藏界面了，否则用户只看到窗口消失、什么都没发生
        if not target:
            single = len(items) == 1
            in_history = single and self._in_history(items)
            move_top = in_history and bool(self.cfg["move_copied_to_top"])
            if in_history:
                self._pause_capture()
            n, skipped = self._put_to_clipboard(items, plain)
            self._mark_used(items)
            if not quiet:
                self._mark_copied(items)
            self.view.viewport().update()
            if not n:
                if in_history:
                    self.watcher.pause(0)
                self.status.showMessage(self._skip_msg(skipped, len(items), "复制"), 2500)
            else:
                if in_history and not quiet:
                    self._beep()
                    if move_top:
                        self._add_history_copy(items[0], plain)
                self.status.showMessage("没有可粘贴的目标窗口，已复制到剪贴板", 2500)
            return

        delay = int(self.cfg["paste_delay_ms"])
        compat = int(self.cfg["compat_delay_ms"])

        # 粘贴 ≠ 复制。这次往剪贴板写内容只是为了发一次 Ctrl+V，
        # 剪贴板里留着这条是对的（粘完手动 Ctrl+V 还是它，符合直觉），
        # 但它不是「用户复制的东西」，不该在历史里多出一条记录。
        # 例外：内容是片段库搬过来的，那是跨库取用，历史里要有痕迹。
        from_history = self._in_history(items)
        move_top = from_history and bool(self.cfg["move_copied_to_top"])
        if from_history:
            # 同 copy_current：从历史取用一律自己记账，不靠监听器猜
            self._pause_capture()

        n, skipped = self._put_to_clipboard(items, plain)
        if not n:
            # 全是图片，粘贴个空字符串过去等于什么都没发生，直接说明
            if from_history:
                self.watcher.pause(0)       # 什么都没写进去，别白暂停一秒
            self.status.showMessage(self._skip_msg(skipped, len(items), "粘贴"), 2500)
            return
        self._mark_used(items)
        if not quiet:
            self._mark_copied(items)
            # 监听器被暂停时声音得自己响；没暂停时会由 _on_captured 响，
            # 这里再响就重复了。快捷窗口一律不响（quiet）
            if from_history:
                self._beep()
                if move_top:
                    self._add_history_copy(items[0], plain)

        hide = bool(self.cfg["hide_after_paste"])
        hwnd_self = self._native_hwnd()
        was_topmost = winutil.is_topmost(hwnd_self)

        if hide:
            self.hide()
        elif was_topmost:
            # 不隐藏时：窗口是置顶的，目标窗口会被压在下面。
            # 临时取消置顶，让它浮上来——界面没消失，只是退到后面。
            winutil.set_topmost(hwnd_self, False)

        target_title = winutil.window_title(target)[:30]

        logging.info("粘贴开始 -> 目标 0x%X %r  条数=%d  隐藏=%s  原置顶=%s",
                     target, winutil.window_title(target)[:40], n, hide, was_topmost)

        focus_ctrl = int(getattr(self, "_paste_focus", 0) or 0)
        # 贴之前再向目标窗口现查一次焦点控件：固定小窗场景里目标窗口可能
        # 在我们记录之后才换过焦点，现查到的更准；查不到就沿用之前记下的
        try:
            live = winutil.focused_control(target)
            if live and winutil.belongs_to(live, target):
                focus_ctrl = live
                self._paste_focus = live
        except Exception:
            pass

        def send():
            ok = winutil.set_foreground(target)
            restored = False
            if ok and focus_ctrl and winutil.belongs_to(focus_ctrl, target):
                # 把焦点还给原来的输入框（DOpus 过滤器、地址栏…）。
                # 不还的话 Ctrl+V 会打在整窗口上，DOpus 就变成
                # 「往文件列表粘出一个剪贴板文本.txt」
                restored = winutil.set_focus(focus_ctrl)
            logging.info("激活目标 0x%X 成功=%s 焦点还原=%s  当前前台 0x%X %r",
                         target, ok, restored, winutil.foreground_hwnd(),
                         winutil.window_title(winutil.foreground_hwnd())[:40])
            if not ok and not hide:
                # 激活失败：这时不能把按键发给自己的搜索框，隐藏后再试
                self.hide()
                QTimer.singleShot(60, lambda: winutil.set_foreground(target))
            QTimer.singleShot(delay, lambda: self._send_keys(compat))
            self._notify_pasted(target_title, n)
            if not hide and was_topmost:
                # 粘贴时为了让目标窗口浮上来临时取消了置顶，这里补回来，
                # 否则窗口会一直「掉」在普通层，用户以为置顶失效了
                QTimer.singleShot(900, lambda: self._restore_topmost(hwnd_self))

        QTimer.singleShot(70, send)

    def _mark_used(self, items: list[Item]) -> None:
        """记「用过」。多选里的图片没被复制，不算用过。"""
        for it in items:
            if len(items) == 1 or it.kind != KIND_IMAGE:
                self._db_for(it).mark_used(it.id)

    def _send_keys(self, extra_delay: int) -> None:
        def go():
            winutil.send_ctrl_v(shift_insert=False)
            winutil.send_key_up()
        if extra_delay > 0:
            QTimer.singleShot(extra_delay, go)
        else:
            go()

    # ------------------------------------------------------------ 选中预览
    def _peek_should_stay(self) -> bool:
        """悬浮窗正在被操作（鼠标在上面 / 它是当前活动窗口）时，刷新列表别把它收掉。

        典型场景：在悬浮窗「文本」里选中文字 Ctrl+C，剪贴板捕获会刷新历史列表，
        之前这里会顺手 hide_peek，导致想连续复制几段时窗口一下就没了。
        """
        pk = getattr(self, "peek", None)
        if pk is None or not pk.isVisible():
            return False
        try:
            if pk.isActiveWindow() or pk.mouse_inside():
                return True
        except Exception:
            pass
        return False

    def _on_view_scrolled(self, *_a) -> None:
        # 鼠标在悬浮窗上时，列表的滚动（多为程序触发的刷新）不该把悬浮窗收掉
        pk = getattr(self, "peek", None)
        if pk is not None and pk.isVisible():
            try:
                if pk.mouse_inside():
                    return
            except Exception:
                pass
            pk.hide_peek()

    def _on_escape(self) -> None:
        """Esc 先收起预览浮窗，再按一次才隐藏窗口。"""
        if getattr(self, "peek", None) is not None and self.peek.isVisible():
            self.peek.hide_peek()
        else:
            self.hide()

    def _on_current_changed(self, *_) -> None:
        # 键盘上下翻 / 点选换条目：预览跟着选中走。这里必须清掉鼠标悬停行，
        # 否则键盘翻页时浮窗还赖在鼠标最后划过的那一行上
        self._hover_index = None
        self._peek_timer.start()

    def _on_row_hovered(self, idx) -> None:
        """鼠标划过某一行就预览那一条，不用先选中它。

        划到条目之间的空白处 → 收起浮窗。
        浮窗已经开着的时候立刻换内容：再走 400ms 延迟的话，用户看到的是
        「上一条的浮窗被延长了」，而不是「切到了新的一条」。
        """
        if not idx.isValid():
            self._hover_index = None
            if self.peek.isVisible():
                if self.peek.mouse_inside():
                    return
                # 鼠标正从条目移向浮窗：给它一点时间，别立刻消失
                self._peek_leave_timer.start(260)
            return
        if (self._hover_index is not None and idx.isValid()
                and idx.row() == self._hover_index.row()):
            return          # 同一行重复触发（hovered 和 entered 都发了）
        self._peek_leave_timer.stop()
        self._hover_index = idx
        if self.peek.isVisible():
            self._show_peek()
        else:
            self._peek_timer.start()

    def _on_peek_edited(self, item, new_text: str) -> None:
        """悬浮窗「文本」模式里保存：写库并刷新列表。"""
        if item is None or not item.id:
            return
        text = str(new_text or "")
        first = (text.strip().splitlines() or [""])[0][:200]
        fields = {"content": text, "title": first, "html": "", "is_html": 0}
        try:
            fields["hash"] = storage.text_hash(text)
        except Exception:
            pass
        try:
            self._db_for(item).update_item(item.id, **fields)
        except Exception:
            logging.exception("保存悬浮窗编辑失败")
            return
        self.peek.hide_peek()
        self.reload()
        self.status.showMessage("已保存修改", 2000)

    def _on_peek_burst_copy(self, item, text: str) -> None:
        """悬浮窗大爆炸里点「复制」：存历史并写剪贴板，浮窗不关。"""
        if item is None or not str(text or "").strip():
            return
        self._save_text_item_and_copy(text, item, "已复制并存入历史")

    def _on_peek_burst_ok(self, item, text: str) -> None:
        """悬浮窗大爆炸里点「确定」：存历史并写剪贴板，收起浮窗。"""
        if item is not None and str(text or "").strip():
            self._save_text_item_and_copy(text, item,
                                          "已炸开拼好：已复制并存入历史")
        self.peek.hide_peek()

    def _image_items_in_list(self) -> list[Item]:
        """当前列表里的所有图片条目（给大图查看窗口的上一张/下一张用）。"""
        out: list[Item] = []
        try:
            n = self.model.rowCount()
            for i in range(n):
                it = self.model.item_at(i)
                if it is not None and it.kind == KIND_IMAGE:
                    out.append(it)
        except Exception:
            pass
        return out

    def _open_image_viewer(self, item) -> None:
        """打开独立大图查看窗口（参考 KwikPaste：缩放/旋转/复制/另存/切换）。"""
        if item is None or item.kind != KIND_IMAGE:
            return
        if self.image_viewer is None:
            self.image_viewer = ImageViewerWindow(self.cfg)
        items = self._image_items_in_list()
        self.image_viewer.show_item(item, items)
        self.peek.hide_peek()

    def _on_peek_activated(self, item) -> None:
        """点悬浮窗里的图片 → 打开独立大图查看窗口。"""
        if item is None:
            return
        if item.kind == KIND_IMAGE:
            self._open_image_viewer(item)

    def _on_peek_mouse_entered(self) -> None:
        self._peek_leave_timer.stop()
        self._peek_timer.stop()

    def _on_peek_mouse_left(self) -> None:
        # 鼠标离开浮窗：没停在任何条目上就准备收起；停回条目则由悬停逻辑接管
        if self._hover_index is None and self.peek.isVisible():
            self._peek_leave_timer.start(120)

    def _hide_peek_if_away(self) -> None:
        if not self.peek.isVisible():
            return
        if self.peek.mouse_inside():
            return
        if self._hover_index is not None:
            return          # 鼠标又回到某条目上了
        self.peek.hide_peek()

    def _show_peek(self) -> None:
        if not self.cfg.get("preview_on_hover", True):
            return
        if self._suppress_peek:
            return
        if not self.isVisible():
            return
        idx = self._hover_index
        if idx is None or not idx.isValid():
            # 「选中即预览」这条路只在窗口激活时走。窗口没焦点时它没道理弹，
            # 否则后台换选中/定时器到点，鼠标离窗口老远也会冒出预览。
            if not self.isActiveWindow():
                return
            idx = self.view.currentIndex()
        else:
            # 悬停预览不要求焦点，但必须确认鼠标真的在列表里面（有些环境下
            # hover 事件会比鼠标真正进入视口早一步/晚一步，凑近就弹）
            vp = self.view.viewport()
            if not vp.rect().contains(vp.mapFromGlobal(QCursor.pos())):
                return
        if not idx.isValid():
            return
        item = self.model.item_at(idx.row())
        if not item:
            return
        r = self.view.visualRect(idx)
        if not r.isValid() or r.height() <= 1:
            return
        tl = self.view.viewport().mapToGlobal(r.topLeft())
        br = self.view.viewport().mapToGlobal(r.bottomRight())
        self.peek.show_item(item, QRect(tl, br), self.frameGeometry())

    def eventFilter(self, obj, ev):
        # 这个过滤器挂在 QApplication 上，界面还没搭完就会被调用，
        # 所以 view / clip_strip 一律 getattr 取，别直接 self.view
        view = getattr(self, "view", None)
        strip = getattr(self, "clip_strip", None)
        peek = getattr(self, "peek", None)
        # F2：应用级拦截。QAction/QShortcut 都会在 shortcut 阶段把 F2 吞掉，
        # 到不了 keyPressEvent，只能在这一层截。
        # 模态对话框（编辑器/设置）打开时不拦，否则会一层层叠着弹。
        if (ev.type() == QEvent.KeyPress
                and ev.key() in (Qt.Key_F2, Qt.Key_F3)
                and ev.modifiers() == Qt.NoModifier
                and self.isVisible()
                and QApplication.activeModalWidget() is None
                # 焦点在主窗口里才响应：大爆炸是非模态窗口，
                # 在它里面再按 F3 不该又开一个
                and QApplication.activeWindow() is self):
            if ev.key() == Qt.Key_F2:
                self.edit_current()
            else:
                self.burst_current()
            return True
        if view is not None and obj is view.viewport():
            if ev.type() == QEvent.Wheel:
                if peek is not None:
                    peek.hide_peek()
            elif ev.type() == QEvent.Leave:
                # 移到浮窗上时不收；离开视口先给过渡时间
                if (peek is not None and peek.isVisible()
                        and not peek.mouse_inside()):
                    self._peek_leave_timer.start(260)
        if (obj is not None and isinstance(obj, QMenu)
                and bool(obj.property("cd_paste_menu"))
                and ev.type() == QEvent.KeyPress and ev.key() == Qt.Key_Space):
            # 空格当回车：触发当前项 / 展开当前子菜单。直接转发一个回车，
            # 菜单原有的键盘逻辑（含子菜单）全复用，不用另写一套
            QApplication.sendEvent(obj, QKeyEvent(
                QEvent.KeyPress, Qt.Key_Return, ev.modifiers(), chr(13)))
            return True
        if (obj is not None and isinstance(obj, QMenu)
                and bool(obj.property("cd_paste_menu"))
                and bool(obj.property("cd_pinned"))
                and ev.type() == QEvent.MouseButtonRelease
                and ev.button() == Qt.LeftButton):
            # 固定模式：左键点条目自己触发动作，不让 QMenu 顺手把菜单收掉
            act = obj.actionAt(ev.position().toPoint())
            if act is not None and act.menu() is None and act.isEnabled():
                if act.data() is not None:
                    act.trigger()
                    return True
                if act.text() and not act.isSeparator():
                    act.trigger()
                    return True
        if (obj is not None and isinstance(obj, QMenu)
                and bool(obj.property("cd_paste_menu"))
                and ev.type() == QEvent.MouseButtonPress
                and ev.button() == Qt.RightButton):
            # 右键菜单项 = 只复制到剪贴板，不贴出去；收起整条菜单链
            act = obj.actionAt(ev.position().toPoint())
            it = act.data() if act is not None else None
            if it is not None:
                for _ in range(8):
                    pop = QApplication.activePopupWidget()
                    if not isinstance(pop, QMenu):
                        break
                    pop.close()
                top = getattr(self, "_paste_menu", None)
                if top is not None and not bool(top.property("cd_pinned")):
                    top.hide()
                self._copy_from_popup(it)
                return True
        if (obj is not None and isinstance(obj, QMenu)
                and bool(obj.property("cd_paste_menu"))):
            if (ev.type() == QEvent.WindowDeactivate
                    and obj.parent() is self
                    and not bool(obj.property("cd_pinned"))
                    and not isinstance(QApplication.activePopupWidget(), QMenu)):
                # 未固定的粘贴菜单：点到别的窗口就收起（子菜单弹着时不算）
                obj.hide()
                return False
            if ev.type() == QEvent.KeyPress and ev.key() == Qt.Key_Escape:
                pop = QApplication.activePopupWidget()
                if isinstance(pop, QMenu):
                    pop.close()
                top = getattr(self, "_paste_menu", None)
                if top is not None:
                    top.hide()
                return True
        if obj is self and ev.type() == QEvent.WindowDeactivate:
            # 失去焦点（切去别的程序）时把悬停预览收掉，别留在屏幕上。
            # 但点在悬浮窗本身（切换原文/大爆炸/文本、拖选文字）也会让主窗口失焦，
            # 这时浮窗不能收，否则一点按钮浮窗就没了
            if peek is not None and peek.isVisible():
                if peek.mouse_inside() or peek.isActiveWindow():
                    return False
                peek.hide_peek()
        # 顶部「当前剪贴板」条：跟列表条目一样，移上去弹浮窗看全文/图/文件清单
        if strip is not None and obj is strip:
            if ev.type() == QEvent.Enter:
                self._peek_clip_strip()
            elif ev.type() == QEvent.Leave:
                if peek is not None:
                    peek.hide_peek()
            elif ev.type() == QEvent.Wheel:
                # 鼠标停在这条上滚轮也要能滚列表，不然顶上 28px 是死区
                if peek is not None:
                    peek.hide_peek()
                if view is not None:
                    bar = view.verticalScrollBar()
                    bar.setValue(bar.value() - ev.angleDelta().y())
                return True
            return False
        return super().eventFilter(obj, ev)

    def _peek_clip_strip(self) -> None:
        """顶部条悬浮预览。剪贴板里的图还没落盘，直接把内存里的图交给浮窗。"""
        item = getattr(self, "_clip_item", None)
        if item is None:
            return
        pm = None
        if item.kind == KIND_IMAGE:
            img = QGuiApplication.clipboard().image()
            if img.isNull():
                return
            pm = QPixmap.fromImage(img)
        rect = self.clip_strip.rect()
        anchor = QRect(self.clip_strip.mapToGlobal(rect.topLeft()), rect.size())
        self.peek.show_item(item, anchor, self.frameGeometry(), pixmap=pm)

    def hideEvent(self, e):
        self.peek.hide_peek()
        # 设置窗、宏/触发器编辑窗现在是独立顶层窗口，不会跟着主窗口一起收，
        # 主窗口藏到托盘时把它们一并隐藏；记下名单，主窗口再显示时一起恢复
        hidden: list = []
        dlg = getattr(self, "_settings_dlg", None)
        if dlg is not None:
            try:
                if dlg.isVisible():
                    dlg.hide()
                    hidden.append(dlg)
            except Exception:
                pass
        try:
            from .macro_page import hide_open_dialogs
            hidden.extend(hide_open_dialogs())
        except Exception:
            logging.exception("隐藏编辑窗口失败")
        self._hidden_with_main = hidden
        # Esc / 关闭到托盘都会走到这里，顺手把当前位置记下来，
        # 免得用户拖完窗口就按 Esc，下次启动又回中间
        self._save_geometry()
        super().hideEvent(e)

    def preview_current(self) -> None:
        item = self._current_item()
        if item:
            if item.kind == KIND_IMAGE:
                self._open_image_viewer(item)
                return
            if self.preview is None:
                # 懒建：这个窗口 2.3MB，只在真按 F8 时才需要
                self.preview = PreviewWindow()
            self.preview.show_item(item)

    def show_context(self) -> None:
        """查看前后历史：取消搜索 + 回到这条所在的库 + 选中它滚到中间。

        搜索结果只列命中的那几条，取消搜索之后它前后的记录自然就在上下，
        这就是上下文——不用另开窗口。
        """
        item = self._current_item()
        if item is None:
            return
        self._jump_id = item.id
        # 搜索框和类型过滤都清回默认，且屏蔽信号：清一次就够，
        # 不屏蔽会各自触发一次 reload，跳转会被中间那次吃掉
        if self.search.text():
            self.search.blockSignals(True)
            self.search.clear()
            self.search.blockSignals(False)
        if self.kind_bar.currentIndex() != 0:
            self.kind_bar.blockSignals(True)
            self.kind_bar.setCurrentIndex(0)
            self.kind_bar.blockSignals(False)
        # 换库会自己 reload；同一个库时这个分支也会 reload
        self.switch_to_library(item.db_file or self.library.current_name)

    def quick_paste(self, delta: int) -> None:
        """热键直接取上一条/下一条并粘贴，窗口不用先弹出来。"""
        if not self.model.rowCount():
            return
        row = self.view.currentIndex().row()
        if row < 0:
            row = 0 if delta > 0 else self.model.rowCount() - 1
        else:
            row = max(0, min(row + delta, self.model.rowCount() - 1))
        self.view.setCurrentIndex(self.model.index(row, 0))
        item = self.model.item_at(row)
        if not item:
            return
        fg = winutil.foreground_hwnd()
        if fg and winutil.window_pid(fg) != os.getpid():
            self._target_hwnd = fg
        else:
            # 从任务栏点回来时前台已经是自己，退回用持续追踪到的外部窗口
            self._target_hwnd = self._last_external_hwnd
        self._do_paste([item])

    def quick_pick(self, row: int) -> None:
        """按行首那个序号取用：数字/字母键对应的那一条，直接粘贴。

        序号只标在根节点上（子项没有编号），所以这里按 _roots 索引。
        """
        if not (0 <= row < len(self._roots)):
            return
        item = self._roots[row]
        if not item:
            return
        self.view.setCurrentIndex(self.model.index(row, 0))
        fg = winutil.foreground_hwnd()
        if fg and winutil.window_pid(fg) != os.getpid():
            self._target_hwnd = fg
        else:
            self._target_hwnd = self._last_external_hwnd
        self._do_paste([item])

    # ================================================================ 编辑
    def add_item_dialog(self) -> None:
        """新建片段：可以建文件夹，也可以把新条目塞进当前文件夹里。

        对应旧版右键菜单的 Add（Ctrl+N）：标题 + 类型 + 「子项目」。
        """
        from PySide6.QtWidgets import (
            QCheckBox, QDialog, QDialogButtonBox, QGroupBox, QRadioButton,
        )

        cur = self._current_item()
        can_nest = bool(cur and (cur.kind == KIND_FOLDER or cur.has_children))

        dlg = QDialog(self)
        dlg.setWindowTitle("新建片段")
        dlg.resize(420, 380)
        lay = QVBoxLayout(dlg)

        lay.addWidget(QLabel("标题"))
        title_edit = QLineEdit()
        title_edit.setPlaceholderText("文件夹名或片段标题")
        lay.addWidget(title_edit)

        g = QGroupBox("Add")
        gl = QVBoxLayout(g)
        rb_folder = QRadioButton("文件夹")
        rb_text = QRadioButton("文本")
        rb_text.setChecked(True)
        rb_rtf = QRadioButton("丰富文本 (RTF)")
        rb_clip = QRadioButton("剪辑")
        for rb in (rb_folder, rb_text, rb_rtf, rb_clip):
            gl.addWidget(rb)
        lay.addWidget(g)

        cb_sub = QCheckBox("子项目（放到当前选中项下面）")
        cb_sub.setEnabled(can_nest)
        if can_nest:
            cb_sub.setChecked(cur.kind == KIND_FOLDER)
        lay.addWidget(cb_sub)

        bb = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Save).setText("保存")
        bb.button(QDialogButtonBox.Cancel).setText("取消")
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        lay.addWidget(bb)

        if dlg.exec() != QDialog.Accepted:
            return
        title = title_edit.text().strip()
        if not title:
            return

        is_folder = rb_folder.isChecked()
        parent_id = cur.id if (cb_sub.isChecked() and can_nest and cur) else 0
        now = int(time.time())
        new_id = self.db.add_item(Item(
            tab_id=1,
            kind=KIND_FOLDER if is_folder else KIND_TEXT,
            title=title,
            content="" if is_folder else title,
            parent_id=parent_id,
            src_app="手动",
            created=now,
            hash=storage.text_hash(f"{now}|{title}"),
        ))
        # 片段库里新建的条目接在同层最后（顺序是用户自己排的），
        # 历史库仍然新建在最前
        if self.library.current_name != HISTORY:
            mn = self.db.conn.execute(
                "SELECT COALESCE(MIN(sort_key), 0) FROM items WHERE parent_id=?",
                (parent_id,)).fetchone()[0]
            self.db.set_sort_key(new_id, float(mn or 0) - 0.001)
        # 加到折叠着的文件夹里，先把它展开，不然用户看不到新建的东西
        if parent_id:
            self._collapsed.discard(parent_id)
        self.reload()
        self.status.showMessage(f"已新建「{title}」", 2000)

    def new_snippet(self) -> None:
        from PySide6.QtWidgets import QInputDialog, QPlainTextEdit, QDialog, QDialogButtonBox
        dlg = QDialog(self)
        dlg.setWindowTitle("新建片段")
        dlg.resize(520, 380)
        lay = QVBoxLayout(dlg)
        title_edit = QLineEdit()
        title_edit.setPlaceholderText("标题（可留空，自动取首行）")
        body = QPlainTextEdit()
        body.setPlaceholderText("内容...")
        lay.addWidget(title_edit)
        lay.addWidget(body)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        lay.addWidget(bb)
        if dlg.exec() != QDialog.Accepted:
            return
        text = body.toPlainText()
        if not text.strip():
            return
        title = title_edit.text().strip() or text.strip().splitlines()[0][:200]
        item = Item(
            tab_id=1, kind=KIND_TEXT, title=title, content=text,
            src_app="手动", created=int(time.time()),
            hash=storage.text_hash(text + str(time.time())),
        )
        self.db.add_item(item)
        self.reload()

    def edit_current(self) -> None:
        item = self._current_item()
        if not item:
            return
        if item.kind == KIND_IMAGE:
            path = storage.abs_path(item.img_path)
            if not path.exists():
                self.status.showMessage("原图文件不在了（可能被清理过）", 3000)
                return
            self._show_image_in_viewer(path)
            return

        # 编辑框改成非阻塞：开着它也能继续操作主界面
        dlg = RichEditor(item.title, item.content, item.html, self.cfg, self)
        dlg.setModal(False)
        self._editors.append(dlg)

        def cleanup(*_a, d=dlg) -> None:
            if d in self._editors:
                self._editors.remove(d)

        dlg.finished.connect(cleanup)
        dlg.accepted.connect(lambda d=dlg, it=item: self._apply_editor(d, it))
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _show_image_in_viewer(self, path) -> None:
        """用看图工具打开图片；已经开着一个就让它切到新图，别再开一个窗口。

        做法是给上次的看图窗口发 WM_DROPFILES（等于把文件拖进去），
        主流的看图软件都会在同一窗口里换图。
        """
        # 统一用 8.3 短路径：中文/空格路径有些看图软件吃不下
        arg = winutil.short_path(path)
        viewer = str(self.cfg["image_viewer_path"] or "").strip()

        # 先找「已经开着的」看图窗口：它已经占着 catalog，再启动第二个实例
        # XnViewMP 会弹 Catalog problem。直接往里丢文件换图最稳。
        view = int(getattr(self, "_img_viewer_hwnd", 0) or 0)
        if not (view and winutil.is_window(view)
                and winutil.window_pid(view) != os.getpid()):
            view = winutil.find_window_by_exe(viewer) if viewer else 0
        logging.info("打开图片: 目标窗口=0x%X 参数=%r 看图软件=%r",
                     view, arg, viewer)
        if view and winutil.drop_files(view, [arg]):
            self._img_viewer_hwnd = view
            logging.info("已把图片丢给窗口 0x%X，前台切换=%s",
                         view, winutil.set_foreground(view))
            return
        self._img_viewer_hwnd = 0

        try:
            if viewer:
                # 没开着的实例：用 ShellExecute 起一个，跟 DOpus 里那条命令
                # 的启动方式一致（不是 CreateProcess 直接子进程）
                if not winutil.shell_run(viewer, arg):
                    raise OSError("ShellExecute 启动失败")
            else:
                os.startfile(arg)
        except Exception:
            logging.exception("打开图片失败: %s（看图软件=%r）", path, viewer)
            self.status.showMessage("打开图片失败，检查设置的看图软件路径", 3500)
            return

        # 等它起来以后记住这个窗口，下次直接往里丢文件
        def remember() -> None:
            hwnd = winutil.foreground_hwnd()
            if hwnd and winutil.window_pid(hwnd) != os.getpid():
                self._img_viewer_hwnd = hwnd
                logging.info("记住看图窗口 0x%X %r", hwnd,
                             winutil.window_title(hwnd)[:30])

        QTimer.singleShot(700, remember)

    def _apply_editor(self, dlg, item: Item) -> None:
        """编辑框点保存后的落地：写库 + 刷新列表。"""
        title, text, html = dlg.values()
        fields = {"title": title, "content": text}
        if html:
            fields["html"] = html
            fields["is_html"] = 1
        else:
            fields["html"] = ""
            fields["is_html"] = 0
        self._db_for(item).update_item(item.id, **fields)
        self.reload()

    def delete_current(self) -> None:
        items = self._selected_items()
        if not items:
            return
        # 星标条目受保护，不能直接删：要先取消星标（跟清空/自动裁剪保留星标一致）
        protected = [it for it in items if it.starred]
        todo = [it for it in items if not it.starred]
        if not todo:
            self.status.showMessage("星标条目不能删除，先取消星标", 3000)
            return
        row = self.view.currentIndex().row()
        # 跨库搜索时选中的条目来自不同库，得按库分组删
        by_db: dict[str, list[int]] = {}
        for it in todo:
            by_db.setdefault(it.db_file or self.library.current_name, []).append(it.id)
        paths: list[str] = []
        for name, ids in by_db.items():
            try:
                paths += self.library.db_of(name).delete_items(ids)
            except Exception:
                logging.exception("从库 %s 删除失败", name)
        self._remove_images(paths)
        self.reload()
        if self.model.rowCount():
            self.view.setCurrentIndex(self.model.index(min(row, self.model.rowCount() - 1), 0))
        if protected:
            self.status.showMessage(
                f"已跳过 {len(protected)} 条星标条目（先取消星标才能删）", 3000)

    def to_simplified_item(self) -> None:
        """把当前这条转成简体，并在历史里新增一条转换结果。

        原条目不动：转错了还能对照原文。转出来的一样进历史库，
        跟平时复制进来的条目行为一致（能搜、能粘贴、能星标）。
        """
        item = self._current_item()
        if item is None:
            return
        src = item.content or item.title
        conv = to_simplified(src)
        if not conv.strip() or conv == src:
            self.status.showMessage("这条已经是简体，没有需要转换的字", 4000)
            return

        self._save_text_item_and_copy(conv, item, "已转成简体：已复制到剪贴板并存入历史")

    def burst_current(self) -> None:
        """大爆炸：把当前这条文字炸成词块，挑完拼成新内容（复制 + 存历史）。

        非阻塞：窗口开着的时候主界面照常能用，想再看别的条目就看，
        不用先把这个窗口关掉。
        """
        item = self._current_item()
        if item is None:
            return
        self._open_burst(item)

    def copy_and_burst(self) -> None:
        """全局热键：把前台程序里选中的内容复制过来（等于按 Ctrl+C），再炸开它。

        不能用「列表当前选中项」——按热键时你人在别的软件里选字，
        列表里选中的是上次看的那条旧条目，炸它毫无意义。
        """
        hwnd = winutil.foreground_hwnd()
        if not hwnd or hwnd == self._native_hwnd():
            # 前台就是 ClipDesk 自己：没有外部选区可复制，退化成炸当前条目
            self.burst_current()
            return
        # 热键的修饰键这会儿可能还按着（shift+alt+z），直接发 Ctrl+C 会被
        # 前台程序认成 Ctrl+Shift+Alt+C，等于什么都没复制。先松开修饰键。
        winutil.send_key_up(winutil.VK_SHIFT)
        winutil.send_key_up(winutil.VK_ALT)
        try:
            self._pre_burst_id = self.library.history.query(limit=1)[0].id
        except Exception:
            self._pre_burst_id = 0
        self.status.showMessage("已发送复制，等剪贴板…", 1500)
        # 80ms 让修饰键的 keyup 先生效，再发 Ctrl+C；之后再等去抖+入库
        QTimer.singleShot(80, self._send_copy_for_burst)
        QTimer.singleShot(520, self._burst_newest)

    def _send_copy_for_burst(self) -> None:
        if winutil.send_ctrl_c() <= 0:
            self.status.showMessage("没能把复制键发给前台程序", 2500)

    def _burst_newest(self) -> None:
        """炸历史里最新捕获到的那条（就是刚才从别的软件复制过来的）。"""
        try:
            rows = self.library.history.query(limit=3)
        except Exception:
            logging.exception("取最新条目失败")
            return
        if not rows:
            return
        item = rows[0]
        if item.id == getattr(self, "_pre_burst_id", 0):
            # 最新那条还是按热键之前的那条：说明 Ctrl+C 没复制出东西
            # （前台没选中文字 / 选中的是图片之外的不可复制内容）
            self.status.showMessage("没取到新内容：前台可能没有选中文字", 3000)
            logging.info("复制并爆炸: 没有新条目，跳过（前台无选中内容？）")
            return
        logging.info("复制并爆炸: 最新条目 id=%s kind=%s", item.id, item.kind)
        self._open_burst(item)

    def _open_burst(self, item: Item) -> None:
        text = item.content or item.title
        if not text.strip():
            self.status.showMessage("这条没有文字，炸不了", 3000)
            return
        dlg = BurstDialog(text, self.cfg, self)
        dlg.setAttribute(Qt.WA_DeleteOnClose, True)
        dlg.accepted.connect(lambda: self._on_burst_done(dlg, item))
        dlg.copy_requested.connect(lambda t: self._on_burst_copy(t, item))
        self._burst_dlg = dlg
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _on_burst_copy(self, text: str, item: Item) -> None:
        """大爆炸里的「复制」：存进历史 + 写剪贴板，窗口不关、不跳转。

        跟「确定」只差最后一步收摊，方便边改边复制。
        """
        self._save_text_item_and_copy(text, item, "已复制并存入历史")

    def _on_burst_done(self, dlg, item: Item) -> None:
        text = dlg.result_text
        if text.strip():
            self._save_text_item_and_copy(text, item,
                                          "已炸开拼好：已复制并存入历史")

    def _save_text_item_and_copy(self, text: str, src: Item | None,
                                 note: str = "") -> None:
        """把一段文本存进历史，同时写进系统剪贴板，并跳过去选中。

        繁体转简体、大爆炸共用：两边都是「生成新文本 → 用起来」。
        """
        if not text.strip():
            return
        hist = self.library.history
        tabs = hist.tabs()
        new = Item(
            tab_id=int(tabs[0]["id"]) if tabs else 1,
            kind=KIND_TEXT,
            title=" ".join(text.split())[:200],
            content=text,
            # 来源沿用原条目：从哪抄来的还是哪抄来的
            src_app=src.src_app if src else "",
            src_title=src.src_title if src else "",
            hash=storage.text_hash(text),
        )
        try:
            new_id = hist.add_item(new)
        except Exception:
            logging.exception("存入条目失败")
            self.status.showMessage("没存进去", 4000)
            return
        # 先告诉监听器「这条我自己写过、已经入库」：它照常响应这次剪贴板变化，
        # 但会认出是重复内容，不会再多记一条（不是暂停捕获那种屏蔽）
        self.watcher.note_self_write(text)
        ok = winutil.set_clipboard_text(text)
        if not ok:
            # 原生接口失败再退回 Qt 试一次，两条路都记日志，出问题能查
            QGuiApplication.clipboard().setText(text)
            ok = winutil.clipboard_text().strip() == text.strip()
        logging.info("存库并复制：写剪贴板%s（%d 字）", "成功" if ok else "失败", len(text))
        # 一律跳过去选中：用户要看到「刚存的那条在哪」
        self._jump_id = new_id
        self.switch_to_library(HISTORY)
        self.status.showMessage(note if ok else "已存进历史，但写入剪贴板失败", 4000)

    def _tag_db(self):
        """当前用于统计/保存标签的库。"""
        return self.db

    def edit_tags(self) -> None:
        """右键「设置标签…」：多选时给选中的整批记录设置同一组标签。"""
        items = self._selected_items()
        if not items:
            it = self._current_item()
            items = [it] if it else []
        if not items:
            return
        try:
            all_tags = [t for t, _ in self.db.all_tags()]
        except Exception:
            all_tags = []
        first_tags = items[0].tag_list()
        dlg = TagDialog(all_tags, first_tags, len(items), self)
        if dlg.exec() != QDialog.Accepted:
            return
        tags = dlg.tags()
        raw = ",".join(tags)
        for it in items:
            try:
                self._db_for(it).update_item(it.id, tags=raw)
                it.tags = raw
            except Exception:
                logging.exception("保存标签失败 id=%s", it.id)
        ids = {it.id for it in items}
        self.reload()
        # 刷新后把原来选的这批重新选上
        sel = self.view.selectionModel()
        sel.clearSelection()
        first = None
        for i in range(self.model.rowCount()):
            it = self.model.item_at(i)
            if it and it.id in ids:
                idx = self.model.index(i, 0)
                sel.select(idx, QItemSelectionModel.Select | QItemSelectionModel.Rows)
                if first is None:
                    first = idx
        if first is not None:
            self.view.setCurrentIndex(first)
        self.status.showMessage(
            ("已设置标签：" + "、".join(tags)) if tags else "已清空标签",
            2500)

    def _on_kind_tab_clicked(self, index: int) -> None:
        """点「星标」分类页时弹出标签下拉，可进一步按标签过滤星标。"""
        if self.kind_bar.tabData(index) == FILTER_STARRED:
            QTimer.singleShot(0, self._show_star_filter_menu)

    def _show_star_filter_menu(self) -> None:
        """星标下拉菜单：全部星标 + 各标签（带星标条数）。"""
        try:
            all_tags = [t for t, _ in self.db.all_tags()]
            counts = dict(self.db.star_tags())
        except Exception:
            all_tags, counts = [], {}
        tags = list(dict.fromkeys(list(counts.keys()) + all_tags))
        try:
            default_n = self.db.star_default_count()
        except Exception:
            default_n = 0
        m = QMenu(self)
        a_all = m.addAction("全部星标")
        a_all.setCheckable(True)
        a_all.setChecked(not self._star_filter_tag and not self._star_filter_default)
        a_all.triggered.connect(lambda: self._set_star_filter(""))
        a_def = m.addAction(f"默认星标  ({default_n})")
        a_def.setCheckable(True)
        a_def.setChecked(bool(self._star_filter_default))
        a_def.triggered.connect(
            lambda: self._set_star_filter("", default=True))
        if tags:
            m.addSeparator()
            for t in tags:
                act = m.addAction(f"{t}  ({counts.get(t, 0)})")
                act.setCheckable(True)
                act.setChecked(self._star_filter_tag == t and not self._star_filter_default)
                act.triggered.connect(lambda _=False, tt=t: self._set_star_filter(tt))
        idx = self._star_tab_index if self._star_tab_index >= 0 else self.kind_bar.currentIndex()
        m.exec(self.kind_bar.mapToGlobal(
            self.kind_bar.tabRect(idx).bottomLeft()))

    def _set_star_filter(self, tag: str, default: bool = False) -> None:
        self._star_filter_tag = tag or ""
        self._star_filter_default = bool(default) and not self._star_filter_tag
        if self._star_tab_index >= 0:
            if self._star_filter_default:
                label = "星标:默认"
            elif self._star_filter_tag:
                label = f"星标:{self._star_filter_tag}"
            else:
                label = "星标"
            self.kind_bar.setTabText(self._star_tab_index, label)
        self.reload()

    def _star_with_tag(self, tag: str) -> None:
        """右键「星标」子菜单点某个标签：把选中条目星标到该标签（再点一次取消）。"""
        items = self._selected_items()
        if not items:
            it = self._current_item()
            items = [it] if it else []
        if not items:
            return
        same = all(it.starred and (it.star_tag or "") == tag for it in items)
        for it in items:
            db = self._db_for(it)
            if same:
                db.update_item(it.id, starred=0, star_tag="")
                it.starred = 0
                it.star_tag = ""
            else:
                db.update_item(it.id, starred=1, star_tag=tag)
                it.starred = 1
                it.star_tag = tag
        ids = {it.id for it in items}
        self.reload()
        sel = self.view.selectionModel()
        sel.clearSelection()
        first = None
        for i in range(self.model.rowCount()):
            it = self.model.item_at(i)
            if it and it.id in ids:
                idx = self.model.index(i, 0)
                sel.select(idx, QItemSelectionModel.Select | QItemSelectionModel.Rows)
                if first is None:
                    first = idx
        if first is not None:
            self.view.setCurrentIndex(first)
        self.status.showMessage(
            f"已取消星标 {len(ids)} 条" if same else f"已星标到「{tag}」 {len(ids)} 条",
            2000)

    def _star_submenu(self, m: QMenu) -> None:
        """右键菜单里的「星标」子菜单：列出已设置的标签，点了就星标到该标签。"""
        sub = m.addMenu("星标")
        try:
            tags = [t for t, _ in self.db.all_tags()]
        except Exception:
            tags = []
        items = self._selected_items()
        if not items:
            it = self._current_item()
            items = [it] if it else []
        cur_tag = items[0].star_tag if items else ""
        # 条目自己挂的标签也列上（防止全局统计漏了）
        for it in items:
            for t in it.tag_list():
                if t not in tags:
                    tags.append(t)
        act_def = sub.addAction("默认星标")
        act_def.setCheckable(True)
        act_def.setChecked(any(it.starred and not (it.star_tag or "") for it in items))
        act_def.triggered.connect(lambda: self._star_with_tag(""))
        if tags:
            for t in tags:
                act = sub.addAction(t)
                act.setCheckable(True)
                act.setChecked(bool(cur_tag) and cur_tag == t)
                act.triggered.connect(lambda _=False, tt=t: self._star_with_tag(tt))
        else:
            sub.addSeparator()
            a = sub.addAction("（还没有标签，先用「设置标签…」）")
            a.setEnabled(False)
        if any(it.starred for it in items):
            sub.addSeparator()
            sub.addAction("取消星标", self.toggle_star)

    def toggle_star(self) -> None:
        """加/取消星标。多选时整批一起处理。

        规则：只要有一条还没星标就全部加星；全都星标了才全部取消。
        """
        items = self._selected_items()
        if not items:
            item = self._current_item()
            items = [item] if item else []
        if not items:
            return

        starred = 1 if not all(it.starred for it in items) else 0
        for it in items:
            self._db_for(it).update_item(it.id, starred=starred, star_tag="")

        # 刷新后把这一批重新选上，别让用户「选完就散了」
        ids = {it.id for it in items}
        self.reload()
        sel = self.view.selectionModel()
        sel.clearSelection()
        first = None
        for i in range(self.model.rowCount()):
            it = self.model.item_at(i)
            if it and it.id in ids:
                idx = self.model.index(i, 0)
                sel.select(idx, QItemSelectionModel.Select | QItemSelectionModel.Rows)
                if first is None:
                    first = idx
        if first is not None:
            self.view.setCurrentIndex(first)
        self.status.showMessage(
            f"{'已加星' if starred else '已取消星标'} {len(ids)} 条", 2000)

    def move_current(self, delta: int) -> None:
        item = self._current_item()
        if not item:
            return
        self._db_for(item).move_item(item.id, delta, newest_first=bool(self.cfg["newest_on_top"]))
        self.reload()
        # 必须按 id 找位置。原来用 row+delta 推算，一旦排序变化就指到别的条目上，
        # 表现出来就是「移动一次选中就丢了，再按又换成另一条」
        row = self.model.row_of(item.id)
        if row < 0:
            row = max(0, min(self.view.currentIndex().row(), self.model.rowCount() - 1))
        if row >= 0 and self.model.rowCount():
            self.view.setCurrentIndex(self.model.index(row, 0))

    def clear_current_tab(self) -> None:
        if QMessageBox.question(
            self, "清空", "删除当前标签下所有条目（星标保留）？"
        ) != QMessageBox.Yes:
            return
        paths = self.db.clear_tab(1, keep_starred=True)
        storage.remove_files(paths)
        self.reload()

    def vacuum_db(self) -> None:
        for name in self.library.names:
            self.library.db_of(name).vacuum()
        self.status.showMessage("所有数据库已压缩", 2000)

    def import_images(self) -> None:
        from PySide6.QtWidgets import QFileDialog
        files, _ = QFileDialog.getOpenFileNames(
            self, "导入图片", "", "图片 (*.png *.jpg *.jpeg *.bmp *.gif)"
        )
        if not files:
            return
        from PIL import Image
        added = 0
        for f in files:
            try:
                with Image.open(f) as im:
                    path, w, h, size = storage.save_pil_image(im)
                thumb = storage.make_thumb(path)
                self.db.add_item(Item(
                    tab_id=1, kind=KIND_IMAGE, title=f"Image {w}×{h}",
                    img_path=path, thumb_path=thumb, img_w=w, img_h=h,
                    img_bytes=size, src_app="导入", created=int(time.time()),
                    hash=storage.text_hash(path),
                ))
                added += 1
            except Exception:
                continue
        self.reload()
        self.status.showMessage(f"已导入 {added} 张图片", 2500)

    # ================================================================ 其他
    def _toggle_monitor(self) -> None:
        on = not self.watcher.enabled
        self.watcher.set_enabled(on)
        self.act_monitor.setChecked(on)
        rec = getattr(self, "act_record", None)
        if rec is not None:
            rec.setChecked(on)
        self.status.showMessage("剪贴板监视已" + ("开启" if on else "关闭"), 2000)

    def set_triggers_enabled(self, on: bool) -> None:
        self.cfg["triggers_enabled"] = bool(on)
        self.macros.set_enabled(bool(on))
        self.act_macro.setChecked(bool(on))
        self.status.showMessage("触发器已" + ("开启" if on else "关闭"), 2000)

    def _toggle_macros(self) -> None:
        self.set_triggers_enabled(not bool(self.cfg["triggers_enabled"]))

    def _run_macro_on_current(self, name: str) -> None:
        """对选中条目（多条逐个）的文本运行指定宏。结果走 set_text 写剪贴板。"""
        items = self._selected_items()
        if not items:
            cur = self._current_item()
            items = [cur] if cur else []
        if not items:
            return
        done = 0
        for it in items:
            text = it.content or it.title or ""
            ok, err = self.macros.run_script(name, text)
            if ok:
                done += 1
            else:
                self.status.showMessage(f"宏「{name}」执行失败：{err}", 3500)
                logging.warning("对条目 %s 运行宏「%s」失败：%s", it.id, name, err)
        if done:
            self.status.showMessage(f"已对 {done} 条运行宏「{name}」", 2000)
            self.reload()

    def _toggle_compact(self) -> None:
        on = not bool(self.cfg["compact_mode"])
        self.cfg["compact_mode"] = on
        self.act_compact.setChecked(on)
        self.delegate.clear_cache()
        self.reload()
        self.view.doItemsLayout()
        self.view.viewport().update()
        self.status.showMessage("精简模式已" + ("开启" if on else "关闭"), 1500)

    def _toggle_top(self) -> None:
        want = not bool(self.cfg["always_on_top"])
        self.cfg["always_on_top"] = want
        ok = self._apply_always_on_top()
        # 以实际生效状态回写 UI，避免按钮显示和真实状态不一致
        self.act_pin.setChecked(want if ok else (not want))
        if not ok:
            self.cfg["always_on_top"] = not want
            self.status.showMessage("置顶切换失败（窗口句柄无效）", 2500)
        else:
            self.status.showMessage("窗口已置顶" if want else "已取消置顶", 1500)

    # ================================================================ 窗口位置
    def _restore_geometry(self) -> None:
        """回到上次关闭时的位置。

        存的是外框坐标，move() 也按外框算，两边同一套坐标系，重启多少次
        都不会慢慢漂移。落点不在任何屏幕上（副屏拔了、分辨率变了）就不动，
        免得窗口出现在看不见的地方。
        """
        if not self.cfg["remember_geometry"]:
            return
        try:
            x = int(self.cfg["window_x"])
            y = int(self.cfg["window_y"])
        except (TypeError, ValueError):
            return
        if x == -1 and y == -1:
            return      # 从没记过位置。注意不能用 x<0 判断：副屏在左边时 x 本来就是负数
        # 用标题栏上的一个点判断：只要那块看得见，窗口就拖得回来
        probe = QPoint(x + 60, y + 10)
        if not any(s.availableGeometry().contains(probe) for s in QGuiApplication.screens()):
            logging.info("记住的位置 (%s,%s) 不在任何屏幕上，忽略", x, y)
            return
        self.move(x, y)
        if self.cfg["window_maximized"]:
            self.setWindowState(self.windowState() | Qt.WindowMaximized)

    def _save_geometry(self) -> None:
        if not self.cfg["remember_geometry"]:
            return
        if self.isMaximized():
            # 最大化时外框就是整个屏幕，不能拿来当位置存。
            # 只记标志，位置沿用上次记录的那个还原位置。
            if not self.cfg["window_maximized"]:
                self.cfg.update(window_maximized=True)
            return
        # 位置必须存 frameGeometry()、恢复必须用 move()，这两者是同一套
        # 坐标系，实测自洽（存 308 → move(308) → 真实外框正好落在 300）。
        # 千万别改成存 GetWindowRect：那套比 Qt 小 8px（DWM 阴影边框），
        # 和 move() 混用会每次重启往左上漂 8px。
        geo = self.frameGeometry()
        new = (geo.x(), geo.y(), self.width(), self.height(), False)
        cur = (
            int(self.cfg["window_x"]), int(self.cfg["window_y"]),
            int(self.cfg["window_w"]), int(self.cfg["window_h"]),
            bool(self.cfg["window_maximized"]),
        )
        # 位置没变就不写盘：Esc 收起会频繁触发 hideEvent，
        # 而 config 每次 update 都要落一次文件
        if new == cur:
            return
        self.cfg.update(
            window_x=new[0], window_y=new[1], window_w=new[2],
            window_h=new[3], window_maximized=new[4],
        )

    def _native_hwnd(self) -> int:
        """拿真正的主窗口句柄。

        坑：窗口还没显示时 self.winId() 会返回一个占位/辅助窗口的句柄，
        拿它去 SetWindowPos 等于把置顶打在了看不见的窗口上，
        主窗口纹丝不动——表现就是「点了置顶没反应」。
        windowHandle() 在窗口真正建立后指向的才是主窗口。
        """
        wh = self.windowHandle()
        if wh is not None:
            try:
                h = int(wh.winId())
                if h:
                    return h
            except Exception:
                pass
        return int(self.winId())

    def _apply_always_on_top(self) -> bool:
        # 用 Win32 改 Z 序，不能用 setWindowFlags（会重建窗口导致热键失效）
        try:
            h = self._native_hwnd()
            want = bool(self.cfg["always_on_top"])
            ok = winutil.set_topmost(h, want)
            logging.info("置顶应用 want=%s hwnd=0x%X 返回=%s 实际=%s 可见=%s",
                         want, h, ok, winutil.is_topmost(h), self.isVisible())
            return ok
        except Exception:
            logging.exception("置顶应用异常")
            return False

    def showEvent(self, e):
        super().showEvent(e)
        # 刚才跟着主窗口一起藏起来的设置/编辑窗，现在一起恢复显示
        hidden = getattr(self, "_hidden_with_main", None)
        if hidden:
            self._hidden_with_main = []
            for w in hidden:
                try:
                    if w is not None:
                        w.show()
                except Exception:
                    logging.exception("恢复编辑窗口失败")
        # 窗口刚显示时句柄才稳定，延迟一拍再套用置顶
        QTimer.singleShot(0, self._apply_always_on_top)

    def open_settings(self, macro_tab: int | None = None) -> None:
        # 非阻塞窗口：开着设置也能继续用主窗口
        if isinstance(macro_tab, bool):
            macro_tab = None      # QAction.triggered 传进来的 checked 参数，不是子页编号
        dlg = getattr(self, "_settings_dlg", None)
        if dlg is not None and dlg.isVisible():
            if macro_tab is not None:
                # 从帮助菜单指定「脚本/触发器」打开：已开着就切到那一页
                try:
                    dlg.tabs.setCurrentWidget(dlg.macro_page)
                    dlg.macro_page.select_tab(int(macro_tab))
                except Exception:
                    logging.exception("切换剪贴板宏标签失败")
            dlg.showNormal()
            dlg.raise_()
            dlg.activateWindow()
            return
        # parent 传 None：有 parent 的窗口在 Windows 上是「owned 窗口」，
        # 会永远浮在父窗口上面，点主窗口也压不过它。独立顶层窗口才能互相覆盖。
        dlg = SettingsDialog(self.cfg, self.db, self.sound, None,
                             macros=self.macros, macro_tab=macro_tab)
        self._settings_dlg = dlg
        dlg.accepted.connect(self._after_settings_saved)
        dlg.finished.connect(lambda _r, d=dlg: self._settings_closed(d))
        try:
            icon = self.windowIcon()
            if not icon.isNull():
                dlg.setWindowIcon(icon)
        except Exception:
            pass
        dlg.setModal(False)
        dlg.show()
        if bool(self.cfg["always_on_top"]):
            # 主窗口置顶时，设置窗口也要置顶，不然会被主窗口压在下面
            try:
                winutil.set_topmost(int(dlg.winId()), True)
            except Exception:
                logging.exception("设置窗口置顶失败")
        dlg.raise_()
        dlg.activateWindow()

    def _settings_closed(self, dlg) -> None:
        if getattr(self, "_settings_dlg", None) is dlg:
            self._settings_dlg = None
        dlg.deleteLater()

    def _after_settings_saved(self) -> None:
        self.apply_thumb_setting()
        self.reload()
        # 热键改过就要重注册，否则得重启才生效
        reload_hotkeys = getattr(self, "reload_hotkeys", None)
        if reload_hotkeys is not None:
            try:
                reload_hotkeys()
            except Exception:
                logging.exception("重新注册热键失败")
        self.status.showMessage("设置已保存", 2000)

    def create_snippet(self, mode: str = "text") -> None:
        """创建片段：选类型 → 选数据库 → 切过去并打开新条目的编辑器。

        对应旧版右键菜单的 高级 → 创建片段 → 文本 / 丰富文本(RTF) / 剪辑。
        """
        items = self._selected_items()
        if not items:
            return
        targets = [n for n in self.library.names if n != HISTORY]
        if not targets:
            QMessageBox.information(
                self, "创建片段",
                "还没有片段数据库。\n先在标签栏上右键「新建片段数据库...」建一个。")
            return

        from PySide6.QtWidgets import QInputDialog
        label = {"text": "文本", "rtf": "丰富文本 (RTF)", "clip": "剪辑"}.get(mode, "文本")
        name, ok = QInputDialog.getItem(
            self, f"创建片段 · {label}", "保存到哪个数据库：", targets, 0, False)
        if not ok or not name:
            return

        db = self.library.db_of(name)
        now = int(time.time())
        new_id = 0
        for it in items:
            new_id = db.add_item(self._snippet_item(it, mode, now))
            # add_item 默认给个最大的 sort_key（顶到最前），但片段库的顺序
            # 是用户自己整理的，新建的应该接在最下面
            db.set_sort_key(new_id, db.prev_sort_key())

        # 切到目标库，选中刚建的那条，直接打开编辑器
        self.switch_to_library(name)
        row = self.model.row_of(new_id)
        if row >= 0:
            self.view.setCurrentIndex(self.model.index(row, 0))
        self.status.showMessage(f"已在「{name}」创建片段", 2000)
        self.edit_current()

    def _snippet_item(self, it: Item, mode: str, now: int) -> Item:
        """按创建类型生成片段条目。

        text  只留纯文本（原条目是图片的话，用标题顶上）
        rtf   存 HTML；原条目没有 HTML 就把纯文本包一层
        clip  原样搬：类型、图片路径、HTML 全保留
        """
        common = dict(
            tab_id=1, src_app=it.src_app or "片段", src_title=it.src_title,
            created=now,
        )
        if it.kind == KIND_FILES:
            # 文件条目必须原样保留（kind + 路径 JSON），否则到了片段库里
            # 就变成一段 JSON 文本，双击也复制不出文件
            return Item(
                kind=KIND_FILES, title=it.title, content=it.content,
                html="", is_html=0,
                hash=storage.text_hash(f"{now}|{it.title}|files"),
                **common,
            )
        if mode == "clip":
            return Item(
                kind=it.kind, title=it.title, content=it.content, html=it.html,
                img_path=it.img_path, thumb_path=it.thumb_path,
                img_w=it.img_w, img_h=it.img_h, img_bytes=it.img_bytes,
                is_html=it.is_html,
                hash=storage.text_hash(f"{now}|{it.title}|{it.img_path}"),
                **common,
            )
        if mode == "rtf":
            html = it.html
            if not html:
                body = (it.content or it.title).replace("&", "&amp;").replace("<", "&lt;")
                html = f"<p>{body.replace(chr(10), '<br>')}</p>"
            return Item(
                kind=KIND_TEXT, title=it.title, content=it.content or it.title,
                html=html, is_html=1,
                hash=storage.text_hash(f"{now}|{it.title}|rtf"),
                **common,
            )
        return Item(
            kind=KIND_TEXT, title=it.title, content=it.content or it.title,
            html="", is_html=0,
            hash=storage.text_hash(f"{now}|{it.title}"),
            **common,
        )

    def _on_items_moved(self, src_row: int, dst_row: int) -> None:
        """拖拽排序：把源条目的 sort_key 挪到目标位置中间。

        只改排序键、不改 parent_id —— 拖拽是调顺序，不是搬家。
        """
        if self.library.current_name == HISTORY:
            return          # 历史是自动捕获的流水，不让人手工排
        n = self.model.rowCount()
        if not (0 <= src_row < n and 0 <= dst_row < n) or src_row == dst_row:
            return
        items = [self.model.item_at(i) for i in range(n)]
        src = items[src_row]
        if dst_row > src_row:
            # 往后拖：插到目标行后面
            before = items[dst_row].sort_key
            after = (items[dst_row + 1].sort_key
                     if dst_row + 1 < n else before - 1000.0)
        else:
            before = (items[dst_row - 1].sort_key
                      if dst_row > 0 else items[dst_row].sort_key + 1000.0)
            after = items[dst_row].sort_key
        new_sk = (before + after) / 2.0
        self._db_for(src).set_sort_key(src.id, new_sk)
        self.reload()
        row = self.model.row_of(src.id)
        if row >= 0:
            self.view.setCurrentIndex(self.model.index(row, 0))

    def show_quick_picker(self, start: int = 0) -> None:
        """热键弹出快捷选择浮窗：滚轮/方向键选，回车或点击直接贴。

        替代原来「盲选上一条/下一条」——那个得靠记忆猜按几次，实际没法用。
        """
        fg = self._capture_paste_target()

        # 这是「快速输入文本」用的，只要纯文本和富文本；
        # 图片、文件、文件夹粘不进去，混在里面只会碍事
        items = self._text_only(self.library.history.query(limit=2000))
        if not items:
            self.status.showMessage("历史里还没有文本", 2000)
            return

        # 上次还开着（比如固定模式 / 重复按热键）：先关掉再开新的，别叠两个
        old = getattr(self, "_picker", None)
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        picker = QuickPicker(items, start, self.cfg)
        # quiet=True：这是快速上屏，不是复制。不响提示音、不在主列表标红/置顶
        picker.picked.connect(lambda it: self._do_paste([it], quiet=True))
        # 右键：只复制到剪贴板，不往目标窗口贴
        picker.copy_requested.connect(self._copy_from_popup)
        # Ctrl+左键(后进先出) / Ctrl+右键(先进先出) 开始连续粘贴；停止按钮终止
        picker.sequence_started.connect(self._start_paste_sequence)
        picker.sequence_stop.connect(self._finish_paste_sequence)
        # 关闭小窗：固定着的（点 ×）算停止；没固定的关闭后由主窗口继承连续粘贴
        picker.closed.connect(self._on_picker_closed)
        # 关掉之后把引用放掉：Popup 只是隐藏不会销毁，一直挂着
        # 就等于把整份条目和列表项留在内存里
        # 只放掉「自己这个」引用：新窗口可能已经建好并占着 _picker 了，
        # 旧的延迟回调不能把新的引用清掉（清了下次就找不到旧的、叠出两个窗口）
        picker.closed.connect(
            lambda p=picker: QTimer.singleShot(0, lambda: self._drop_picker(p)))
        # Popup 关掉后焦点会落在我们自己身上（浏览器输入框里的光标就没了）。
        # 不论选没选条，都把焦点还给原来的窗口/输入框。
        picker.closed.connect(self._restore_focus_after_popup)
        self._picker = picker       # 持有引用，防止被回收
        picker.show_at(QCursor.pos())

    def _drop_picker(self, picker=None) -> None:
        if picker is None or self._picker is picker:
            self._picker = None

    # ------------------------------------------------------------ 连续粘贴
    def _start_paste_sequence(self, row: int, mode: str) -> None:
        """开始连续粘贴。

        lifo（Ctrl+左键，锚点变绿）：从第 1 条往下贴到被标记的这条为止。
        fifo（Ctrl+右键，锚点变紫）：从被标记的这条往上贴到第 1 条为止。
        之后由低级键盘钩子接管：你按 Ctrl+V 时先换好剪贴板，再把这次按键
        原样放行给目标窗口（不合成、不抢热键）。
        """
        picker = getattr(self, "_picker", None)
        if picker is None:
            return
        items = list(picker._items)
        if not (0 <= row < len(items)):
            return
        seq = items[:row + 1]
        if mode == "fifo":
            seq = list(reversed(seq))
        self._begin_sequence(seq, anchor_id=items[row].id, mode=mode)
        picker.set_sequence_mark(row, mode)
        picker.set_sequence_remaining(len(seq))

    def _begin_sequence(self, seq: list[Item], anchor_id: int = 0,
                        mode: str = "lifo") -> None:
        """开始一个连续粘贴序列（小窗和主界面共用），同步着色到主界面。"""
        self._seq_items = list(seq)
        self._seq_pos = 0
        if not self._keyhook.start():
            logging.warning("连续粘贴：键盘钩子安装失败")
        self._seq_mode = mode
        color = "#84DE02" if mode == "lifo" else "#9861EB"
        try:
            self.delegate.mark_sequence(anchor_id, color)
            self.view.viewport().update()
        except Exception:
            pass
        self._update_seq_label(len(self._seq_items))

    def _on_picker_closed(self) -> None:
        """小窗关闭：固定状态的关闭=停止；没固定的关闭后连续粘贴继续。"""
        picker = getattr(self, "_picker", None)
        if picker is not None and bool(getattr(picker, "_pinned", False)):
            self._finish_paste_sequence()

    def _start_sequence_from_main(self, mode: str) -> None:
        """主界面右键菜单：对当前条目开启连续粘贴。

        mode="lifo" 后进先出：从列表第 1 条贴到当前条；
        mode="fifo" 先进先出：从当前条往上贴到第 1 条。
        """
        n = self.model.rowCount()
        row = self.view.currentIndex().row()
        if n <= 0 or row < 0:
            return
        items = [self.model.item_at(i) for i in range(row + 1)]
        items = [it for it in items if it is not None and it.kind == KIND_TEXT
                 and (it.content or it.title)]
        if not items:
            self.status.showMessage("前面没有可粘贴的文本条目", 2000)
            return
        seq = list(reversed(items)) if mode == "fifo" else list(items)
        self._begin_sequence(seq, anchor_id=items[-1].id, mode=mode)

    def _seq_on_ctrl_v(self) -> bool:
        """钩子里抓到 Ctrl+V：把下一条写进剪贴板，然后放行原始按键。

        返回 True = 吞掉这次按键；返回 False = 放行让目标窗口正常粘贴。
        """
        seq = getattr(self, "_seq_items", None) or []
        if not seq:
            return False
        pos = int(getattr(self, "_seq_pos", 0) or 0)
        if pos >= len(seq):
            return False
        item = seq[pos]
        self._seq_pos = pos + 1
        last = self._seq_pos >= len(seq)
        txt = item.content or item.title or ""
        # 写剪贴板但暂停监听：连续贴出去的条目不该在历史里重复刷一堆。
        # 钩子回调里用原生接口写，稳妥不依赖 Qt 的剪贴板内部状态。
        self._pause_capture()
        if not winutil.set_clipboard_text(txt):
            try:
                QGuiApplication.clipboard().setText(txt)
            except Exception:
                pass
        # 界面更新（进度色、用过次数）放回事件循环里做，钩子回调里只干必要的
        QTimer.singleShot(0, lambda it=item: self._seq_mark_progress(it))
        if last:
            # 最后一条已经换进剪贴板，放行这次 Ctrl+V 后稍晚结束模式
            QTimer.singleShot(350, self._finish_paste_sequence)
            # 全部贴完响一声（用设置里的提示音），提示已到结尾
            QTimer.singleShot(120, self._seq_play_done_sound)
        return False

    def _seq_status_text(self) -> str:
        """底部状态行用的连续粘贴提示：先进先出 剩余 N 条。"""
        seq = getattr(self, "_seq_items", None) or []
        if not seq:
            return ""
        rem = max(0, len(seq) - int(getattr(self, "_seq_pos", 0) or 0))
        mode = "后进先出" if getattr(self, "_seq_mode", "lifo") == "lifo" else "先进先出"
        return f"{mode} 剩余 {rem} 条"

    def _update_seq_label(self, remaining: int | None = None) -> None:
        """连续粘贴状态变化：重刷底部状态行（左对齐，替代临时提示）。"""
        try:
            self._update_status()
        except Exception:
            pass

    def _seq_mark_progress(self, item: Item) -> None:
        try:
            self._mark_used([item])
        except Exception:
            pass
        rem = max(0, len(getattr(self, "_seq_items", None) or [])
                  - int(getattr(self, "_seq_pos", 0) or 0))
        self._update_seq_label(rem)
        try:
            self.delegate.mark_sequence_progress(item.id)
            self.view.viewport().update()
        except Exception:
            pass
        picker = getattr(self, "_picker", None)
        if picker is not None:
            try:
                picker.advance_sequence_progress(item.id)
                picker.set_sequence_remaining(rem)
            except Exception:
                pass

    def _seq_play_done_sound(self) -> None:
        try:
            if self.sound is not None:
                self.sound.play()
        except Exception:
            logging.exception("连续粘贴结束提示音播放失败")

    def _finish_paste_sequence(self) -> None:
        """结束连续粘贴：停掉键盘钩子，清掉锚点颜色和进度色。"""
        try:
            self._keyhook.stop()
        except Exception:
            pass
        self._seq_items = []
        self._seq_pos = 0
        self._update_seq_label(0)
        try:
            self.delegate.clear_sequence()
            self.view.viewport().update()
        except Exception:
            pass
        picker = getattr(self, "_picker", None)
        if picker is not None:
            try:
                picker.clear_sequence_mark()
            except Exception:
                pass

    def _refresh_picker_if_open(self) -> None:
        """固定的快捷浮窗还开着：重新取历史文本刷新它的列表。"""
        picker = getattr(self, "_picker", None)
        if picker is None or not picker.isVisible():
            return
        if not bool(getattr(picker, "_pinned", False)):
            return      # 普通弹窗马上就关了，不用跟着刷新
        try:
            items = self._text_only(self.library.history.query(limit=2000))
            picker.refresh_items(items)
        except Exception:
            logging.exception("刷新快捷浮窗失败")

    def _restore_focus_after_popup(self) -> None:
        """浮窗/菜单关掉后，把前台窗口和输入框焦点还回去。

        Qt 的 Popup 关闭后焦点会回到我们的窗口，用户在浏览器/DOpus 输入框里
        打字，光标就"消失"了——表现为「粘贴完还得再点一下输入框」。
        """
        tgt = int(getattr(self, "_target_hwnd", 0) or 0)
        if not tgt or not winutil.is_window(tgt):
            return
        ctrl = int(getattr(self, "_paste_focus", 0) or 0)
        fg = winutil.foreground_hwnd()
        if fg != tgt:
            if not winutil.set_foreground(tgt):
                return
        if ctrl and winutil.belongs_to(ctrl, tgt):
            winutil.set_focus(ctrl)

    def _pin_paste_menu(self, menu, on: bool) -> None:
        """粘贴菜单的「固定」：只改标记，不再切换窗口类型。

        固定 = 失焦/点外面不自动关；不固定 = 失焦自动关。
        """
        menu.setProperty("cd_pinned", bool(on))
        if hasattr(menu, "set_pinned"):
            menu.set_pinned(bool(on))
        if on:
            try:
                menu.raise_()
            except Exception:
                pass
        self._paste_menu = menu

    def show_paste_menu(self) -> None:
        """就地粘贴菜单：热键唤出。跟快捷小窗同一套：旧的关掉，马上建新的。"""
        old_pm = getattr(self, "_paste_menu", None)
        if old_pm is not None:
            try:
                old_pm.close()
            except Exception:
                pass
            self._paste_menu = None
        self._open_paste_menu()

    def _open_paste_menu(self) -> None:
        """真正创建并弹出就地粘贴菜单（列出最近几条 + 各片段库，选中即粘贴）。"""
        fg = self._capture_paste_target()
        m = _PasteMenu(self, self.cfg)
        # 圆角需要窗口透明底（不然四个角是方的白底）
        m.setAttribute(Qt.WA_TranslucentBackground, True)
        # 始终当普通无边框窗口用（不用 QMenu.popup 的弹出抓取）：
        # 这样固定/未固定、重复呼出都跟快捷小窗一样，只是普通窗口显隐
        m.setWindowFlags(Qt.Window | Qt.FramelessWindowHint
                         | Qt.WindowStaysOnTopHint)
        # 标记成「粘贴菜单」，事件过滤器里据此把空格当回车（上屏）
        m.setProperty("cd_paste_menu", True)
        m.setProperty("cd_pinned", False)
        # 让菜单里的 tooltip 能弹出来（默认 QMenu 不显示 action 的 tooltip）
        m.setToolTipsVisible(True)
        m.setStyleSheet(
            _PASTE_MENU_QSS
        )
        def style_sub(menu: QMenu) -> None:
            # 圆角要让窗口透明才露得出来
            menu.setAttribute(Qt.WA_TranslucentBackground, True)
            menu.setStyleSheet(_PASTE_MENU_QSS)

        # 顶部标题栏：按住拖动菜单，带固定 / 关闭
        hdr_action = QWidgetAction(m)
        hdr = _MenuHeader(m, lambda on, mm=m: self._pin_paste_menu(mm, on), m)
        m._hdr = hdr
        hdr_action.setDefaultWidget(hdr)
        m.addAction(hdr_action)

        tip = tips.HoverTip()
        self._menu_tip = tip      # 持有引用，否则气泡会被回收

        def bind_hover(menu: QMenu) -> None:
            """鼠标停到某一项时在旁边弹气泡显示完整内容。"""
            def on_hover(action, m=menu) -> None:
                it = action.data() if action is not None else None
                if it is None:
                    tip.hide_tip()
                    return
                r = m.actionGeometry(action)
                tip.show_for(it, QRect(m.mapToGlobal(r.topLeft()), r.size()))
            menu.hovered.connect(on_hover)

        # 这个窗口现在只放片段库和文件夹；历史记录改由快捷小窗负责，
        # 两个窗口不再都列历史，省得功能重叠、窗口也小了一圈
        others = [x for x in self.library.names if x != HISTORY]

        def add_tree(items: list[Item], menu: QMenu, limit: int = 36) -> None:
            """片段库按树显示：文件夹变成子菜单，悬停才展开它的内容。

            原来的做法是把整个库摊平成一条长菜单，文件夹和它的子条目混在
            一起分不清谁属于谁。这里按 parent_id 还原层级。
            """
            ids = {it.id for it in items}
            children: dict[int, list[Item]] = {}
            for it in items:
                pid = it.parent_id if it.parent_id in ids else 0
                children.setdefault(pid, []).append(it)

            ic_dir = self.style().standardIcon(QStyle.SP_DirIcon)
            ic_text = self.style().standardIcon(QStyle.SP_FileIcon)

            def fill(pid: int, m: QMenu) -> None:
                kids = children.get(pid, [])[:limit]
                # 顺序完全照库里的顺序，不把文件夹提前：编号也把文件夹算进去，
                # 这样跟原版一致（文件夹就是列表里的一项，只是点了才展开）
                for i, it in enumerate(kids):
                    mark = SLOT_CHARS[i] if i < len(SLOT_CHARS) else "·"
                    if it.kind == KIND_FOLDER:
                        sub = m.addMenu(ic_dir, f"({mark})  {(it.title or '（未命名文件夹）')[:46]}")
                        sub.setProperty("cd_paste_menu", True)
                        sub.setToolTipsVisible(True)
                        style_sub(sub)
                        bind_hover(sub)
                        if children.get(it.id):
                            fill(it.id, sub)
                        else:
                            sub.addAction("（空）").setEnabled(False)
                    elif it.kind == KIND_TEXT:
                        title = (it.title or it.content or it.kind_label)
                        title = title.replace(chr(10), " ")
                        a = m.addAction(ic_text, f"({mark})  {title[:46]}")
                        a.setData(it)
                        a.triggered.connect(
                            lambda _=False, item=it: self._do_paste([item], quiet=True))
                    # 图片/文件在这个菜单里粘不出效果，直接略过

            fill(0, menu)

        def add_tabs() -> None:
            for name in others:
                sub = m.addMenu(name)
                sub.setProperty("cd_paste_menu", True)
                sub.setToolTipsVisible(True)
                style_sub(sub)
                # 库可能有几千条，等它真被打开时再建，别在弹菜单时卡住
                state = {"built": False}

                def build(the_menu=sub, lib=name, flag=state) -> None:
                    if flag["built"]:
                        return
                    flag["built"] = True
                    the_menu.clear()
                    try:
                        add_tree(self.library.db_of(lib).query(limit=10000),
                                 the_menu)
                    except Exception:
                        logging.exception("读库 %s 失败", lib)

                sub.aboutToShow.connect(build)
                sub.addAction("加载中…").setEnabled(False)

        if others:
            add_tabs()
        else:
            a = m.addAction("（还没有片段库）")
            a.setEnabled(False)

        # 弹出位置：鼠标旁 or 活动窗口边
        pos = QCursor.pos()
        if str(self.cfg["paste_menu_anchor"] or "cursor") == "window" and fg:
            r = winutil.window_rect(fg)
            if r[2] > r[0]:
                pos = QPoint(r[0] + 40, r[1] + 80)

        # 用 popup 而不是 exec：
        # 1) exec 是阻塞模态循环，而我们是从热键的 native 事件回调里调过来的，
        #    在这种上下文里跑模态循环，点菜单外面不会触发关闭；
        # 2) popup 不阻塞，点任意地方都会自然收起。
        self._paste_menu = m
        m.aboutToHide.connect(tip.hide_tip)
        m.aboutToHide.connect(lambda: setattr(self, "_paste_menu", None))
        m.move(pos)
        m.show()
        m.raise_()
        m.activateWindow()
        QTimer.singleShot(0, m.apply_saved_size)

    def switch_to_library(self, name: str) -> None:
        """切到指定数据库。切换本身会触发 _on_tab_changed 完成 reload。"""
        idx = self.library.index_of(name)
        if idx < 0:
            return
        if self.tabbar.currentIndex() == idx:
            self.library.select_name(name)
            self.db = self.library.db
            self.reload()
        else:
            self.tabbar.setCurrentIndex(idx)

    def _view_menu(self, pos: QPoint) -> None:
        idx = self.view.indexAt(pos)
        # 右键点在「已选中」的条目上时不要动当前项：setCurrentIndex 会把多选
        # 塌成一条，导致随后的星标/复制/删除只作用在一条上
        if idx.isValid() and not self.view.selectionModel().isSelected(idx):
            self.view.setCurrentIndex(idx)
        # 历史库和片段库的菜单不一样：历史是自动捕获的流水，
        # 不需要手动建条目/文件夹，也没有树可折叠
        in_history = self.library.current_name == HISTORY
        m = QMenu(self)
        m.addAction("预览", self.preview_current)
        m.addAction("查看前后历史", self.show_context)
        m.addSeparator()
        # 富文本条目默认带格式粘贴/复制，这两个强制走纯文本
        m.addAction("按纯文本粘贴", lambda: self.paste_current(plain=True))
        m.addAction("按纯文本复制", lambda: self.copy_current(plain=True))
        m.addSeparator()
        if not in_history:
            m.addAction("新建片段...", self.add_item_dialog)
        m.addAction("编辑", self.edit_current)
        m.addAction("删除", self.delete_current)
        m.addAction("繁体转简体", self.to_simplified_item)
        m.addAction("大爆炸", self.burst_current)
        sub_macro = m.addMenu("运行宏")
        try:
            script_names = [str(sc.get("name", "")) for sc in self.macros.scripts()
                            if str(sc.get("name", "")).strip()]
        except Exception:
            script_names = []
        if script_names:
            for nm in script_names:
                sub_macro.addAction(
                    nm, lambda _=False, n=nm: self._run_macro_on_current(n))
        else:
            sub_macro.addAction("（没有宏）").setEnabled(False)
        m.addSeparator()
        m.addAction("先进先出", lambda: self._start_sequence_from_main("fifo"))
        m.addAction("后进先出", lambda: self._start_sequence_from_main("lifo"))
        a_stop = m.addAction("停止连续", self._finish_paste_sequence)
        a_stop.setEnabled(bool(getattr(self, "_seq_items", None)))
        sub = m.addMenu("创建片段")
        sub.addAction("文本", lambda: self.create_snippet("text"))
        sub.addAction("丰富文本 (RTF)", lambda: self.create_snippet("rtf"))
        sub.addAction("剪辑", lambda: self.create_snippet("clip"))
        self._star_submenu(m)
        m.addAction("设置标签…", self.edit_tags)
        if not in_history:
            m.addSeparator()
            m.addAction("折叠全部", lambda: self.collapse_all(False))
            m.addAction("折叠除当前外的全部", lambda: self.collapse_all(True))
        m.addSeparator()
        m.addAction(self.act_compact)
        m.exec(self.view.viewport().mapToGlobal(pos))

    def about(self) -> None:
        total = images = img_bytes = 0
        for name in self.library.names:
            st = self.library.db_of(name).stats()
            total += st["total"]
            images += st["images"]
            img_bytes += st["img_bytes"]
        QMessageBox.about(
            self, "关于 AIclip",
            f"<b>AIclip</b><br>个人剪贴板管理器<br><br>"
            f"{len(self.library.names)} 个数据库，共 {total} 条，图片 {images} 张，"
            f"占用 {storage.human_size(img_bytes)}<br>"
            f"数据目录：{storage.DATA_DIR}",
        )

    def quit_app(self) -> None:
        try:
            self._keyhook.stop()
        except Exception:
            pass
        self._save_geometry()
        self.watcher.stop()
        self.library.close_all()
        QGuiApplication.quit()

    # ================================================================ 窗口
    def show_window(self) -> None:
        """从托盘/热键唤起。记录调用前的前台窗口作为粘贴目标。"""
        fg = winutil.foreground_hwnd()
        if fg and fg != int(self.winId()):
            self._target_hwnd = fg
        self.showNormal()
        self._apply_always_on_top()
        self.raise_()
        self.activateWindow()
        self.search.setFocus()
        self.search.selectAll()

    def closeEvent(self, e) -> None:
        if self.cfg["close_to_tray"]:
            e.ignore()
            self.hide()
        else:
            self.quit_app()
