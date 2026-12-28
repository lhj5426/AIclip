"""Window aim button and process picker dialog."""
from __future__ import annotations

from PySide6.QtCore import QFileInfo, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QDialog, QDialogButtonBox,
    QFileIconProvider, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QToolButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout,
)

from .. import winutil


class _AimButton(QToolButton):
    """Aim button: press and drag onto a window; release emits that window handle."""

    hwnd_picked = Signal(int)

    def __init__(self, tip: str = "", parent=None):
        super().__init__(parent)
        self.setText("◎")
        self.setToolTip(tip)
        self.setFixedWidth(30)
        self.setCursor(Qt.CrossCursor)
        self._dragging = False

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.LeftButton:
            self._dragging = True
            QApplication.setOverrideCursor(Qt.CrossCursor)

    def mouseReleaseEvent(self, e) -> None:
        if not self._dragging:
            return
        self._dragging = False
        try:
            QApplication.restoreOverrideCursor()
        except Exception:
            pass
        hwnd = winutil.cursor_window_hwnd()
        if hwnd:
            self.hwnd_picked.emit(int(hwnd))


class ProcessPickerDialog(QDialog):
    """Choose an application: two columns (app / path), icons, filter, drag aim."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("选择应用程序")
        self.resize(700, 560)
        self._apps = winutil.list_process_windows()
        self._provider = QFileIconProvider()
        self._icons: dict = {}

        lay = QVBoxLayout(self)
        self.tree = QTreeWidget()
        self.tree.setColumnCount(2)
        self.tree.setHeaderLabels(["应用程序", "路径"])
        self.tree.setRootIsDecorated(False)
        self.tree.setAlternatingRowColors(True)
        self.tree.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tree.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tree.header().setStretchLastSection(True)
        self.tree.setColumnWidth(0, 240)
        self.tree.itemDoubleClicked.connect(lambda *_: self.accept())
        lay.addWidget(self.tree, 1)

        row = QHBoxLayout()
        self.btn_aim = _AimButton("将其拖拽到窗口上可自动选中列表中该窗口对应的进程")
        self.btn_aim.hwnd_picked.connect(self._from_hwnd)
        row.addWidget(self.btn_aim)
        row.addWidget(QLabel("将其拖拽到窗口上可自动选中该进程"))
        row.addStretch(1)
        self.ed_search = QLineEdit()
        self.ed_search.setPlaceholderText("过滤器...")
        self.ed_search.setFixedWidth(180)
        self.ed_search.textChanged.connect(self._filter)
        row.addWidget(self.ed_search)
        btn_refresh = QPushButton("刷新")
        btn_refresh.clicked.connect(self._refresh)
        row.addWidget(btn_refresh)
        lay.addLayout(row)

        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("确定")
        bb.button(QDialogButtonBox.Cancel).setText("取消")
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self._fill()

    def _icon(self, path: str):
        if not path:
            return self._provider.icon(QFileIconProvider.IconType.File)
        ic = self._icons.get(path.lower())
        if ic is None:
            ic = self._provider.icon(QFileInfo(path))
            self._icons[path.lower()] = ic
        return ic

    def _fill(self) -> None:
        kw = self.ed_search.text().strip().lower()
        current = self.selected_name()
        self.tree.clear()
        first = None
        for app in self._apps:
            name, pid, title, path = app
            if (kw and kw not in name.lower() and kw not in str(pid)
                    and kw not in title.lower() and kw not in path.lower()):
                continue
            it = QTreeWidgetItem([name, path])
            it.setIcon(0, self._icon(path))
            it.setToolTip(0, "%s  (PID %s)" % (name, pid))
            it.setToolTip(1, title)
            it.setData(0, Qt.UserRole, name)
            self.tree.addTopLevelItem(it)
            if first is None:
                first = it
            if current and name == current:
                self.tree.setCurrentItem(it)
                first = it
        if self.tree.currentItem() is None and first is not None:
            self.tree.setCurrentItem(first)

    def _filter(self, text: str = "") -> None:
        self._fill()

    def _refresh(self) -> None:
        self._apps = winutil.list_process_windows()
        self._fill()

    def _from_hwnd(self, hwnd: int) -> None:
        pid = winutil.window_pid(hwnd)
        name = winutil.process_name(pid, strip_ext=False) if pid else ""
        if not name:
            return
        path = winutil.process_path(pid) if pid else ""
        for i in range(self.tree.topLevelItemCount()):
            it = self.tree.topLevelItem(i)
            if it.data(0, Qt.UserRole) == name:
                self.tree.setCurrentItem(it)
                self.tree.scrollToItem(it)
                return
        it = QTreeWidgetItem([name, path])
        it.setIcon(0, self._icon(path))
        it.setToolTip(0, "%s  (PID %s)" % (name, pid))
        it.setToolTip(1, winutil.window_title(hwnd))
        it.setData(0, Qt.UserRole, name)
        self.tree.insertTopLevelItem(0, it)
        self.tree.setCurrentItem(it)

    def selected_name(self) -> str:
        it = self.tree.currentItem()
        return str(it.data(0, Qt.UserRole)) if it is not None else ""
